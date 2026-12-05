"""Provider registry + model resolution (provider:model / bare / default)."""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from aisha.providers.registry import (
    ModelInfo,
    ProviderError,
    ProviderInfo,
    ProviderRegistry,
)


class FakeCatalog:
    """Monkeypatches the shipped catalog with a small controlled one."""

    def __init__(self, data: dict):
        self.data = data

    def __call__(self) -> dict:
        return self.data


@pytest.fixture
def catalog(monkeypatch) -> dict:
    data = {
        "providers": {
            "nvidia_nim": {
                "name": "Nvidia NIM",
                "base_url": "https://integrate.api.nvidia.com/v1",
                "api": "openai",
                "api_key_env": "NVIDIA_API_KEY",
                "free_tier": True,
                "models": [
                    {"id": "nvidia/nemotron-3-ultra-550b-a55b",
                     "context": 200000, "free": True, "tools": True},
                    {"id": "meta/llama-3.3-70b-instruct", "context": 128000,
                     "free": True, "tools": True},
                    {"id": "deepseek-ai/deepseek-r1", "context": 131072,
                     "free": True, "tools": False},
                ],
            },
            "groq": {
                "name": "Groq",
                "base_url": "https://api.groq.com/openai/v1",
                "api": "openai",
                "api_key_env": "GROQ_API_KEY",
                "free_tier": True,
                "models": [
                    {"id": "llama-3.3-70b-versatile", "context": 131072,
                     "free": True, "tools": True},
                ],
            },
            "anthropic": {
                "name": "Anthropic",
                "base_url": "https://api.anthropic.com",
                "api": "anthropic",
                "api_key_env": "ANTHROPIC_API_KEY",
                "free_tier": False,
                "models": [
                    {"id": "claude-sonnet-4-5", "context": 200000,
                     "free": False, "tools": True},
                ],
            },
        }
    }
    import aisha.providers.registry as reg
    monkeypatch.setattr(reg, "_read_catalog", lambda: data)
    return data


def test_registry_loads_providers(cfg, catalog):
    r = ProviderRegistry(cfg)
    assert set(r.providers) == {"nvidia_nim", "groq", "anthropic"}
    nim = r.get("nvidia_nim")
    assert nim.free_tier is True
    assert len(nim.models) == 3
    assert nim.api_key_env == "NVIDIA_API_KEY"


def test_resolve_provider_colon_model(cfg, catalog, monkeypatch):
    monkeypatch.setenv("NVIDIA_API_KEY", "nvapi-test")
    r = ProviderRegistry(cfg)
    resolved = r.resolve("nvidia_nim:meta/llama-3.3-70b-instruct")
    assert resolved.provider.id == "nvidia_nim"
    assert resolved.model.id == "meta/llama-3.3-70b-instruct"
    assert resolved.ref == "nvidia_nim:meta/llama-3.3-70b-instruct"
    assert resolved.api_key == "nvapi-test"


def test_resolve_model_containing_colon(cfg, catalog, monkeypatch):
    """A model id with its own ':' (llama3.1:8b) must not split wrongly."""
    catalog["providers"]["ollama"] = {
        "name": "Ollama", "base_url": "http://localhost:11434/v1",
        "api": "openai", "api_key_env": "OLLAMA_API_KEY",
        "local": True, "free_tier": True,
        "models": [{"id": "llama3.1:8b", "free": True, "tools": True}],
    }
    r = ProviderRegistry(cfg)
    resolved = r.resolve("ollama:llama3.1:8b")
    assert resolved.provider.id == "ollama"
    assert resolved.model.id == "llama3.1:8b"


def test_resolve_bare_model_prefers_default_provider(cfg, catalog, monkeypatch):
    monkeypatch.setenv("NVIDIA_API_KEY", "k")
    r = ProviderRegistry(cfg)
    # both nvidia_nim and groq have llama-ish models; bare id picks nvidia
    resolved = r.resolve("meta/llama-3.3-70b-instruct")
    assert resolved.provider.id == "nvidia_nim"


def test_resolve_default_when_none(cfg, catalog, monkeypatch):
    monkeypatch.setenv("NVIDIA_API_KEY", "k")
    r = ProviderRegistry(cfg)
    resolved = r.resolve(None)
    assert resolved.ref == "nvidia_nim:nvidia/nemotron-3-ultra-550b-a55b"


def test_resolve_unknown_model_raises(cfg, catalog):
    r = ProviderRegistry(cfg)
    with pytest.raises(ProviderError):
        r.resolve("groq:does-not-exist")


