"""Hermes backbone remote admin login — dashboard on admin IP :9119,
username/password via POST /auth/password-login, session checked with
GET /api/auth/me (hermes_session_at cookie)."""

from __future__ import annotations

import asyncio
import json
import threading
import tomllib
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import pytest

from aisha.backbones.hermes import HermesBackbone
from aisha.config import BackboneConfig
from aisha.core.toml_edit import delete_toml_key, set_toml_key

VALID = {"provider": "basic", "username": "admin", "password": "s3cret"}


class FakeDashboard(BaseHTTPRequestHandler):
    """Minimal stand-in for the Hermes dashboard auth API on :9119."""

    def log_message(self, *a):  # quiet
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

    def do_POST(self):
        n = int(self.headers.get("Content-Length") or 0)
        body = json.loads(self.rfile.read(n) or b"{}")
        if self.path == "/auth/password-login":
            if (body.get("provider") == VALID["provider"]
                    and body.get("username") == VALID["username"]
                    and body.get("password") == VALID["password"]):
                self._json(200, {"ok": True, "next": "/"}, {
                    "hermes_session_at": "AT-TOKEN",
                    "hermes_session_rt": "RT-TOKEN",
                    "hermes_session_provider": "basic"})
            else:
                self._json(401, {"detail": "Invalid credentials"})
        elif self.path == "/auth/logout":
            self._json(200, {"ok": True})
        else:
            self._json(404, {"detail": "not found"})

    def do_GET(self):
        if self.path == "/api/auth/me":
            cookie = self.headers.get("Cookie") or ""
            if "hermes_session_at=AT-TOKEN" in cookie:
                self._json(200, {"user": {"username": "admin"},
                                 "provider": "basic"})
            else:
                self._json(401, {"detail": "Unauthorized"})
        else:
            self._json(404, {"detail": "not found"})


@pytest.fixture
def dashboard():
    srv = ThreadingHTTPServer(("127.0.0.1", 0), FakeDashboard)
    t = threading.Thread(target=srv.serve_forever, daemon=True)
    t.start()
    yield f"http://127.0.0.1:{srv.server_address[1]}"
    srv.shutdown()
    srv.server_close()


def make_bb(cfg, options) -> HermesBackbone:
    cfg.backbones["hermes"] = BackboneConfig(id="hermes", enabled=True,
                                            options=options)
    return HermesBackbone(cfg)


# ---------------------------------------------------------------------------
# option parsing
# ---------------------------------------------------------------------------

def test_admin_url_from_ip_and_default_port_9119(cfg):
    bb = make_bb(cfg, {"admin_ip": "100.72.70.77"})
    assert bb.admin_url == "http://100.72.70.77:9119"


def test_admin_url_custom_port_and_explicit_url_wins(cfg):
    bb = make_bb(cfg, {"admin_ip": "10.0.0.5", "admin_port": 19119})
    assert bb.admin_url == "http://10.0.0.5:19119"
    bb2 = make_bb(cfg, {"admin_url": "https://box.lan:9119/",
                        "admin_ip": "10.0.0.5"})
    assert bb2.admin_url == "https://box.lan:9119"


def test_admin_password_env_override(cfg, monkeypatch):
    monkeypatch.setenv("HERMES_ADMIN_PASSWORD", "env-pw")
    bb = make_bb(cfg, {"admin_password": "toml-pw"})
    assert bb.admin_password == "env-pw"


# ---------------------------------------------------------------------------
# login / status / logout against the fake dashboard
# ---------------------------------------------------------------------------

def test_remote_login_success(cfg, dashboard):
    bb = make_bb(cfg, {})
    res = asyncio.run(bb.remote_login(
        url=dashboard, username=VALID["username"], password=VALID["password"]))
    assert res["ok"] is True
    assert res["url"] == dashboard
    assert res["user"] == "admin"
    # session cookies cached + persisted under data_dir
    sess = cfg.data_dir / "backbone-hermes-remote.json"
    assert sess.is_file()
    saved = json.loads(sess.read_text(encoding="utf-8"))
    assert saved["cookies"]["hermes_session_at"] == "AT-TOKEN"
    assert saved["url"] == dashboard


def test_remote_login_bad_password(cfg, dashboard):
    bb = make_bb(cfg, {})
    res = asyncio.run(bb.remote_login(
        url=dashboard, username="admin", password="wrong"))
    assert res["ok"] is False
    assert "401" in res["error"]
    assert bb.remote_summary()["logged_in"] is False


def test_remote_login_requires_url_and_creds(cfg):
    bb = make_bb(cfg, {})
    res = asyncio.run(bb.remote_login())
    assert res["ok"] is False
    assert "no admin URL" in res["error"]
    res = asyncio.run(bb.remote_login(url="http://127.0.0.1:1"))
    assert res["ok"] is False
    assert "username and password" in res["error"]


