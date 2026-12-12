"""Decide whether an Editor fragment applies to the draft: its condition first, then (recast and rewrite) the Judge."""

from __future__ import annotations

import asyncio
import logging
from collections.abc import Mapping, Sequence
from functools import partial
from typing import Any

import httpx

from ....analysis import ConditionInputs, ConditionResult, condition_report, evaluate_condition
from ....core import Macros
from ....core.llm_types import ParsedToolCall
from ....inference import (
    MAX_QUESTION_BYTES,
    MAX_STATE_BYTES,
    AbortToken,
    DecisionClient,
    DecisionQuestion,
    DecisionTransportError,
    LLMCallError,
)
from ..judge import JudgeConfig, SkipReason
from ..judge.judge import REQUEST_TIMEOUT_SECONDS

logger = logging.getLogger(__name__)

GATE_THRESHOLD = 0.5
# Shared by every gate in one reply-edit step; Editor calls do not spend it.
GATE_BUDGET_SECONDS = REQUEST_TIMEOUT_SECONDS
GATE_RECORD_NAME = "fragment_gate"
CONDITION_RECORD_NAME = "fragment_condition"
STRICT_RECORD_NAME = "fragment_strict"

# Validated against the configured Judge on fixed drafts: bare "Yes."/"No." put
# a borderline two-action reply exactly on the cutoff, where it fires.
_GATE_CRITERIA: Mapping[str, str] = {
    "true": "The answer to the question is yes based on the reply.",
    "false": "The answer to the question is no based on the reply.",
}

CONDITION_MET = "condition_met"
CONDITION_NOT_MET = "condition_not_met"


def gate_question(fragment: Mapping[str, Any]) -> str:
    """The fragment's gate text, or ``""`` when it runs every turn."""
    value = fragment.get("gate_question")
    return value.strip() if isinstance(value, str) else ""


def strict_gates(fragment: Mapping[str, Any]) -> tuple[bool, bool]:
    """Which of a recast or rewrite *fragment*'s gates, (condition, Judge), are strict: set so, and defined."""
    script = fragment.get("gate_script")
    has_script = isinstance(script, str) and bool(script.strip())
    return (
        has_script and bool(fragment.get("gate_script_strict")),
        bool(gate_question(fragment)) and bool(fragment.get("gate_question_strict")),
    )


def turn_conditions(history: Sequence[Mapping[str, Any]] | None, turn_message: str, reply: str = "") -> ConditionInputs:
    """What this turn's fragment conditions read. A step whose edits change the reply fills it in as it stands at each check.

    The turn's own message is never in *history* yet. A turn without one (a later group speaker, /speak) finds the user's
    newest message there already; an empty one counts as none, as exchange_history treats it.
    """
    transcript = [(str(m.get("role") or ""), str(m.get("content") or "")) for m in history or ()]
    return ConditionInputs(reply, [*transcript, ("user", turn_message)] if turn_message else transcript)


def condition_gate(
    fragment: Mapping[str, Any], inputs: ConditionInputs, *, macros: Macros | None = None, subject: str = "draft"
) -> tuple[ConditionResult, ParsedToolCall, str] | None:
    """Evaluate a defined condition and return the result, Inspector record and ``{{condition}}`` text, which calls the
    reply checked *subject*."""
    value = fragment.get("gate_script", "")
    script = value.strip() if isinstance(value, str) else ""
    if script:
        result = evaluate_condition(script, inputs, expand=macros.resolve_prompt if macros is not None else None)
    elif isinstance(value, str):
        return None
    else:
        result = ConditionResult(passed=False, error="Condition must be text.")
    arguments: dict[str, Any] = {
        "fragment_id": fragment.get("id", ""),
        "label": fragment.get("label") or fragment.get("id", ""),
        "condition": script,
        "values": dict(result.values),
        "passed": int(result.passed),
    }
    if result.error:
        arguments["error"] = result.error
        logger.warning("Condition of fragment %r failed (%s); skipping it", fragment.get("id", ""), result.error)
    return result, {"name": CONDITION_RECORD_NAME, "arguments": arguments}, condition_report(script, result, subject=subject)


def gate_replies(fragment: Mapping[str, Any]) -> int:
    """How many previous replies the fragment's gate shows the Judge."""
    value = fragment.get("gate_replies")
    return value if isinstance(value, int) and value > 0 else 0


