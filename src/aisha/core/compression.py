"""Context compression — keep conversations inside the window.

Strategy: when estimated tokens exceed context_window * threshold, summarize
the *middle* of the conversation with an LLM call and keep recent turns
verbatim. Falls back to deterministic truncation when no LLM is available.
"""

from __future__ import annotations

import json
from typing import Any

from ..providers.client import LLMClient
from ..providers.registry import ProviderError, ResolvedModel
from .events import StatusEvent

KEEP_RECENT = 8
SUMMARY_MAX_TOKENS = 700

SUMMARIZE_PROMPT = (
    "Summarize the following conversation for continuity. Preserve: goals, "
    "decisions, file paths, commands run, unresolved tasks, and named entities. "
    "Be dense and factual. Output only the summary.\n\n"
)


def estimate_tokens(messages: list[dict[str, Any]]) -> int:
    """Rough token estimate (chars/4) — good enough for thresholds."""
    total = 0
    for m in messages:
        total += len(str(m.get("content") or "")) // 4
        for tc in m.get("tool_calls") or []:
            total += len(json.dumps(tc)) // 4
    return total + 4 * len(messages)


def needs_compression(messages: list[dict[str, Any]], context_window: int,
                      threshold: float = 0.8) -> bool:
    return estimate_tokens(messages) > int(context_window * threshold)


async def compress(
    messages: list[dict[str, Any]],
    client: LLMClient,
    resolved: ResolvedModel | None,
    *,
    context_window: int,
    emit=None,
) -> list[dict[str, Any]]:
    """Return a compressed message list (summary replaces older turns)."""
    if len(messages) <= KEEP_RECENT + 2:
        return messages

    head = messages[:-KEEP_RECENT]
    tail = messages[-KEEP_RECENT:]

    summary_text = ""
    if resolved is not None:
        try:
            transcript = "\n".join(
                f"{m.get('role')}: {_plain(m.get('content'))}" for m in head
            )
            resp = await client.complete(
                resolved,
                [{"role": "user", "content": SUMMARY_PROMPT + transcript}],
                max_tokens=SUMMARY_MAX_TOKENS,
            )
            summary_text = (resp.text or "").strip()
        except (ProviderError, Exception):  # noqa: BLE001
            summary_text = ""

    if summary_text:
        summary_msg = {
            "role": "user",
            "content": "[Conversation summary of earlier turns — for continuity]\n"
                       + summary_text,
        }
        if emit:
            await emit(StatusEvent("context compressed (summarized earlier turns)"))
        return [summary_msg, *tail]

    # fallback: keep the newest half
    if emit:
        await emit(StatusEvent("context compressed (dropped oldest turns)"))
    half = len(messages) // 2
    return messages[half:]


def _plain(content: Any) -> str:
    if isinstance(content, str):
        return content
    if content is None:
        return ""
    return json.dumps(content, ensure_ascii=False)
