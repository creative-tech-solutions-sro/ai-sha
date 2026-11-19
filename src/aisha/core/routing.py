"""Model routing (Phase 1).

Cost/latency-aware dispatcher that picks between local providers
(Ollama/vLLM — free, good for indexing/formatting) and remote frontier APIs
(Nvidia NIM, OpenAI, Anthropic — for complex planning/code gen).

Configuration lives in ``aisha.toml`` under ``[routing]`` and per-provider
``[providers.<id>]`` tables:

.. code-block:: toml

    [routing]
    local_provider = "ollama"          # provider id for cheap/local tasks
    local_models = ["codellama:7b", "phi3:mini"]
    remote_provider = "nvidia_nim"     # provider id for complex tasks
    cost_cap_usd = 0.05                # per-session soft cap
    complexity_keywords = ["refactor", "architect", "design", "algorithm"]

    [providers.ollama]
    enabled = true
    base_url = "http://localhost:11434/v1"

    [providers.ollama.models]
    "codellama:7b" = { cost_per_1k = 0.0, tokens_per_sec = 40 }
    "phi3:mini" = { cost_per_1k = 0.0, tokens_per_sec = 60 }

    [providers.nvidia_nim.models]
    "nvidia/nemotron-3-ultra-550b-a55b" = { cost_per_1k = 0.0, tokens_per_sec = 100 }
"""

from __future__ import annotations

import re
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from ..config import AishaConfig
from ..providers.registry import ProviderRegistry, ProviderError, ResolvedModel


_COMPLEXITY_KEYWORDS = (
    "refactor", "architecture", "architect", "design", "algorithm",
    "optimize", "security", "auth", "crypto", "protocol", "distributed",
    "concurrency", "race condition", "deadlock", "scalability",
    "migration", "breaking change", "api design", "schema",
)


@dataclass(frozen=True)
class ModelRoute:
    """A routing decision: which provider/model to use and why."""
    provider: str
    model: str
    tier: str                 # "local" | "remote"
    reason: str
    est_cost_usd: float
    est_latency_s: float
    allowed: bool             # True when within cost_cap / latency_budget


@dataclass
class RouteConfig:
    local_provider: str = "ollama"
    local_models: list[str] = field(default_factory=list)
    remote_provider: str = "nvidia_nim"
    remote_models: list[str] = field(default_factory=list)
    cost_cap_usd: float = 0.0
    complexity_keywords: tuple[str, ...] = _COMPLEXITY_KEYWORDS
    default_complexity: float = 0.5   # 0..1


def _load_route_config(config: AishaConfig) -> RouteConfig:
    rt = {}
    # aisha.toml [routing] table is not yet a typed config field; read it raw
    root = config.root
    toml_path = root / "aisha.toml"
    import tomllib
    data: dict[str, Any] = {}
    if toml_path.is_file():
        with toml_path.open("rb") as fh:
            data = tomllib.load(fh)
    rt = data.get("routing", {})
    prov_models = {}
    for pid, pcfg in (data.get("providers") or {}).items():
        if isinstance(pcfg, dict):
            models = pcfg.get("models")
            if isinstance(models, dict):
                prov_models[pid] = models
    return RouteConfig(
        local_provider=str(rt.get("local_provider", "ollama")),
        local_models=[str(m) for m in (rt.get("local_models") or [])],
        remote_provider=str(rt.get("remote_provider", "nvidia_nim")),
        remote_models=[str(m) for m in (rt.get("remote_models") or [])],
        cost_cap_usd=float(rt.get("cost_cap_usd", 0.0)),
        complexity_keywords=tuple(str(k) for k in (rt.get("complexity_keywords") or _COMPLEXITY_KEYWORDS)),
    )


def _model_cost(provider_models: dict[str, dict[str, Any]], model: str) -> float:
    entry = provider_models.get(model, {})
    return float(entry.get("cost_per_1k", 0.0)) / 1000.0


def _model_speed(provider_models: dict[str, dict[str, Any]], model: str) -> float:
    entry = provider_models.get(model, {})
    return float(entry.get("tokens_per_sec", 50)) or 50.0


def _estimate_complexity(prompt: str, keywords: tuple[str, ...]) -> float:
    """Heuristic complexity score 0..1 based on keywords + length."""
    low = prompt.lower()
    kw_hits = sum(1 for k in keywords if re.search(rf"\b{re.escape(k)}\b", low))
    kw_score = min(kw_hits / 3.0, 1.0)          # 3+ keyword hits = max
    len_score = min(len(prompt) / 4000.0, 1.0)  # 4k+ chars = max
    return round(max(kw_score * 0.7, len_score * 0.3), 2)


