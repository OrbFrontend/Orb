"""The right-panel assistant: a bounded tool loop, the tools it runs against a host its caller supplies, and Apply."""

from __future__ import annotations

from .contracts import (
    MAX_ITEM_CHARS,
    MAX_RESULT_CHARS,
    MAX_SELECTION_CHARS,
    MAX_TOOL_EXECUTIONS,
    AssistantEvent,
    AssistantTool,
    AssistantUnavailable,
    NoArguments,
    RequestMark,
    ToolArguments,
    ToolFailure,
    ToolOutput,
    ToolSet,
    Transcript,
    ViewContext,
)
from .fragment_session import FragmentSession, fragment_session
from .loop import run_assistant, settled
from .prompt import DEFAULT_INSTRUCTIONS, PANEL
from .session import (
    REWIND_NOTE,
    admitted,
    chat_moved,
    flush_transcripts,
    forget_transcript,
    held_transcript,
    hold_transcript,
    rewound,
)
from .tools.targets import ChatScope
from .unattended import RunRecord, chat_scope, run_unattended
