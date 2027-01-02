"""A turn's agentic fragments: runs that work beside the Judge and the Director, and the Answers the prompts get.

A run never holds up or fails a turn beyond its own limits: what goes wrong leaves the turn as it would be without the fragment,
with a warning. The turn handler closes its :class:`TurnLookups` however the turn ends, which stops and awaits every run.
"""

from __future__ import annotations

import asyncio
import logging
import uuid
from collections.abc import AsyncIterator, Mapping, Sequence
from dataclasses import dataclass, field
from datetime import UTC, datetime
from typing import TYPE_CHECKING, Any, Literal

from .. import database as db
from ..core import (
    AGENTIC_FINISHED,
    AGENTIC_TOOLS,
    AgenticFragment,
    answer_mark,
    answer_text,
    card_description,
    card_personality,
    is_agentic_row,
    is_granted,
    parse_agentic_fragment,
)
from ..database.models import AgenticRunRow, GenerationTimingRow
from ..features.assistant import RunRecord, ViewContext, chat_scope, run_unattended
from ..inference import AbortToken, agent_lane_from_settings, client_from_settings
from .agentic import LookupRequest, agentic_problems, build_request
from .events import AgenticData, CoreTurnEvent, step_data
from .failures import STAGE_LOOKUP, describe_failure, step_failure_warning, step_unfinished_warning
from .passes.director import cooldown
from .passes.editor import condition_gate, turn_conditions
from .passes.judge import DecisionSnapshot, build_snapshot, macros_used, state_text
from .timing import measure_step

if TYPE_CHECKING:
    from .context import PipelineContext
    from .state import TurnState

logger = logging.getLogger(__name__)

# How many runs of one turn work at once.
MAX_TOGETHER = 4
# How many of its last Answers a run is reminded of.
_REMEMBERED = 2
_DIRECTOR_HEADING = "**Prepared for this turn**"

# Why a fragment did not run, as the turn's report names it.
SkipReason = Literal["invalid", "not_allowed", "resting", "condition", "no_message", "no_search_server", "failed"]


@dataclass(slots=True)
class _Lookup:
    """One fragment's run this turn, or the earlier run that stands for it."""

    fragment: AgenticFragment
    request: LookupRequest
    run_id: str = field(default_factory=lambda: uuid.uuid4().hex)
    record: RunRecord = field(default_factory=RunRecord)
    reused: bool = False
    # An earlier run's own trace, where it stands for this one.
    earlier_trace: dict[str, Any] | None = None
    token: AbortToken | None = None
    task: asyncio.Task[None] | None = None
    # Whether it got one of the turn's lanes.
    began: bool = False
    # Its Answer as the prompts carry it; empty when it has none. Made with the run, where a failure is the run's and not the turn's.
    text: str = ""
    # Why the turn ended it, when it did.
    cut: Literal["", "late", "skipped", "stopped"] = ""
    error: Exception | None = None

    @property
    def status(self) -> str:
        return self.record.status if self.record.status in AGENTIC_FINISHED else self.cut or self.record.status

    @property
    def trace(self) -> dict[str, Any]:
        """What the run did, as agentic_runs keeps it and the Inspector shows it."""
        if self.earlier_trace is not None:
            return self.earlier_trace
        record = self.record
        return {
            "label": self.fragment.label,
            "tools": list(self.fragment.tools),
            "reason": record.reason,
            "steps": [{key: value for key, value in step.items() if key != "call_id"} for step in record.steps],
            "chats": record.chats,
            "chats_left_out": record.chats_left_out,
            "model_calls": record.model_calls,
            "prompt_tokens": record.prompt_tokens,
            "cached_tokens": record.cached_tokens,
            "completion_tokens": record.completion_tokens,
            "elapsed_ms": record.elapsed_ms,
        }

    def end(self, why: Literal["late", "skipped", "stopped"]) -> None:
        """Stop the run. Its task still saves how far it came."""
        if self.task is not None and not self.task.done() and self.token is not None:
            self.cut = self.cut or why
            self.token.abort()


