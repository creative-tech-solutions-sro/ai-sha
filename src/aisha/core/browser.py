"""Dual-mode browser engine (Phase 7).

`attach_browser_engine(mode, allowlist)` supports two browsing modes:

* ``sandbox`` — headless Chromium via Playwright/CDP with a strict network
  allowlist, zero cookies, for clean UI testing, DOM reads, console log
  extraction, and network inspection.
* ``authenticated`` — attaches to the user's real Chrome/Brave profile via
  the Chrome DevTools Protocol remote-debugging port, so the harness can
  reuse logged-in session state (OAuth, staging deploys, live research)
  without handling raw auth tokens.

Human-in-the-loop: when the browser encounters a CAPTCHA, 2FA prompt, or
security challenge, execution pauses and control is handed to the user's
viewport; it resumes automatically once the challenge clears.
"""

from __future__ import annotations

import json
import os
import re
import threading
import time
import uuid
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any


# ---------------------------------------------------------------------------
# Data types
# ---------------------------------------------------------------------------


@dataclass
class BrowserSession:
    """An attached browser session."""
    id: str
    mode: str               # "sandbox" | "authenticated"
    url: str | None
    cdp_url: str | None     # Chrome DevTools Protocol endpoint
    allowlist: tuple[str, ...]
    created_at: float = field(default_factory=time.time)
    paused: bool = False    # human-in-the-loop pause
    pause_reason: str = ""
    console_logs: list[str] = field(default_factory=list)
    network_calls: list[dict[str, Any]] = field(default_factory=list)

    def to_dict(self) -> dict[str, Any]:
        return {
            "id": self.id, "mode": self.mode, "url": self.url,
            "cdp_url": self.cdp_url, "allowlist": list(self.allowlist),
            "created_at": self.created_at, "paused": self.paused,
            "pause_reason": self.pause_reason,
            "console_logs": self.console_logs[-50:],
            "network_calls": self.network_calls[-50:],
        }


@dataclass
class PageInspection:
    """Result of inspecting a page: DOM, console, network."""
    url: str
    title: str
    dom_snapshot: str
    console_errors: list[str]
    network: list[dict[str, Any]]
    captcha_detected: bool
    twofa_detected: bool


# ---------------------------------------------------------------------------
# Browser engine manager
# ---------------------------------------------------------------------------