class ModelRouter:
    """Dispatch a task to the cheapest capable provider/model.

    Rules:
      * complexity < 0.4  → local provider (if available & in local_models)
      * complexity >= 0.4 → remote provider
      * cost_cap_usd blocks remote routes when exceeded (falls back to local)
      * latency_budget prefers the faster model within the chosen tier
    """

    def __init__(self, config: AishaConfig, providers: ProviderRegistry):
        self.config = config
        self.providers = providers
        self.route_cfg = _load_route_config(config)

    # ------------------------------------------------------------------
    def route_model(self, task_type: str, prompt: str,
                    complexity: float | None = None,
                    latency_budget_s: float | None = None,
                    cost_cap_usd: float | None = None,
                    session_cost_used: float = 0.0) -> ModelRoute:
        """Pick (provider, model) for a task.

        Returns a :class:`ModelRoute` with ``allowed=False`` when nothing
        fits the budget — the caller must then degrade gracefully.
        """
        cap = self.route_cfg.cost_cap_usd if cost_cap_usd is None else cost_cap_usd
        remaining_cap = cap - session_cost_used if cap > 0 else float("inf")

        comp = self.route_cfg.default_complexity if complexity is None \
            else max(0.0, min(1.0, float(complexity)))
        if comp < 0.2 and prompt:
            comp = max(comp, _estimate_complexity(prompt, self.route_cfg.complexity_keywords))

        local_models = self.route_cfg.local_models or []
        remote_models = self.route_cfg.remote_models or []
        local_provider = self.route_cfg.local_provider
        remote_provider = self.route_cfg.remote_provider

        # Build candidate routes
        candidates: list[ModelRoute] = []

        # ---- local tier ----
        if local_models and self._provider_enabled(local_provider):
            pm = self._provider_models(local_provider)
            for m in local_models:
                cost = _model_cost(pm, m)
                speed = _model_speed(pm, m)
                est_tokens = max(100, len(prompt) // 4 + 500)
                latency = est_tokens / speed
                allowed = (cost <= remaining_cap) and (
                    latency_budget_s is None or latency <= latency_budget_s)
                candidates.append(ModelRoute(
                    provider=local_provider, model=m, tier="local",
                    reason=f"local model {m} (complexity {comp})",
                    est_cost_usd=cost * est_tokens / 1000.0,
                    est_latency_s=latency, allowed=allowed,
                ))

        # ---- remote tier ----
        if remote_models and self._provider_enabled(remote_provider):
            pm = self._provider_models(remote_provider)
            for m in remote_models:
                cost = _model_cost(pm, m)
                speed = _model_speed(pm, m)
                est_tokens = max(100, len(prompt) // 4 + 500)
                latency = est_tokens / speed
                allowed = (cost <= remaining_cap) and (
                    latency_budget_s is None or latency <= latency_budget_s)
                candidates.append(ModelRoute(
                    provider=remote_provider, model=m, tier="remote",
                    reason=f"frontier model {m} (complexity {comp})",
                    est_cost_usd=cost * est_tokens / 1000.0,
                    est_latency_s=latency, allowed=allowed,
                ))

        if not candidates:
            return ModelRoute(
                provider="", model="", tier="",
                reason="no configured models for routing",
                est_cost_usd=0.0, est_latency_s=0.0, allowed=False)

        # Prefer local for low complexity, remote for high
        threshold = 0.4
        want_remote = comp >= threshold
        ordered = sorted(candidates, key=lambda r: (
            0 if (r.tier == "remote") == want_remote else 1,
            not r.allowed,
            r.est_latency_s,
            r.est_cost_usd,
        ))

        best = ordered[0]
        if not best.allowed:
            # try any allowed candidate
            for c in ordered:
                if c.allowed:
                    best = c
                    break
            else:
                best = ModelRoute(
                    provider=best.provider, model=best.model, tier=best.tier,
                    reason=best.reason + " — OVER BUDGET (degrade gracefully)",
                    est_cost_usd=best.est_cost_usd,
                    est_latency_s=best.est_latency_s, allowed=False,
                )
        return best

    # ------------------------------------------------------------------
    def _provider_enabled(self, provider_id: str) -> bool:
        pcfg = self.providers.config_for(provider_id) if hasattr(
            self.providers, "config_for") else None
        if pcfg is None:
            return True
        return bool(getattr(pcfg, "enabled", True))

    def _provider_models(self, provider_id: str) -> dict[str, dict[str, Any]]:
        # try the registry's catalog for per-model metadata
        pm: dict[str, dict[str, Any]] = {}
        try:
            from ..providers.registry import ProviderRegistry
            reg = self.providers
            for p in reg.enabled():
                if p.id == provider_id:
                    for mi in p.models or []:
                        pm[mi.id] = {
                            "cost_per_1k": getattr(mi, "cost_per_1k", 0.0),
                            "tokens_per_sec": getattr(mi, "tokens_per_sec", 50),
                        }
        except Exception:  # noqa: BLE001 — routing must not hard-fail
            pass
        # fall back to toml-configured models
        if not pm:
            toml_models = {}
            root = self.config.root
            toml_path = root / "aisha.toml"
            import tomllib
            data: dict[str, Any] = {}
            if toml_path.is_file():
                with toml_path.open("rb") as fh:
                    data = tomllib.load(fh)
            toml_models = (data.get("providers") or {}).get(provider_id, {}) \
                .get("models") or {}
            if isinstance(toml_models, dict):
                pm = {k: dict(v) for k, v in toml_models.items()}
        return pm

    def summary(self) -> dict[str, Any]:
        return {
            "local_provider": self.route_cfg.local_provider,
            "local_models": self.route_cfg.local_models,
            "remote_provider": self.route_cfg.remote_provider,
            "remote_models": self.route_cfg.remote_models,
            "cost_cap_usd": self.route_cfg.cost_cap_usd,
        }
