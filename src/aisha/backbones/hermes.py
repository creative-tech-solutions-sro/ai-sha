"""Hermes backbone — drives the Hermes Agent CLI headlessly.

Confirmed contract (docs/audit/hermes.md §9):

    hermes -z "PROMPT" [--provider P --model M] [--usage-file path]
    # stdout = final response text ONLY; exit codes: 0 ok · 1 no text ·
    # 2 failed/partial · 130 interrupted. `--usage-file` JSON is written even
    # on failure (tokens, cost, completed/failed/partial, turn_exit_reason).
    # `-z` spawns/attaches a gateway daemon (cold start boots one) and runs
    # unattended (approvals bypassed).

Probe order falls back to `hermes chat -q/-Q` for older builds. Override the
invocation entirely with [backbones.hermes] options.args_template.
"""

from __future__ import annotations

import asyncio
import json
import os
import shutil
import tempfile
import urllib.error
import urllib.request
from collections.abc import AsyncIterator
from pathlib import Path
from urllib.parse import urlparse

from ..core.events import (
    ErrorEvent,
    Event,
    RunFinished,
    StatusEvent,
    TextDelta,
    Usage,
    UsageEvent,
)
from .base import BackboneRequest, Health

# candidate one-shot invocations (probe order — `-z` is the confirmed one)
_CANDIDATES: list[list[str]] = [
    ["-z", "{prompt}"],
    ["--oneshot", "{prompt}"],
    ["chat", "-q", "{prompt}"],
    ["chat", "-Q", "{prompt}"],
    ["--prompt", "{prompt}"],
    ["-p", "{prompt}"],
]

def _first_line(text: str) -> str:
    """First descriptive line of a soul/prompt (same rule as harness_sync)."""
    fallback = ""
    for line in (text or "").splitlines():
        line = line.strip()
        if not line:
            continue
        if not fallback:
            fallback = line.lstrip("#").strip()
        if not line.startswith("#"):
            return line[:160]
    return fallback[:160]


_ONESHOT_PREFIXES = ("-z", "--oneshot")
_EXIT_MEANING = {
    1: "completed turn produced no text",
    2: "failed or partial run (budget/stopped), or a usage error",
    130: "interrupted",
}


