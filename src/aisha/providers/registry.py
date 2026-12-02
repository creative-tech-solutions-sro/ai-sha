"""Provider registry — data-driven catalog of API providers and models.

Catalog source: providers/catalog.json (shipped, updatable).
Resolution rules for a model reference:
    "provider:model"   → exact provider + model
    "model"            → search all enabled providers (default provider first,
                         free models preferred on ties)
"""

from __future__ import annotations

import json
import os
from dataclasses import dataclass, field
from importlib import resources
from pathlib import Path

from ..config import AishaConfig


@dataclass
class ModelInfo:
    id: str
    name: str
    context: int = 64_000
    free: bool = False
    tools: bool = True
    discovered: bool = False   # found on a running local runtime
    installed: bool = True     # False = catalog entry not present locally
    meta: dict = field(default_factory=dict)


@dataclass
class ProviderInfo:
    id: str
    name: str
    base_url: str
    api: str = "openai"            # "openai" | "anthropic"
    api_key_env: str | None = None
    base_url_env: str | None = None
    key_url: str | None = None
    free_tier: bool = False
    local: bool = False
    models: list[ModelInfo] = field(default_factory=list)
    enabled: bool = True

    @property
    def key_present(self) -> bool:
        return bool(self.api_key)

    @property
    def api_key(self) -> str | None:
        if self.api_key_env:
            val = os.environ.get(self.api_key_env, "")
            if val:
                return val
        return None

    @property
    def effective_base_url(self) -> str:
        if self.base_url_env:
            val = os.environ.get(self.base_url_env)
            if val:
                return val.rstrip("/")
        return self.base_url.rstrip("/")


@dataclass
class ResolvedModel:
    provider: ProviderInfo
    model: ModelInfo
    api_key: str | None

    @property
    def ref(self) -> str:
        return f"{self.provider.id}:{self.model.id}"


class ProviderError(RuntimeError):
    pass


