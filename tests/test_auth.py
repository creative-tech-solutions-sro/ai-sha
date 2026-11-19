"""Device pairing + token store tests."""

from __future__ import annotations

from pathlib import Path

import pytest

from aisha.auth import PAIR_TTL, TokenStore, is_loopback, lan_ip


def test_mint_and_redeem(tmp_path: Path) -> None:
    store = TokenStore(tmp_path / "devices.json")
    code = store.mint_pair()
    assert len(code) >= 20
    dev = store.redeem_pair(code)
    assert dev is not None
    assert store.verify(dev.token) is dev


def test_pair_code_single_use(tmp_path: Path) -> None:
    store = TokenStore(tmp_path / "devices.json")
    code = store.mint_pair()
    assert store.redeem_pair(code) is not None
    assert store.redeem_pair(code) is None      # burned


def test_pair_code_expiry(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    import aisha.auth as auth_mod

    monkeypatch.setattr(auth_mod, "PAIR_TTL", -1.0)
    store = TokenStore(tmp_path / "devices.json")
    code = store.mint_pair()
    assert store.redeem_pair(code) is None      # already expired


def test_verify_rejects_bad_tokens(tmp_path: Path) -> None:
    store = TokenStore(tmp_path / "devices.json")
    assert store.verify(None) is None
    assert store.verify("") is None
    assert store.verify("short") is None
    assert store.verify("x" * 40) is None       # not issued


def test_persistence_roundtrip(tmp_path: Path) -> None:
    path = tmp_path / "devices.json"
    store = TokenStore(path)
    dev = store.issue_device(name="phone")
    again = TokenStore(path)
    found = again.verify(dev.token)
    assert found is not None and found.id == dev.id
    assert [d.name for d in again.devices()] == ["phone"]


def test_revoke(tmp_path: Path) -> None:
    store = TokenStore(tmp_path / "devices.json")
    dev = store.issue_device(name="tablet")
    assert store.revoke(dev.id) is True
    assert store.verify(dev.token) is None
    assert store.revoke(dev.id) is False


def test_is_loopback() -> None:
    assert is_loopback("127.0.0.1")
    assert is_loopback("127.42.0.9")
    assert is_loopback("::1")
    assert not is_loopback("192.168.1.7")
    assert not is_loopback("10.0.0.1")


def test_lan_ip_returns_non_loopback_or_none() -> None:
    ip = lan_ip()
    assert ip is None or (ip and not ip.startswith("127."))
    assert PAIR_TTL > 0