class HermesBackbone:
    id = "hermes"
    label = "Hermes Agent (CLI)"

    def __init__(self, config):
        self.config = config
        bcfg = config.backbones.get("hermes")
        self._cmd: list[str] = list(bcfg.command) if bcfg and bcfg.command else ["hermes"]
        opts = bcfg.options if bcfg else {}
        self._args_template: list[str] | None = (
            list(opts["args_template"]) if opts.get("args_template") else None)
        # hermes provider names differ from AISHA's catalog ids (audit §3),
        # so model forwarding is opt-in: options.pass_model = true
        self._pass_model = bool(opts.get("pass_model", False))
        self._working_template: list[str] | None = None
        # -- remote admin login ([backbones.hermes.options]) ----------------
        # admin_url = "http://<admin-ip>:9119"   (or admin_ip + admin_port)
        # admin_username / admin_password (env HERMES_ADMIN_PASSWORD wins)
        # admin_provider = "basic" (dashboard password-login provider)
        self.admin_url = self._resolve_admin_url(opts)
        self.admin_username = str(opts.get("admin_username") or "")
        self.admin_password = (os.environ.get("HERMES_ADMIN_PASSWORD")
                               or str(opts.get("admin_password") or ""))
        self.admin_provider = str(opts.get("admin_provider") or "basic")
        self._remote: dict | None = None   # cached admin session
        self._profiles_cache: tuple[float, list] | None = None
        self._memory_cache: tuple[float, dict] | None = None
        # SKILL.md content by skill name — hermes skills are mostly global
        # per home, so one fetch per unique name serves every profile
        self._skill_cache: dict[str, str] = {}
        # Fall back to the cached session file (0600, under data_dir — never
        # in the tracked aisha.toml) so re-login keeps working after cookies
        # expire even when the toml only has admin_url/admin_username.
        if not (self.admin_url and self.admin_username and self.admin_password):
            try:
                spath = self._session_path()
                sess = (json.loads(spath.read_text(encoding="utf-8"))
                        if spath.is_file() else {})
            except (ValueError, OSError):
                sess = {}
            if isinstance(sess, dict):
                if not self.admin_url:
                    self.admin_url = str(sess.get("url") or "").rstrip("/")
                if not self.admin_username:
                    self.admin_username = str(sess.get("user") or "")
                if not self.admin_password:
                    self.admin_password = str(sess.get("password") or "")

    @staticmethod
    def _resolve_admin_url(opts: dict) -> str:
        url = str(opts.get("admin_url") or "").strip()
        if url:
            return url.rstrip("/")
        ip = str(opts.get("admin_ip") or "").strip()
        if not ip:
            return ""
        if "://" not in ip:
            ip = "http://" + ip
        port = int(opts.get("admin_port") or 9119)
        if urlparse(ip).port is None:
            ip = f"{ip.rstrip('/')}:{port}"
        return ip.rstrip("/")

    def _binary(self) -> str | None:
        return shutil.which(self._cmd[0])

    def _env(self) -> dict[str, str]:
        env = {**os.environ, **{k: str(v) for k, v in
                                (self.config.env or {}).items()}}
        mode = getattr(getattr(self.config, "approval", None), "mode", "dangerous")
        if mode == "never":
            # unattended: let hermes run tools without approval prompts
            env.setdefault("HERMES_YOLO_MODE", "1")
        return env

    # ------------------------------------------------------------------
    # remote admin login — Hermes dashboard on the admin box (default
    # port 9119), username/password via POST /auth/password-login
    # (provider "basic"), session cookies verified with GET /api/auth/me.
    # ------------------------------------------------------------------

    def _session_path(self) -> Path:
        return Path(self.config.data_dir) / "backbone-hermes-remote.json"

    @staticmethod
    def _parse_set_cookies(headers) -> dict[str, str]:
        out: dict[str, str] = {}
        for h in headers.get_all("Set-Cookie") or []:
            first = h.split(";", 1)[0].strip()
            if "=" in first:
                k, v = first.split("=", 1)
                if k.strip():
                    out[k.strip()] = v.strip()
        return out

    @staticmethod
    def _cookie_header(cookies: dict[str, str]) -> str:
        return "; ".join(f"{k}={v}" for k, v in cookies.items())

    def _remote_request(self, base: str, path: str, cookies: dict[str, str],
                        payload: dict | None, timeout: float):
        """One HTTP call against the remote dashboard. Returns (status, body)."""
        url = base.rstrip("/") + path
        data = None
        headers = {"Accept": "application/json"}
        if payload is not None:
            data = json.dumps(payload).encode("utf-8")
            headers["Content-Type"] = "application/json"
        if cookies:
            headers["Cookie"] = self._cookie_header(cookies)
        req = urllib.request.Request(url, data=data, headers=headers,
                                     method="POST" if data is not None
                                     else "GET")
        try:
            with urllib.request.urlopen(req, timeout=timeout) as resp:
                return resp.status, resp.read().decode("utf-8", "replace"), \
                    self._parse_set_cookies(resp.headers)
        except urllib.error.HTTPError as exc:
            body = ""
            try:
                body = exc.read().decode("utf-8", "replace")[:200]
            except Exception:  # noqa: BLE001
                pass
            return exc.code, body, {}
        except (urllib.error.URLError, OSError, TimeoutError) as exc:
            return 0, f"{type(exc).__name__}: {exc}", {}

    def _load_remote_session(self) -> dict | None:
        if self._remote is not None:
            return self._remote
        path = self._session_path()
        try:
            if path.is_file():
                data = json.loads(path.read_text(encoding="utf-8"))
                if isinstance(data, dict) and data.get("cookies"):
                    self._remote = data
        except (ValueError, OSError):
            pass
        return self._remote

    def _save_remote_session(self) -> None:
        path = self._session_path()
        try:
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(json.dumps(self._remote or {}, indent=2),
                            encoding="utf-8")
            try:
                path.chmod(0o600)
            except OSError:
                pass
        except OSError:
            pass

    def _remote_login_sync(self, base: str, provider: str, username: str,
                           password: str, timeout: float) -> dict:
        code, body, set_cookies = self._remote_request(
            base, "/auth/password-login",
            {}, {"provider": provider, "username": username,
                 "password": password}, timeout)
        if code != 200:
            return {"ok": False, "url": base,
                    "error": f"login HTTP {code}: {body[:120]}" if code
                    else body[:160]}
        cookies = set_cookies
        if not cookies.get("hermes_session_at"):
            # some builds only answer via the JSON body; still try /me
            pass
        me_code, me_body, _ = self._remote_request(
            base, "/api/auth/me", cookies, None, timeout)
        user = username
        if me_code == 200:
            try:
                me = json.loads(me_body or "{}")
                user = (me.get("user") or {}).get("username") \
                    or me.get("username") or username
            except ValueError:
                pass
        elif me_code != 401:
            return {"ok": False, "url": base,
                    "error": f"/api/auth/me HTTP {me_code}: {me_body[:120]}"}
        # password is stored in the 0600 session file (data_dir, outside the
        # repo) so expired cookies can be refreshed without aisha.toml
        self._remote = {"url": base, "user": user, "provider": provider,
                        "cookies": cookies, "password": password}
        self._save_remote_session()
        return {"ok": True, "url": base, "user": user, "provider": provider,
                "logged_in": True}

    async def remote_login(self, url: str | None = None,
                           username: str | None = None,
                           password: str | None = None,
                           provider: str | None = None,
                           timeout: float = 15.0) -> dict:
        """Log in to a remote Hermes dashboard/admin endpoint.

        Falls back to the configured admin_* options when args are omitted.
        On success the session cookies are cached (and persisted under
        <data_dir>/backbone-hermes-remote.json, mode 0600).
        """
        base = (url or self.admin_url or "").strip().rstrip("/")
        if base and "://" not in base:
            base = "http://" + base
        user = (username if username is not None else self.admin_username).strip()
        pw = password if password is not None else self.admin_password
        prov = provider or self.admin_provider or "basic"
        if not base:
            return {"ok": False, "error": "no admin URL — pass --url/--ip "
                                          "or set admin_url in aisha.toml"}
        if not user or not pw:
            return {"ok": False, "url": base,
                    "error": "username and password required "
                             "(args, options, or HERMES_ADMIN_PASSWORD env)"}
        # remember what we logged in with (in-memory; toml persist is the
        # caller's job via core.toml_edit)
        self.admin_url, self.admin_username, self.admin_password = \
            base, user, pw
        self.admin_provider = prov
        return await asyncio.to_thread(self._remote_login_sync,
                                       base, prov, user, pw, timeout)

    async def remote_status(self, timeout: float = 8.0) -> dict:
        """Check (or establish) the remote admin session."""
        remote = self._load_remote_session()
        if remote is None and self.admin_url and self.admin_username \
                and self.admin_password:
            return await self.remote_login(timeout=timeout)
        if remote is None:
            return {"supported": True, "url": self.admin_url, "logged_in": False,
                    "user": ""}
        base = str(remote.get("url") or self.admin_url or "").rstrip("/")
        cookies = remote.get("cookies") or {}
        code, body, _ = await asyncio.to_thread(
            self._remote_request, base, "/api/auth/me", cookies, None, timeout)
        if code == 200:
            user = remote.get("user", "")
            try:
                me = json.loads(body or "{}")
                user = (me.get("user") or {}).get("username") \
                    or me.get("username") or user
            except ValueError:
                pass
            remote["user"] = user
            return {"supported": True, "url": base, "logged_in": True,
                    "user": user}
        if code == 401 and self.admin_username and self.admin_password:
            # session expired — re-login with the configured credentials
            return await self.remote_login(timeout=timeout)
        return {"supported": True, "url": base, "logged_in": False,
                "user": remote.get("user", ""),
                "error": f"HTTP {code}" if code else body[:120]}

    async def remote_logout(self, timeout: float = 8.0) -> dict:
        """Log out of the remote dashboard and drop the cached session."""
        remote = self._load_remote_session()
        if remote:
            base = str(remote.get("url") or self.admin_url or "").rstrip("/")
            if base:
                await asyncio.to_thread(
                    self._remote_request, base, "/auth/logout",
                    remote.get("cookies") or {}, {}, timeout)
        self._remote = None
        try:
            self._session_path().unlink(missing_ok=True)
        except OSError:
            pass
        return {"ok": True}

    def remote_summary(self) -> dict:
        """Cheap sync summary for /api/state (no network)."""
        remote = self._load_remote_session()
        return {"supported": True,
                "url": (remote or {}).get("url") or self.admin_url,
                "logged_in": bool(remote and remote.get("cookies")),
                "user": (remote or {}).get("user", "")}

    # ------------------------------------------------------------------
    # remote profiles (the dashboard's /api/profiles — each profile is one
    # agent/persona of the remote harness; SOUL.md via /api/profiles/<n>/soul,
    # skills via /api/skills?profile=<n>, memory via /api/files on memories/)
    # ------------------------------------------------------------------

    def _remote_ctx(self) -> tuple[str, dict[str, str]]:
        remote = self._load_remote_session()
        base = str((remote or {}).get("url") or self.admin_url or "").rstrip("/")
        return base, (remote or {}).get("cookies") or {}

    async def _remote_get_json(self, path: str, timeout: float = 12.0):
        """GET a JSON endpoint on the remote dashboard. None on any failure."""
        base, cookies = self._remote_ctx()
        if not base:
            return None
        code, body, _ = await asyncio.to_thread(
            self._remote_request, base, path, cookies, None, timeout)
        if code != 200:
            return None
        try:
            return json.loads(body or "{}")
        except ValueError:
            return None

    async def remote_profiles(self, timeout: float = 12.0,
                              cache_ttl: float = 0.0) -> list[dict]:
        """GET /api/profiles — the remote harness's profiles (agents).

        cache_ttl > 0 reuses a recent result (used by /api/state so polling
        the UI doesn't hammer the remote dashboard). Expired/missing cookies
        trigger one re-login with the saved credentials, then a retry.
        """
        import time
        now = time.monotonic()
        if cache_ttl and self._profiles_cache \
                and now - self._profiles_cache[0] < cache_ttl:
            return self._profiles_cache[1]
        if self._load_remote_session() is None and self.admin_url \
                and self.admin_username and self.admin_password:
            await self.remote_login(timeout=timeout)
        data = await self._remote_get_json("/api/profiles", timeout)
        if data is None and self.admin_url and self.admin_username \
                and self.admin_password:
            # session cookie expired — re-login once and retry
            await self.remote_login(timeout=timeout)
            data = await self._remote_get_json("/api/profiles", timeout)
        profiles = ([p for p in (data.get("profiles") or [])
                     if isinstance(p, dict)] if isinstance(data, dict) else [])
        self._profiles_cache = (now, profiles)
        return profiles

    async def remote_memory(self, timeout: float = 10.0,
                            cache_ttl: float = 0.0) -> dict | None:
        """GET /api/memory on the remote gateway — the active vector provider
        (ChromaDB-backed, e.g. 'odysseus_vector'), per-provider status, and
        builtin memory file sizes. Same re-login-on-401 retry as profiles."""
        import time
        now = time.monotonic()
        if cache_ttl and self._memory_cache \
                and now - self._memory_cache[0] < cache_ttl:
            return self._memory_cache[1]
        if self._load_remote_session() is None and self.admin_url \
                and self.admin_username and self.admin_password:
            await self.remote_login(timeout=timeout)
        data = await self._remote_get_json("/api/memory", timeout)
        if data is None and self.admin_url and self.admin_username \
                and self.admin_password:
            await self.remote_login(timeout=timeout)
            data = await self._remote_get_json("/api/memory", timeout)
        if isinstance(data, dict):
            self._memory_cache = (now, data)
            return data
        return None

    async def remote_profile_soul(self, name: str,
                                  timeout: float = 10.0) -> str:
        from urllib.parse import quote
        data = await self._remote_get_json(
            f"/api/profiles/{quote(name, safe='')}/soul", timeout)
        if isinstance(data, dict) and data.get("exists"):
            return str(data.get("content") or "")
        return ""

    async def remote_profile_skills(self, name: str,
                                    timeout: float = 10.0) -> list[dict]:
        """Skill names + SKILL.md content for one remote profile."""
        from urllib.parse import quote
        qname = quote(name, safe="")
        data = await self._remote_get_json(
            f"/api/skills?profile={qname}", timeout)
        out: list[dict] = []
        if isinstance(data, list):
            for s in data:
                if isinstance(s, dict) and s.get("name"):
                    out.append({"name": str(s["name"]), "content": ""})
        return out

    async def remote_skill_content(self, profile: str, skill: str,
                                   timeout: float = 10.0) -> str:
        from urllib.parse import quote
        key = skill.strip().lower()
        if key in self._skill_cache:
            return self._skill_cache[key]
        data = await self._remote_get_json(
            f"/api/skills/content?name={quote(skill, safe='')}"
            f"&profile={quote(profile, safe='')}", timeout)
        content = str(data.get("content") or "") if isinstance(data, dict) else ""
        self._skill_cache[key] = content
        return content

    async def _remote_list_dir(self, dir_path: str, profile: str,
                               timeout: float = 10.0) -> list[dict]:
        from urllib.parse import quote
        data = await self._remote_get_json(
            f"/api/files?path={quote(dir_path, safe='/')}"
            f"&profile={quote(profile, safe='')}", timeout)
        if isinstance(data, dict):
            return [e for e in (data.get("entries") or [])
                    if isinstance(e, dict)]
        return []

    async def _remote_profile_path(self, name: str,
                                   timeout: float = 10.0) -> str:
        for p in await self.remote_profiles(timeout):
            if str(p.get("name") or "") == name:
                return str(p.get("path") or "")
        return ""

    async def remote_profile_memory(self, name: str,
                                    timeout: float = 10.0) -> list[dict]:
        """memories/*.md of one remote profile as [{name, content}].

        /api/files requires ABSOLUTE paths on the remote host, so the
        profile's home path (from GET /api/profiles) is used as the base.
        """
        import base64
        from urllib.parse import quote
        home = await self._remote_profile_path(name, timeout)
        if not home:
            return []
        home = home.rstrip("/\\")
        mem_dir = f"{home}/memories"
        entries = await self._remote_list_dir(mem_dir, "", timeout)
        base_dir = mem_dir
        if not entries:
            # some layouts keep MEMORY.md at the profile root
            entries = await self._remote_list_dir(home, "", timeout)
            base_dir = home
        out: list[dict] = []
        for e in entries:
            fname = str(e.get("name") or "")
            is_dir = bool(e.get("is_directory") or e.get("type") == "dir")
            if is_dir or not fname.lower().endswith((".md", ".txt")):
                continue
            if fname.upper() in ("SOUL.MD", "AGENT.MD", "PROMPT.MD",
                                 "CONFIG.YAML"):
                continue
            if base_dir == home and fname.upper() not in ("MEMORY.MD",
                                                         "USER.MD"):
                continue
            fpath = f"{base_dir}/{fname}"
            data = await self._remote_get_json(
                f"/api/files/read?path={quote(fpath, safe='/')}", timeout)
            content = ""
            if isinstance(data, dict) and data.get("data_url"):
                try:
                    payload = str(data["data_url"]).split(",", 1)[-1]
                    content = base64.b64decode(payload).decode("utf-8",
                                                                "replace")
                except Exception:  # noqa: BLE001
                    content = ""
            out.append({"name": fname, "content": content})
        return out

    async def remote_agents(self, timeout: float = 15.0) -> list[dict]:
        """Remote profiles shaped like harness_sync.discover_agents() output."""
        base, _ = self._remote_ctx()
        profiles = await self.remote_profiles(timeout)
        agents: list[dict] = []
        for p in profiles:
            name = str(p.get("name") or "").strip()
            if not name:
                continue
            soul = await self.remote_profile_soul(name, timeout)
            skills = [s["name"] for s in
                      await self.remote_profile_skills(name, timeout)]
            mem = await self.remote_profile_memory(name, timeout)
            agents.append({
                "name": name,
                "harness": "hermes",
                "remote": True,
                "url": base,
                "profile": name,
                "path": str(p.get("path") or ""),
                "soul_file": "SOUL.md",
                "soul": soul,
                "description": str(p.get("description") or "").strip()
                or _first_line(soul),
                "skills": skills,
                "memory_files": [m["name"] for m in mem],
                "model": p.get("model"),
                "provider": p.get("provider"),
                "is_default": bool(p.get("is_default")),
            })
        return agents

    async def remote_agent_export(self, name: str,
                                  timeout: float = 20.0) -> dict:
        """Full import payload for one remote profile (soul+skills+memory)."""
        base, _ = self._remote_ctx()
        profiles = await self.remote_profiles(timeout)
        meta = next((p for p in profiles
                     if str(p.get("name") or "") == name), {})
        soul = await self.remote_profile_soul(name, timeout)
        skills = await self.remote_profile_skills(name, timeout)
        # content is cached per skill NAME (shared across profiles), so a
        # full sync-all costs one fetch per unique skill, not per profile
        for s in skills:
            s["content"] = await self.remote_skill_content(name, s["name"],
                                                           timeout)
        memory = await self.remote_profile_memory(name, timeout)
        return {
            "name": name,
            "harness": "hermes",
            "remote": True,
            "url": base,
            "profile": name,
            "path": str(meta.get("path") or ""),
            "soul_file": "SOUL.md",
            "soul": soul,
            "description": str(meta.get("description") or "").strip()
            or _first_line(soul),
            "skills": skills,
            "memory": memory,
            "model": meta.get("model"),
            "provider": meta.get("provider"),
        }

    # ------------------------------------------------------------------
    async def health(self) -> Health:
        exe = self._binary()
        remote: dict = {"supported": True, "url": self.admin_url,
                        "logged_in": False, "user": ""}
        if self.admin_url:
            try:
                remote = await self.remote_status()
            except Exception as exc:  # noqa: BLE001
                remote = {"supported": True, "url": self.admin_url,
                          "logged_in": False, "user": "",
                          "error": f"{type(exc).__name__}: {exc}"[:120]}
        if not exe:
            detail = (f"'{self._cmd[0]}' not found on PATH "
                      f"(install: hermes-agent.nousresearch.com)")
            if remote.get("url"):
                r = remote
                detail += (f" · remote admin {r['url']}: "
                           + (f"logged in as {r['user']}"
                              if r.get("logged_in") else "not logged in"))
            return Health(ok=bool(remote.get("logged_in")), detail=detail,
                          url=remote.get("url") or "", extra={"remote": remote})
        try:
            proc = await asyncio.create_subprocess_exec(
                exe, "--version",
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.PIPE,
                env=self._env())
            out, _ = await asyncio.wait_for(proc.communicate(), timeout=20)
            version = (out.decode(errors="replace") or "").strip().splitlines()
            detail = exe
            if remote.get("url"):
                detail += (f" · remote admin {remote['url']}: "
                           + (f"logged in as {remote['user']}"
                              if remote.get("logged_in") else "not logged in"))
            return Health(ok=proc.returncode == 0, url=exe,
                          version=version[0] if version else "",
                          detail=detail, extra={"remote": remote})
        except (asyncio.TimeoutError, OSError) as exc:
            return Health(ok=bool(remote.get("logged_in")), detail=str(exc),
                          url=remote.get("url") or "",
                          extra={"remote": remote})

    # ------------------------------------------------------------------
    def _model_args(self, ref: str | None) -> list[str]:
        if not ref or not self._pass_model:
            return []
        head, sep, tail = ref.partition(":")
        if sep and head and "/" not in head and tail:
            return ["--provider", head, "--model", tail]
        return ["--model", ref]

    async def _run_once(self, template: list[str], prompt: str,
                         model_ref: str | None = None,
                         timeout: float = 600.0,
                         ) -> tuple[int, str, str, dict | None]:
        """Returns (exit_code, stdout, stderr, usage_dict)."""
        exe = self._binary()
        assert exe is not None
        args = [exe, *[a.replace("{prompt}", prompt) for a in template],
                *self._model_args(model_ref)]
        usage_path: Path | None = None
        if template and template[0] in _ONESHOT_PREFIXES:
            # --usage-file has no effect outside -z (audit §9); only pass it there
            usage_path = Path(tempfile.mkdtemp(prefix="aisha-hermes-")) / "usage.json"
            args += ["--usage-file", str(usage_path)]
        proc = await asyncio.create_subprocess_exec(
            *args,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
            cwd=str(self.config.root),
            env=self._env(),
        )
        try:
            out, err = await asyncio.wait_for(proc.communicate(), timeout=timeout)
        except asyncio.TimeoutError:
            proc.kill()
            return 124, "", "[hermes timeout]", None
        stdout = out.decode(encoding="utf-8", errors="replace")
        stderr = err.decode(encoding="utf-8", errors="replace")
        usage: dict | None = None
        if usage_path and usage_path.exists():
            try:
                usage = json.loads(usage_path.read_text(encoding="utf-8"))
            except (ValueError, OSError):
                usage = None
        return proc.returncode, stdout, stderr, usage

    async def _resolve_template(self, prompt: str,
                                model_ref: str | None) -> list[str] | None:
        if self._args_template:
            return self._args_template
        if self._working_template:
            return self._working_template
        # probe with a tiny prompt (first -z run may boot a gateway daemon)
        probe = "Reply with OK only."
        for template in _CANDIDATES:
            code, out, _, _ = await self._run_once(template, probe,
                                                   model_ref, timeout=120.0)
            if code == 0 and out.strip():
                self._working_template = template
                return template
        return None

    # ------------------------------------------------------------------
    async def stream(self, req: BackboneRequest) -> AsyncIterator[Event]:
        session_id = req.session_id or "aisha"
        if not self._binary():
            remote = self._load_remote_session()
            extra = ""
            if remote and remote.get("url"):
                extra = (f" (remote admin session at {remote['url']} is "
                         f"login-only — install the CLI to run prompts)")
            yield ErrorEvent("hermes backbone: CLI not found on PATH" + extra)
            yield RunFinished(reason="error", session_id=session_id)
            return
        try:
            template = await self._resolve_template(req.prompt, req.model)
            if template is None:
                yield ErrorEvent(
                    "hermes backbone: no working one-shot invocation found — "
                    "set [backbones.hermes] options.args_template in aisha.toml "
                    "(see docs/audit/hermes.md §9)")
                yield RunFinished(reason="error", session_id=session_id)
                return
            yield StatusEvent(
                "hermes: running headless one-shot "
                "(first run starts a gateway daemon)…")
            code, stdout, stderr, usage = await self._run_once(
                template, req.prompt, req.model)

            if usage:
                tokens = {k: int(usage.get(k) or 0)
                          for k in ("input_tokens", "output_tokens")}
                if tokens["input_tokens"] or tokens["output_tokens"]:
                    yield UsageEvent(Usage(
                        input_tokens=tokens["input_tokens"],
                        output_tokens=tokens["output_tokens"]))

            text = stdout.strip()
            if code == 0:
                yield TextDelta(text or "(hermes produced no output)")
                yield RunFinished(reason="stop", session_id=session_id)
                return
            if code == 1:
                # exit 1: completed turn produced no text
                yield ErrorEvent("hermes completed but produced no text")
                yield RunFinished(reason="error", session_id=session_id)
                return
            reason_hint = ""
            if usage:
                reason_hint = str(usage.get("turn_exit_reason") or "")
            detail = reason_hint or _EXIT_MEANING.get(code, "")
            tail = (stderr.strip() or text)[:400]
            if code == 130:
                yield ErrorEvent(f"hermes interrupted{': ' + tail if tail else ''}")
                yield RunFinished(reason="aborted", session_id=session_id)
                return
            yield ErrorEvent(
                f"hermes exited {code}"
                + (f" ({detail})" if detail else "")
                + (f": {tail}" if tail else ""))
            yield RunFinished(reason="error", session_id=session_id)
        except Exception as exc:  # noqa: BLE001
            yield ErrorEvent(f"hermes backbone: {exc}")
            yield RunFinished(reason="error", session_id=session_id)

    async def aclose(self) -> None:
        return None
