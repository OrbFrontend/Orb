"""A turn's agentic fragments: runs that work beside the Judge and the Director, and the Answers the prompts get. Those that run
after the reply work on the saved one, and the next turn's prompts get their Answers.

A run never holds up or fails a turn beyond its own limits: what goes wrong leaves the turn as it would be without the fragment,
with a warning. The turn handler closes its :class:`TurnLookups` however the turn ends, which stops and awaits every run.
"""

from __future__ import annotations

import asyncio
import logging
import uuid
from collections.abc import AsyncIterator, Awaitable, Callable, Mapping, Sequence
from dataclasses import dataclass, field, replace
from datetime import UTC, datetime
from typing import TYPE_CHECKING, Any, Literal

from .. import database as db
from ..analysis import ConditionInputs
from ..core import (
    AGENTIC_FINISHED,
    AgenticFragment,
    StateView,
    answer_mark,
    answer_text,
    card_description,
    card_personality,
    is_agentic_row,
    parse_agentic_fragment,
    runs_after_reply,
)
from ..database.models import AgenticProposalRow, AgenticRunRow, GenerationTimingRow
from ..features.assistant import RunRecord, ViewContext, chat_scope, run_unattended
from ..features.assistant.tools import Proposal, proposal_card
from ..inference import AbortToken, agent_lane_from_settings, client_from_settings
from .agentic import LookupRequest, agentic_problems, build_request, prepared_digest
from .events import AgenticData, CoreTurnEvent, step_data
from .failures import STAGE_LOOKUP, describe_failure, step_failure_warning, step_unfinished_warning
from .passes.director import cooldown
from .passes.editor import condition_gate, turn_conditions
from .passes.judge import DecisionSnapshot, build_snapshot, macros_used, state_text
from .predicates import post_writer_enabled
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
SkipReason = Literal["invalid", "resting", "condition", "no_message", "no_search_server", "failed"]


@dataclass(slots=True)
class _Lookup:
    """One fragment's run this turn, or the earlier run that stands for it."""

    fragment: AgenticFragment
    request: LookupRequest
    run_id: str = field(default_factory=lambda: uuid.uuid4().hex)
    record: RunRecord = field(default_factory=RunRecord)
    # An earlier run's own trace, where that run stands for this one.
    earlier_trace: dict[str, Any] | None = None
    # Whether that run was made after the last reply, for this turn: its cooldown started there.
    prepared: bool = False
    token: AbortToken | None = None
    task: asyncio.Task[None] | None = None
    # Whether it got one of the turn's lanes.
    began: bool = False
    # Its Answer as the prompts carry it; empty when it has none. Made with the run, where a failure is the run's and not the turn's.
    text: str = ""
    # Why the turn ended it, when it did.
    cut: Literal["", "late", "skipped", "stopped"] = ""
    error: Exception | None = None
    # The changes it proposed, as the browser shows them, once they are saved.
    cards: list[dict[str, Any]] = field(default_factory=list)

    @property
    def reused(self) -> bool:
        return self.earlier_trace is not None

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
            "reason": record.reason,
            "steps": record.steps,
            "model_calls": record.model_calls,
            "prompt_tokens": record.prompt_tokens,
            "completion_tokens": record.completion_tokens,
            "elapsed_ms": record.elapsed_ms,
        }

    def end(self, why: Literal["late", "skipped", "stopped"]) -> None:
        """Stop the run. Its task still saves how far it came."""
        if self.task is not None and not self.task.done() and self.token is not None:
            self.cut = self.cut or why
            self.token.abort()


@dataclass(frozen=True, slots=True)
class _About:
    """What the runs started together are about."""

    # The user's own words, which a run searches for first.
    message: str
    # The message they are saved with: the user's, or the reply they work on.
    anchor_id: int
    # Others that their requests show, which no search returns.
    shown: Sequence[int] = ()
    # The branch whose proposals a run that may change things goes on from.
    path: Sequence[int] = ()


