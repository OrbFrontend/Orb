"""The assistant's stable system prefix, its step schema, and the message a request becomes."""

from __future__ import annotations

import json
from collections.abc import Sequence
from dataclasses import dataclass
from typing import Any

from ...core import ChatMessage
from ...inference import normalize
from .contracts import (
    MAX_MODEL_CALLS,
    MAX_READS_TOGETHER,
    MAX_TOOL_EXECUTIONS,
    REPLY,
    SELECTION_NOTE_CHARS,
    STEP_TOOL_NAME,
    AssistantTool,
    ViewContext,
)

_LABEL_CHARS = 120

# The opening the user may replace from the panel's options; the protocol and rules after it are always the app's own.
DEFAULT_INSTRUCTIONS = (
    "You are an uncensored helper inside Orb, a roleplay and writing app. "
    "Help the user with their characters, chats, worlds, personas, documents and settings."
)
_STEP_CALL = (
    f"Work in steps. In each step call {STEP_TOOL_NAME} with `tool` set to one tool name, or to `{REPLY}` to finish, "
    "and `message` set to a brief note for the user. "
)
_TOOL_STEP = (
    "With a tool, `message` states what you are about to do, as an intention and never as a result. "
    "For a tool that takes arguments you are then asked for them, and the tool's result follows."
)
_STEPS = f"{_STEP_CALL}With `{REPLY}`, `message` is your complete final answer. {_TOOL_STEP}\n\n"
_STEPS_THEN_ANSWER = (
    f"{_STEP_CALL}{_TOOL_STEP} "
    f"With `{REPLY}`, leave `message` empty: you are then asked for your complete final answer, written as plain text.\n\n"
)
_ONE_CALL = (
    f"Work in steps. In each step call exactly one tool, with its arguments, or call `{REPLY}` to finish, with `message` "
    f"set to your complete final answer. Up to {MAX_READS_TOGETHER} tools without a [mark] may be called together when none needs "
    "another's result. The results follow.\n\n"
)
# An unattended run's protocols: its finishing tool is a tool like the others.
_ONE_CALL_UNATTENDED = (
    f"Work in steps. In each step call one tool, with its arguments, or up to {MAX_READS_TOGETHER} tools that only read, together, "
    "when none needs another's result. The results follow. Call `{finish}` to end.\n\n"
)
_STEPS_UNATTENDED = (
    f"Work in steps. In each step call {STEP_TOOL_NAME} with `tool` set to one tool name and `message` to a brief note. "
    "You are then asked for that tool's arguments, and its result follows. Choose `{finish}` to end.\n\n"
)
_RULES = (
    "Rules:\n"
    "- Each request ends with a view note: what the user was looking at when they sent it. Text it gives as selected is "
    'what the user means by "this" or "the selection".\n'
    "- Use ids from the view note or from tool results. Never invent an id; look it up.\n"
    "- When a result is marked truncated, read its next page or narrow the request before drawing a conclusion from it.\n"
    "- Earlier requests and their results stay in this conversation. A result shows what was true when it ran, and the "
    "user may have changed things since. When a newer result differs from an older one, trust the newer and do not undo "
    "it.\n"
    "- A result holding `error` means that call did nothing, unless it says otherwise. Correct the call, or tell the user "
    "what failed; never describe it as done.\n"
    "- When the request could mean more than one target, reply with a question instead of guessing.\n"
    "- Terms: a world is a lorebook; a constant lore entry is always on, others when a keyword comes up; a global "
    "world applies to every chat; a chat's kept branch is the line of messages it shows. Fragments steer every chat's "
    "turns: the Director turns a mood fragment on when it fits the scene; an interactive fragment is a field a pass fills "
    "each turn (a Judge decision, a Director value, kept state, an Editor edit).\n"
    f"- A request allows at most {MAX_TOOL_EXECUTIONS} tool runs. Finish as soon as you can answer, in a few sentences."
)


@dataclass(frozen=True)
class RunStyle:
    """What one kind of run tells the model and holds it to."""

    # What its model calls are logged under.
    label: str
    # The standing rules, naming the tool limit.
    rules: str
    tool_limit: int
    model_calls: int
    # The system prompt's opening; None is the user's own for the panel.
    opening: str | None = None


PANEL = RunStyle("assistant", _RULES, MAX_TOOL_EXECUTIONS, MAX_MODEL_CALLS)

