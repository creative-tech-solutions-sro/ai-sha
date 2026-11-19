"""AISHA event model + shared LLM datatypes.

Every streaming source (native loop, backbones) yields `Event` instances,
so the CLI/web surfaces render any source uniformly.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any, Union


# ---------------------------------------------------------------------------
# LLM datatypes (shared by providers.client and core.loop)
# ---------------------------------------------------------------------------


@dataclass
class ToolCall:
    """A tool call requested by the model (fully assembled)."""

    id: str
    name: str
    arguments: dict[str, Any] = field(default_factory=dict)
    raw_arguments: str = ""


@dataclass
class Usage:
    input_tokens: int = 0
    output_tokens: int = 0

    @property
    def total(self) -> int:
        return self.input_tokens + self.output_tokens


@dataclass
class ModelResponse:
    """A complete (non-incremental) model message."""

    text: str = ""
    tool_calls: list[ToolCall] = field(default_factory=list)
    finish_reason: str = "stop"
    usage: Usage = field(default_factory=Usage)
    model: str = ""

    @property
    def has_tool_calls(self) -> bool:
        return bool(self.tool_calls)


# ---------------------------------------------------------------------------
# Events
# ---------------------------------------------------------------------------


@dataclass
class TextDelta:
    """Incremental assistant text."""
    text: str


@dataclass
class ThinkingEvent:
    """Model's internal reasoning / chain-of-thought, shown in chat."""
    text: str
    done: bool = False


@dataclass
class ToolCallStarted:
    """Model began a tool call (arguments already assembled)."""
    id: str
    name: str
    arguments: dict[str, Any] = field(default_factory=dict)


@dataclass
class ToolCallFinished:
    """A tool call completed (result attached)."""
    id: str
    name: str
    arguments: dict[str, Any] = field(default_factory=dict)
    result: str = ""
    is_error: bool = False
    duration_ms: int = 0
    requires_approval: bool = False
    denied: bool = False


@dataclass
class ModelComplete:
    """Terminal event of one model call: the assembled response."""
    response: ModelResponse


@dataclass
class UsageEvent:
    """Usage accounting (per model call)."""
    usage: Usage


@dataclass
class RunStarted:
    """A run (one user turn through the loop) began."""
    session_id: str = ""
    model: str = ""
    backbone: str = "native"
    bot: str = ""


@dataclass
class RunFinished:
    """A run ended."""
    reason: str = "stop"          # stop | tool_calls | max_iterations | error | aborted
    session_id: str = ""


@dataclass
class StatusEvent:
    """Human-readable status (compression, backbone switch, retries...)."""
    message: str


@dataclass
class ErrorEvent:
    """An error surfaced to the caller."""
    message: str
    retriable: bool = False


@dataclass
class BotMessage:
    """A message routed on the bot bus (bot↔bot or channel)."""
    sender: str
    target: str
    text: str
    kind: str = "chat"            # chat | delegate | result | cron
    thread_id: str = ""
    task_id: str = ""


Event = Union[
    TextDelta,
    ThinkingEvent,
    ToolCallStarted,
    ToolCallFinished,
    ModelComplete,
    UsageEvent,
    RunStarted,
    RunFinished,
    StatusEvent,
    ErrorEvent,
    BotMessage,
]