@dataclass(frozen=True, slots=True)
class _Later:
    """What the runs after the reply work from, kept from the turn's start."""

    ctx: PipelineContext
    rows: Sequence[Mapping[str, Any]]
    history: Sequence[Mapping[str, Any]]
    message: str
    anchor_id: int | None


@dataclass(slots=True)
class TurnLookups:
    """The lookups of one turn, or of one group exchange."""

    _lookups: list[_Lookup] = field(default_factory=list)
    _skipped: list[dict[str, Any]] = field(default_factory=list)
    _announced: set[str] = field(default_factory=set)
    # Whether the Judge and the Director have to wait for all of them: taking turns on one slot would evict the chat's cache on
    # every call.
    _first: bool = False
    # The time the turn waited before it had a state to keep it on.
    _waited: list[GenerationTimingRow] = field(default_factory=list)
    _later: _Later | None = None

    async def start(
        self,
        ctx: PipelineContext,
        history: Sequence[Mapping[str, Any]],
        message: str,
        anchor_id: int | None,
        *,
        pre_writer_on: bool,
    ) -> None:
        """Start every agentic fragment of *ctx* that has something to do for *message*, the row *anchor_id*, after *history*, and
        take up what those that run after the reply prepared for it.

        A regenerate passes the original message, whatever steers it, and a later speaker's its exchange's, so each finds the run
        the first reply was written with. Never raises.
        """
        agentic = [row for row in ctx.interactive_fragments if is_agentic_row(row)]
        if (later := [row for row in agentic if runs_after_reply(row)]) and post_writer_enabled(ctx.settings):
            self._later = _Later(ctx, later, history, message, anchor_id)
            self._lookups.extend(await _prepared(ctx, later, history))
        rows = [row for row in agentic if not runs_after_reply(row)] if pre_writer_on else []
        if not rows:
            return
        try:
            resting = cooldown.blocked(cooldown.branch_baseline(history))
            snapshot = await _snapshot(ctx, rows, history, message, anchor_id)
        except Exception as exc:
            logger.exception("Agentic fragments could not be prepared; the turn goes on without them")
            self._skipped = [_skip(row, "failed", describe_failure(exc)["sentence"]) for row in rows]
            return
        waiting = await self._admit(
            rows, lambda row: _prepare(ctx, row, snapshot, history, message, anchor_id, resting), "the turn goes on without it"
        )
        if not waiting:
            return
        assert anchor_id is not None
        # Those the Director waits for go first where there are more than may run at once.
        waiting.sort(key=lambda item: item.fragment.reader == "writer")
        self._first = await self._launch(ctx, waiting, _About(message, anchor_id)) == 1

    async def _admit(
        self,
        rows: Sequence[Mapping[str, Any]],
        prepare: Callable[[Mapping[str, Any]], Awaitable[_Lookup | dict[str, Any]]],
        without: str,
    ) -> list[_Lookup]:
        """Keep what *prepare* makes of each of *rows*, a run or why there is none, and return the runs still to be made."""
        waiting: list[_Lookup] = []
        for row in rows:
            try:
                made = await prepare(row)
            except Exception as exc:
                logger.exception("Agentic fragment %r could not be prepared; %s", row["id"], without)
                made = _skip(row, "failed", describe_failure(exc)["sentence"])
            if not isinstance(made, _Lookup):
                self._skipped.append(made)
                continue
            self._lookups.append(made)
            if not made.reused:
                waiting.append(made)
        return waiting

    async def _launch(self, ctx: PipelineContext, waiting: Sequence[_Lookup], about: _About) -> int | None:
        """Start *waiting* in order, as many at once as the server's slots leave room for, and return how many slots it has. Those
        that may propose changes go one after another, each from what the last one left."""
        model = ctx.settings.get("agent_model_name") if ctx.agent_client else None
        slots = await (ctx.agent_client or ctx.client).slot_count(model or ctx.settings["model_name"])
        # One slot stays the chat's, so its cache is not evicted while the Director runs.
        lanes = asyncio.Semaphore(MAX_TOGETHER if slots is None else max(1, min(MAX_TOGETHER, slots - 1)))
        changing: asyncio.Task[None] | None = None
        for lookup in waiting:
            lookup.token = ctx.client.abort_token.child()
            changes = bool(lookup.fragment.change_tools)
            lookup.task = asyncio.create_task(_run(ctx, lookup, lookup.token, lanes, about, changing if changes else None))
            changing = lookup.task if changes else changing
        return slots

    async def after_reply(self, state: TurnState, token: AbortToken) -> AsyncIterator[CoreTurnEvent]:
        """Run the fragments that work on the saved reply of *state*, and wait for them. What they hand over is the next turn's."""
        later, reply_id = self._later, state.reply_id
        if later is None or reply_id is None:
            return
        ctx, history, message = later.ctx, later.history, later.message
        before = {*(row["id"] for row in history), later.anchor_id}
        resting = cooldown.blocked(ctx.director.get("fragment_cooldowns") or {})
        try:
            # Every reply of a group exchange is new, not only the last speaker's.
            replies = [row for row in await db.get_path_to_leaf(ctx.conv["id"], reply_id) if row["id"] not in before]
            snapshot = await _snapshot(ctx, later.rows, history, message, later.anchor_id, view=state.state_view)
            written = (await _snapshot(ctx, (), replies, "", None)).history
        except Exception as exc:
            logger.exception("Agentic fragments could not be prepared after the reply, which stands without them")
            self._skipped += [_skip(row, "failed", describe_failure(exc)["sentence"]) for row in later.rows]
            state.agentic_report = {**self._report(self._lookups)}
            return
        # A group's earlier replies come between the user's message and the last one, as they do for a feedback fragment.
        earlier = [{"role": "user", "content": message}, *replies[:-1]] if message and replies[:-1] else replies[:-1]
        conditions = turn_conditions([*history, *earlier], "" if replies[:-1] else message, state.resp_text)

        async def prepare(row: Mapping[str, Any]) -> _Lookup | dict[str, Any]:
            fragment = _eligible(ctx, row, conditions, resting)
            if not isinstance(fragment, AgenticFragment):
                return fragment
            request = await _request(ctx, fragment, snapshot, history, message, later.anchor_id, replies=written)
            return _Lookup(fragment, request._replace(digest=prepared_digest(fragment, state.resp_text)))

        waiting = await self._admit(later.rows, prepare, "the reply stands without it")
        if waiting:
            shown = [row["id"] for row in replies] + ([later.anchor_id] if later.anchor_id is not None else [])
            path = [*(row["id"] for row in history), *shown]
            await self._launch(ctx, waiting, _About(message, reply_id, shown, path))
        async for event in self._settle(self._lookups, state.latency_breakdown, token):
            yield event
        state.agentic_report = {**self._report(self._lookups)}
        self._rest(state, waiting)

    def _rest(self, state: TurnState, lookups: Sequence[_Lookup]) -> None:
        """Start the cooldowns of those of *lookups* that finished this turn."""
        finished = {
            lookup.fragment.id: lookup.fragment.cooldown_turns
            for lookup in lookups
            if lookup.status in AGENTIC_FINISHED and not lookup.prepared
        }
        state.fragment_cooldowns = cooldown.fire(state.fragment_cooldowns, set(finished), finished)

    async def before_judge(self, token: AbortToken) -> AsyncIterator[CoreTurnEvent]:
        """Wait for all of them where the server has one slot, which the Judge may use as well."""
        if self._first:
            async for event in self._settle(self._lookups, self._waited, token):
                yield event

    async def before_director(self, state: TurnState, token: AbortToken) -> AsyncIterator[CoreTurnEvent]:
        """Wait for what the Director is to read."""
        state.latency_breakdown.extend(self._waited)
        due = [lookup for lookup in self._lookups if lookup.fragment.reader != "writer"]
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
        self._rest(state, self._lookups)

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
            run.update(answer=lookup.record.text, sources=lookup.record.sources, trace=lookup.trace, proposals=lookup.cards)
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
                # Made in this turn for the next one, which reads its Answer.
                **({"for_next": True} if lookup.fragment.after_reply and not lookup.prepared else {}),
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
    return bool(lookup.text) and lookup.fragment.reader in (target, "both")