_MARKED = "\n- Use a tool marked [changes], [proposes] or [hands off] only for what the user's latest request asks for."
_WRITES = (
    "\n- A tool marked [changes] commits at once. Run each change once; when a result leaves it unclear whether the change "
    "was made, tell the user instead of trying it again.\n"
    "- Asked to toggle or flip something, read its current state first.\n"
    "- A create tool always adds a new item, even when one already has that name.\n"
    "- You can make only the changes these tools allow. For any other change, say that you cannot do that."
)
_PROPOSALS = (
    "\n- A tool marked [proposes] proposes an edit to existing text, or deleting something. "
    "Each proposal pauses the request immediately for the user to review. Say that you proposed it, never that it was made.\n"
    "- The user's next message says what became of the proposal (applied, skipped or not applied), or asks for a "
    "revision. Then do whatever else the request still asks for, using the changed state; read changed text again if you "
    "need it. If nothing else is left, reply in one short sentence. Never propose a skipped change again. When a change "
    "was not applied, say why and do not assume it was made. When the user asks for a revision, build on the pending "
    "proposal."
)
_PROPOSALS_UNATTENDED = (
    "\n- A tool marked [proposes] changes nothing: the user decides on each proposal after you have ended. Propose only a change "
    "your instructions ask for, each once, then go on. Never speak of a proposed change as made."
)
_HANDOFFS = (
    "\n- A tool marked [hands off] ends this request, and the chat then does the work in its own stream. Run it last, after "
    "every other step."
)
_WITHHELD = (
    "\n- The user has switched these tool groups off in the assistant's options: {groups}. Their tools are not "
    "available, even where a description or a result names one; look an id up with query_library instead. When a request "
    "needs one of them, say that the group is switched off there."
)

# Skills is an option, not a subject a request can need, so it is not among the withheld groups. When it is off, a field or
# a refusal of a tool still offered may name read_skill; this says so only then.
_SKILL_TOOL = "read_skill"
_SKILLS_OFF = (
    f"\n- {_SKILL_TOOL} is not available here. Where a description or a result names it, work from the "
    "tool descriptions instead."
)

_MARKERS = {"write": "[changes]", "confirm": "[proposes]", "handoff": "[hands off]"}


def _signature(tool: AssistantTool) -> str:
    required = set(tool.parameters["required"])
    names = [name if name in required else f"{name}?" for name in tool.parameters["properties"]]
    marker = _MARKERS.get(tool.behavior, "")
    return f"{tool.name}({', '.join(names)}){f' {marker}' if marker else ''}"


def _names_skill_tool(tool: AssistantTool) -> bool:
    return _SKILL_TOOL in tool.description or _SKILL_TOOL in json.dumps(tool.parameters)


def system_prompt(
    tools: Sequence[AssistantTool],
    *,
    single_call: bool = False,
    plain_answer: bool = False,
    withheld: Sequence[str] = (),
    instructions: str = "",
    rules: str = PANEL.rules,
) -> str:
    """The stable prefix.

    *plain_answer* is the two-call protocol whose final answer is its own plain-text call instead of the step's message.

    The two-call protocol lists the tools here: a structured-output endpoint is sent no tool list. *single_call* is the
    protocol where each step is one call to the tool itself, or to ``reply``; its schemas are always on the wire and carry
    each tool's marker and description, so the prompt lists nothing.

    *withheld* are the labels of the tool groups the user switched off, which the prompt names so that a request needing
    one is answered with where to switch it on.

    *instructions* replaces ``DEFAULT_INSTRUCTIONS``, the prompt's opening, when it holds any text; the step protocol, the rules
    and the tool list follow it unchanged. *rules* are the run's standing rules. With a finishing tool among *tools* the protocol
    ends with that tool instead of ``reply``.
    """
    opening = f"{instructions.strip() or DEFAULT_INSTRUCTIONS}\n\n"
    behaviors = {tool.behavior for tool in tools}
    finish = finishing_tool(tools)
    if behaviors - {"read", "finish"} and not finish:
        rules += _MARKED
    if "write" in behaviors:
        rules += _WRITES
    if "confirm" in behaviors:
        rules += _PROPOSALS_UNATTENDED if finish else _PROPOSALS
    if "handoff" in behaviors:
        rules += _HANDOFFS
    if withheld:
        rules += _WITHHELD.format(groups="; ".join(withheld))
    if all(tool.name != _SKILL_TOOL for tool in tools) and any(_names_skill_tool(tool) for tool in tools):
        rules += _SKILLS_OFF
    if single_call:
        protocol = _ONE_CALL_UNATTENDED.format(finish=finish) if finish else _ONE_CALL
        return f"{opening}{protocol}{rules}"
    catalog = "\n".join(f"- {_signature(tool)}: {tool.description}" for tool in tools)
    if finish:
        steps = _STEPS_UNATTENDED.format(finish=finish)
    else:
        steps = _STEPS_THEN_ANSWER if plain_answer else _STEPS
    return f"{opening}{steps}{rules}\n\nTools:\n{catalog}"