@dataclass(slots=True)
class TurnLookups:
    """The lookups of one turn, or of one group exchange."""

    _lookups: list[_Lookup] = field(default_factory=list)
    _skipped: list[dict[str, Any]] = field(default_factory=list)
    _announced: set[str] = field(default_factory=set)
    # Whether the Judge and the Director have to wait for all of them: taking turns on one slot would evict the chat's cache on
    # every call.
    _first: bool = False
    # Whether the user asked for new runs in place of the earlier ones that would stand for them.
    afresh: bool = False
    # The time the turn waited before it had a state to keep it on.
    _waited: list[GenerationTimingRow] = field(default_factory=list)

    async def start(
        self, ctx: PipelineContext, history: Sequence[Mapping[str, Any]], message: str, anchor_id: int | None
    ) -> None:
        """Start every agentic fragment of *ctx* that has something to do for *message*, the row *anchor_id*, after *history*.

        A regenerate passes the original message, whatever steers it, and a later speaker's its exchange's, so each finds the run
        the first reply was written with. Never raises.
        """
        rows = [row for row in ctx.interactive_fragments if is_agentic_row(row)]
        if not rows:
            return
        try:
            grants = await db.get_agentic_grants()
            resting = cooldown.blocked(cooldown.branch_baseline(history))
            snapshot = await _snapshot(ctx, rows, history, message, anchor_id)
        except Exception as exc:
            logger.exception("Agentic fragments could not be prepared; the turn goes on without them")
            self._skipped = [_skip(row, "failed", describe_failure(exc)["sentence"]) for row in rows]
            return
        for row in rows:
            try:
                prepared = await _prepare(ctx, row, snapshot, history, message, anchor_id, grants, resting, self.afresh)
            except Exception as exc:
                logger.exception("Agentic fragment %r could not be prepared; the turn goes on without it", row["id"])
                prepared = _skip(row, "failed", describe_failure(exc)["sentence"])
            if isinstance(prepared, _Lookup):
                self._lookups.append(prepared)
            else:
                self._skipped.append(prepared)
        waiting = [lookup for lookup in self._lookups if not lookup.reused]
        if not waiting:
            return
        assert anchor_id is not None
        model = ctx.settings.get("agent_model_name") if ctx.agent_client else None
        slots = await (ctx.agent_client or ctx.client).slot_count(model or ctx.settings["model_name"])
        self._first = slots == 1
        # One slot stays the chat's, so its cache is not evicted while the Director runs.
        lanes = asyncio.Semaphore(MAX_TOGETHER if slots is None else max(1, min(MAX_TOGETHER, slots - 1)))
        # Those the Director waits for go first where there are more than may run at once.
        for lookup in sorted(waiting, key=lambda item: item.fragment.inject == "writer"):
            lookup.token = ctx.client.abort_token.child()
            lookup.task = asyncio.create_task(_run(ctx, lookup, lookup.token, lanes, message, anchor_id))

    async def before_judge(self, token: AbortToken) -> AsyncIterator[CoreTurnEvent]:
        """Wait for all of them where the server has one slot, which the Judge may use as well."""
        if self._first:
            async for event in self._settle(self._lookups, self._waited, token):
                yield event

    async def before_director(self, state: TurnState, token: AbortToken) -> AsyncIterator[CoreTurnEvent]:
        """Wait for what the Director is to read."""
        state.latency_breakdown.extend(self._waited)
        due = [lookup for lookup in self._lookups if lookup.fragment.inject != "writer"]
        if due:
            async for event in self._settle(due, state.latency_breakdown, token):
                yield event

    async def before_writer(self, state: TurnState, token: AbortToken) -> AsyncIterator[CoreTurnEvent]:
        """Wait for the rest, start the cooldowns of those that finished, and put the turn's report on *state*."""
        if not self._lookups and not self._skipped:
            return
        async for event in self._settle(self._lookups, state.latency_breakdown, token):
            yield event
        state.agentic_report = {**self._report(self._lookups)}
        finished = {
            lookup.fragment.id: lookup.fragment.cooldown_turns for lookup in self._lookups if lookup.status in AGENTIC_FINISHED
        }
        state.fragment_cooldowns = cooldown.fire(state.fragment_cooldowns, set(finished), finished)

    async def _settle(
        self, lookups: Sequence[_Lookup], timings: list[GenerationTimingRow], token: AbortToken
    ) -> AsyncIterator[CoreTurnEvent]:
        pending = [lookup for lookup in lookups if lookup.task is not None and not lookup.task.done()]
        if pending:
            labels = [lookup.fragment.label for lookup in pending]
            name = labels[0] if len(labels) == 1 else f"{len(labels)} agentic fragments"
            # Only this wait counts in the turn's time; a run's own time is in its record.
            with token.skippable("agentic", name) as scope:
                yield {"event": "step_start", "data": step_data("agentic", labels)}
                with measure_step(timings, "agentic", f"Waiting for {name}", interrupted=scope.interruption):
                    await _until_done(pending, token)
        for lookup in lookups:
            if lookup.run_id not in self._announced:
                self._announced.add(lookup.run_id)
                if warning := _warning(lookup):
                    yield warning
        report = self._report(lookups)
        for run, lookup in zip(report["runs"], lookups, strict=True):
            run.update(answer=lookup.record.text, sources=lookup.record.sources, trace=lookup.trace)
        yield {"event": "agentic", "data": report}

    def _report(self, lookups: Sequence[_Lookup]) -> AgenticData:
        """What the turn's log keeps, which is exported: each run by id, without what it found."""
        runs: list[dict[str, Any]] = [
            {
                "run_id": lookup.run_id,
                "fragment_id": lookup.fragment.id,
                "label": lookup.fragment.label,
                "status": lookup.status,
                "reused": lookup.reused,
                "elapsed_ms": lookup.record.elapsed_ms,
                "chats": lookup.record.chats,
                "chats_left_out": lookup.record.chats_left_out,
            }
            for lookup in lookups
        ]
        return {"runs": runs, "skipped": list(self._skipped)}

    def for_director(self) -> str:
        """The Answers the Director's requests open with."""
        found = [f"{lookup.fragment.heading}: {lookup.text}" for lookup in self._lookups if _reaches(lookup, "director")]
        return "\n\n".join([_DIRECTOR_HEADING, *found]) if found else ""

    def for_writer(self) -> tuple[dict[str, str], dict[str, str]]:
        """The Writer's guidance line of each Answer by fragment id, its text left out, and those texts by run id."""
        found = [lookup for lookup in self._lookups if _reaches(lookup, "writer")]
        lines = {lookup.fragment.id: f"{lookup.fragment.heading}: {answer_mark(lookup.run_id)}" for lookup in found}
        return lines, {lookup.run_id: lookup.text for lookup in found}

    async def close(self) -> None:
        """Stop what still runs, and wait until each run is saved and its connection closed."""
        for lookup in self._lookups:
            lookup.end("stopped")
        if tasks := [lookup.task for lookup in self._lookups if lookup.task is not None and not lookup.task.done()]:
            await asyncio.wait(tasks)


