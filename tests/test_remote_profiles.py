"""Remote hermes profile sync — the admin dashboard's /api/profiles surface
(profiles = the remote harness's agents), exported and imported as AISHA bots."""

from __future__ import annotations

import asyncio
import base64
import json
import threading
import urllib.parse
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import pytest

from aisha.backbones.hermes import HermesBackbone
from aisha.config import BackboneConfig
from aisha.core.harness_sync import import_agent_payload

PROFILES = [
    {"name": "default", "path": "/srv/hermes", "is_default": True,
     "description": "Main assistant", "skill_count": 1, "model": "m1"},
    {"name": "researcher", "path": "/srv/hermes/profiles/researcher",
     "description": "Deep research persona", "skill_count": 1},
]
SOULS = {
    "default": "# Default\nYou are the main assistant.\n",
    "researcher": "# Researcher\nYou research topics deeply.\n",
}
SKILLS = {"default": ["web-search"], "researcher": ["deep-dive"]}
SKILL_MD = {"web-search": "# Web search\nSearch the web.\n",
            "deep-dive": "# Deep dive\nGo deep.\n"}
MEMORY = {"default": {"MEMORY.md": "# Memory\nLikes tea.\n"},
          "researcher": {"MEMORY.md": "# Memory\nCites sources.\n",
                         "NOTES.txt": "raw notes\n"}}
MEMORY_STATUS = {
    "active": "odysseus_vector",
    "providers": [{"name": "odysseus_vector", "configured": True,
                   "available": True, "status": "ready"}],
    "builtin_files": {"memory": 4455, "user": 1371},
}


class FakeDashboard(BaseHTTPRequestHandler):
    me_fail_once = False        # /api/auth/me → 401 once (expired cookie)
    profiles_fail_once = False  # /api/profiles → 401 once
    profiles_calls = 0
    memory_fail_once = False    # /api/memory → 401 once (expired cookie)
    memory_calls = 0

    def log_message(self, *a):
        pass

    def _json(self, code, obj, cookies=None):
        body = json.dumps(obj).encode()
        self.send_response(code)
        self.send_header("Content-Type", "application/json")
        for k, v in (cookies or {}).items():
            self.send_header("Set-Cookie", f"{k}={v}; Path=/; HttpOnly")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def _authed(self):
        return "hermes_session_at=AT-TOKEN" in (self.headers.get("Cookie") or "")

    def do_POST(self):
        n = int(self.headers.get("Content-Length") or 0)
        body = json.loads(self.rfile.read(n) or b"{}")
        if self.path == "/auth/password-login":
            if body.get("username") == "admin" and body.get("password") == "pw":
                self._json(200, {"ok": True}, {"hermes_session_at": "AT-TOKEN",
                                               "hermes_session_rt": "RT",
                                               "hermes_session_provider": "basic"})
            else:
                self._json(401, {"detail": "Invalid credentials"})
        else:
            self._json(200, {"ok": True})

    def do_GET(self):
        u = urllib.parse.urlparse(self.path)
        q = urllib.parse.parse_qs(u.query)
        if not self._authed():
            return self._json(401, {"detail": "Unauthorized"})
        if u.path == "/api/auth/me":
            if FakeDashboard.me_fail_once:
                FakeDashboard.me_fail_once = False
                return self._json(401, {"detail": "Unauthorized"})
            return self._json(200, {"user": {"username": "admin"},
                                    "provider": "basic"})
        if u.path == "/api/profiles":
            FakeDashboard.profiles_calls += 1
            if FakeDashboard.profiles_fail_once:
                FakeDashboard.profiles_fail_once = False
                return self._json(401, {"detail": "Unauthorized"})
            return self._json(200, {"profiles": PROFILES})
        if u.path == "/api/memory":
            FakeDashboard.memory_calls += 1
            if FakeDashboard.memory_fail_once:
                FakeDashboard.memory_fail_once = False
                return self._json(401, {"detail": "Unauthorized"})
            return self._json(200, MEMORY_STATUS)
        if u.path.startswith("/api/profiles/") and u.path.endswith("/soul"):
            name = urllib.parse.unquote(u.path.split("/")[3])
            if name in SOULS:
                return self._json(200, {"content": SOULS[name], "exists": True})
            return self._json(200, {"content": "", "exists": False})
        if u.path == "/api/skills":
            prof = (q.get("profile") or [""])[0]
            return self._json(200, [{"name": s} for s in SKILLS.get(prof, [])])
        if u.path == "/api/skills/content":
            name = (q.get("name") or [""])[0]
            if name in SKILL_MD:
                return self._json(200, {"name": name, "content": SKILL_MD[name]})
            return self._json(404, {"detail": "not found"})
        if u.path == "/api/files":
            p = urllib.parse.unquote((q.get("path") or [""])[0])
            matches = sorted((pr for pr in PROFILES
                              if p == pr["path"] or p.startswith(pr["path"] + "/")),
                             key=lambda pr: -len(pr["path"]))
            prof = matches[0]["name"] if matches else None
            home = matches[0]["path"] if matches else None
            if home and p == f"{home}/memories":
                entries = [{"name": f, "is_directory": False}
                           for f in MEMORY.get(prof, {})]
                return self._json(200, {"path": p, "entries": entries})
            return self._json(404, {"detail": "Path not found"})
        if u.path == "/api/files/read":
            p = urllib.parse.unquote((q.get("path") or [""])[0])
            fname = p.rsplit("/", 1)[-1]
            matches = sorted((pr for pr in PROFILES
                              if p == pr["path"] or p.startswith(pr["path"] + "/")),
                             key=lambda pr: -len(pr["path"]))
            prof = matches[0]["name"] if matches else None
            content = MEMORY.get(prof, {}).get(fname)
            if content is None:
                return self._json(404, {"detail": "File not found"})
            b64 = base64.b64encode(content.encode()).decode()
            return self._json(200, {"name": fname, "size": len(content),
                                    "data_url": f"data:text/markdown;base64,{b64}"})
        self._json(404, {"detail": "not found"})


