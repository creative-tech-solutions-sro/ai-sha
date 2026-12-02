"""Tests for local runtime model discovery (Ollama)."""

from __future__ import annotations

import json

import pytest

from aisha.providers.discovery import (
    DiscoveredModel,
    DiscoveryResult,
    discover,
    discover_all,
)
from aisha.providers.registry import ProviderRegistry, _runtime_root


# ------------------------------------------------------------- parsing ---
def _payload():
    return {"models": [
        {"name": "qwen2.5:0.5b", "size": 397821319,
         "details": {"family": "qwen2", "parameter_size": "494.03M",
                     "quantization_level": "Q4_K_M", "context_length": 32768}},
        {"name": "gemma4:12b", "size": 7556508396,
         "details": {"family": "gemma4", "parameter_size": "11.9B",
                     "quantization_level": "Q4_K_M", "context_length": 262144}},
        {"name": "no_ctx:latest", "size": 10, "details": {}},
        {"name": "", "size": 1, "details": {}},
        "not-a-dict",
    ]}


def test_parse_ollama_models():
    from aisha.providers.discovery import _parse_ollama
    models = _parse_ollama(_payload())
    assert len(models) == 3          # blank name + non-dict skipped
    ids = [m.id for m in models]
    assert "qwen2.5:0.5b" in ids
    assert "gemma4:12b" in ids
    assert "no_ctx:latest" in ids


def test_parse_ollama_context_and_meta():
    from aisha.providers.discovery import _parse_ollama
    models = {m.id: m for m in _parse_ollama(_payload())}
    q = models["qwen2.5:0.5b"]
    assert q.context == 32768
    assert q.family == "qwen2"
    assert q.params == "494.03M"
    assert q.quantization == "Q4_K_M"
    assert q.size_bytes == 397821319
    g = models["gemma4:12b"]
    assert g.context == 262144
    # missing context falls back to the default
    assert models["no_ctx:latest"].context == 8000


def test_parse_ollama_sorted():
    from aisha.providers.discovery import _parse_ollama
    models = _parse_ollama(_payload())
    assert [m.id for m in models] == sorted(
        [m.id for m in models], key=str.lower)


def test_parse_ollama_empty():
    from aisha.providers.discovery import _parse_ollama
    assert _parse_ollama({}) == []
    assert _parse_ollama({"models": []}) == []


def test_context_is_clamped():
    from aisha.providers.discovery import _parse_ollama
    data = {"models": [{"name": "x", "details": {"context_length": 99_999_999}}]}
    assert _parse_ollama(data)[0].context == 1_048_576


# ------------------------------------------------------------ discovery ---
def test_discover_unknown_provider():
    res = discover("nope")
    assert res.running is False
    assert "no discovery probe" in res.error


def test_discover_unreachable(monkeypatch):
    import urllib.request

    def boom(*a, **k):
        raise OSError("connection refused")
    monkeypatch.setattr(urllib.request, "urlopen", boom)
    res = discover("ollama", timeout=0.1)
    assert res.running is False
    assert res.error


def test_discover_ok(monkeypatch):
    import urllib.request

    class _Resp:
        def __init__(self, data):
            self._d = json.dumps(data).encode()

        def read(self):
            return self._d

        def __enter__(self):
            return self

        def __exit__(self, *a):
            return False

    monkeypatch.setattr(urllib.request, "urlopen",
                        lambda *a, **k: _Resp(_payload()))
    res = discover("ollama", timeout=1.0)
    assert res.running is True
    assert len(res.models) == 3
    assert res.error == ""
    d = res.as_dict()
    assert d["count"] == 3
    assert d["provider"] == "ollama"


def test_discover_all(monkeypatch):
    import urllib.request

    class _Resp:
        def read(self):
            return json.dumps(_payload()).encode()

        def __enter__(self):
            return self

        def __exit__(self, *a):
            return False

    monkeypatch.setattr(urllib.request, "urlopen",
                        lambda *a, **k: _Resp())
    out = discover_all(["ollama"])
    assert "ollama" in out
    assert out["ollama"].running is True


# ------------------------------------------------------------- registry ---
@pytest.mark.parametrize("base,expected", [
    ("http://localhost:11434/v1", "http://localhost:11434"),
    ("http://localhost:11434/v1/", "http://localhost:11434"),
    ("http://localhost:11434", "http://localhost:11434"),
    ("http://localhost:11434/openai/v1", "http://localhost:11434"),
    ("", ""),
])
def test_runtime_root(base, expected):
    assert _runtime_root(base) == expected


def _registry(tmp_path, monkeypatch):
    from aisha.config import load_config
    import urllib.request

    class _Resp:
        def read(self):
            return json.dumps(_payload()).encode()

        def __enter__(self):
            return self

        def __exit__(self, *a):
            return False

    monkeypatch.setattr(urllib.request, "urlopen",
                        lambda *a, **k: _Resp())
    cfg = load_config(tmp_path)
    return ProviderRegistry(cfg)


def test_discover_local_merges(tmp_path, monkeypatch):
    reg = _registry(tmp_path, monkeypatch)
    before = len(reg.get("ollama").models)
    summary = reg.discover_local(timeout=1.0)
    assert summary["ollama"]["running"] is True
    assert summary["ollama"]["count"] == 3

    p = reg.get("ollama")
    disc = [m for m in p.models if m.discovered]
    assert len(disc) == 3
    assert all(m.installed for m in disc)
    assert all(m.free for m in disc)
    # discovered come first
    assert p.models[0].discovered is True
    # catalog-only entries are kept but flagged
    missing = [m for m in p.models if not m.installed]
    assert len(missing) == before - 1  # qwen2.5:0.5b was in the catalog
    assert len(p.models) == before + 2


def test_discover_local_idempotent(tmp_path, monkeypatch):
    reg = _registry(tmp_path, monkeypatch)
    reg.discover_local(timeout=1.0)
    n1 = len(reg.get("ollama").models)
    reg.discover_local(timeout=1.0)
    n2 = len(reg.get("ollama").models)
    assert n1 == n2


def test_discovered_model_resolves(tmp_path, monkeypatch):
    reg = _registry(tmp_path, monkeypatch)
    reg.discover_local(timeout=1.0)
    r = reg.resolve("ollama:gemma4:12b")
    assert r.model.discovered is True
    assert r.model.context == 262144
    # local providers never need a key
    assert reg.require_key(r) == "local"


def test_local_status(tmp_path, monkeypatch):
    reg = _registry(tmp_path, monkeypatch)
    reg.discover_local(timeout=1.0)
    st = reg.local_status()
    assert "ollama" in st
    assert st["ollama"]["discovered"] == 3
    assert st["ollama"]["probed"] is True


def test_discover_local_offline_keeps_catalog(tmp_path, monkeypatch):
    import urllib.request
    from aisha.config import load_config

    def boom(*a, **k):
        raise OSError("down")
    monkeypatch.setattr(urllib.request, "urlopen", boom)
    cfg = load_config(tmp_path)
    reg = ProviderRegistry(cfg)
    before = len(reg.get("ollama").models)
    summary = reg.discover_local(timeout=0.1)
    assert summary["ollama"]["running"] is False
    assert len(reg.get("ollama").models) == before