async def _snapshot(
    ctx: PipelineContext,
    rows: Sequence[Mapping[str, Any]],
    history: Sequence[Mapping[str, Any]],
    message: str,
    anchor_id: int | None,
    *,
    view: StateView | None = None,
) -> DecisionSnapshot:
    """The branch at the message the runs are about, as a decision's Situation sees it. The state is *view*, or without one that at
    the message: a correction anchored on a reply being replaced is not in it, so the regenerate still matches the first run."""
    grouped = ctx.cast.grouped
    state = ""
    if any("state" in macros_used(str((row.get("agentic") or {}).get("situation") or "")) for row in rows):
        if view is None:
            path = [*(row["id"] for row in history), *([anchor_id] if anchor_id is not None else [])]
            view = await db.fold_path_state(ctx.conv["id"], path)
        state = state_text(ctx.state_contract.fragments, ctx.macros, view)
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


def _eligible(
    ctx: PipelineContext, row: Mapping[str, Any], conditions: ConditionInputs, resting: frozenset[str]
) -> AgenticFragment | dict[str, Any]:
    """The definition of *row* when it may run now, or why it does not."""
    fragment = None if (problems := agentic_problems(row)) else parse_agentic_fragment(row)
    if fragment is None:
        return _skip(row, "invalid", "; ".join(problems))
    if fragment.id in resting:
        return _skip(row, "resting")
    gate = condition_gate(row, conditions, macros=ctx.macros, subject="reply")
    if gate is not None and not gate[0].passed:
        return _skip(row, "condition", gate[0].error)
    if not ctx.settings.get("searxng_url") and fragment.tools == ("web",):
        return _skip(row, "no_search_server")
    return fragment