def test_unknown_provider_head_treated_as_custom_model(cfg, catalog):
    """'nope:some-model' doesn't name a known provider → searched as a bare
    model id, falling back to a custom (uncatalogued) model on the default
    provider — the escape hatch for models the catalog doesn't list yet."""
    r = ProviderRegistry(cfg)
    resolved = r.resolve("nope:some-model")
    assert resolved.provider.id == "nvidia_nim"      # default provider
    assert resolved.model.id == "nope:some-model"


def test_disabled_provider_excluded(cfg, catalog):
    from aisha.config import ProviderConfig
    cfg.providers["groq"] = ProviderConfig(id="groq", enabled=False)
    r = ProviderRegistry(cfg)
    assert "groq" not in [p.id for p in r.enabled()]


def test_free_models_listing(cfg, catalog):
    r = ProviderRegistry(cfg)
    free = r.free_models()
    ids = {(p.id, m.id) for p, m in free}
    assert ("nvidia_nim", "meta/llama-3.3-70b-instruct") in ids
    assert ("groq", "llama-3.3-70b-versatile") in ids
    # anthropic is not free
    assert not any(p == "anthropic" for p, _ in ids)


def test_list_models_free_only(cfg, catalog):
    from aisha.config import ProviderConfig
    cfg.providers["anthropic"] = ProviderConfig(id="anthropic", enabled=True)
    r = ProviderRegistry(cfg)
    all_rows = r.list_models()
    free_rows = r.list_models(free_only=True)
    assert len(free_rows) < len(all_rows)
    assert all(m.free for _, m in free_rows)


def test_require_key_missing_raises(cfg, catalog, monkeypatch):
    monkeypatch.delenv("NVIDIA_API_KEY", raising=False)
    r = ProviderRegistry(cfg)
    resolved = r.resolve("nvidia_nim:meta/llama-3.3-70b-instruct")
    with pytest.raises(ProviderError) as exc:
        r.require_key(resolved)
    assert "NVIDIA_API_KEY" in str(exc.value)


def test_require_key_local_provider_returns_placeholder(cfg, catalog):
    catalog["providers"]["ollama"] = {
        "name": "Ollama", "base_url": "http://localhost:11434/v1",
        "api": "openai", "local": True, "free_tier": True,
        "models": [{"id": "llama3.1:8b", "free": True}],
    }
    r = ProviderRegistry(cfg)
    resolved = r.resolve("ollama:llama3.1:8b")
    assert r.require_key(resolved) == "local"


def test_shipped_catalog_is_valid_json():
    """The real catalog must load and contain nvidia_nim + free models."""
    import aisha.providers.registry as reg
    # temporarily restore the real reader
    data = reg._read_catalog()
    assert "providers" in data
    assert "nvidia_nim" in data["providers"]
    nim = data["providers"]["nvidia_nim"]
    assert nim["free_tier"] is True
    assert any(m.get("free") for m in nim["models"])


# -- payload sanitization: internal `thinking` roles must never hit the wire --
# (Nvidia NIM answers HTTP 400 "unknown variant `thinking`" otherwise)

def _ns(**kw):
    from types import SimpleNamespace
    return SimpleNamespace(**kw)


def test_sanitize_openai_messages_drops_thinking():
    from aisha.providers.client import _sanitize_openai_messages
    msgs = [
        {"role": "system", "content": "sys"},
        {"role": "user", "content": "hi"},
        {"role": "thinking", "content": "let me think…"},
        {"role": "assistant", "content": "hello"},
        {"role": "tool", "tool_call_id": "t1", "content": "42"},
    ]
    out = _sanitize_openai_messages(msgs)
    assert [m["role"] for m in out] == ["system", "user", "assistant", "tool"]
    # tool fields survive
    assert out[-1]["tool_call_id"] == "t1"


def test_payload_openai_strips_thinking_role():
    from aisha.providers.client import LLMClient
    client = LLMClient.__new__(LLMClient)          # skip httpx client setup
    resolved = _ns(provider=_ns(api="openai"), model=_ns(id="m1"))
    msgs = [{"role": "system", "content": "s"},
            {"role": "thinking", "content": "reasoning trace"},
            {"role": "user", "content": "q"}]
    payload = client._payload(resolved, msgs, None, False, None, None)
    assert [m["role"] for m in payload["messages"]] == ["system", "user"]


def test_anthropic_messages_skip_thinking_not_user():
    from aisha.providers.client import _to_anthropic_messages
    msgs = [{"role": "system", "content": "sys"},
            {"role": "thinking", "content": "trace"},
            {"role": "user", "content": "hi"}]
    system, out = _to_anthropic_messages(msgs)
    assert system == "sys"
    assert out == [{"role": "user", "content": "hi"}]   # thinking dropped, not re-roled
