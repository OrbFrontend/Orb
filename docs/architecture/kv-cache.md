# How Orb Reuses the LLM's KV Cache

An LLM builds a KV cache as it reads a prompt. A later request can reuse that
work when its prompt starts with the same tokens. The cache is prefix-based:
changing an early token invalidates everything after it, while appending text at
the end is cheap.

Orb's prompt architecture keeps stable conversation context at the front and
puts turn-specific instructions at the end.

> **Animation:** [KV cache animation](https://orbfrontend.github.io/Orb/architecture/kv-cache-animation.html)
> walks through two turns and the reasoning-mode caveat.

## The prompt shape

Think of a call as a stack. The bottom is shared; only the top changes:

```text
system prompt       ← stable
conversation history ← stable for this exchange
trailing request     ← varies by pass and speaker
```

`CachedBase` captures the stable part once per turn and endpoint. Director,
Writer, Editor, and workflow calls extend that base with their own trailing
messages.

## The three passes

| Pass | Adds to the base | Output |
|---|---|---|
| Director | OOC instruction and the current user message | A forced `direct_scene` tool call |
| Writer | Selected lore, scene direction, and the user message | Streaming prose |
| Editor | The Writer request, the evolving draft, and an edit instruction | Audit fixes, the subject fixation edit, recast patches, or rewrite-fragment rewrites |

The Editor replays the Writer request with the draft. With reasoning on, each
audit iteration appends the tool call and its result. With reasoning off,
the next iteration replaces the draft and audit instruction. Any assistant
opening from the layout stays at the start of the draft on every iteration.

Director output, keyword lore, and other per-turn values stay in the trailing
request. They must not change the system prompt or the shared history.

## Rules that preserve reuse

### Build the base once

The system prompt and history are assembled once in
`backend/pipeline/config.py` and held in an immutable `CachedBase` from
`backend/inference/cached_call.py`. Passes call `base.complete(...)`; they do
not assemble their own prefix.

Deterministic message and context construction lives in `backend/prompting/`.
Pass-specific instruction prose lives beside its pass under
`backend/pipeline/passes/`; provider and cache execution remain in
`backend/inference/`.

The system prompt includes stable card, persona, scenario, constant lore, and
scene instructions. History is shared byte-for-byte, including attachment
encoding. A macro that changes those bytes, such as an unseeded `{{roll}}`,
breaks reuse; persisted message text is used for later turns.

### Open each request with one message

The Director and the default Writer layout each start with a single user
message directly after the base. On models whose cache cannot be rewound to any position, such as
sliding-window Gemma 4 and hybrid-attention Qwen3.8, llama.cpp keeps restore
points at the start of each request's last user message. A one-message request
therefore leaves a restore point at the end of the history, and the next turn's
Director resumes there. Text shared inside a request, such as the lore block the
solo Director and Writer both open with, is not reused: a request resumes at the
message start, unless the previous call ended within a few hundred tokens of the
divergence.

Measured on Qwen3.8 27B: moving the lore into a user message of its own let the
Writer reuse it (about 1,250 tokens), but left no restore point at the end of the
history. The next Director then re-read about 6,000 tokens. Text mode has no
message boundaries to place restore points at, so on these models it re-reads
400 to 1,200 more tokens per call than chat mode.

### Keep group context consistent

In a group, history labels each assistant message with its member. The selected
[character context mode](group-chats.md#character-context) determines whether
card text is in the shared body or in the active speaker's trailing message.
Every call for a speaker uses the same mode and speaker, so the Editor never
audits a draft against a different cast.

Swap mode creates a cache lane per speaker because the active card appears before
history. Private perspective keeps the card after history, leaving one common
trunk. Shared dossier has one common body containing every member's dossier.

The Director runs before a speaker is selected, so it uses the neutral group
base. The first speaker must still rebuild when the mode makes the prefix
speaker-specific.

### Treat tools as part of the prompt

Orb sends a stable, ordered tool list through the base, even to passes that do
not call a tool. The pass selects its behavior with `tool_choice`:

- Director and Editor force one tool.
- Writer uses `tool_choice="none"` so it writes prose.
- Workflow tools add their schemas to the same per-turn list.

`backend/prompting/tool_catalog.py` owns the list. Built-ins are emitted in the
explicit `BUILTIN_TOOL_ORDER`; workflow tools append in registration order, and
re-registering one preserves its position. Schema property order and compact,
insertion-order-preserving JSON bytes are part of the cache contract.

`forced_tool_call` appends the forced schema when the per-turn map does not
already carry it, and an appended schema is a diverging tools region: it renders
ahead of history, so it evicts the whole conversation from the server's prefix
cache rather than costing only its own bytes. A call that forces a tool therefore
has to pick a side. Either it rides the turn's lane, and the tool must be in the
map **before** `resolve_pipeline_config` freezes it into a `CachedBase` — what
the Agent's own tools do, and what a workflow would do
by yielding `enable_tools` from a pre-pipeline hook. Or it rides its own lane, and
shares nothing with the turn: its own short prefix, and `enabled_tools=None` so
`forced_tool_call` ships the forced tool alone. What it cannot do is force a tool
against the turn's blob without being in it.

The second option is usually cheaper when the call is closed over its explicit
input. `format_consistency`'s voice rewrite restates one draft against the newest
reply already in the target voice and does not need the rest of the conversation;
sending the history would only add prompt cost. Servers can
retain multiple cached sequences, so this short lane can coexist with the
conversation lane.

Inference servers may render only the forced tool, or no tools for `none`. As a
result, the three passes can share the conversation body without sharing the
entire rendered prefix. Think in **cache lanes**: each distinct rendered shape
warms and reuses its own lane across turns.

The exact cache hit is provider-specific. Provider `usage` is the source of
truth; Orb's local tracker is only a diagnostic signal.

The Agent's own tools follow the same rule. Whenever the Agent is on, the blob
offers `direct_scene`, `editor_apply_patch`, `editor_rewrite`, and
`editor_find_replace`, and
`select_lorebook` whenever Agentic Lorebook is enabled. The Director toggle,
the output auditor toggle, and whether any entry is pickable
gate the passes through `PipelineConfig.active_tools` and the lorebook turn;
they never change the schemas. `PipelineConfig.enabled_tools` is the offered
map that workflow calls rebuild the blob from.

Fragment cooldowns follow the same rule as the speaking-plan roster: their
volatile availability is stated in the trailing Director prompt and enforced
server-side, never by changing the tool schema.

[Fragment conditions](../features/fragment-conditions.md) do too. A feedback
fragment whose condition fails leaves only the feedback call's trailing live
view; a recast or rewrite fragment whose condition fails makes no call. What
`{{condition}}` stands for is filled into the trailing fragment request.

Enabling or disabling a fragment follows it too. `direct_scene`,
`give_feedback`, and `update_state` are built from every fragment the user and
the cast's cards define, enabled or not, in an order no toggle moves.
`direct_scene` lists every fragment flagged required as top-level `required`,
enabled or not, because upstreams that decode against the tool schema follow it
and ignore a "Required:" line in the trailing request; a disabled required field
is filled and dropped. Per-fragment Director mode leaves `required` empty, since
each step fills one field, and so does a defined decision between two Director
fragments with Director or Both injection. A combined call can then split,
and the first segment would otherwise be forced to fill the second segment’s
required fields before it sees the ruling. Each segment's `json_schema` carries its own `required`, and
its trailing request names them. Placement is read over all defined rows, so
enabling or disabling a decision preserves the blob. Adding, moving or removing
a middle decision, or editing its Inject setting, can change requiredness.
`give_feedback` and `update_state` carry no
`required`, and `give_feedback` joins the list once any feedback fragment is
defined. A fragment-built property carries its
name and type only. The blob reaches every call on the lane, the Writer's
included in single-model mode, so a description there would put a disabled
fragment's instructions in front of the reply. Code-authored properties
(`moods`, `speaking_plan`, `retire`) and tool descriptions keep their text. Each
call's trailing request lists only its live fields with their descriptions and
requiredness, names the offered-but-unavailable ones, and passes that live view,
descriptions restored, as the per-call `json_schema`, which narrows text-mode
grammars and structured-output endpoints while leaving the prompt bytes alone.
Values for fields the call was not offered live are dropped. Editing a
fragment's description leaves the blob unchanged; creating or deleting a
fragment, renaming its id, flagging it required, or moving it to another tool or
between a single value and a list still rewrites it, as an authoring change rather than a toggle.

The stakes, measured on an 8k-token Director call: a tools list that changes
on a toggle rebuilds the whole prefix wherever tools render ahead of the
conversation. llama.cpp with Gemma 4 keeps 0 of 7.8k tokens (8.8 s of prefill
against 1.2 s), and Claude through OpenRouter reads 0% and rewrites 11k tokens.
Providers that render only the forced tool (NanoGPT, OpenRouter's Together
upstream) ignore a tool appearing, but still lose the conversation when
`direct_scene` itself changes.

Endpoints with `structured_tool_calls` use a response schema and omit tool
schemas from every chat request. Native text-completion mode also omits tools
from the prompt and uses a grammar or client-side parsing. These modes keep the
same stable system/history contract with a simpler prefix.

### Separate model lanes

When the Agent uses a different model from the Writer, the models cannot share a
KV cache. The Writer sends no Agent tools; Director and Editor share the Agent
model's base instead.

### Keep optional work on the same path

Agentic Lorebook selection is one more trailing request on the Agent lane's
base, between the Director and the Writer. Its catalog omits constant entries;
the constants stay in the shared system prompt. A selection prefix of its own
would diverge inside the system prompt, ahead of the whole history: on a
single-slot llama.cpp server with Gemma 4, that re-prefilled the conversation
twice per turn, once for selection and once for the Writer after it.

Feedback, state updates, and document auditing extend the relevant prompt in
the same way as the Editor. Image prompting rebuilds the neutral scene prefix
through the shared cast resolver, so off-turn calls use the same group history
and context rules as a turn. Images an image prompt adds -- each review's render,
and the chat's earlier image when prompter reference is on -- ride in the compose
tail and never in the prefix, so the selector and compose calls share it and each
review extends the compose request byte for byte. A selected moment
cuts the anchor reply at the selection's end and quotes the selection in each
tail, so the prefix stays a byte prefix of the chat's own, and Regenerate replays
the span stored on its image.

### Keep the assistant off the turn's prefix

The [panel assistant](assistant-panel.md) is a lane of its own on the Agent
model: its system prompt, which lists its tools and stays stable for a tool set,
then one conversation that only grows. Its tools never enter the turn's tool
catalog, and it shares nothing with a chat's prefix.

Within a run each call extends the last, and each request extends the one
before it byte for byte: the server holds the conversation as the model was
sent it, every call and result whole (see
[The conversation](assistant-panel.md#the-conversation)). The `CachedBase`
prefix ends where the previous request did, and the 1 h anchor sits there.
Tool-returned image previews append as normal user-role multimodal content after
their text tool result. They stay byte-stable in this conversation and are not
counted as new user requests. A text-only transport is sent each preview as its
caption and a limitation note on every call; the transcript keeps the preview. Nothing the model has read is shortened or
summarized between requests on the same transport.
One thing rewrites the prefix: a conversation past its budget loses its oldest
requests, a quarter of the budget at a time, so it happens once in several
requests rather than on each. A start that moved with every request re-read
the whole history each time: on Gemma 4, 6,200 tokens and 2.0 s a request
against 300 tokens and 0.6 s.

A native tool endpoint takes the single-call protocol, where every call is
offered every schema anyway. Elsewhere every call forces one tool, yet an
endpoint that honours forced choice is still sent every schema on every call:
the tool blob renders ahead of the messages on a native tool endpoint, so
sending only the forced schema would change it between the step call and the
argument call and re-read the whole request each time. A run keeps its protocol
to the end, so its system prompt and tool blob never change mid-run.
Each schema's description is a pointer to the system prompt's tool list, which
keeps the blob small. An endpoint that ignores forced tool choice is sent only
the forced schema, so its tool blob changes between calls; text completion and
structured output send no tool blob at all.

### Give the assistant's lane a slot

The assistant's prefix is about 6,500 tokens of system prompt and tool schemas,
and it opens differently from a chat's from the first token. A llama.cpp server
with one slot holds one of the two: each assistant request evicts the chat, and
the chat's next turn evicts the assistant. llama.cpp's host-memory prompt cache
(`--cache-ram`) parks the evicted side, but one chat of 21,000 tokens with its
checkpoints is 3 GB there, so a 4 GB cache holds one lane and drops the other.

Measured on Gemma 4 26B, one RTX 3090, a 21,000-token chat, the first call after
switching lanes:

| Server flags | Chat's next Director call | Assistant's next request |
|---|---|---|
| `-np 1 -cram 4096` | 21,000 tokens re-read, 7.9 s | 8,000 re-read, 4.1 s |
| `-np 1 -cram 12288` | 680 re-read, 3.0 s | 85 re-read, 2.9 s |
| `-np 2 -cram 4096` | 680 re-read, 2.9 s | 85 re-read, 2.8 s |
| `-np 2 --no-cache-idle-slots` | 680 re-read, 1.0 s | 85 re-read, 0.8 s |

The last row equals a chat that was never interrupted. Two slots keep both lanes
on the GPU, and llama.cpp routes each request to the slot whose prompt it most
resembles, so Orb sends no slot id. Without `--no-cache-idle-slots` the server
still copies the idle slot to host memory on every switch, which is the 2 s in
the middle rows. `-c` is divided between slots, so double it to keep each
slot's context; the second slot cost 1.3 GB of VRAM here. A larger `--cache-ram`
alone also keeps both lanes, for that copy on each switch and 3 GB or more of
host memory per parked chat.

### Agentic fragments have a lane of their own

An [agentic fragment's](../features/agentic-fragments.md) run uses the Agent's
model with a prompt of its own: a system prompt and the tools the user picked, then
one request with the instructions first and the scene last. The start is the same from turn
to turn, and it shares nothing with the chat's prefix. Within a run each call
extends the last.

The run's tools never join the turn's list, so a fragment that is added, switched
on or edited leaves the tool blob alone. Answers ride the trailing requests: the
Writer's in `scene_guidance`, the Director's beside the lore. The history never
holds one, so the next turn's prefix is the same with and without them.

A run after the reply uses the same lane, when the chat's slot is idle.

Running beside the Director takes a second slot. Orb reads the count from
llama.cpp's `/props` (`total_slots`):

| Slots | What happens |
|---|---|
| 1 | The runs go first, one at a time; the Judge and the Director start after them. Alternating would evict the chat on every call. |
| More | Up to four runs at once, but one slot fewer than there are, so the chat keeps its own. |
| Not reported | Up to four at once. Hosted endpoints are in this row. |

With one slot each turn still loses the lane once in each direction, as with the
assistant; `-np 2` keeps both, as measured above.

## One turn, briefly

For a user message such as `I draw my sword`:

1. Build the base from the system prompt and prior history, and start any agentic fragments.
2. Ask the Director for scene direction.
3. Ask the Writer for prose, adding direction and selected lore to the tail.
4. If needed, extend that request with the draft and let the Editor apply audit
   fixes, then the subject fixation edit, then each recast or rewrite fragment
   in order, or, with the Editor's individual fragment processing off, one call
   for all rewrite fragments and one for all recast fragments. With the Output
   Auditor's **Run after Fragments** on, the audit fixes and subject fixation
   edit come after the fragments instead.
5. Run Feedback and secondary workflows against the resulting draft.

The first three calls may have different tool-rendered lanes, but each call
keeps its own reusable prefix.

## The Judge sits beside the lanes

Decision fragments go to the Judge's own endpoint, so no Judge point touches a
chat prefix. The list order sets the points: decisions above every Director
fragment form the opening point, ahead of the Director; decisions below every
one form the closing point, between the before-Writer state step and the
Writer; each run of decisions between two Director fragments is a middle point
between those two Director steps. A card's decisions are placed against the
card's own Director fragments. A point only waits when one of its decisions
reads what changes there: `{{scene_guidance}}` in the middle, `{{scene_guidance}}`
or `{{state}}` at the close. Every other decision renders the same as at the
start, so it joins the opening request, and its ruling still enters the
decided list at its place. A waiting middle point whose fragment above gave no
value skips its decisions without a Judge request.

Every Director-routed ruling, the opening point's included, goes only in the
decided-so-far list, in run order: the opening point's head it, ahead of the
first fragment's value. The list sits after the per-step `Fill ONLY` line, the
first byte where the steps already differ, so rulings add no divergence on any
provider or lane. Each request names all eligible Questions still below the
fields it fills, including closing Questions, and any opening Writer-only Questions. These
also ride the trailing request. Closing outcomes and other Writer-bound lines
enter the Writer request below the layout divider.

In combined mode, a middle place splits `direct_scene` only when it has
Director-routed guidance, or a pending decision there may produce it. A known
skip or an already-settled empty outcome adds no boundary. A waiting Writer-only
decision reads a snapshot through its anchor after the containing call. Each
segment has a per-call `json_schema` for its fields. The last also fills moods,
the speaking plan and one-value state. Each extra segment re-reads its tail,
including lorebook, state and attachments. On llama.cpp SWA/hybrid models a
request resumes at its message start, so that is the whole tail. Individual
processing already separates the fields. Its one-value state fields ride the
final moods call.

The gaps are only free while the Judge holds its own memory. If the Judge model
shares a GPU with the chat model through a swapper that keeps one model loaded,
such as a llama-swap group of one, each Judge call unloads the chat model and
its KV cache. A waiting middle point then makes the next Director step start
cold, and a waiting closing point makes the Writer start cold, re-reading the whole conversation,
on every turn that asks one. Keep the Judge resident on its own server. Each
point is also one Judge round trip, in sequence.

On the Judge's side, questions whose Situations render to the same text go in
one request, so decisions that share a Situation template share one read of
it. Decisions at different points never share a request: a later one's
Situation carries more of the plan. A middle Situation's `{{scene_guidance}}`
grows by appending from one point to the next, so a Situation that ends with it
sends the Judge's server a growing prefix.

## Across turns

The next turn appends the saved user and assistant messages to the old history:

```text
turn N:   system + history + writer request
turn N+1: system + history + user N + assistant N + director request
```

That shared beginning is why a long conversation does not require a complete
prefill on every call. A group exchange follows the same rule as speakers add
their replies; lore activation itself remains frozen until the next exchange.

## Prompt layout regions

The prompt layout's divider is a cost boundary. A block above it is part of the
shared prefix, so toggling or editing it moves bytes before the history and the
next call re-reads the chat. On llama.cpp (Qwen3.8 27B and Gemma 4 31B, one
slot) that happens once: the first call after the change (the Director) reads
the prefix uncached, and the Writer and Editor reuse it. A block below the
divider is part of the Writer's request, so it costs its own tokens on every
turn and nothing more: a ~500-token block added about that much uncached prefill
to each Writer call, and the Editor's first call still reused the whole Writer
request. On providers that keep a separate cache per `tool_choice`, a prefix edit
is re-read once per lane instead.

## Batch lanes

A few passes are not conversation turns at all: the library auto-tagger sends one
call per card, and every call carries the same system message and the same tools
blob, with only the card's text moving. That is a prefix shared across the whole
run rather than across a conversation, and it is why the run is sequential —
parallel requests land in separate llama.cpp slots with separate KV caches, so
the instruction block gets paid for once per slot instead of once per run.

The test-time checker knows about these: a batch pass groups its calls by the
pass name instead of by the conversation, or N calls would land in N groups of
one and be skipped. See ``_BATCH_PASSES`` in ``tests/integration/_llm_mock.py``.

## Reasoning can create another lane

Common chat templates rewrite the top of the system turn on the thinking flag:
Gemma 4 inserts `<|think|>`, and Qwen3.8 inserts a reasoning-effort preamble. A
pass that reasons and a pass that does not therefore render different prefixes
from the first bytes.

In text mode Orb renders the prompt itself, so it keeps one render per lane.
`lane_template_thinking` turns the lane's thinking on when any pass sharing that
server reasons, and `CachedBase.template_thinking` carries it to every call on
the lane. A call with reasoning off keeps the thinking-on bytes and closes the
thought at the tail with the template's own empty span. `forced_tool_call` uses
the Agent lane's value.

In chat mode the server renders the template, so differing
`reasoning_enabled_passes` values still split the lane. llama.cpp's host-memory
prompt cache restores each side on hybrid-attention models such as Qwen3.8, but
not on sliding-window models such as Gemma 4. Keep the setting uniform when
cross-pass reuse matters on chat endpoints.

Every call reads its reasoning toggle and prefill from the Inspector through
`pass_reasoning`, whichever lane serves it. An off-turn call takes the pass it
stands in for: the Director for chat titles and public or scene profiles, the
Editor for after-reply work (state, World changes, sheet updates, the voice
rewrite), the Writer for summaries. The Assistant, auto-tagging, the card
generator and the image prompter have toggles of their own.

Templates such as Gemma 4's and Qwen3.8's render an assistant turn's reasoning
only after the latest user message unless `preserve_thinking` is set, and GLM's
unless `clear_thinking` is false. Without them a replayed turn loses its
reasoning once a newer request follows, and the prefix changes at that turn.
Recent llama.cpp builds set both by default (seen in b13494); older ones, such as
9960, follow the template unless started with `--reasoning-preserve`. The
assistant's thinking runs send both, and the request's own value wins over the
server's default. On Gemma 4 31B a thinking
follow-up re-read 235–306 tokens with them and 462–1,071 without. Toggling Think
still moves the first bytes, as above.

Qwen3.6 also drops the empty thought that opens a reasoning-off reply, so the
Editor would re-read the whole draft. `lane_history_params` sends
`preserve_thinking` on every call of a lane where no pass reasons, in chat and
text mode. With Qwen3.6's template on build 9960, the Editor's first call after
a 300-token draft re-read 21 tokens instead of 360; a build that preserves by
default needs no help. On a lane where some pass
reasons, no call sends it: the reasoning-off calls would render a different
history from the others. Turning reasoning on for the first pass, or off for the
last, therefore re-reads the history once on Qwen3.6. Gemma 4 and Qwen3.5 have
no switch for the empty thought, and still re-read the draft. An endpoint that
refuses `preserve_thinking` loses that key alone for the session.

## Continue resends the Writer's bytes

In text mode, Send with an empty box on the latest reply continues that reply
in place. Each text-mode Writer call records the exact `/completion` prompt and
the raw bytes it generated before the reply text: the thought and its channel
tags, or nothing when reasoning was off. The latest reply's record is kept in
`reply_prompts`, one row per chat, with the model that rendered it. Continue
sends that prompt, that head, and
the reply's saved text, with trailing spaces trimmed, to `/completion`, so the
request is the original Writer request extended by the reply. The model picks
up mid-turn with the Writer's own lore, direction, and thought in front of it.
Nothing else runs: no Judge, Director, Editor, or workflow hook.

Editing or rewriting any other message in the chat drops the record, since the
stored prompt quotes that message as it was.

A reply without a record (a greeting, a reply written in chat mode, one another
model wrote, or one whose history changed since) rides the conversation's own
prefix with the reply as an open assistant turn. That render uses the lane's
thinking flag, so its first bytes match the lane's other calls. The prompt it
sent before the reply becomes the reply's record, so later continues on it send
the same bytes.

Some servers refuse that open turn: Qwen's template when the chat has no user
message, llama.cpp when two assistant turns end it. Orb then renders the reply
as a finished turn with a placeholder user message after it and cuts the prompt
where the reply ends, which gives the bytes the next turn sends. If that is
refused too, Continue stops with the server's error. It never falls back to
Chat Completions, which would answer afresh. Document mode follows the same
rules.

## A summary extends the turn that followed its history

Compress History summarizes the history before the kept messages, which is the
history the turn after it was built on. The summary call rebuilds that turn's
Writer lane with `pipeline.context.offturn_config`: the neutral prefix the
Director reads (the scene's own group context mode, no swapped-in card), the
shared tool blob under `tool_choice="none"`, and the Writer's reasoning setup.
Only its request is new. In a solo chat with two kept messages, the summarized
history ends where the latest turn's request began, the position that turn
cached; with more kept, it ends where an earlier turn's request began.
Pre-pipeline hooks do not run, so a hook that adds a tool would put the summary
on its own lane.

The title button in the character portrait works the same way on the Agent
lane. The call builds the next turn's prefix over the chat's history with the
Director's reasoning setup, then adds one request, so the next Director call
finds that prefix already cached. A rejected title (not a title, or one a
sibling chat has) is replayed with its reason for one corrective request.

## Rolling Compression

A chat with Rolling Compression enabled checks its text estimate before the
turn's shared base is frozen. It waits until the threshold is reached, then
summarizes whole exchanges toward a lower target. A long backlog can take
several windows. Each call uses the Writer lane over the previous recap and
only the exchanges being retired. The current user request and retained
tail stay out of that call. Summary calls appear in the KV report.

The recap follows the layout prefix, oldest paragraph first. Each paragraph
is a separate user block. The last one carries a `PrefixBoundary`, a string
that serializes as plain text. Marked transports put a 1 h breakpoint there,
within the base. When an update appends a paragraph, the previous paragraph
still ends at exactly the same bytes. Providers can reuse that prefix.
The new paragraph and retained dialogue need a fresh read. Occasional
consolidation replaces the recap from the beginning. Between rolls no
moving window, message count or position enters the prefix.

The active branch is never truncated in storage. A checkpoint is keyed by
chat and final covered message, with a digest of the ordered roles and
message text. The latest valid checkpoint is selected for the actual path
being generated. State folding, decision anchors, and keyword scans still
read the original rows. The context estimate, Compress History's summary,
the chat title and off-turn workflows use the saved projection without
triggering generation. A checkpoint copy re-anchors the recaps on its
copied rows: the copy is linear from the root, so each depth and digest
still holds.

## Providers that cache only where asked

llama.cpp, DeepSeek, OpenAI, and most routed open models reuse any matching
prefix on their own. Claude (natively or behind OpenRouter and NanoGPT), and
Gemini and Qwen behind OpenRouter, cache nothing unless the request marks where
a reusable prefix ends, and they find an entry again only at a position an
earlier request marked. A single marker on the last block, which is what
top-level automatic caching does, never matches in Orb: the trailing request
differs on every call. Measured on Claude, that layout wrote the whole prompt on
every call and read none of it.

`backend/inference/prompt_cache.py` marks the following positions on eligible
chat requests.

| Anchor | TTL | Reused by |
|---|---|---|
| End of the system prompt | 1 h | Every call on the lane, including edited histories and batch lanes |
| Last recap paragraph, when present | 1 h | The next incremental recap and the turns that read it |
| Last message of the `CachedBase` prefix | 1 h | Every pass of the turn, and the next turn |
| End of the replay, when a slot is free | 5 min | Repeated edits or calls that read the same finished reply |
| Final block | 5 min | The Editor extending the Writer's request, and its ReAct iterations |

`cache_replay_len` counts the complete messages shared after the base. For
edits that replace the draft, the marker goes just before the draft. An
assistant opening shares the draft's message, so it stays on the draft side
of that boundary. Feedback, after-reply state and World changes share the
finished reply too. For example, two individual state updates can reuse
everything through that reply even though their instructions differ.

The replay marker uses a spare slot under the
[four-breakpoint limit](https://platform.claude.com/docs/en/build-with-claude/prompt-caching).
The system, recap, base and final block take priority. Reuse still depends
on the provider keeping the calls on the same lane. A change of
`tool_choice` can invalidate the message cache on Claude.

Forced workflow calls mark the end of their supplied prefix too. A workflow
with its own tools keeps the system marker at 1 h and uses the final block's
5 min lifetime for its history and any recap. This gives image selection and
composition a common breakpoint before their instructions diverge without
extending the lifetime of the conversation on the image lane. Each review
uses the spare replay marker at the end of the previous request, just before
the assistant tool call that produced the render. A voice rewrite has only
a system message in its prefix, so it keeps the same two markers.

The experimental Claude Code CLI marks its system prompt and the final block of
its input itself. Orb sends the transcript as JSON data in one CLI user message,
split into one text block per entry, and marks the last `CachedBase` entry with
the CLI's 1 h TTL; the CLI keeps that marker on the wire. Every earlier base end
is a block boundary, so each turn and regeneration reads the previous call's
base and writes only the entries after it.

A structured call reaches the model as the CLI's `StructuredOutput` tool, and
tools precede the system prompt in the cached prefix. The adapter therefore
builds that schema from the lane's tool list alone, one key per tool plus
`none`, so every agent pass of a turn sends the same tool. The pass's tool
choice rides in the final block as an instruction, and the adapter rejects an
answer under another key than the forced one.

`CachedBase.complete` passes its prefix length as `cache_prefix_len`, so the
base anchor sits exactly where the frozen base ends. Calls without a base get
only the system and final anchors. The 1 h TTL on the base covers a reader's
pause between turns: a miss there rewrites the whole conversation, while the
longer TTL only doubles the price of each turn's new messages.

Servers that do their own prefix caching ignore the markers. A marked message
travels as a one-part text list instead of a string, and that renders to the
same bytes (llama.cpp's template output and hosted token counts agree), so the
marker moving between messages never changes the rendered prefix. A server
whose schema refuses the list shape gets one unmarked retry; if that retry is
accepted, the pair is sent no markers for the rest of the process.

Each request also carries an `x-session-id` derived from the model and the
lane's first message. OpenRouter spreads a model across upstreams with separate
caches, and without a session id it only becomes sticky after a cache hit, which
a lane that changes upstream on every call may never get. Servers that do not
read the header ignore it.

Configuration wins over both: a top-level `cache_control` in the endpoint's extra
body replaces the breakpoints, and an `x-session-id` in its extra headers (any
casing) replaces the derived one.

## What the tracker tells you

Orb records two kinds of cache information:

- **Provider usage:** the number of prompt tokens actually served from cache.
- **Local estimate:** message-prefix overlap and whether the sent tool blob
  changed from the previous same-label call.

The local values cannot know where a provider's template renders tools, so they
are kept separate. A high message overlap with a low provider hit can indicate
different tool rendering or reasoning lanes.

For Anthropic usage, the report totals `input_tokens`,
`cache_read_input_tokens`, and `cache_creation_input_tokens`; `input_tokens`
alone is only the uncached portion. The Claude Code CLI transport reports its
provider cache reads, but its adapted response schema is not sent as an Orb
tool array, so the tracker does not compare tool arrays for that transport.

The tracker compares a call with the previous call **on its own lane**, falling
back to the last same-label call on that lane from an earlier turn — which makes
the first call of a new turn useful rather than an unhelpful zero baseline.

A tracker lane is `(server, model, shape)`. Server and model identify the physical
cache owner, matching the first two fields used by the test-time checker. Shape is
empty for the shared conversation prompt and has a stable name for an
intentionally independent rendered prefix. For example, format consistency's
self-contained voice rewrite records `format_consistency:voice_rewrite`, so a
group exchange's next Director call skips that short prefix and compares with the
last conversation call instead. `forced_tool_call` accepts this as
`cache_shape` and passes it to the tracker. Under Swap each speaker's prefix is
its own lane, `swap:<speaker_key>`, carried by `CachedBase.shape`, so a speaker is
compared with its own last call even across exchanges it sat out.

The shape is a semantic discriminator, not a fingerprint of the current message
or tools bytes. Calls in one intended family must remain comparable so an
accidental change still appears in the report. Keying on the model name alone is
also insufficient: dual-model runs the writer and the agent on different servers,
and the two routinely answer to the same name. When a turn spans more than one
lane the report prints a `lanes:` legend and tags each row, so a pass with no
predecessor reads as "first call on its lane" rather than as a broken prefix.

## In short

Keep system prompt and history stable. Put changing direction, lore, and tool
choices at the tail. Extend an existing prompt for Editor and workflow work.
Use provider usage to judge the result, and expect separate lanes when model,
tool rendering, speaker context, or reasoning mode changes.