class ProviderRegistry:
    def __init__(self, config: AishaConfig):
        self.config = config
        self.providers: dict[str, ProviderInfo] = {}
        self._load()

    # ------------------------------------------------------------------
    def _load(self) -> None:
        raw = _read_catalog()
        for pid, pcfg in raw.get("providers", {}).items():
            override = self.config.providers.get(pid)
            info = ProviderInfo(
                id=pid,
                name=pcfg.get("name", pid),
                base_url=pcfg.get("base_url", ""),
                api=pcfg.get("api", "openai"),
                api_key_env=pcfg.get("api_key_env"),
                base_url_env=pcfg.get("base_url_env"),
                key_url=pcfg.get("key_url"),
                free_tier=bool(pcfg.get("free_tier", False)),
                local=bool(pcfg.get("local", False)),
                models=[
                    ModelInfo(
                        id=m["id"],
                        name=m.get("name", m["id"]),
                        context=int(m.get("context", 64_000)),
                        free=bool(m.get("free", False)),
                        tools=bool(m.get("tools", True)),
                    )
                    for m in pcfg.get("models", [])
                ],
                enabled=True if override is None else override.enabled,
            )
            # config overrides
            if override:
                if override.base_url:
                    info.base_url = override.base_url
                if override.api_key:
                    # inject as instance-level key via env shadow
                    os.environ.setdefault(info.api_key_env or "", override.api_key)
            self.providers[pid] = info

    # ------------------------------------------------------------------
    def get(self, provider_id: str) -> ProviderInfo:
        try:
            return self.providers[provider_id]
        except KeyError:
            raise ProviderError(
                f"Unknown provider '{provider_id}'. Known: {', '.join(sorted(self.providers))}"
            ) from None

    def enabled(self) -> list[ProviderInfo]:
        return [p for p in self.providers.values() if p.enabled]

    # ------------------------------------------------------------------
    # local runtime discovery
    # ------------------------------------------------------------------
    def discover_local(self, timeout: float = 3.0) -> dict[str, Any]:
        """Probe every local runtime and merge what it has into the catalog.

        Discovered models are prepended to the provider's model list and
        flagged with ``discovered=True``. Catalog entries that are *not*
        installed locally stay available but are flagged ``installed=False``
        so the UI can group them separately.

        Returns a summary dict keyed by provider id.
        """
        from .discovery import discover

        summary: dict[str, Any] = {}
        for pid, provider in self.providers.items():
            if not provider.local:
                continue
            res = discover(pid, timeout, _runtime_root(provider.effective_base_url))
            summary[pid] = res.as_dict()
            if not res.running:
                continue

            found = {m.id: m for m in res.models}
            merged: list[ModelInfo] = []
            seen: set[str] = set()
            # 1) discovered models first (real context, real metadata)
            for mid, dm in found.items():
                seen.add(mid)
                merged.append(ModelInfo(
                    id=mid,
                    name=dm.id,
                    context=dm.context,
                    free=True,
                    tools=True,
                    discovered=True,
                    installed=True,
                    meta={
                        "size_bytes": dm.size_bytes,
                        "family": dm.family,
                        "params": dm.params,
                        "quantization": dm.quantization,
                    },
                ))
            # 2) catalog entries that are not installed locally
            for m in provider.models:
                if m.id in seen:
                    continue
                merged.append(ModelInfo(
                    id=m.id, name=m.name, context=m.context, free=m.free,
                    tools=m.tools, discovered=False, installed=False,
                    meta=dict(m.meta),
                ))
            provider.models = merged
        return summary

    def discovered_models(self, provider_id: str) -> list[ModelInfo]:
        """Models actually found on a local runtime (empty if not probed)."""
        p = self.providers.get(provider_id)
        if p is None:
            return []
        return [m for m in p.models if m.discovered]

    def local_status(self) -> dict[str, Any]:
        """Summary of local runtimes for the UI (no network calls)."""
        out = {}
        for pid, p in self.providers.items():
            if not p.local:
                continue
            disc = [m for m in p.models if m.discovered]
            out[pid] = {
                "id": pid,
                "name": p.name,
                "discovered": len(disc),
                "total": len(p.models),
                "probed": bool(disc),
            }
        return out

    def free_models(self) -> list[tuple[ProviderInfo, ModelInfo]]:
        out = []
        for p in self.enabled():
            for m in p.models:
                if m.free:
                    out.append((p, m))
        return out

    def list_models(self, provider_id: str | None = None, free_only: bool = False) -> list[tuple[ProviderInfo, ModelInfo]]:
        out = []
        for p in self.enabled():
            if provider_id and p.id != provider_id:
                continue
            for m in p.models:
                if free_only and not (m.free and p.free_tier):
                    continue
                out.append((p, m))
        return out

    # ------------------------------------------------------------------
    def resolve(self, model_ref: str | None = None) -> ResolvedModel:
        """Resolve 'provider:model' or bare 'model' (or config default)."""
        if not model_ref:
            model_ref = f"{self.config.default_provider}:{self.config.default_model}"

        if ":" in model_ref:
            # careful: model ids can contain ':' (e.g. llama3.1:8b, ...:free)
            # split on the FIRST colon only if the head names a known provider
            head, _, tail = model_ref.partition(":")
            if head in self.providers:
                pid, mid = head, tail
            else:
                pid, mid = None, model_ref
        else:
            pid, mid = None, model_ref

        if pid:
            provider = self.get(pid)
            model = _find_model(provider, mid)
            if model is None:
                raise ProviderError(f"Model '{mid}' not in catalog for provider '{pid}'")
            return ResolvedModel(provider=provider, model=model, api_key=provider.api_key)

        # bare model id: search providers (default first, then free-capable)
        order = [self.get(self.config.default_provider)] if self.config.default_provider in self.providers else []
        order += [p for p in self.enabled() if p.id != self.config.default_provider]
        for p in order:
            m = _find_model(p, mid)
            if m:
                return ResolvedModel(provider=p, model=m, api_key=p.api_key)

        # last resort: custom (uncatalogued) model on a default provider
        if self.config.default_provider in self.providers:
            p = self.get(self.config.default_provider)
            return ResolvedModel(
                provider=p,
                model=ModelInfo(id=mid, name=mid, context=p.models[0].context if p.models else 64_000),
                api_key=p.api_key,
            )
        raise ProviderError(f"Cannot resolve model '{model_ref}'")

    def require_key(self, resolved: ResolvedModel) -> str:
        key = resolved.api_key
        if not key and not resolved.provider.local:
            env = resolved.provider.api_key_env or "API key"
            raise ProviderError(
                f"No API key for '{resolved.provider.name}'. "
                f"Set {env} (get one at {resolved.provider.key_url or 'the provider website'})"
            )
        return key or "local"


def _runtime_root(base_url: str) -> str:
    """Strip the OpenAI-compat suffix from a provider base URL.

    ``http://localhost:11434/v1`` → ``http://localhost:11434`` so the native
    runtime endpoints (``/api/tags``) are reachable.
    """
    url = (base_url or "").strip().rstrip("/")
    # longest suffix first — "/openai/v1" must be tried before "/v1"
    for suffix in ("/openai/v1", "/api/v1", "/v1"):
        if url.endswith(suffix):
            return url[: -len(suffix)]
    return url


def _find_model(provider: ProviderInfo, model_id: str) -> ModelInfo | None:
    for m in provider.models:
        if m.id == model_id:
            return m
    # allow unknown custom models declared via config default_model
    if provider.id and model_id == getattr(provider, "_custom", None):
        return ModelInfo(id=model_id, name=model_id)
    return None


def _read_catalog() -> dict:
    # shipped catalog next to this module
    here = Path(__file__).with_name("catalog.json")
    if here.is_file():
        with here.open("r", encoding="utf-8") as fh:
            return json.load(fh)
    # package-data fallback
    ref = resources.files("aisha.providers").joinpath("catalog.json")
    return json.loads(ref.read_text(encoding="utf-8"))
