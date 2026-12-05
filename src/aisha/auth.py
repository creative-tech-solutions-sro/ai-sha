"""Device pairing and token auth for LAN access.

When the server binds to a non-loopback interface, every API request must
carry a device token. Tokens are minted through a one-time pairing link:

    aisha pair                 → http://<lan-ip>:8756/auth/connect/<code>

The code is single-use and expires after :data:`PAIR_TTL` seconds; redeeming
it issues a long-lived device token persisted in ``<home>/devices.json``.
Loopback requests (127.0.0.1) bypass auth entirely, so local use never needs
a token.
"""

from __future__ import annotations

import hmac
import json
import os
import secrets
import time
from dataclasses import dataclass
from pathlib import Path

PAIR_TTL = 300.0          # one-time pairing link valid for 5 minutes
MIN_TOKEN_LEN = 16


@dataclass
class Device:
    id: str
    name: str
    token: str
    created: float

    def to_json(self) -> dict:
        return {"id": self.id, "name": self.name,
                "token": self.token, "created": self.created}

    @classmethod
    def from_json(cls, d: dict) -> "Device":
        return cls(id=str(d.get("id") or ""),
                   name=str(d.get("name") or "device"),
                   token=str(d.get("token") or ""),
                   created=float(d.get("created") or 0.0))


class TokenStore:
    """Persistent device tokens + ephemeral one-time pairing codes."""

    def __init__(self, path: Path):
        self.path = path
        self._devices: dict[str, Device] = {}
        self._pairs: dict[str, float] = {}   # code -> expiry (monotonic-ish)
        self._load()

    # -- persistence ---------------------------------------------------
    def _load(self) -> None:
        try:
            raw = json.loads(self.path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return
        for d in raw.get("devices", []):
            dev = Device.from_json(d)
            if dev.id and dev.token:
                self._devices[dev.id] = dev

    def _save(self) -> None:
        data = {"devices": [d.to_json() for d in self._devices.values()]}
        try:
            self.path.parent.mkdir(parents=True, exist_ok=True)
            tmp = self.path.with_suffix(".tmp")
            tmp.write_text(json.dumps(data, indent=2), encoding="utf-8")
            if os.name != "nt":
                os.chmod(tmp, 0o600)
            tmp.replace(self.path)
        except OSError:
            pass

    # -- pairing -------------------------------------------------------
    def mint_pair(self) -> str:
        """Create a fresh single-use pairing code (5 min TTL)."""
        self.prune()
        code = secrets.token_urlsafe(18)
        self._pairs[code] = time.monotonic() + PAIR_TTL
        return code

    def redeem_pair(self, code: str) -> Device | None:
        """Exchange a pairing code for a new device token (single use)."""
        if not code or len(code) < MIN_TOKEN_LEN:
            return None
        expiry = self._pairs.pop(code, None)
        if expiry is None or time.monotonic() > expiry:
            return None
        return self.issue_device(name="paired")

    def issue_device(self, name: str = "device") -> Device:
        dev = Device(id=secrets.token_hex(6), name=name,
                     token=secrets.token_urlsafe(24), created=time.time())
        self._devices[dev.id] = dev
        self._save()
        return dev

    def prune(self) -> None:
        now = time.monotonic()
        for code in [c for c, exp in self._pairs.items() if now > exp]:
            self._pairs.pop(code, None)

    # -- verification ---------------------------------------------------
    def verify(self, token: str | None) -> Device | None:
        if not token or len(token) < MIN_TOKEN_LEN:
            return None
        for dev in self._devices.values():
            if hmac.compare_digest(dev.token, token):
                return dev
        return None

    # -- management ------------------------------------------------------
    def devices(self) -> list[Device]:
        return sorted(self._devices.values(), key=lambda d: d.created)

    def revoke(self, device_id: str) -> bool:
        if device_id in self._devices:
            del self._devices[device_id]
            self._save()
            return True
        return False


# ---------------------------------------------------------------------------
# helpers
# ---------------------------------------------------------------------------

LOOPBACK_ADDRS = ("127.0.0.1", "::1", "localhost")


def is_loopback(addr: str) -> bool:
    return addr in LOOPBACK_ADDRS or addr.startswith("127.")


def lan_ip() -> str | None:
    """Best-effort primary LAN IP (no packets actually sent)."""
    import socket
    try:
        s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        try:
            s.connect(("10.255.255.255", 1))
            ip = s.getsockname()[0]
        finally:
            s.close()
        return ip if ip and not ip.startswith("127.") else None
    except OSError:
        try:
            ip = socket.gethostbyname(socket.gethostname())
            return ip if ip and not ip.startswith("127.") else None
        except OSError:
            return None


def tailscale_ip() -> str | None:
    """The machine's Tailscale IPv4 (100.x), if the CLI is available."""
    import shutil
    import subprocess
    try:
        if shutil.which("tailscale"):
            out = subprocess.run(["tailscale", "ip", "-4"], capture_output=True,
                                 text=True, timeout=5).stdout.strip()
            if out:
                return out.split()[0]
    except Exception:  # noqa: BLE001
        pass
    return None


def preferred_lan_ip() -> str | None:
    """Tailscale IP first (reachable cross-network), then plain LAN IP."""
    return tailscale_ip() or lan_ip()