async def _prepared(
    ctx: PipelineContext, rows: Sequence[Mapping[str, Any]], history: Sequence[Mapping[str, Any]]
) -> list[_Lookup]:
    """What those of *rows* handed over after the last reply of *history*, where that reply and what it drew on still stand."""
    last = history[-1] if history and history[-1].get("role") == "assistant" else None
    if last is None:
        return []
    found: list[_Lookup] = []
    for row in rows:
        try:
            fragment = None if agentic_problems(row) else parse_agentic_fragment(row)
            if fragment is None or not fragment.reader:
                continue
            digest = prepared_digest(fragment, last["content"] or "")
            earlier = await db.find_agentic_run(ctx.conv["id"], fragment.id, last["id"], digest)
            # One that found nothing has nothing to say of this turn, and the last reply's log tells of it.
            if earlier and earlier["status"] == "found":
                found.append(replace(_reused(fragment, LookupRequest("", "", "", digest), earlier), prepared=True))
        except Exception:
            logger.exception(
                "The Answer agentic fragment %r prepared could not be read; the turn goes on without it", row["id"]
            )
    return found


async def _prepare(
    ctx: PipelineContext,
    row: Mapping[str, Any],
    snapshot: DecisionSnapshot,
    history: Sequence[Mapping[str, Any]],
    message: str,
    anchor_id: int | None,
    resting: frozenset[str],
) -> _Lookup | dict[str, Any]:
    """The run *row* makes this turn, with an earlier run of the same request in its place, or why it makes none."""
    if anchor_id is None:
        return _skip(row, "no_message")
    fragment = _eligible(ctx, row, turn_conditions(history, message), resting)
    if not isinstance(fragment, AgenticFragment):
        return fragment
    request = await _request(ctx, fragment, snapshot, history, message, anchor_id)
    if earlier := await db.find_agentic_run(ctx.conv["id"], fragment.id, anchor_id, request.digest):
        return _reused(fragment, request, earlier)
    return _Lookup(fragment, request)