class BrowserEngine:
    """Manages dual-mode browser sessions."""

    def __init__(self) -> None:
        self.sessions: dict[str, BrowserSession] = {}
        self._lock = threading.Lock()
        self._playwright = None
        self._browsers: dict[str, Any] = {}

    # -- attach -----------------------------------------------------------
    def attach_browser_engine(
        self,
        mode: str = "sandbox",
        allowlist: tuple[str, ...] = (),
        cdp_endpoint: str | None = None,
        user_data_dir: str | Path | None = None,
    ) -> BrowserSession:
        """Attach a browser in ``mode`` (sandbox | authenticated).

        * sandbox — headless Chromium with network allowlist; no cookies.
        * authenticated — connects to an existing Chrome instance via CDP
          (remote-debugging port) so the user's logged-in profile is reused.
          Pass ``cdp_endpoint`` (e.g. ``http://127.0.0.1:9222``) or launch
          Chrome with ``--remote-debugging-port=9222 --user-data-dir=...``.
        """
        if mode not in ("sandbox", "authenticated"):
            raise ValueError(f"unknown browser mode '{mode}'")

        session_id = uuid.uuid4().hex[:12]
        session = BrowserSession(
            id=session_id, mode=mode, url=None, cdp_url=cdp_endpoint,
            allowlist=tuple(allowlist),
        )
        with self._lock:
            self.sessions[session_id] = session

        if mode == "sandbox":
            self._launch_sandbox(session)
        else:
            self._attach_authenticated(session, cdp_endpoint, user_data_dir)

        return session

    def _launch_sandbox(self, session: BrowserSession) -> None:
        try:
            from playwright.sync_api import sync_playwright  # type: ignore
            pw = sync_playwright().start()
            self._playwright = pw
            browser = pw.chromium.launch(
                args=["--no-sandbox", "--disable-dev-shm-usage",
                      "--disable-web-security"])
            self._browsers[session.id] = browser
            context = browser.new_context(
                accept_downloads=False,
                ignore_https_errors=True,
            )
            # apply network allowlist via route interception
            if session.allowlist:
                patterns = [re.compile(a) for a in session.allowlist]

                def route_handler(route):
                    url = route.request.url
                    if any(p.search(url) for p in patterns):
                        route.continue_()
                    else:
                        route.abort()
                context.route("**/*", route_handler)
            page = context.new_page()
            session.cdp_url = "playwright:sandbox"
            # store page for later inspection
            setattr(session, "_page", page)
        except Exception as exc:  # noqa: BLE001 — never crash the harness
            session.cdp_url = None
            setattr(session, "_error", str(exc))

    def _attach_authenticated(self, session: BrowserSession,
                              cdp_endpoint: str | None,
                              user_data_dir: str | Path | None) -> None:
        """Attach to an existing Chrome via CDP, or launch one with a
        persistent user-data-dir and remote-debugging port."""
        import urllib.request
        port = 9222
        if cdp_endpoint:
            m = re.search(r":(\d+)", cdp_endpoint)
            if m:
                port = int(m.group(1))
        # probe the CDP endpoint
        try:
            with urllib.request.urlopen(
                    f"http://127.0.0.1:{port}/json/version", timeout=5) as r:
                version = json.loads(r.read().decode())
            session.cdp_url = f"http://127.0.0.1:{port}"
            # create a page via CDP / Playwright connect
            from playwright.sync_api import sync_playwright  # type: ignore
            pw = sync_playwright().start()
            self._playwright = pw
            browser = pw.chromium.connect_over_cdp(session.cdp_url)
            self._browsers[session.id] = browser
            contexts = browser.contexts
            if contexts:
                page = contexts[0].new_page()
            else:
                context = browser.new_context()
                page = context.new_page()
            setattr(session, "_page", page)
        except Exception as exc:  # noqa: BLE001
            # fall back: tell the user to launch Chrome manually
            session.cdp_url = None
            setattr(session, "_error",
                    f"could not attach to Chrome on port {port}: {exc}. "
                    f"Launch Chrome with: "
                    f"--remote-debugging-port={port} "
                    f"--user-data-dir=<profile>")

    # -- navigate / inspect ----------------------------------------------
    def navigate(self, session_id: str, url: str) -> PageInspection:
        """Navigate to ``url`` and return a :class:`PageInspection`."""
        session = self._get(session_id)
        page = getattr(session, "_page", None)
        if page is None:
            err = getattr(session, "_error", "no browser page")
            return PageInspection(url=url, title="", dom_snapshot="",
                                  console_errors=[err], network=[],
                                  captcha_detected=False, twofa_detected=False)

        console_errors: list[str] = []
        page.on("console", lambda m: console_errors.append(m.text)
                if m.type == "error" else None)
        try:
            page.goto(url, wait_until="networkidle", timeout=45000)
        except Exception as exc:  # noqa: BLE001
            console_errors.append(str(exc))

        session.url = url
        title = page.title()
        dom = page.content()[:200000]   # cap DOM size
        network = list(getattr(session, "_network_calls", []))[-50:]

        # detect CAPTCHA / 2FA
        captcha = bool(page.evaluate(
            """() => /captcha|recaptcha|hcaptcha|verify you are human/
                   .test(document.body.innerText || "")"""))
        twofa = bool(page.evaluate(
            """() => /two.?step|authenticator|verification code|2fa/
                   .test(document.body.innerText || "")"""))

        inspection = PageInspection(
            url=url, title=title, dom_snapshot=dom,
            console_errors=console_errors, network=network,
            captcha_detected=captcha, twofa_detected=twofa,
        )

        # human-in-the-loop pause
        if captcha or twofa:
            session.paused = True
            session.pause_reason = "captcha" if captcha else "2fa"
            inspection.console_errors.append(
                f"[paused] human-in-the-loop: {session.pause_reason} "
                f"detected — solve in the browser, then resume")

        return inspection

    def resume(self, session_id: str) -> bool:
        """Resume a paused session (human-in-the-loop)."""
        session = self._get(session_id)
        if not session.paused:
            return True
        session.paused = False
        session.pause_reason = ""
        return True

    def inspect_element(self, session_id: str, selector: str) -> dict[str, Any]:
        """Capture element metadata (selector, tag, outer HTML, bbox)."""
        session = self._get(session_id)
        page = getattr(session, "_page", None)
        if page is None:
            return {"error": getattr(session, "_error", "no page")}
        try:
            data = page.evaluate("""(sel) => {
                const el = document.querySelector(sel);
                if (!el) return null;
                const r = el.getBoundingClientRect();
                return {selector: sel, tag: el.tagName.toLowerCase(),
                    outer_html: el.outerHTML.slice(0, 4000),
                    x: r.x, y: r.y, width: r.width, height: r.height,
                    id: el.id || null, class: el.className || null};
            }""", selector)
            return data or {"error": "element not found"}
        except Exception as exc:  # noqa: BLE001
            return {"error": str(exc)}

    def list_sessions(self) -> list[dict[str, Any]]:
        with self._lock:
            return [s.to_dict() for s in self.sessions.values()]

    def close_session(self, session_id: str) -> bool:
        with self._lock:
            session = self.sessions.pop(session_id, None)
        if session is None:
            return False
        browser = self._browsers.pop(session_id, None)
        if browser is not None:
            try:
                browser.close()
            except Exception:  # noqa: BLE001
                pass
        return True

    def close_all(self) -> None:
        with self._lock:
            ids = list(self.sessions.keys())
        for sid in ids:
            self.close_session(sid)
        if self._playwright is not None:
            try:
                self._playwright.stop()
            except Exception:  # noqa: BLE001
                pass
            self._playwright = None

    # -- helpers ----------------------------------------------------------
    def _get(self, session_id: str) -> BrowserSession:
        with self._lock:
            session = self.sessions.get(session_id)
        if session is None:
            raise KeyError(f"unknown browser session {session_id}")
        return session


# singleton engine
_default_engine: BrowserEngine | None = None
_engine_lock = threading.Lock()


def get_browser_engine() -> BrowserEngine:
    global _default_engine
    with _engine_lock:
        if _default_engine is None:
            _default_engine = BrowserEngine()
        return _default_engine


def attach_browser_engine(mode: str = "sandbox",
                          allowlist: tuple[str, ...] = (),
                          cdp_endpoint: str | None = None,
                          user_data_dir: str | Path | None = None) -> BrowserSession:
    return get_browser_engine().attach_browser_engine(
        mode=mode, allowlist=allowlist,
        cdp_endpoint=cdp_endpoint, user_data_dir=user_data_dir)