@pytest.fixture
def dashboard():
    srv = ThreadingHTTPServer(("127.0.0.1", 0), FakeDashboard)
    t = threading.Thread(target=srv.serve_forever, daemon=True)
    t.start()
    yield f"http://127.0.0.1:{srv.server_address[1]}"
    srv.shutdown()
    srv.server_close()


def make_bb(cfg, url) -> HermesBackbone:
    cfg.backbones["hermes"] = BackboneConfig(
        id="hermes", enabled=True,
        options={"admin_url": url, "admin_username": "admin",
                 "admin_password": "pw"})
    return HermesBackbone(cfg)


def login(bb):
    res = asyncio.run(bb.remote_login())
    assert res["ok"], res


def test_remote_agents_lists_profiles(cfg, dashboard):
    bb = make_bb(cfg, dashboard)
    login(bb)
    agents = asyncio.run(bb.remote_agents())
    names = {a["name"] for a in agents}
    assert names == {"default", "researcher"}
    by = {a["name"]: a for a in agents}
    assert by["default"]["remote"] is True
    assert by["default"]["url"] == dashboard
    assert "main assistant" in by["default"]["soul"]
    assert by["default"]["skills"] == ["web-search"]
    assert by["researcher"]["skills"] == ["deep-dive"]
    assert by["researcher"]["memory_files"] == ["MEMORY.md", "NOTES.txt"]
    assert by["default"]["description"] == "Main assistant"


def test_remote_agent_export_full_payload(cfg, dashboard):
    bb = make_bb(cfg, dashboard)
    login(bb)
    payload = asyncio.run(bb.remote_agent_export("researcher"))
    assert payload["soul_file"] == "SOUL.md"
    assert "research topics deeply" in payload["soul"]
    assert payload["skills"] == [{"name": "deep-dive",
                                  "content": SKILL_MD["deep-dive"]}]
    mem = {m["name"]: m["content"] for m in payload["memory"]}
    assert mem["MEMORY.md"] == MEMORY["researcher"]["MEMORY.md"]
    assert mem["NOTES.txt"] == MEMORY["researcher"]["NOTES.txt"]


def test_remote_agents_requires_login(cfg, dashboard):
    bb = make_bb(cfg, dashboard)  # no login yet
    agents = asyncio.run(bb.remote_agents())
    # auto-login kicks in because creds are configured
    assert {a["name"] for a in agents} == {"default", "researcher"}