async def _request(
    ctx: PipelineContext,
    fragment: AgenticFragment,
    snapshot: DecisionSnapshot,
    history: Sequence[Mapping[str, Any]],
    message: str,
    anchor_id: int | None,
    *,
    replies: Sequence[str] = (),
) -> LookupRequest:
    # Without a message of the user's own, as in /speak, the runs are about the last reply, which *history* holds.
    cid, path = ctx.conv["id"], [row["id"] for row in history if row["id"] != anchor_id]
    answers = await db.get_agentic_answers(cid, fragment.id, path, limit=_REMEMBERED) if fragment.reader else []
    reach: dict[str, Any] = {}
    if "chats" in fragment.tools:
        persona = ctx.active_persona
        reach = {"cards": sorted(set(_card_ids(ctx))), "persona": persona["id"] if persona else None}
    return build_request(fragment, snapshot, history, message, answers=answers, reach=reach, replies=replies)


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
    )
    return _Lookup(fragment, request, run_id=run["id"], record=record, text=_text(record), earlier_trace=trace)


def _text(record: RunRecord) -> str:
    return answer_text(record.text, record.sources) if record.status == "found" else ""


async def _run(
    ctx: PipelineContext,
    lookup: _Lookup,
    token: AbortToken,
    lanes: asyncio.Semaphore,
    about: _About,
    earlier: asyncio.Task[None] | None,
) -> None:
    """Work on *lookup* once *earlier* has ended, until it ends itself or *token* cuts it, then save what it did. Never raises."""
    created_at = datetime.now(UTC).isoformat()
    cid = ctx.conv["id"]

    async def work() -> None:
        if earlier is not None:
            await asyncio.wait({earlier})
        async with lanes:
            lookup.began = True
            # A client of its own: the turn's are bound to the turn's token, where a Skip of the Director would cut this run too.
            writer = client_from_settings(ctx.settings, abort_token=token)
            client, model = agent_lane_from_settings(ctx.settings, writer_client=writer, abort_token=token)
            changes = bool(lookup.fragment.change_tools)
            await run_unattended(
                client,
                model,
                settings=ctx.settings,
                fragment=lookup.fragment,
                view=_view(ctx),
                instructions=lookup.request.instructions,
                situation=lookup.request.situation,
                scope=await chat_scope(cid, about.anchor_id, _card_ids(ctx), ctx.active_persona, asked=about.shown),
                memory=lookup.request.memory,
                message=about.message,
                proposed=await db.get_agentic_proposals(about.path, ("pending", "rejected")) if changes else (),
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
            status = "running" if lookup.began else "queued"
            lookup.record.reason = f"The fragment was still {status} after a {lookup.fragment.wait_seconds}-second wait."
    elif isinstance(ended, Exception):
        logger.error("Agentic fragment %r failed", lookup.fragment.id, exc_info=ended)
        lookup.error, lookup.record.status = ended, "failed"
        lookup.record.reason = " ".join(part for part in _reason(ended) if part)
    run = _row(ctx, lookup, about.anchor_id, created_at)
    # Those of a run that was cut or failed are left out: it may have been about to take one back.
    made = lookup.record.proposals if lookup.status in AGENTIC_FINISHED else []
    rows = [_proposal_row(run, lookup, proposal) for proposal in made]
    try:
        await db.save_agentic_run(run, rows, {proposal.replaces for proposal in made if proposal.replaces})
        lookup.cards = [proposal_card(row) for row in rows]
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


def _proposal_row(run: AgenticRunRow, lookup: _Lookup, proposal: Proposal) -> AgenticProposalRow:
    return {
        "id": proposal.id,
        "conversation_id": run["conversation_id"],
        "message_id": run["anchor_message_id"],
        "run_id": run["id"],
        "fragment_label": lookup.fragment.label,
        "kind": proposal.kind,
        "action": proposal.action,
        "target": dict(proposal.target),
        "label": proposal.label,
        "field": proposal.name,
        "before": proposal.before,
        "after": proposal.after,
        "options": dict(proposal.options),
        "status": "pending",
        "created_at": run["finished_at"] or run["created_at"],
        "decided_at": None,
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
        "agentic", f"{lookup.record.reason} Orb will continue without this answer.".strip(), stage=STAGE_LOOKUP, label=label
    )