def _skip(row: Mapping[str, Any], reason: SkipReason, detail: str = "") -> dict[str, Any]:
    entry = {"fragment_id": row["id"], "label": row.get("label") or row["id"], "reason": reason}
    return {**entry, "detail": detail} if detail else entry


def _reaches(lookup: _Lookup, target: Literal["director", "writer"]) -> bool:
    return bool(lookup.text) and lookup.fragment.inject in (target, "both")


async def _snapshot(
    ctx: PipelineContext,
    rows: Sequence[Mapping[str, Any]],
    history: Sequence[Mapping[str, Any]],
    message: str,
    anchor_id: int | None,
) -> DecisionSnapshot:
    """The branch at the message the runs are about, as a decision's Situation sees it. The state is the one at that message: a
    correction anchored on a reply being replaced is not in it, so the regenerate still matches the first run."""
    grouped = ctx.cast.grouped
    state = ""
    if any("state" in macros_used(str((row.get("agentic") or {}).get("situation") or "")) for row in rows):
        path = [*(row["id"] for row in history), *([anchor_id] if anchor_id is not None else [])]
        state = state_text(ctx.state_contract.fragments, ctx.macros, await db.fold_path_state(ctx.conv["id"], path))
    return build_snapshot(
        history=history,
        current_request=message,
        macros=ctx.macros,
        scope="group" if grouped else "solo",
        speaker_names=ctx.speaker_names,
        scripts=ctx.card_scripts,
        speaker_scripts=ctx.speaker_scripts,
        description=None if grouped else card_description(ctx.card),
        personality=None if grouped else card_personality(ctx.card),
        anchor_message_id=anchor_id,
        state=state,
    )


def _card_ids(ctx: PipelineContext) -> list[str]:
    """The characters in the chat now. A former member's chats are not its to read."""
    return [member.card_id for member in ctx.cast.members if member.card_id]