def test_import_agent_payload_creates_bot(cfg, dashboard, tmp_path):
    bb = make_bb(cfg, dashboard)
    login(bb)
    payload = asyncio.run(bb.remote_agent_export("researcher"))
    bots_dir = tmp_path / "bots"
    bots_dir.mkdir()
    res = import_agent_payload(payload, bots_dir, "hermes")
    assert res["ok"], res
    bot = bots_dir / "researcher"
    assert (bot / "SOUL.md").read_text(encoding="utf-8").startswith("# Researcher")
    toml = (bot / "bot.toml").read_text(encoding="utf-8")
    assert 'source = "harness:hermes"' in toml
    assert (bot / "skills" / "deep-dive" / "SKILL.md").is_file()
    assert (bot / "memory" / "MEMORY.md").read_text(encoding="utf-8") \
        == MEMORY["researcher"]["MEMORY.md"]
    assert res["skills"] == 1 and res["memory"] == 2
    # re-sync is allowed (provenance matches), foreign bot is not
    res2 = import_agent_payload(payload, bots_dir, "hermes")
    assert res2["ok"]
    foreign = bots_dir / "mine"
    foreign.mkdir()
    (foreign / "bot.toml").write_text('[bot]\nname = "mine"\n', encoding="utf-8")
    clash = import_agent_payload({"name": "mine", "soul": "x"}, bots_dir,
                                 "hermes")
    assert clash["ok"] is False and clash["error"] == "bot already exists"


def test_import_agent_payload_rejects_bad_name(cfg, tmp_path):
    bots_dir = tmp_path / "bots"
    bots_dir.mkdir()
    res = import_agent_payload({"name": "!!!", "soul": "x"}, bots_dir, "hermes")
    assert res["ok"] is False and "invalid agent name" in res["error"]


def test_session_file_stores_password_not_toml(cfg, dashboard):
    """Login persists the password only in the 0600 session file (data_dir),
    never in the tracked aisha.toml — url/username are the toml-safe keys."""
    bb = make_bb(cfg, dashboard)
    login(bb)
    data = json.loads(bb._session_path().read_text(encoding="utf-8"))
    assert data["password"] == "pw"
    assert data["cookies"]["hermes_session_at"] == "AT-TOKEN"
    assert data["url"] == dashboard


def test_session_file_restores_credentials_for_relogin(cfg, dashboard):
    """A fresh backbone built from a toml WITHOUT admin_password (reverted
    config) still re-logs in after cookie expiry, using the session file."""
    bb = make_bb(cfg, dashboard)
    login(bb)
    cfg.backbones["hermes"] = BackboneConfig(
        id="hermes", enabled=True, options={"admin_url": dashboard})
    bb2 = HermesBackbone(cfg)
    assert bb2.admin_url == dashboard
    assert bb2.admin_username == "admin"
    assert bb2.admin_password == "pw"      # restored from session file
    FakeDashboard.me_fail_once = True      # cookie now expired
    try:
        st = asyncio.run(bb2.remote_status())
        assert st["logged_in"] is True
        assert st["user"] == "admin"
    finally:
        FakeDashboard.me_fail_once = False


def test_remote_profiles_relogin_on_expired_cookie(cfg, dashboard):
    bb = make_bb(cfg, dashboard)
    login(bb)
    FakeDashboard.profiles_fail_once = True
    try:
        profs = asyncio.run(bb.remote_profiles())
        assert {p["name"] for p in profs} == {"default", "researcher"}
    finally:
        FakeDashboard.profiles_fail_once = False


def test_remote_profiles_cache_ttl(cfg, dashboard):
    bb = make_bb(cfg, dashboard)
    login(bb)
    FakeDashboard.profiles_calls = 0
    asyncio.run(bb.remote_profiles(cache_ttl=60.0))
    asyncio.run(bb.remote_profiles(cache_ttl=60.0))
    assert FakeDashboard.profiles_calls == 1      # second call served from cache
    asyncio.run(bb.remote_profiles(cache_ttl=0.0))
    assert FakeDashboard.profiles_calls == 2      # cache_ttl=0 → always fresh


def test_remote_memory_status_and_cache(cfg, dashboard):
    """GET /api/memory — the synced instance's ChromaDB/vector provider."""
    bb = make_bb(cfg, dashboard)
    login(bb)
    FakeDashboard.memory_calls = 0
    m = asyncio.run(bb.remote_memory())
    assert m["active"] == "odysseus_vector"
    assert m["providers"][0]["name"] == "odysseus_vector"
    assert m["builtin_files"]["memory"] == 4455
    assert FakeDashboard.memory_calls == 1
    m2 = asyncio.run(bb.remote_memory(cache_ttl=60.0))
    assert m2 == m and FakeDashboard.memory_calls == 1   # cached
    asyncio.run(bb.remote_memory(cache_ttl=0.0))
    assert FakeDashboard.memory_calls == 2               # fresh fetch


def test_remote_memory_relogin_on_expired_cookie(cfg, dashboard):
    bb = make_bb(cfg, dashboard)
    login(bb)
    FakeDashboard.memory_fail_once = True
    try:
        m = asyncio.run(bb.remote_memory())
        assert m["active"] == "odysseus_vector"
    finally:
        FakeDashboard.memory_fail_once = False
