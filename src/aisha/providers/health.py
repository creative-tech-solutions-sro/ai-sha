"""Provider health checks — `aisha provider test`."""

from __future__ import annotations

import asyncio
import time
from dataclasses import dataclass

from .client import LLMClient
from .registry import ProviderError, ProviderRegistry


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