def _gate_state(effective_msg: str, draft: str, previous_replies: Sequence[str] = (), user_name: str = "") -> str:
    """The Judge's view: who the user plays, *previous_replies* (oldest first), the request, the draft.

    Naming the user lets a question that names them (``{{user}}``) be tied to a draft that calls them "you". The placeholder
    name "User" says nothing, so it is left out.
    """
    persona = f"The user plays {user_name}.\n\n" if user_name.strip() and user_name.strip().casefold() != "user" else ""
    context = "".join(f"Previous reply:\n{reply}\n\n" for reply in previous_replies)
    return f"{persona}{context}Current request:\n{effective_msg}\n\nReply:\n{draft}"


def _record(
    fragment: Mapping[str, Any], question: str, *, fired: bool, reason: str, previous_replies: int = 0, **extra: Any
) -> ParsedToolCall:
    arguments: dict[str, Any] = {
        "fragment_id": fragment.get("id", ""),
        "label": fragment.get("label") or fragment.get("id", ""),
        "question": question,
        "fired": int(fired),
        "reason": reason,
        **extra,
    }
    if previous_replies:
        arguments["previous_replies"] = previous_replies
    return {"name": GATE_RECORD_NAME, "arguments": arguments}


async def judge_gate(
    config: JudgeConfig | None,
    fragment: Mapping[str, Any],
    *,
    effective_msg: str,
    draft: str,
    timeout_seconds: float,
    recent_replies: Sequence[str] = (),
    macros: Macros | None = None,
    abort: AbortToken | None = None,
) -> ParsedToolCall:
    """Evaluate *fragment*'s gate on *draft* and return its Inspector record.

    *recent_replies* is the conversation's assistant replies, newest first; the gate shows the Judge as many as the fragment
    asks for. *macros* fills ``{{user}}``, ``{{char}}`` and the other prompt macros in the question, as the Editor's prompts
    are filled, and names the user for the Judge. Anything that keeps the Judge from answering fails open (``fired: 1``) and records why. A Stop raises
    ``DecisionCancelled`` instead.
    """
    question = gate_question(fragment)
    if macros is not None:
        question = macros.resolve_prompt(question)
    previous = list(reversed(recent_replies[: gate_replies(fragment)]))
    record = partial(_record, fragment, question, previous_replies=len(previous))
    if config is None or not config.configured:
        return record(fired=True, reason=SkipReason.NOT_CONFIGURED)

    state = _gate_state(effective_msg, draft, previous, macros.user if macros is not None else "")
    state_bytes = len(state.encode())
    question_bytes = len(question.encode()) + sum(len(text.encode()) for text in _GATE_CRITERIA.values())
    if state_bytes > MAX_STATE_BYTES or question_bytes > MAX_QUESTION_BYTES:
        return record(
            fired=True,
            reason=SkipReason.OVERSIZED_INPUT,
            oversize_state_bytes=state_bytes,
            oversize_question_bytes=question_bytes,
            state_limit=MAX_STATE_BYTES,
            question_limit=MAX_QUESTION_BYTES,
        )

    if timeout_seconds <= 0:
        return record(fired=True, reason=SkipReason.BUDGET_EXHAUSTED)

    key = str(fragment.get("id", "") or "gate")
    timeout = min(GATE_BUDGET_SECONDS, timeout_seconds)
    client = DecisionClient(config.url, config.api_key, config.model, timeout=timeout, proxy=config.proxy)
    try:
        # httpx times each phase separately; this bounds the whole request.
        async with asyncio.timeout(timeout):
            response = await client.decide(
                state, [DecisionQuestion(key, question, _GATE_CRITERIA)], timeout=timeout, abort=abort
            )
    except (httpx.TimeoutException, TimeoutError):
        return record(fired=True, reason=SkipReason.TIMEOUT)
    except (LLMCallError, DecisionTransportError, httpx.HTTPError) as exc:
        logger.warning("Gate for %r failed (%r); running the fragment", key, exc)
        return record(fired=True, reason=SkipReason.TRANSPORT_FAILURE)

    answer = response.answers.get(key)
    if not isinstance(answer, float):
        return record(fired=True, reason=SkipReason.INVALID_ANSWER)
    met = answer >= GATE_THRESHOLD
    return record(fired=met, reason=CONDITION_MET if met else CONDITION_NOT_MET, probability=answer)