async def _prepare(
    ctx: PipelineContext,
    row: Mapping[str, Any],
    snapshot: DecisionSnapshot,
    history: Sequence[Mapping[str, Any]],
    message: str,
    anchor_id: int | None,
    grants: Mapping[str, str],
    resting: frozenset[str],
    afresh: bool,
) -> _Lookup | dict[str, Any]:
    """The run *row* makes this turn, with an earlier run of the same request in its place, or why it makes none."""
    fragment = None if (problems := agentic_problems(row)) else parse_agentic_fragment(row)
    if fragment is None:
        return _skip(row, "invalid", "; ".join(problems))
    if not is_granted(fragment, grants):
        return _skip(row, "not_allowed")
    if anchor_id is None:
        return _skip(row, "no_message")
    if fragment.id in resting:
        return _skip(row, "resting")
    gate = condition_gate(row, turn_conditions(history, message), macros=ctx.macros, subject="reply")
    if gate is not None and not gate[0].passed:
        return _skip(row, "condition", gate[0].error)
    if not ctx.settings.get("searxng_url") and "search_web" in fragment.tools and {*AGENTIC_TOOLS["web"]} >= {*fragment.tools}:
        return _skip(row, "no_search_server")

    request = await _request(ctx, fragment, snapshot, history, message, anchor_id)
    if not afresh and (earlier := await db.find_agentic_run(ctx.conv["id"], fragment.id, anchor_id, request.digest)):
        return _reused(fragment, request, earlier)
    return _Lookup(fragment, request)


async def _request(
    ctx: PipelineContext,
    fragment: AgenticFragment,
    snapshot: DecisionSnapshot,
    history: Sequence[Mapping[str, Any]],
    message: str,
    anchor_id: int | None,
) -> LookupRequest:
    # Without a message of the user's own, as in /speak, the runs are about the last reply, which *history* holds.
    cid, path = ctx.conv["id"], [row["id"] for row in history if row["id"] != anchor_id]
    last = await db.get_finished_agentic_runs(cid, fragment.id, path, limit=1)
    answers = await db.get_finished_agentic_runs(cid, fragment.id, path, statuses=("found",), limit=_REMEMBERED)
    reach: dict[str, Any] = {}
    if fragment.chats == "character_chats":
        persona = ctx.active_persona
        reach = {"cards": sorted(set(_card_ids(ctx))), "persona": persona["id"] if persona else None}
    last_anchor = last[0]["anchor_message_id"] if last else None
    return build_request(fragment, snapshot, history, message, last_anchor=last_anchor, answers=answers, reach=reach)


async def agentic_request(ctx: PipelineContext, row: Mapping[str, Any]) -> str:
    """What *row*'s run for the latest message the user wrote in the chat of *ctx* is shown, for a user who works with the
    fragment itself; empty when there is no such message."""
    fragment, path = parse_agentic_fragment(row), await db.get_active_path(ctx.conv["id"])
    at = next((index for index in reversed(range(len(path))) if path[index]["role"] == "user"), None)
    if fragment is None or at is None:
        return ""
    history, message, anchor_id = path[:at], path[at]["content"] or "", path[at]["id"]
    snapshot = await _snapshot(ctx, [row], history, message, anchor_id)
    request = await _request(ctx, fragment, snapshot, history, message, anchor_id)
    return "\n\n".join(filter(None, (request.memory, request.situation)))


def _view(ctx: PipelineContext) -> ViewContext:
    """The chat of *ctx* as the tools of a run name what is in view."""
    conv, card = ctx.conv, None if ctx.cast.grouped else ctx.card
    return ViewContext(
        "chat",
        conversation_id=conv["id"],
        conversation_title=conv["title"],
        group=ctx.cast.grouped,
        character_id=conv.get("character_card_id") if card else None,
        character_name=str(card.get("name") or "") if card else "",
    )


def _reused(fragment: AgenticFragment, request: LookupRequest, run: AgenticRunRow) -> _Lookup:
    trace = run["trace"]
    record = RunRecord(
        status="found" if run["status"] == "found" else "nothing",
        text=run["answer"] or "",
        sources=run["sources"],
        elapsed_ms=int(trace.get("elapsed_ms") or 0),
        chats=int(trace.get("chats") or 0),
        chats_left_out=int(trace.get("chats_left_out") or 0),
    )
    return _Lookup(fragment, request, run_id=run["id"], record=record, text=_text(record), reused=True, earlier_trace=trace)


def _text(record: RunRecord) -> str:
    return answer_text(record.text, record.sources) if record.status == "found" else ""


