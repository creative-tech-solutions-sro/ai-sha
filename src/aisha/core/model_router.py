"""Model routing by task size.

Cron jobs (and Kanban tasks) can pick a model automatically based on how
big the work looks:

``auto``     — pick by heuristic (default)
``small``    — tiny local model (fast, cheap)
``medium``   — mid-size model
``large``    — biggest capable model
``manual``   — use the explicitly pinned model

The heuristic looks at the prompt length, the number of tool-ish verbs and
the presence of "heavy" keywords (code, refactor, analyse, architect …).
"""

from __future__ import annotations

import re

# Size buckets → ordered model preference lists.
# Each entry is (model_ref, provider_hint). The first available model wins.
SMALL_MODELS: list[str] = [
    "ollama:qwen2.5:0.5b",
    "ollama:qwen2.5:1.5b",
    "ollama:llama3.2:1b",
    "ollama:llama3.2:3b",
    "ollama:phi3:mini",
    "ollama:gemma2:2b",
]

MEDIUM_MODELS: list[str] = [
    "ollama:qwen3:8b",
    "ollama:llama3.1:8b",
    "ollama:gemma3:12b",
    "ollama:mistral:7b",
    "groq:llama-3.1-8b-instant",
    "nvidia_nim:openai/gpt-oss-20b",
]

LARGE_MODELS: list[str] = [
    "ollama:qwen2.5:32b",
    "ollama:qwen3:32b",
    "ollama:llama3.3:70b",
    "ollama:deepseek-r1:32b",
    "nvidia_nim:nvidia/nemotron-3-ultra-550b-a55b",
    "nvidia_nim:stepfun-ai/step-5-preview",
]

_HEAVY_WORDS = re.compile(
    r"\b(refactor|architect|analyz|analys|debug|optimi[sz]|design|"
    r"migrat|implement|rewrite|review|benchmark|performance|"
    r"multi[- ]?file|entire codebase|full repo|plan a|strategy)\b",
    re.I,
)
_LIGHT_WORDS = re.compile(
    r"\b(ping|hello|list|show|count|summari[sz]e this file|read|"
    r"check status|remind|who is|what time|date)\b",
    re.I,
)

SIZES = ("small", "medium", "large")


def classify(prompt: str) -> str:
    """Heuristically classify a prompt as small / medium / large."""
    text = (prompt or "").strip()
    if not text:
        return "small"
    words = len(text.split())
    heavy = len(_HEAVY_WORDS.findall(text))
    if words > 120 or heavy >= 2:
        return "large"
    if words > 35 or heavy == 1:
        return "medium"
    if _LIGHT_WORDS.search(text) and words < 20:
        return "small"
    if words <= 12:
        return "small"
    return "medium"


def candidates(size: str) -> list[str]:
    if size == "small":
        return list(SMALL_MODELS)
    if size == "large":
        return list(LARGE_MODELS)
    if size == "medium":
        return list(MEDIUM_MODELS)
    return list(SMALL_MODELS) + list(MEDIUM_MODELS) + list(LARGE_MODELS)


def pick_model(prompt: str, mode: str = "auto",
               manual: str = "", available: list[str] | None = None) -> str:
    """Resolve the model ref for a task.

    Parameters
    ----------
    prompt    : the task text (used for the size heuristic)
    mode      : ``auto`` | ``small`` | ``medium`` | ``large`` | ``manual``
    manual    : the pinned model ref (used when mode is ``manual``)
    available : optional list of known model refs (``provider:model``).
                When given, only refs in this list are returned.
    """
    avail = set(available or [])

    def _first(lst: list[str]) -> str:
        for m in lst:
            if not avail or m in avail:
                return m
        return ""

    if mode == "manual" and manual:
        return manual
    if mode in SIZES:
        # exact bucket first, then widen so we never return empty
        return (_first(candidates(mode))
                or _first(candidates("medium"))
                or _first(candidates("large"))
                or manual)
    # auto
    size = classify(prompt)
    order = [size]
    for other in ("small", "medium", "large"):
        if other not in order:
            order.append(other)
    for sz in order:
        got = _first(candidates(sz))
        if got:
            return got
    return manual


def size_label(size: str) -> str:
    return {"small": "⚡ small", "medium": "◆ medium",
            "large": "▲ large"}.get(size, size)
