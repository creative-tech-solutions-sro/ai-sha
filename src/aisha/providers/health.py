"""Provider health checks — `aisha provider test`."""

from __future__ import annotations

import asyncio
import json
import time
import urllib.error
import urllib.request
from dataclasses import dataclass

from .client import LLMClient
from .registry import ProviderError, ProviderRegistry

# ---------------------------------------------------------------------------
# local-runtime auto-detect (Ollama)
# ---------------------------------------------------------------------------

OLLAMA_TAGS_URL = "http://localhost:11434/api/tags"


def probe_ollama(timeout: float = 2.0) -> dict:
    """Detect a running Ollama instance without any LLM call.

    Returns {running, url, models: [name…], error}. Uses the stdlib so it
    works even when httpx/openai clients are mid-setup.
    """
    try:
        req = urllib.request.Request(OLLAMA_TAGS_URL, method="GET")
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            data = json.loads(resp.read().decode("utf-8", "replace") or "{}")
        names = [str(m.get("name", "")) for m in (data.get("models") or [])
                 if isinstance(m, dict)]
        return {"running": True, "url": OLLAMA_TAGS_URL,
                "models": [n for n in names if n], "error": ""}
    except urllib.error.URLError as exc:
        return {"running": False, "url": OLLAMA_TAGS_URL, "models": [],
                "error": str(getattr(exc, "reason", exc))[:200]}
    except Exception as exc:  # noqa: BLE001 — anything else = not running
        return {"running": False, "url": OLLAMA_TAGS_URL, "models": [],
                "error": f"{type(exc).__name__}: {exc}"[:200]}


def detect_local(provider_id: str) -> dict | None:
    """Auto-detect probe for known local providers (None = no probe)."""
    if provider_id == "ollama":
        return probe_ollama()
    return None


@dataclass
class HealthResult:
    provider: str
    provider_name: str
    model: str
    ok: bool
    latency_ms: int = 0
    error: str = ""
    key_present: bool = False
    free: bool = False

    @property
    def status(self) -> str:
        if not self.key_present and "local" not in self.provider:
            return "no key"
        return "ok" if self.ok else "fail"


async def test_provider(
    registry: ProviderRegistry,
    client: LLMClient,
    provider_id: str,
    model_id: str | None = None,
    timeout: float = 25.0,
) -> HealthResult:
    info = registry.get(provider_id)
    model = None
    if model_id:
        model = next((m for m in info.models if m.id == model_id), None)
    if model is None:
        # prefer a free tool-capable model
        model = next((m for m in info.models if m.free and m.tools), None) \
            or (info.models[0] if info.models else None)
    if model is None:
        return HealthResult(provider_id, info.name, "-", ok=False,
                            error="no models in catalog", key_present=bool(info.api_key))

    key_present = bool(info.api_key) or info.local
    if not key_present:
        return HealthResult(provider_id, info.name, model.id, ok=False,
                            error=f"missing {info.api_key_env} "
                                  f"(get key: {info.key_url})",
                            key_present=False, free=model.free)

    # local providers: auto-detect first so a stopped daemon reads clearly
    detect = detect_local(provider_id)
    if detect is not None and not detect["running"]:
        return HealthResult(
            provider_id, info.name, model.id, ok=False,
            error=f"{provider_id} not running — start it "
                  f"(e.g. `ollama serve`) [{detect['error']}]",
            key_present=True, free=model.free)

    try:
        resolved = registry.resolve(f"{provider_id}:{model.id}")
        start = time.monotonic()
        resp = await asyncio.wait_for(
            client.complete(resolved, [{"role": "user", "content": "Reply with OK only."}],
                            max_tokens=16),
            timeout=timeout,
        )
        latency = int((time.monotonic() - start) * 1000)
        text = (resp.text or "").strip()
        return HealthResult(provider_id, info.name, model.id, ok=True,
                            latency_ms=latency,
                            error="" if text else "empty response",
                            key_present=True, free=model.free)
    except ProviderError as exc:
        return HealthResult(provider_id, info.name, model.id, ok=False,
                            error=str(exc)[:200], key_present=key_present, free=model.free)
    except (asyncio.TimeoutError, Exception) as exc:  # noqa: BLE001
        return HealthResult(provider_id, info.name, model.id, ok=False,
                            error=f"{type(exc).__name__}: {exc}"[:200],
                            key_present=key_present, free=model.free)


async def test_all(
    registry: ProviderRegistry,
    client: LLMClient,
    provider_ids: list[str] | None = None,
    free_only: bool = False,
) -> list[HealthResult]:
    ids = provider_ids or [p.id for p in registry.enabled()]
    if free_only:
        ids = [pid for pid in ids if registry.get(pid).free_tier]
    results = await asyncio.gather(
        *(test_provider(registry, client, pid) for pid in ids)
    )
    return list(results)
