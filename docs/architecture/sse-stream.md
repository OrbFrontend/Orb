# How a Turn Streams from Backend to Browser

Orb sends a chat turn over **Server-Sent Events (SSE)**. The browser makes one
request; the backend keeps the connection open and sends events as the turn
runs.

This page describes the frontend/backend wire contract. For prompt construction
and cache reuse, see [KV Cache Reuse](kv-cache.md).

> **Animation:** [SSE stream animation](https://orbfrontend.github.io/Orb/architecture/sse-stream-animation.html)
> shows a complete turn and the main stop and error paths.

## One long-lived request

```text
browser ── POST /conversations/{cid}/send ──▶ backend
        ◀──── user_message_created
        ◀──── director_start / director_done
        ◀──── token (many)
        ◀──── step_start / editor_done
        ◀──── reply_saved                 (the reader has the reply)
        ◀──── step_start / feedback / state
        ◀──── done
```

The stream ends after `done`. Until then, all turn events use the same
connection.

## Frame format

Each frame is plain text:

```text
event: <name>
data: <payload>

```

The backend's `sse_stream` wrapper serializes dictionary data as one-line JSON.
String data escapes backslashes as `\\`, carriage returns as `\r`, and newlines
as `\n`, in that order. `unescapeSSE` decodes those three escapes in one pass,
so literal escape sequences and line endings survive streaming unchanged.
Keepalive comments prevent an idle connection from being dropped.

`frontend/sse.js` parses frames and yields `{event, data}`. It does not decide
what an event means or unescape the payload. `chat_stream.js` dispatches by event
name; other streaming features use the same parser with their own handlers.

Token paints are coalesced to one per animation frame. Each snapshot still goes
through the message sanitiser, but the live body patches compatible DOM nodes
in place and uses a stable CSS scope for that bubble. This keeps existing images,
controls and animations alive while text grows. Incomplete tags and style blocks
are held until complete; structural markup changes can still cause layout shifts.
Finalisation and editor rewrites render the authoritative complete body.

Expression Playback's optional expression-based rendering buffers turn text
instead of painting tokens or cosmetic rewrites. After the normal settlement
refetch, the frontend classifies sentence chunks of the saved replies and reveals
consecutive runs of the same resolved expression on click/Space. Group replies
share one ordered playback buffer. This display state never changes stored
message content or the SSE contract; classification failure reveals the full
saved text. While tokens arrive, settled sentences (any sentence with later text
after it) are classified one at a time into a per-turn cache keyed by sentence
text; settlement reuses those labels and classifies only what the saved text
changed. Nothing streamed is ever shown. Classic rendering retains the live
paint path.

The status bar describes the step that is running. `director_start` and
`step_start` mark where each core step begins, and while the turn streams a
workflow hook's `phase_status` label describes its own step. The text holds
until the next step starts, so the indicator follows stream events rather than
timers. A `step_start` that names its fragments shows them on the same row:
the step, the fragment (or a combined call's count), and the call's place. Only
the fragment truncates, and a narrow strip shortens the step to its verb.

Only `token` is normally raw text. Other payloads are JSON, with `error` also
accepting a legacy string.

## Turn events

Events are conditional unless marked terminal. The frontend must tolerate a
pass being skipped.

| Event | Payload | Purpose |
|---|---|---|
| `user_message_created` | `{id, content}` | Replaces the optimistic user row with its saved id and text. `/send` only. |
| `director_start` | — | Starts the directing phase. |
| `decisions` | `{evaluations, skipped, cooldowns, inherited?}` | Publishes the resolved decision fragments, once per turn and once per group exchange, before the directing phase. Sent only when the turn had a decision to run or to report. `inherited: 1` marks a later speaker's regeneration that reused its exchange's committed result without asking. |
| `agentic` | `{runs, skipped}` | The turn's [agentic fragments](#agentic-fragments) so far; each payload replaces the previous one. A run has its id, fragment, status, time, `reused`, what it handed over (`answer`, `sources`), its `trace` of steps and tokens, and the changes it proposed (`proposals`). `for_next: true` marks a run made after the reply, for the next turn. `skipped` says why a fragment did not run. |
| `step_start` | `{step, fragment?, index?, total?, fragments?, retry?}` | Names the step that is starting: `rolling_compression` (one per batch), `agentic`, `judge`, `director`, `lorebook`, `state`, `writer`, `output_auditor`, `subject_fixation`, `recast`, `rewrite`, `feedback`, `world_changes`, or `sheet_updates`. Director, state, recast and rewrite calls each announce themselves again: a call for one fragment names it (`fragment`, by label) with its place among the step's calls when there are several (`index` of `total`, counted per kind for recast and rewrite); a combined call gives only how many fragments it carries (`fragments`). `retry` counts a strict fragment's further edits. |
| `skippable` | `{scopes: [{id, step, label}]}` | The steps [Skip](#skip) may target now, outermost first: a stage, then the call running inside it. Sent after any event that changed them; `[]` means nothing may be skipped. `step` uses the `step_start` names plus `editor`; `label` names the fragment or call, or is empty. |
| `reasoning` | `{pass, delta}` | Adds thinking text to a pass's reasoning buffer. |
| `director_done` | Director data | Updates the inspector. |
| `latency` | `{agent_latency_ms, latency_breakdown}` | Replaces the Inspector timing snapshot after completed stages. Each row has `phase`, `label`, `elapsed_ms`, `status`, and an optional `fragment_id`. |
| `token` | Text delta | Appends visible Writer output. |
| `draft_update` | `{draft}` | Optional cosmetic Editor or Prose Rewriter progress update. The browser never keeps it as the reply. |
| `writer_rewrite` | `{refined_text}` | Replaces the visible draft after an Editor or workflow change. |
| `editor_done` | Editor data | Updates the inspector. |
| `reply_saved` | `{message_id}` | The reply is final and stored; every step still to come only reads it. A group speaker's `speaker_done` says the same. |
| `feedback` | Feature data | Updates feature panels. |
| `state` | `{changes, rejected, dropped}` | This turn's state-fragment changes so far, the operations refused, and the carried corrections dropped. Sent after each state step that changed or refused something, and after carried corrections are applied; each payload replaces the previous one. Shown on the Inspector's Main tab; its State tab refetches after the stream. |
| `world_change_proposed` | `{message_id, changeset}` | Shows a pending Dynamic Worlds proposal. Sent just before `done`. |
| `warning` | Warning data | Shows a non-terminal warning; the turn continues. |
| `error` | JSON object or string | Terminal failure. |
| `done` | — | Terminal success; the stream closes. |

`decisions` carries a projection, not the stored record: each evaluation has its
identity, `outcome`, `guidance`, `answer_source` and `probability`/`draw`, but not
the rendered classifier state, question, criteria or the authored output map. The
Inspector reads those in full from the reply's director-log route, which keeps a
16 KiB rendered state off a stream the client cannot skip. `skipped` entries carry
no outcome at all — a skipped decision resolved to nothing.

The saved log keeps no Answer. Its `agentic_report` names each run by id, and its
injection block carries a mark in the Answer's place, because logs are exported
with the chat and an Answer can quote another chat. The director-log routes fill
both from `agentic_runs`, a table that exports leave out, so a reload shows what
the event did. A run that is gone reads as not kept.

Timings measure non-overlapping generation steps with a monotonic clock: Director
calls, lorebook selection and update proposals, Writer, Editor sub-steps and
fragments, and state updates. A fragment gate is included in that fragment's
time, including a gate that skips editing (status `skipped`). Failed, stopped
and user-skipped (status `user_skipped`) steps keep their elapsed time; a stage
Skip marks each call it cut. Cancellation and explicit generator closure are reported as stopped,
and a timing wrapper closes its source before recording the final duration.
The total is the sum of recorded steps; prompt setup, secondary
workflows, pre-turn decision judging, and persistence are outside this total.
Combined fragment calls have one shared timing. Group replies inherit their
exchange's shared Director timings and add their own subsequent steps. The same
rows are persisted in `conversation_logs.latency_breakdown` and returned by both
Inspector log routes. Older or cleaned logs return an empty breakdown.

Each pass shares one reasoning buffer across repeated calls and sub-steps. The
backend inserts one blank line at each call boundary in both the stream and the
persisted text, so the frontend appends deltas verbatim.

Workflow events such as `phase_status` and `tts_autoplay` use the same stream.
See [Secondary Workflows](secondary-workflow.md).

## Agentic fragments

[Agentic fragments](../features/agentic-fragments.md) start as the turn opens,
beside the Judge and the Director, each as a task with an abort token and a
connection of its own. The turn waits for them where their Answers are read: before
the Director for those that go to the Director or both, before the Writer for the
rest.

- A run the turn has to wait for shows as the `agentic` step, with the fragments
  waited for. Only that wait is a latency row; the run's own time is in its trace.
- The wait ends after the fragment's own limit, counted from when the turn began to
  wait. The run is then cut and recorded as late.
- The wait is skippable. Skipping the Director leaves a run beside it alone, and
  skipping the wait cuts the runs. Stop cuts everything.
- A run that is late or fails is a `warning`, and the reply is written without it.
- Before the stream closes, the turn waits until every run has closed its
  connection and is saved.
- Where the Agent's server says it has one slot, they go first and the Judge
  and Director wait; see [Agentic fragments have a lane of their
  own](kv-cache.md#agentic-fragments-have-a-lane-of-their-own).

Those with `run: "after_reply"` start once the reply is saved, as the last of the
[after-reply](../features/agentic-fragments.md#before-or-after-the-reply) stages, and
the turn waits for them in the same way: each up to its own limit, skippable, and
shown as the `agentic` step. They are about the saved reply, so their run is anchored
on it with a digest of the fragment and the reply's text. The next turn looks that run
up as it opens, and its Answer then stands in the Writer's guidance like any other. A reply that was
edited or swiped away no longer matches. In a group exchange they run once, after the
last speaker. Those that may propose changes run one after another.

Each run is stored with a digest of what it was asked: its tools and Think,
the rendered instructions and Situation, its memory, the user's message, and what
decides which chats its searches cover. A regenerate, a rewrite or a later speaker of the
exchange that would ask the same uses the stored run, if its source messages
still have the same text and, in another chat, are still on the branch that chat
keeps.

## Group exchanges

A group request wraps those events in three group events:

| Event | Purpose |
|---|---|
| `speaking_plan` | Announces the speakers and their cues for the exchange. |
| `speaker_start` | Starts the bubble and context for one speaker. |
| `speaker_done` | Confirms that speaker's saved message. |

The ordinary turn events between `speaker_start` and `speaker_done` belong to
that speaker, as do the after-reply steps that follow `speaker_done`: its own
feedback, and after the last speaker the exchange's state, World and sheet
steps. There is still one request-level `done`. If a later speaker fails,
earlier saved replies remain; the final refetch reconciles the group exchange.

## Persistence and reconciliation

The internal `_result` event carries the completed reply to the persistence
layer. It is consumed by `consume_pipeline` and never sent to the browser.
The pipeline yields it as soon as nothing can change the reply any more: after
the Editor and the post-pipeline hooks, and before the steps that only read the
reply. `consume_pipeline` saves the reply there and announces it with
`reply_saved`, so the reader never waits on those steps:

```text
Writer → Editor → workflow hooks → save → feedback → state → World changes → sheets → done
                                    └─ reply_saved
```

The after-reply steps go on changing the same `TurnState`. However the pipeline
ends, `_finish_reply` commits what they produced exactly once: the new state
changes and the cooldowns in one transaction, the World proposals, the subject
tags, and the log row. The state a reply was *written with* still commits in the
reply's own INSERT. A failure in this second write costs only that update and is
a `warning`, because the reply is already stored.

The internal `_turn_state` event, emitted just before the Writer starts, hands
persistence the turn's live working state and is consumed the same way. When a
turn fails or is cancelled before `_result`, persistence saves that state as a
finished turn would: the latest authoritative draft (the streamed Writer text,
or the Editor's latest draft) with the Director's moods, cooldowns, decisions,
state changes, and the Inspector log. The `error` event still ends the stream.
A turn with no reply text saves nothing, including the Director's moods.
Persistence happens before `done`, so the browser can trust the server when the
stream closes.

`pipeline/events.py` owns the fixed public turn payloads and the two internal
handoffs. `run_pipeline` yields `PipelineEvent`; persistence consumes those
internal events and yields `PublicTurnEvent` through the entrypoints to the API.
The two handoffs, `_turn_state` and `_result`, both carry the live `TurnState`,
so persistence reads the same fields the passes wrote; there is no second copy
to keep in step. Feature and provider JSON inside those fields remains open. Validated hook envelopes use the nominal
`HookEvent` wrapper (still a dictionary at runtime), so an open custom event
cannot erase fixed core payload checks or narrowing. Consumers distinguish that
wrapper before narrowing core events by name. The public SSE encoder rejects
internal names, and its input type excludes both internal handoffs. Its generic
envelope validation imposes no turn ownership policy on other streams.

The reply is saved at most once. Once the `_result` save has started, a
cancellation waits for that same save and the fallback never runs; its INSERT
may already have committed. A save that fails is raised as a `saving the reply`
failure, which is reported as `error` even when the turn was stopped.

"Authoritative" advances only with finished work:

- the Writer's result is the text it streamed, also when Skip cut it short;
- the Editor's result grows with each completed patch batch, whole rewrite, or
  recast or rewrite fragment edit, never with a call that Stop or Skip cut short;
- a workflow's result grows with each whole replacement draft, complete
  artifact, or message state that it hands over. Its
  [`draft_update` previews](secondary-workflow.md#a-workflow-inside-a-turn)
  never become part of the result.

### Showing the saved reply early

The browser does not wait for `done` to show a saved reply. When a `step_start`
follows `reply_saved` (or the last `speaker_done`), `showSavedReplies()`
refetches the messages and hands the streamed bubble over to the message list.
Hidden and expression-buffered replies are revealed at this point, and TTS
auto-play finds its attachment. A turn with no after-reply step goes straight to
`done` and settles in one refetch.

From then on `turnWriting()` is false while `turnActive()` stays true. The reply
is an ordinary row: it can be edited (the edit is queued like any other during a
turn), and its in-chat Inspector blocks stay live until the log is stored. The
conversation lane is still held, because the next turn reads the state these
steps write, so Send, Regenerate and branch switches wait and say why. Stop skips
the steps that are left and keeps the reply.

`afterStream()` then:

- refetches messages and Director state;
- finds this request's own saved reply: an assistant row that was not on screen
  when the request started (and, in a group, has the same exchange and
  speaker). The branch that a regeneration replaces is therefore never
  mistaken for its result;
- finalizes the streaming bubble with that row's id, or fully rerenders when
  there is none (or for a group exchange). This also reveals a
  hide-until-finished reply;
- redraws the Editor diff against the saved reply, or drops it;
- applies edits that were queued behind the conversation stream lock;
- clears phase indicators.

The stream is optimistic while it runs and authoritative after this refetch.
Reply text that the server did not confirm (because the refetch failed, the Stop
did not settle, or the turn failed) stays on screen as a row without an id. It
cannot be targeted by message actions until the next sync.

## Stop, disconnect, and errors

Stop and a client disconnect signal the same conversation abort token. The
backend stops upstream generation and persists any prose it has already
received. A per-conversation stream lock prevents two generations from running
at once.

Stop interrupts the whole model-call attempt, including connection setup,
waiting for response headers or an error body, and text-mode template
preparation. The pending step is cancelled and awaited, and its generator is
closed before the turn continues to persistence. Deltas already handed to the
turn remain; an interrupted call returns no assembled message or tool call.

Stop does not drop the connection. The browser posts `/stop` and keeps reading:

```text
browser ── POST /stop ─────────────▶ abort token set
        ◀──── writer_rewrite / ...    (stages wind down, nothing new starts)
        ◀──── done                    (after everything is saved)
stream closes                          lock released
        ◀── /stop: {active, settled}
browser refetches
```

The backend records the stream that owns each conversation lock. `/stop` aborts
that stream, then waits (up to 15 s) until it has settled: the generator,
including its persistence, has finished and the lock has been released.
Its answer is `{ok, active, settled}`. `active: false` means that nothing was
registered when the request arrived, which does not prove that a request still
in flight can never start.

The browser drops the connection only when `/stop` failed, found nothing
active, or did not settle, or when the stream did not close shortly after
settlement. The server treats a dropped connection as Stop, and also checks for
one right after the stream registers, before any generation, so Stop sent ahead
of its request still stops it. After a drop, the browser posts `/stop` again
and refetches only after that response.

For streamed replies, the initial `/stop` request and settlement retry each
have a 20-second deadline, including the response body. A timeout aborts that
request and follows the same fallback as a failed request; a timed-out
settlement retry leaves the reply unconfirmed. EOF without
`done` or `error` is also a disconnect, so a truncated stream cannot claim that
the server finished saving. Its received prose stays visible without an id if
the refetch cannot confirm it.

When the stream completes normally, the browser cancels any pending `/stop`
request and reconciles immediately: the completed stream already confirms
persistence, so its HTTP response must not hold Send disabled until the deadline.

`frontend/stream_settle.js` models the operation as `open`, `stopping`,
`disconnected`, `stopping-and-disconnected`, or terminal `finished`. Stop and
disconnect can arrive in either order. Settlement first enters `finished`,
then cancels the pending `/stop`, then sends a fresh `/stop` only if the stream
disconnected. This order prevents cancellation callbacks, late replies, and
close-grace timers from changing the completed stream. The terminal state
retains its last live phase so callers can still report whether it was stopped.
Repeated settlement calls share the same confirmation promise; they cannot
cancel or replace a cleanup request already in progress. The shared stream
reader treats every exit before a terminal event as a disconnect, including
EOF after Stop and a consumer leaving the event loop early.

When the client goes away, the request is cancelled but the turn is not. The
turn still finishes stopping: the stream runs its generator to the end with
the token aborted, discards the events, and saves normally, for up to 10 s.
Only then is the pending step cancelled and the fallback save used. The lock
is held throughout, so a queued `/edit`, `/delete`, `/switch-branch`, or the
next turn starts only after that save.

After Stop, no new call or hook starts. A call that Stop cut short is
discarded. Stop does not interrupt either save: an after-reply step that had
already finished is kept. The stopped turn ends with `done`,
not `error`. A failure caused by cutting a call short is logged instead. A
failed save is still reported as `error`.

Once Stop is pressed, the browser freezes the bubble and repaints it from the
saved row after settlement. The same conversation `/stop` route also stops
work that is not a chat reply, such as compression, which has no bubble.

`error` is terminal. `warning` is optional work that declined and does not stop
the turn. An Editor call that fails is a `warning`: the reply keeps the best
draft the Editor reached, and the turn continues through workflows and the
after-reply steps. Workflow hooks may emit custom events, but names owned by the
core dispatcher or names beginning with `_` are reserved.

### Skip

Skip ends the step that is running, not the turn. It keeps everything that
finished and goes on with the next step, where Stop would end the turn.

The backend opens a scope around each skippable step and announces the open
scopes with `skippable`. A stage scope (the Director, the Editor, the
before-Writer or after-reply state step) holds one scope per call inside it:
a Director call, a state group, the Output Auditor loop, the subject fixation
edit, one recast or rewrite call with its gates and strict retries. The Judge
points, the wait for agentic fragments, rolling compression batches, lorebook selection, the Writer, feedback,
World changes and sheet updates are single scopes. Workflow hooks and the
on-demand continue are not skippable; Stop still ends them.

```text
browser ── POST /skip {scope_id} ──▶ that scope and those inside it cut
        ◀── /skip: {ok, skipped}
        ◀──── skippable / step_start / ...   (the turn goes on)
```

`POST /conversations/{cid}/skip?operation_id=…` with `{scope_id}` cuts that
open scope. A click or Esc sends the innermost scope; Shift+click or Shift+Esc
the outermost, the whole stage. `skipped: false` means nothing changed: the scope had closed, the
Writer had not streamed a visible token yet, the turn is stopping, or the
operation is another stream's. Ids grow for the whole turn and are never
reused, so a late Skip never cuts a later step.

A cut call is interrupted like a stopped one, wherever it waits, and its
partial output is discarded: a skipped Director call or state group sets
nothing, a skipped Judge point keeps the turn's earlier rulings, a skipped
lorebook selection selects nothing, a skipped feedback, World or sheet step
records what finished before it. A skipped Director stage still runs its
deterministic tail, so the Writer gets its Scene Guidance, state block and
lore. The Writer is skippable from its first visible token and keeps the
partial draft, which the Editor then edits as usual. A skipped rolling
compression batch saves nothing and ends compression for that turn. A cut
call's failure is logged, not sent as a `warning`.

Two readings of the token keep this apart. `is_aborted` means the turn is
stopped and is the only test the turn's own gates, persistence and settlement
make. `is_cut` means the call running now must end: Stop, or a Skip of its
scope. Streams, leases, retry sleeps and Judge requests race the cut signal of
the scope innermost when they started, so a Skip never reaches a call outside
the scope it names.

### Shared failure handling

`backend/inference/errors.py` constructs provider failures, extracts their useful
sentence, redacts the API key, and bounds the response body. Credential-bearing
calls must raise `LLMCallError` through that seam; a bare `HTTPStatusError` has no
credential available to redact.

`backend/pipeline/failures.py` classifies failures into `headline`, `sentence`,
`kind`, and `stage`, with provider status, host, model, and body when available.
Passes add their stage and use the same classification for optional warnings.
The API reuses this contract in `backend/api/errors.py`: uncaught generator or
event-encoding errors become terminal `error` frames, including document,
summary, library, and lazy workflow streams. Internal defects keep their full
traceback in the server log. Cancellation still unwinds through cleanup instead
of becoming an error frame; streams retain their existing Stop and settlement
ownership.

Before response headers are sent, shared exception handlers return FastAPI's
`{"detail": ...}` shape. Configuration problems answer 409, invalid workflow
input 400, unavailable workflow resources 503, and provider failures 502.
Explicit `HTTPException` responses retain their status and detail. Unexpected
defects answer 500 with a generic message and log a traceback. Local route guards
may add context for defects, but must pass `API_PASSTHROUGH_ERRORS` through so
expected failures keep their meaning. Attachment regeneration translates these
same failures into its existing `regenerate_error` payload with `status` and
`detail`.

`frontend/errors.js` owns failure parsing for both request styles.
`responseError(response)` retains `status`, the raw `body`, and a readable
message; body-read failures propagate, including `AbortError`.
`sseError(data)` accepts the structured failure object or a legacy string and
retains the normalized object on `error.failure`. It parses JSON before
unescaping legacy text, so JSON newlines and provider response bodies survive.
Workflow plug-ins access both helpers through `/static/workflow_api.js`.

New features should use these boundaries, keep feature-specific recovery near
the feature, and preserve specialized terminal events their callers rely on.

## Routes using the stream

`/send`, `/continue`, regenerate, fork-edit, super-regenerate, Magic Rewrite,
and `/messages/{id}/continue` all use the same SSE wrapper and event vocabulary.
`/messages/{id}/continue` sends only `step_start`, `token`, and a terminal event.
It grows the reply it names rather than saving a new one, so the browser seeds
that reply's bubble with its saved text and repaints it from the refetch. This
keeps one frontend dispatcher responsible for generated turns.

`/prose-rewrite` is the exception. It rewrites an already-saved assistant row
without creating a message or branch, then passes the result through Format
Consistency when that workflow is enabled. It emits optional
`prose_rewrite_update` events and ends with `prose_rewrite_done`; its client loop
is separate from the turn dispatcher. The replacement is saved all at once, or
not at all. Its client follows the same Stop and settlement handshake, then
refetches the saved row. It shows that row whether or not the replacement
committed before Stop.

In one sentence: one request opens the stream, named events carry progress and
results, tokens carry the visible draft, internal events stay server-side, and
`done` is followed by a server refetch.

## Concurrent ownership and deletion

`S.operations` (`operations.js`) registers each running chat, document, media and
library operation before its first await. Per-chat buffers, reasoning, drafts,
queued edits, group speaker state and the Stop handle live in
`S.conversationStates`; the conversation keys on `S` read the chat in view. A
reply keeps streaming while the user browses or generates elsewhere; a background
completion reconciles its own chat and paints nothing. Selection bumps a view
token, and Send stays disabled until history loads.

Streams carry `?operation_id=`, and Stop sends the same id, so a stale Stop
answers `active: false, settled: true` without aborting a newer request.
`beginStream`/`streamEvents`/`settle` give document generation, summaries and
library scans the same settlement protocol as chat. A run is released once
settled, or once settlement is given up on; the server lane lock still refuses a
second run on the same resource.

Queued history edits save in order after the reply and before Send returns; a
failed one stays on its message with Retry and Discard. Media refreshes merge into
their origin chat and wait while a message is being edited.

The [panel assistant](assistant-panel.md) runs through the same wrapper and
settlement under the reserved key `assistant:run`, one run server-wide, with its
own event set and `done` reasons. Its targets use wire-style keys, so only an
Apply of its chat edits appears in a chat's delete dialog.

Conversation, group and document deletion closes admission, stops registered work,
waits for it to settle and holds the turn lanes through the delete; a timeout
answers 409 and deletes nothing. Message deletion settles the media of the
subtrees it removes. Card deletion and duplicate resolution refuse busy chats and
fence them until commit. These in-memory fences assume one uvicorn process.

`backend/api/work_registry.py` owns one process-local work record per resource
(chat id, `doc:<id>`, or the assistant run key). Its snapshots expose overlapping
phases: streaming, mutating, rendering, committing, deleting, and settling; an
empty snapshot is idle. A stream or queued/active history mutation reserves the
lane, while media jobs can run beside it. Stop moves work into settlement and
retains ownership until cleanup and persistence finish; repeated media Stop calls
and disconnects wait for the same cleanup without cancelling it again. A cancelled
request cannot cancel that cleanup await's job a second time; its registration
remains until it finishes. Final media writes are marked committing and are never
cancelled by Stop.

The API's busy checks deliberately project this same record for different uses:
`conversation_busy` checks lane ownership, `idle_chats_guard` refuses every busy
phase, and `active_work` reports every phase for dataset maintenance. A bulk guard
checks all chats before installing its deletion fences. An existing fence is a
conflict, including the interval before a deletion acquires the lane; a refused
bulk write neither claims other chats nor releases the existing owner's fence.
Queued mutations remain visible during lane handoff. Idle admissions and stream
admissions refuse both owned and queued lanes instead of silently queuing. Resource
records are removed once all work, deletion fences and queued lane claims end.