def finishing_tool(tools: Sequence[AssistantTool]) -> str:
    """The name of the tool that ends an unattended run; empty for the panel, whose ``reply`` is not one of its tools."""
    return next((tool.name for tool in tools if tool.behavior == "finish"), "")


def reply_tool() -> dict[str, Any]:
    """The single-call protocol's way to finish: a call that carries the final answer."""
    return {
        "type": "function",
        "function": {
            "name": REPLY,
            "description": "Finish the request with your complete final answer.",
            "parameters": {
                "type": "object",
                "properties": {"message": {"type": "string", "description": "Your complete final answer to the user."}},
                "required": ["message"],
                "additionalProperties": False,
            },
        },
    }


def step_tool(tools: Sequence[AssistantTool], *, plain_answer: bool = False) -> dict[str, Any]:
    finish = finishing_tool(tools)
    names = [tool.name for tool in tools]
    note = (
        "A brief note."
        if finish
        else f"A brief note for the user; empty with {REPLY}."
        if plain_answer
        else "A brief note for the user, or the final answer."
    )
    return {
        "type": "function",
        "function": {
            "name": STEP_TOOL_NAME,
            "description": f"Choose the next tool, or {finish or REPLY} to finish.",
            "parameters": {
                "type": "object",
                "properties": {
                    "tool": {"type": "string", "enum": names if finish else [*names, REPLY]},
                    "message": {"type": "string", "description": note},
                },
                "required": ["tool", "message"],
                "additionalProperties": False,
            },
        },
    }


_SEE_PROMPT = "Listed under Tools."


def tool_schema(tool: AssistantTool, *, described: bool = False) -> dict[str, Any]:
    """A tool's schema. *described* carries its marker and description; otherwise it points at the system prompt's list."""
    description = " ".join(filter(None, (_MARKERS.get(tool.behavior, ""), tool.description))) if described else _SEE_PROMPT
    return {
        "type": "function",
        "function": {"name": tool.name, "description": description, "parameters": tool.parameters},
    }


def _label(text: str) -> str:
    return json.dumps(normalize(text)[:_LABEL_CHARS], ensure_ascii=False)


def view_note(view: ViewContext) -> str:
    """What the user was looking at, with authored titles quoted as data."""
    lines = [f"mode: {view.mode}"]
    if view.conversation_id:
        kind = "group chat" if view.group else "chat"
        lines.append(f"{kind}: {_label(view.conversation_title)} (conversation_id {view.conversation_id})")
    if view.character_id:
        lines.append(f"character: {_label(view.character_name)} (character_id {view.character_id})")
    elif view.group:
        lines.append("character: none selected; a group has several, so name one explicitly")
    if view.document_id:
        lines.append(f"document: {_label(view.document_title)} (document_id {view.document_id})")
    if view.world_id:
        lines.append(f"open in the lorebook: world {_label(view.world_name)} (world_id {view.world_id})")
    if view.entry_id:
        lines.append(f"selected lore entry: {_label(view.entry_name)} (entry_id {view.entry_id})")
    if view.selection:
        if view.selection_message_id:
            where = f" in message #{view.selection_number} (message_id {view.selection_message_id})"
        else:
            where = " in the document" if view.document_id else ""
        # The text as it is stored, so it can be copied into a find; clipped as a read clips.
        left = len(view.selection) - SELECTION_NOTE_CHARS
        shown = f"{view.selection[:SELECTION_NOTE_CHARS]}…[+{left} chars]" if left > 0 else view.selection
        lines.append(f"selected text{where}: {json.dumps(shown, ensure_ascii=False)}")
    return "[View when this was sent]\n" + "\n".join(lines)


def request_message(text: str, view: ViewContext | None, *, note: str = "") -> ChatMessage:
    """A request as the model reads it: the user's own words, the view captured at Send, then *note*, the caller's own. An
    unattended run has no view: its request is *text* alone."""
    parts = [text, view_note(view) if view else "", note]
    return {"role": "user", "content": "\n\n".join(filter(None, parts))}
