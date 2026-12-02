"""Local runtime model discovery.

A static provider catalog can only *guess* which models a local runtime
has. This module asks the runtime itself.

Currently supported runtimes
-----------------------------
``ollama``  — ``GET http://localhost:11434/api/tags``

The response includes each model's real context length, parameter size and
quantization, so the chat model picker can show exactly what is installed
instead of a hard-coded list of candidates.
"""

from __future__ import annotations

import json
import urllib.error
import urllib.request
from dataclasses import dataclass, field
from typing import Any

# Hard ceiling for a discovered context window (guards against bogus values).
MAX_CONTEXT = 1_048_576
DEFAULT_CONTEXT = 8_000


@dataclass
class RuntimeSpec:
    """How to talk to a local runtime."""
    id: str
    label: str
    tags_url: str
    base_url: str


RUNTIMES: dict[str, RuntimeSpec] = {
    "ollama": RuntimeSpec(
        id="ollama",
        label="Ollama",
        tags_url="http://localhost:11434/api/tags",
        base_url="http://localhost:11434",
    ),
}


@dataclass
class DiscoveredModel:
    """One model found on a local runtime."""
    id: str
    context: int = DEFAULT_CONTEXT
    size_bytes: int = 0
    family: str = ""
    params: str = ""
    quantization: str = ""

    def as_dict(self) -> dict[str, Any]:
        return {
            "id": self.id,
            "context": self.context,
            "size_bytes": self.size_bytes,
            "family": self.family,
            "params": self.params,
            "quantization": self.quantization,
        }


@dataclass
class DiscoveryResult:
    """Outcome of probing one local runtime."""
    provider: str
    label: str = ""
    running: bool = False
    url: str = ""
    models: list[DiscoveredModel] = field(default_factory=list)
    error: str = ""

    def as_dict(self) -> dict[str, Any]:
        return {
            "provider": self.provider,
            "label": self.label or self.provider,
            "running": self.running,
            "url": self.url,
            "count": len(self.models),
            "models": [m.as_dict() for m in self.models],
            "error": self.error,
        }


def _parse_ollama(data: dict) -> list[DiscoveredModel]:
    """Turn an ``/api/tags`` payload into DiscoveredModel entries."""
    out: list[DiscoveredModel] = []
    for entry in (data.get("models") or []):
        if not isinstance(entry, dict):
            continue
        name = str(entry.get("name") or entry.get("model") or "").strip()
        if not name:
            continue
        details = entry.get("details") or {}
        if not isinstance(details, dict):
            details = {}
        ctx = details.get("context_length")
        try:
            ctx = int(ctx) if ctx else 0
        except (TypeError, ValueError):
            ctx = 0
        if ctx <= 0:
            ctx = DEFAULT_CONTEXT
        ctx = min(ctx, MAX_CONTEXT)
        try:
            size = int(entry.get("size") or 0)
        except (TypeError, ValueError):
            size = 0
        out.append(DiscoveredModel(
            id=name,
            context=ctx,
            size_bytes=size,
            family=str(details.get("family") or ""),
            params=str(details.get("parameter_size") or ""),
            quantization=str(details.get("quantization_level") or ""),
        ))
    # newest first is not guaranteed by Ollama — sort by name for stability
    out.sort(key=lambda m: m.id.lower())
    return out


_PARSERS = {"ollama": _parse_ollama}


def discover(provider_id: str, timeout: float = 3.0,
             base_url: str = "") -> DiscoveryResult:
    """Probe a local runtime and return what it has installed."""
    spec = RUNTIMES.get(provider_id)
    if spec is None:
        return DiscoveryResult(provider=provider_id, running=False,
                               error=f"no discovery probe for '{provider_id}'")
    url = spec.tags_url
    if base_url:
        url = base_url.rstrip("/") + "/api/tags"
    try:
        req = urllib.request.Request(url, method="GET",
                                     headers={"Accept": "application/json"})
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            raw = resp.read().decode("utf-8", "replace") or "{}"
        data = json.loads(raw)
    except urllib.error.HTTPError as exc:
        return DiscoveryResult(provider=provider_id, label=spec.label,
                               running=False, url=url,
                               error=f"HTTP {exc.code}")
    except urllib.error.URLError as exc:
        reason = getattr(exc, "reason", exc)
        return DiscoveryResult(provider=provider_id, label=spec.label,
                               running=False, url=url,
                               error=str(reason)[:200])
    except Exception as exc:  # noqa: BLE001
        return DiscoveryResult(provider=provider_id, label=spec.label,
                               running=False, url=url,
                               error=f"{type(exc).__name__}: {exc}"[:200])

    parser = _PARSERS.get(provider_id)
    models = parser(data) if parser else []
    return DiscoveryResult(provider=provider_id, label=spec.label,
                           running=True, url=url, models=models)


def discover_all(providers: list[str] | None = None,
                 timeout: float = 3.0) -> dict[str, DiscoveryResult]:
    """Probe every requested local runtime (default: all known)."""
    ids = providers or list(RUNTIMES)
    return {pid: discover(pid, timeout) for pid in ids}