async def _run(
    ctx: PipelineContext, lookup: _Lookup, token: AbortToken, lanes: asyncio.Semaphore, message: str, anchor_id: int
) -> None:
    """Work on *lookup* until it ends or *token* cuts it, then save what it did. Never raises."""
    created_at = datetime.now(UTC).isoformat()

    async def work() -> None:
        async with lanes:
            lookup.began = True
            # A client of its own: the turn's are bound to the turn's token, where a Skip of the Director would cut this run too.
            writer = client_from_settings(ctx.settings, abort_token=token)
            client, model = agent_lane_from_settings(ctx.settings, writer_client=writer, abort_token=token)
            await run_unattended(
                client,
                model,
                settings=ctx.settings,
                fragment=lookup.fragment,
                view=_view(ctx),
                instructions=lookup.request.instructions,
                situation=lookup.request.situation,
                scope=await chat_scope(lookup.fragment, ctx.conv["id"], anchor_id, _card_ids(ctx), ctx.active_persona),
                memory=lookup.request.memory,
                message=message,
                record=lookup.record,
            )
            lookup.text = _text(lookup.record)

    working = asyncio.ensure_future(work())
    cut = asyncio.ensure_future(token.wait())
    try:
        # Raced as a whole: a page being fetched has no abort of its own.
        await asyncio.wait({working, cut}, return_when=asyncio.FIRST_COMPLETED)
    finally:
        working.cancel()
        cut.cancel()
        [ended, _] = await asyncio.gather(working, cut, return_exceptions=True)
    if token.is_aborted:
        lookup.cut = lookup.cut or "stopped"
        if lookup.status == "late":
            limit = f"the {lookup.fragment.wait_seconds} s it may keep the turn waiting"
            reason = f"It was still working after {limit}." if lookup.began else f"It did not get its turn within {limit}."
            lookup.record.reason = reason
    elif isinstance(ended, Exception):
        logger.error("Agentic fragment %r failed", lookup.fragment.id, exc_info=ended)
        lookup.error, lookup.record.status = ended, "failed"
        lookup.record.reason = " ".join(part for part in _reason(ended) if part)
    try:
        await db.save_agentic_run(_row(ctx, lookup, anchor_id, created_at))
    except Exception:
        logger.exception("Failed to save the run of agentic fragment %r; its Answer is used all the same", lookup.fragment.id)


def _reason(error: Exception) -> tuple[str, str]:
    failure = describe_failure(error)
    return failure["headline"], failure["sentence"]


def _row(ctx: PipelineContext, lookup: _Lookup, anchor_id: int, created_at: str) -> AgenticRunRow:
    record = lookup.record
    return {
        "id": lookup.run_id,
        "conversation_id": ctx.conv["id"],
        "fragment_key": lookup.fragment.id,
        "anchor_message_id": anchor_id,
        "input_digest": lookup.request.digest,
        "status": lookup.status,
        "answer": record.text if record.status == "found" else None,
        "sources": record.sources,
        "trace": lookup.trace,
        "created_at": created_at,
        "finished_at": datetime.now(UTC).isoformat(),
    }


async def _until_done(lookups: Sequence[_Lookup], token: AbortToken) -> None:
    """Wait for *lookups*, each for at most its own limit from now on, or until the step open on *token* is cut."""
    started = asyncio.get_running_loop().time()
    cut = asyncio.ensure_future(token.wait_cut())
    try:
        while pending := [lookup for lookup in lookups if lookup.task is not None and not lookup.task.done()]:
            waited = asyncio.get_running_loop().time() - started
            for lookup in pending:
                if cut.done():
                    lookup.end("stopped" if token.is_aborted else "skipped")
                elif waited >= lookup.fragment.wait_seconds:
                    lookup.end("late")
            tasks = {lookup.task for lookup in pending if lookup.task is not None}
            left = [lookup.fragment.wait_seconds - waited for lookup in pending if not lookup.cut]
            # Once cut a run only has to close its connection and save, so nothing is left to time.
            await asyncio.wait(
                tasks if cut.done() else {*tasks, cut}, timeout=min(left, default=None), return_when=asyncio.FIRST_COMPLETED
            )
    finally:
        cut.cancel()


def _warning(lookup: _Lookup) -> CoreTurnEvent | None:
    """What the user is told of a run that gave no result; nothing when they ended it themselves."""
    label = lookup.fragment.label
    if lookup.error is not None:
        return step_failure_warning(lookup.error, "agentic", stage=STAGE_LOOKUP, label=label)
    if lookup.status not in ("late", "limit", "failed"):
        return None
    return step_unfinished_warning(
        "agentic", f"{lookup.record.reason} The reply is written without it.".strip(), stage=STAGE_LOOKUP, label=label
    )