def test_remote_status_uses_cached_session(cfg, dashboard):
    bb = make_bb(cfg, {"admin_url": dashboard,
                       "admin_username": VALID["username"],
                       "admin_password": VALID["password"]})
    asyncio.run(bb.remote_login())
    st = asyncio.run(bb.remote_status())
    assert st["logged_in"] is True
    assert st["user"] == "admin"
    assert st["url"] == dashboard


def test_remote_status_relogs_in_on_expired_session(cfg, dashboard):
    bb = make_bb(cfg, {"admin_url": dashboard,
                       "admin_username": VALID["username"],
                       "admin_password": VALID["password"]})
    asyncio.run(bb.remote_login())
    bb._remote["cookies"] = {"hermes_session_at": "EXPIRED"}  # simulate 401
    st = asyncio.run(bb.remote_status())
    assert st["logged_in"] is True  # re-authenticated with stored creds
    assert bb._remote["cookies"]["hermes_session_at"] == "AT-TOKEN"


def test_remote_logout_clears_session(cfg, dashboard):
    bb = make_bb(cfg, {"admin_url": dashboard,
                       "admin_username": VALID["username"],
                       "admin_password": VALID["password"]})
    asyncio.run(bb.remote_login())
    assert (cfg.data_dir / "backbone-hermes-remote.json").is_file()
    asyncio.run(bb.remote_logout())
    assert not (cfg.data_dir / "backbone-hermes-remote.json").exists()
    assert bb.remote_summary()["logged_in"] is False


def test_health_reports_remote_login(cfg, dashboard):
    bb = make_bb(cfg, {"admin_url": dashboard,
                       "admin_username": VALID["username"],
                       "admin_password": VALID["password"]})
    asyncio.run(bb.remote_login())
    h = asyncio.run(bb.health())
    assert h.extra["remote"]["logged_in"] is True
    assert h.extra["remote"]["url"] == dashboard
    assert h.extra["remote"]["user"] == "admin"
    assert dashboard in h.detail or "logged in as admin" in h.detail


def test_remote_summary_sync_no_network(cfg, dashboard):
    bb = make_bb(cfg, {"admin_url": dashboard})
    s = bb.remote_summary()
    assert s == {"supported": True, "url": dashboard,
                 "logged_in": False, "user": ""}


# ---------------------------------------------------------------------------
# toml persistence of admin_* options
# ---------------------------------------------------------------------------

def test_toml_edit_set_and_delete_backbone_options(cfg):
    path = cfg.root / "aisha.toml"
    path.write_text('[backbones.hermes]\nenabled = true\n', encoding="utf-8")
    table = "backbones.hermes.options"
    set_toml_key(path, table, "admin_url", "http://100.72.70.77:9119")
    set_toml_key(path, table, "admin_username", "admin")
    set_toml_key(path, table, "admin_port", 9119)
    set_toml_key(path, table, "admin_password", "p@ss\\w\"ord")
    # replace an existing key (no duplicate)
    set_toml_key(path, table, "admin_port", 9120)
    data = tomllib.loads(path.read_text(encoding="utf-8"))
    opts = data["backbones"]["hermes"]["options"]
    assert opts["admin_url"] == "http://100.72.70.77:9119"
    assert opts["admin_username"] == "admin"
    assert opts["admin_port"] == 9120
    assert opts["admin_password"] == 'p@ss\\w"ord'
    assert data["backbones"]["hermes"]["enabled"] is True
    # delete
    assert delete_toml_key(path, table, "admin_password") is True
    assert delete_toml_key(path, table, "admin_password") is False
    data = tomllib.loads(path.read_text(encoding="utf-8"))
    assert "admin_password" not in data["backbones"]["hermes"]["options"]
    assert data["backbones"]["hermes"]["options"]["admin_url"] \
        == "http://100.72.70.77:9119"
    # deleting the last key drops the empty [table] header entirely
    for k in ("admin_url", "admin_username", "admin_port"):
        assert delete_toml_key(path, table, k) is True
    text = path.read_text(encoding="utf-8")
    assert "[backbones.hermes.options]" not in text
    data = tomllib.loads(text)
    assert data["backbones"]["hermes"]["enabled"] is True
    assert "options" not in data["backbones"]["hermes"]


# ---------------------------------------------------------------------------
# CLI parser wiring
# ---------------------------------------------------------------------------

def test_cli_backbones_login_logout_parsed():
    from aisha.cli import build_parser
    p = build_parser()
    args = p.parse_args(["backbones", "login", "hermes", "--ip", "10.1.2.3"])
    assert args.action == "login" and args.name == "hermes"
    assert args.ip == "10.1.2.3" and args.port == 9119
    args = p.parse_args(["backbones", "login", "--url",
                         "http://box:9119", "-u", "admin", "-p", "pw"])
    assert args.action == "login" and args.name == "hermes"
    assert args.url == "http://box:9119" and args.username == "admin"
    args = p.parse_args(["backbones", "logout", "hermes"])
    assert args.action == "logout" and args.name == "hermes"
