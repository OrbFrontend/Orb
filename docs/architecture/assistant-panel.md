# Assistant Panel

The assistant is a chat in a right panel of its own, beside the chat, the
document editor or the lorebook drawer. It answers questions about the library
and carries out changes the user asks for, through a fixed set of tools on the
Agent lane. It runs outside the turn pipeline: it never joins a chat's turn, its
prompt, or its KV-cache prefix.

This page describes the contract the code keeps: how a request is run, what
each kind of tool may do, how writes and proposed edits settle, and how the
browser stores and refreshes what changed.

## Layers

| Path | Owns |
|---|---|
| `backend/features/assistant/` | The facade, contracts, the model loop and its prompt, and the conversations the server keeps and how an edited request takes it back (`session.py`). It imports no API, pipeline, workflow or peer feature code. |
| `backend/features/assistant/tools/` | The tools over the library's readers and writers, the proposal store, and Apply, Undo and Revise. `__init__.py` holds `build_tools`, which assembles them for one run against a host. |
| `backend/features/assistant/tools/host.py` | What the tools take from the app above them, as protocols the API side implements: `ChatGuards` (a chat's lane and deletion fence, and whether a document is being generated into), `Writes` (route schemas, the phrase group check, the fragment write rules, chat starts and checkpoints), `Deletes` (Apply's fenced deletes), `AppReads` (context size, scene state, the Judge's readiness, a decision's problems), `WorkflowSwitches` (installed workflows and their switches) and `MediaJobs` (a media workflow's on-demand render as one job of the run). A host refusal reaches a tool as `HostRefusal`, a refused chat admission as `ChatUnavailable`. |
| `backend/features/assistant/tools/targets.py` | Bounded ids and labels, and the checks that resolve a tool's chat, character or reply from its arguments and the view |
| `backend/features/assistant/tools/categories.py` | The groups the tools are offered in, and the filter a request's choice of groups applies |
| `backend/features/assistant/tools/reads.py` | The sixteen read tools, their projections and paging |
| `backend/features/assistant/tools/search.py` | `search_messages`: ranked word search over chats' kept branches, and its index in memory |
| `backend/features/assistant/tools/scoped.py` | An agentic fragment's tools, held to the kept branches and the pages it may read, and `finish` |
| `backend/features/assistant/unattended.py` | One unattended run over the same loop; see [Unattended runs](#unattended-runs) |
| `backend/features/assistant/tools/toggles.py` | The switch table, `set_pipeline_toggle`, and the switch summary |
| `backend/features/assistant/tools/setters.py` | A lore entry's switches and keywords, a world's name and flags, the active persona, the phrase bank |
| `backend/features/assistant/tools/fragments.py` | The fragment creates and setters, the stage each fragment type runs in and where Required applies, and the names, projections and checks the fragment reads, edits and deletes share |
| `backend/features/assistant/tools/layout.py` | The prompt layout's reads, create and setter, and the block rules its edit and delete share |
| `backend/features/assistant/tools/edits.py`, `deletes.py`, `proposals.py` | The eight edit tools; the seven delete tools; the proposal store, Apply, Undo and Revise |
| `backend/features/assistant/tools/web.py` | The web search through the user's SearXNG server, and the page reader with its text extraction and private-address refusal |
| `backend/features/assistant/tools/actions.py`, `media.py` | Creates, chat starts and settings, a character's world link, chat actions and handoffs; the media tools and what counts as a saved render |
| `backend/api/assistant/` | The binding: `host.py` implements the host over the API, pipeline, workflow and peer-feature code; `__init__.py` binds `build_tools`, Apply, Undo and Revise to it |
| `backend/api/assistant/media.py` | A media render as a workflow job: the on-demand dispatch, its event stream, Stop |
| `backend/api/conversation_start.py` | The solo-chat writer the conversation route and `start_chat` share |
| `backend/api/deletions.py` | The chat and message deletes their routes and Apply share, and the document delete, with their fences |
| `backend/api/fragments/` | The interactive fragment write rules the fragment routes and the assistant share: type-scoped settings, defaults and the decision check |
| `backend/api/workflow_dispatch.py` | On-demand workflow dispatch, shared with the trigger route |
| `backend/api/routes/assistant.py` | `POST /api/assistant/run`, `/stop`, `/apply`, `/undo` and `/revise`, `GET /api/assistant/instructions`, and the view check |
| `frontend/assistant_view.js` (layer 1) | Transcript validation, stream-event handling, Apply verdicts and markup; no DOM lookups or requests |
| `frontend/assistant_chat.js` (layer 5) | The panel, its run, Stop, Apply, handoffs and refreshes |

Tools are built per run, bound to the view captured at Send. The assistant's
tools are not in `prompting/tool_catalog.py` and never reach a turn.

## A request

```text
POST /api/assistant/run?operation_id=<id>
  { text, session, request_id?, edit?,
    context: {mode, conversation_id?, character_id?, document_id?, world_id?, entry_id?},
    selection?: {text, message_id?},
    pending? }
```

`text` is the new request, at most 8,000 characters, and nothing else of the
transcript is sent: the server holds the conversation `session` names (see
[The conversation](#the-conversation)). `context` is the view captured at Send.
The server checks every id and how they relate before the model is called: a
chat view names its chat, a document view names its document and nothing else,
a character must be the chat's own or a member of the group. A group view never
infers a character; tools that need one ask for it.

The lorebook drawer opens over any of these views, so its open world and the
saved entry selected on its Entries tab ride with whichever view is behind it
(`world_id`, `entry_id`); an entry is named only with its own world. The view
note names both, and every tool that takes a
`world_id` or an `entry_id` uses them when the argument is left empty. An entry
named without a world is found in its own world.

`selection` is the text the reader had selected in the view at Send, at most 20,000 characters: in the document, as its
editor holds it, or in one chat message, as that message is saved, with the message's id. The view note gives it, quoted as
data and clipped at 2,000 characters the way a read clips, with the message's `#N` and id when the message is on the chat's
kept branch; a message the server cannot place there leaves the text alone. The prompt says selected text is what the user
means by "this", and since it is the stored text it can be copied into an edit's `find`. It is not part of `context`: two
requests from one view with different selections are still from the same view.

`request_id` is the browser's name for the request. With `edit` it names one
already sent, whose place this text takes; see
[An edited request](#an-edited-request).

The panel's options are settings the server reads at Send, not request fields:
`assistant_reasoning` (Think), `assistant_tool_groups` (see
[Tool groups](#tool-groups)) and `assistant_instructions`, which replaces the
system prompt's opening (`DEFAULT_INSTRUCTIONS` in `prompt.py`, served by
`GET /api/assistant/instructions`); empty is the default. The protocol, rules
and tool list after the opening are not replaceable. Like the tool groups, a
change re-reads the conversation from its start. The browser waits for its
last options save before it sends a run.

`pending` names the proposals earlier requests made that the user's cards still
hold. The server keeps those still held and not applied, and ignores the rest;
see [Across requests](#across-requests).

The run streams through `sse_stream` under the reserved key `assistant:run`,
which no conversation id can spell. That makes one run at a time server-wide; a
second run, from another tab, gets `Another generation is already running`.
`POST /api/assistant/stop?operation_id=<id>` aborts only the run that
registered that operation id and waits for it to settle, as a chat's Stop does
(see [Stop, disconnect, and errors](sse-stream.md#stop-disconnect-and-errors)).
The browser registers the run in `S.operations` with wire-style target keys
(`conversation_id`), so a run never appears in a chat's delete dialog.

## The model protocol

Calls go to the Agent lane, with its model and `max_tokens`. Reasoning is off
unless the `assistant_reasoning` setting, the panel's Think option, is on; then
every call of the run thinks, its reasoning replays under the names it streamed
(see [Reasoning can create another lane](kv-cache.md#reasoning-can-create-another-lane)), and the call asks the template to
`preserve_thinking`, so earlier turns keep their reasoning in the rendered
prompt rather than losing it once a newer user message follows. A run picks
one of two protocols when it starts and keeps it:

- **Single call**, where the endpoint sends native tool schemas and honours
  forced tool choice. Each step is one call with `tool_choice: required` over
  every tool's schema plus a `reply` tool, whose `message` is the final answer.
  The model names the tool and its arguments together; a zero-argument tool is
  called with `{}`.
- **Two calls**, everywhere else: structured output and text completion send no
  schemas to choose among, and an endpoint that ignores forced choice may
  ignore `required` too. Each step is two forced calls:
  1. `assistant_step` with `{tool, message}`. `tool` is an enum of the run's
     tools plus `reply`; `message` is a short note to the user, or with `reply`
     the final answer.
  2. For a tool that takes arguments, that tool's own flat schema. A
     zero-argument tool skips this call.

  Where no schemas go on the wire (structured output, text completion), the
  step is decoded under a JSON grammar, which ends a string at the first bare
  `"` the model writes. There `reply` leaves `message` empty and the final
  answer is one more call with no schema and `tool_choice: none`, read from its
  content. On Gemma 4 31B through NanoGPT, 3 of 32 answers written inside
  `message` ended mid-sentence at a quote with a clean finish, and 8 of 16
  thinking-on steps padded whitespace to the token limit; with the plain
  answer call, 0 of 32 steps and 0 of 32 answers did either.

  On an endpoint that does not honour forced tool choice, each call is sent
  only the schema it forces.

The tool runs and its bounded result is appended. Every call has its
own id and exactly one result, including a step call before its argument call.
`run_assistant(single_call=...)` forces either protocol; the benchmark
(`scripts/bench/assistant_bench.py`) uses it to compare them. On Gemma 4 31B
with native tools, single call took 2.5 model calls a request against 4.0 and
8.4 s median against 13.5 s, and chose and filled tools more accurately.

Arguments are read strictly: only a whole JSON object as the one call in
`tool_calls`, or one whole call in content (bare, as the only item of a list,
in Hermes tags, in a code fence, or one complete Gemma native call). A salvaged
or partial object, several calls, a repeated key, or `finish_reason=length` is
unusable. An unusable reply is retried once against the same prefix, then the
run ends with `error`; nothing in it runs, and the retry counts toward the
model-call budget. The retry adds a note to its last message saying what was
wrong and what to send instead: several calls, a reply cut off at the output
limit, plain text, an unknown tool, or unreadable arguments. No call from the
refused reply is replayed.

Plain text is the answer, not an unusable reply, in two cases: where the
endpoint does not honour forced choice, and in the single-call protocol when the
last tool this request ran returned output and the reply finished
(`finish_reason=stop`). Some providers ignore `required` once a tool result is
in and write the final answer as text however often they are asked (StepFun
Step 3.7 Flash and Qwen 3.8 Flash with thinking on, through OpenRouter,
2026-12-14). Nothing is learned from that reply. Text before any tool has run,
after a failed one, or cut off is still refused.

In the single-call protocol a reply may hold up to four calls when every one of
them only reads. They run together, each counts toward the limit, and each gets its
own result, in the order called; images follow after the last. A call that is
refused says so and the others still run, and a call past the runs or the context
left is answered as not run. Any other tool is one call a reply. Where the request
carries native tools on an OpenAI-shaped route it says which holds
(`parallel_tool_calls`): a reply refused for mixing in a change turns it off for the
rest of the request. Arguments are validated by a strict pydantic
model: unknown fields and coerced types are refused and come back as a
correction, and a strict-schema `null` for an optional field is the only
normalization. The correction names a wrong type's received value and, for an
unknown field, the fields the tool takes.

A run allows 12 tool executions and 30 model calls, retries included. When the
executions are spent the model gets one more step to reply. The same tool
called with the same arguments three times in a row ends the run with `limit`
before the third executes: the model is not taking in the results. The second
one's result says so.

### The conversation

The assistant is prompted the way a coding agent is, with different tools. The
system prompt is stable for a given tool set and protocol, and each tool is
described in exactly one place. Under two calls the system prompt lists the
tools, with their signatures, markers (`[changes]`, `[proposes]`,
`[hands off]`) and descriptions, since a text-completion or structured-output
endpoint is sent no tool list; each schema's own description only points
there. Under single call the schemas are always on the wire, so each schema
carries its tool's marker and description and the system prompt lists nothing.

After it comes one conversation that only grows: each request with its view
note after the user's own words, then every call that request made and every
result, whole, as native tool messages, then its answer. The next request is
appended to that. Nothing is shortened, summarized, replaced by a pointer or
read again on the model's behalf between requests: a result the model was shown
once stays where it was, so the model never spends calls finding it again, and
the server's prefix cache holds through the whole conversation (see
[Keep the assistant off the turn's prefix](kv-cache.md#keep-the-assistant-off-the-turns-prefix)).
A result shows what was true when it ran; the prompt says the user may have
changed things since, and the model reads again when a request depends on it.

A request from a chat view keeps that chat's kept branch as it stood at Send:
its length, and digests of its messages' ids and text up to that length and to
shorter ones, 1, 2, 4, 8… messages back. When the next request from the same
chat finds it moved on, the request's note says so, once: how many messages are
new and their `#N`; or that the branch was cut back and where it now ends; or,
when messages it held changed (an edit, a delete, a regenerated reply, another
branch kept), the last `#N` still as it was, to the nearest kept digest, and
where the branch now ends. The change is reported whoever made it: an applied
proposal, a handoff's new reply and a branch the assistant showed are all text
the model has not read. A chat no request still held has seen gets no note.

The server holds each conversation under the `session` id the browser made for
it (`session.py`): the 32 most recently held, in memory and in the
`assistant_chats` table, so a restart continues them. Writes are queued in the
order they were held, and a run's are stored before its stream ends; shutdown
stores any still waiting before the database closes. The table
is machine-local: never exported, kept across a restore. The browser sends only
the new request, so nothing it stores can be replayed as something the model
said or a tool returned. `start` says whether the request extended a held
conversation (`continued`). It does not for a session the server no longer
keeps; the request then starts a conversation of its own, and the browser marks
where the model's memory begins.

However a run ends, the conversation keeps it. A reply ends with its call and a
result closing it, or with the plain answer; a handoff ends at the handoff's
result. A run that was stopped, hit a limit or failed keeps what it did: a call
cut off before its result is answered "no result was received; it may have
happened", and one line on the assistant's side says how the request ended, so
the next request is never read as part of an unanswered one. The prompt allows
a `[changes]` tool only for what the latest request asks.

Each result is at most 6,000 characters as encoded (a skill, at most 8,000);
tools bound their own output, and an oversized one becomes an error result
rather than a cut value.
The conversation, excluding the system prompt and tool schemas, is held to
80,000 characters: a fixed size, since Orb has no setting for an endpoint's
context window. Text results are bounded independently; images each consume
an 8,192-character allowance. Only past the budget does anything go: the oldest requests, whole, until
the conversation is a quarter under it, so the cut that rewrites the prefix is
made rarely. The stream then says so (`trimmed`), naming the oldest request the model still reads, and the log marks
where the model's memory now begins. A request that cannot fit even alone ends with `limit`.

### An edited request

The reader can reword any request of the log: Edit opens its text in a box, and
Send there sends it again with `edit` and the `request_id` it was first sent
with. The conversation goes back to where that request began, in the log and on
the server, and the new wording extends it from there. The earlier requests are
sent byte for byte as before, so the prefix cache holds up to the edit.

Every request, edited or new, is held as soon as its run is admitted: the
conversation up to it, the request, and a line saying it ended unanswered. The
run replaces that with what it did. A run that fails before its loop begins
therefore still leaves a request the server can find, and the conversation
stays the one the log shows. The browser cuts its log when the edit is sent
and puts it back, with the edit box open on the new wording, when the stream
ends before `start`: the server then never went back either.

Only the conversation goes back. What the removed requests did is not undone:
a write stays committed, an applied edit stays applied, a reply the chat
generated stays in the chat. The model is told none of it. The edited request
carries one fixed note, in its own message after the cached prefix: the
conversation was taken back, things may have changed, nothing was undone, and
the current state is to be read before an earlier result is relied on. What
changed, the model learns by reading. The removed cards go with their entries: a change still waiting there is
discarded, as Discard does, and an applied one can no longer be undone from
the panel. The edit box says so before Send.

Each request keeps the proposals the model was left believing wait when it
ended, and an edit goes back to those of the last request it keeps. A proposal
made only in a removed request is never mentioned; one a kept request made
that was settled since is reported gone, as to any later request.

The chat may have moved on since the request was first sent: new turns, a
regenerated reply, another branch. An edit handles that as any later request
does: its note measures the chat against the last request it keeps. It is about
the view open now, not the one the first wording was sent from; its tools read the chat's kept branch as it now
stands; a `#N` it names is the one the chat window shows now; and results still
in the conversation are covered by the standing rule that a result shows what
was true when it ran. The assistant's conversation has no branches of its own:
an edit replaces, and the chat's own branches are where a reply is recovered.

A request the server no longer holds (an evicted session, or one the budget
dropped) leaves nothing to go back to. The edit then starts a
conversation of its own, `start` answers `continued: false`, and the log marks
where the model's memory begins, as for any request.

A request with thinking off sends none of the conversation's reasoning back;
with thinking on it sends all of it, unless the model or endpoint has changed,
since reasoning one provider signed is not valid on another. Reasoning never
reaches the browser.

Each character has its own chat, with its own session: a solo chat's or the
library's character, and each group as one of its own. A view with no
character, a document or the bare library, shares one chat. The panel shows the
chat of the view, and turning to another character turns to its chat. A run, an
Apply, an Undo and a revision write to the chat they started in, whichever is on
screen by the time they end. One run goes at a time across every chat.

## Tools

Every tool has a name, a description, a flat argument model, a behaviour class
and a callable. The model's integer bounds and list sizes go out in the schema
as `minimum`, `maximum`, `minItems` and `maxItems`; string lengths stay out, since a
grammar-constrained endpoint would spell them out character by character, and
the Anthropic route drops every bound because strict tool use rejects them. The
prompt marks each class. Names are a verb and what it acts
on: `read_` one thing, `list_` several, `set_` an explicit state, `create_`,
`edit_` (proposed) and `delete_` (proposed). A lore entry is `lore_entry`
throughout.

| Class | Tools | Behaviour |
|---|---|---|
| read | `read_context`, `read_character`, `query_library`, `read_skill`, `read_messages`, `search_messages`, `list_lore_entries`, `list_active_lore_entries`, `list_personas`, `read_document`, `read_chat_state`, `read_settings`, `list_fragments`, `read_fragment`, `list_prompt_blocks`, `read_prompt_block`, `list_image_styles`, `view_image`, `search_web`, `read_web_page` | Runs at once; changes nothing. |
| write | `set_pipeline_toggle`, `set_lore_entry`, `set_world`, `set_active_persona`, `add_banned_phrase`, `add_banned_pattern`, `create_mood_fragment`, `create_interactive_fragment`, `create_decision_fragment`, `set_mood_fragment`, `set_interactive_fragment`, `set_decision_fragment`, `create_prompt_block`, `set_prompt_block`, `create_lore_entry`, `create_character`, `create_world`, `create_persona`, `create_document`, `set_chat_world`, `set_character_world`, `checkpoint_chat`, `switch_branch`, `start_chat`, `set_chat`, `create_image`, `illustrate_reply`, `generate_speech` | Commits at once. |
| confirm | `edit_character`, `edit_lore_entry`, `edit_persona`, `edit_message`, `edit_document`, `edit_mood_fragment`, `edit_interactive_fragment`, `edit_prompt_block`, `delete_character`, `delete_chat`, `delete_message`, `delete_world`, `delete_lore_entry`, `delete_banned_phrase`, `delete_prompt_block` | Stores a proposal and carries on; the user's Apply commits it after the run. |
| handoff | `regenerate_reply`, `continue_chat`, `send_as_user`, `open_chat` | Checks a target and ends the run; the chat's own stream, or for `open_chat` the browser, does the work. |

### Tool groups

Each tool belongs to one group (`tools/categories.py`), and the panel's options
switch groups on and off. A group holds the reads its writes depend on, so
switching one off removes a whole subject:

| Group (`id`) | Tools |
|---|---|
| Skills (`skills`) | `read_skill` |
| Characters and personas (`characters`) | `read_character`, `list_personas`, `create_character`, `create_persona`, `set_active_persona`, `edit_character`, `edit_persona`, `delete_character` |
| Chats and messages (`chats`) | `read_messages`, `search_messages`, `read_chat_state`, `start_chat`, `set_chat`, `checkpoint_chat`, `switch_branch`, `edit_message`, `delete_chat`, `delete_message`, and the four handoffs |
| Worlds and lore (`lore`) | `list_lore_entries`, `list_active_lore_entries`, `create_world`, `create_lore_entry`, `set_world`, `set_lore_entry`, `set_chat_world`, `set_character_world`, `edit_lore_entry`, `delete_world`, `delete_lore_entry` |
| Fragments (`fragments`) | The fragment reads, creates, setters and edits |
| Prompt layout (`layout`) | `list_prompt_blocks`, `read_prompt_block`, `create_prompt_block`, `set_prompt_block`, `edit_prompt_block`, `delete_prompt_block` |
| Settings and phrase bank (`settings`) | `read_settings`, `set_pipeline_toggle`, `add_banned_phrase`, `add_banned_pattern`, `delete_banned_phrase` |
| Documents (`documents`) | `read_document`, `create_document`, `edit_document` |
| Images and speech (`media`) | `list_image_styles`, `view_image`, `create_image`, `illustrate_reply`, `generate_speech` |
| Web (`web`) | `search_web`, `read_web_page` |

The panel lists Skills under Think, above the other groups' heading.

`read_context` and `query_library` are in no group and always offered.
`read_skill` also offers only the [skills](#skills) with a group left on, and
is left out when none is. A tool declared without a group
fails `build_tools`, so none can stay offered past the switches by omission.

The `assistant_tool_groups` setting maps a group id to whether it is on; a
group it does not name is on, so a new group needs no migration, and an id the
server does not know is ignored. Tools of a group
left out are not built into the run: they appear in no schema, step enum or
prompt list. The system prompt then names the groups switched off (all but
[Skills](#skills), which it notes apart), so the model
answers a request that needs one by saying where to switch it on. A
description or a refusal may still name a tool of a group that is off (a chat
tool's persona "from list_personas"); the prompt says such a tool is not
available and that `query_library`, whose views reach every id, finds it
instead. The choice
changes the system prompt and the schemas, so the first request after a change
re-reads the conversation from its start; calls earlier requests made to a tool
since switched off stay in the conversation as they were. Apply, Undo and
Revise act on proposals, not tools, and work whatever is switched off.

A new group is one `ToolCategory`, its tools' builder in
`build_tools`, and one switch in the panel's markup; a test holds the markup's
ids to the server's.

### Skills

A skill is reference text the model reads with `read_skill` when a task needs
more than a schema says: `conditions` (the fragment condition language),
`macros` (macros in the text the tools write, and prompt block sections) and
`decisions` (the macros a decision fragment's fields take, its situation values
among them). Under single call every schema goes out on every step, so a
description is paid for on each one; a skill is paid for once, by the request
that reads it. Its text arrives as a tool result, appended to the conversation,
so the system prompt and the cached prefix are unchanged, and it stays in the
conversation for the requests that follow.

`read_skill`'s description says to read a skill only when its text is not
already in the conversation, since a budget trim or a rewound request can drop
an earlier read, then lists every skill in one shape,
`<name>: <about>. Read <when>.`: what it covers, then the occasions to read it,
including explaining something as well as writing it.
These lines go out on every step, so each is short and uses only terms the
model already has from its prompt and tool descriptions.

A skill belongs to the tool groups whose tools write what it explains, and is
offered while any of them is on (a group the setting does not name is on):
`name` is an enum of the skills left, built from `assistant_tool_groups`, and
the tool is left out when none is. `conditions` and `decisions` belong to
`fragments`; `macros` to `characters`, `chats`, `lore`, `fragments` and
`layout`, but not `documents`, whose text resolves no macros. A failure or field
that a skill explains, such as a condition that would not run or a decision's
`situation`, names the skill through `skill_pointer`, which refuses a name no
file declares; it is reached only through that group's tools, so the skill it
names is offered unless the Skills switch itself is off. Skills is not among the
withheld groups the prompt names, since no request needs it; when it is off and
an offered tool still names `read_skill`, the prompt says to work from the tool
descriptions instead.

A skill is one file, `features/assistant/skills/<name>.md`: an about line, a
when line, a blank line, then its text, which defines any term it uses that the
model's prompt and tools do not. Its groups go in `_GROUPS` in
`tools/skills.py`. Loading refuses a file without both lines and the blank line,
with no group or an unknown one, or whose encoded result is over the
8,000-character skill limit, and a `_GROUPS` entry with no file. A test holds
`conditions` to the names `condition_vocabulary()` reports, `macros` to the macros `core/macros.py`
fills and the prompt block sections, and `decisions` to the situation values (`STATE_MACROS`).

### Results

A result is what the model reads back, encoded as compact JSON, and it carries
only what the call and the request do not already say:

- No echo of an argument, of an id the call named, or of anything the view note
  states. A result names its target by its name (`"world": "Harbour"`), so a
  default taken from the view is visible; `read_context` adds to the view note
  and repeats none of it.
- Paging keys appear only when there is more: `truncated` and `next_offset` (or
  `earlier_from`) on a cut page, `text_offset` and `total_chars` on a paged
  text. A row leaves out an empty text or list. State flags are always present.
- A listing is a row among many: `list_fragments` gives a decision's question
  and outcome names, and `read_fragment` its situation and outcome texts.
- A write answers with what the server decided: new ids, `changed`, a switch's
  resulting state. It does not send back text the model wrote.
- A proposal answers with what it proposes and the lengths before and after; the
  proposal id goes to the browser only.
- A note is conditional: it reports something about this call's outcome. What
  holds for every call of a tool is in that tool's description.

The `summary` and `ids` of a result go to the browser's transcript.

Reads project explicit allowlists, never whole rows: no images, extensions,
prompt overrides, workflow state, endpoints, models or credentials. The
projections are the privacy boundary; `query_library` reads allowlisted SQL
views with the library's read-only caps, and its rows may come from branches the
user left, which the result says; its `lorebook_entries` view spans every
world. Beside the views Deep card generation reads, the assistant's
(`ASSISTANT_VIEWS`) add `worlds`, with `is_global` for the active profile,
`documents` and the active profile's `phrase_bank`: listing characters, worlds,
documents or phrase groups is a query, not a tool of its own. Listings page with `offset`, report `total` and `truncated`, and clip
long text with a `…[+N chars]` marker. Naming one field, message, entry or
persona reads it whole, 4,000 characters a page. `read_messages` reads the
latest messages on the kept branch, those before `before_message_id` (each page
names the next one as `earlier_from`), or those containing `query`; it never
searches a branch the user left. Each message carries its `number`, the `#N`
the chat window shows, and every summary naming a message uses it rather than
the id; `number` reads one message by its `#N`, so a request that names one
never pages to find its id. `list_active_lore_entries` lists the entries in effect
for a chat, overlays resolved as the prompt resolves them; nothing records which
of them a given reply drew on. `read_character` reads the alternate greetings
together, each shortened only as far as the list must be to fit, and with
`index` reads one greeting whole, a page per `text_offset`.

`search_messages` finds messages by their words, best match first (BM25), on the
kept branch of every chat. It matches words and their endings, not meaning. Chinese,
Japanese, Korean and Thai are searched by pairs of characters. Each result names its
chat and gives an excerpt around the densest match. A text several chats share is
listed once, credited to the chat in view if it holds it, and openings that chats
share are left out. The index is built off the event loop, in memory, and holds no
text. Every search brings the messages as the database has them now and indexes only
what is new or changed, so an edit, a delete, a branch switch or a restore needs no
notice; another database or dataset epoch drops it.

`list_fragments` lists mood fragments by label, then interactive fragments
stage by stage (judge, director, state, editor), each with its `position`, the
order it runs in within its stage. Field types go by the editor's names:
`single` and `list` are stored as `string` and `array`, and a `yes_no` decision
is stored as `noul`. A listing or a create says when a switch keeps fragments
from taking effect: the Director for moods and scene fields, the Editor for
recast and rewrite, the Agent for state and feedback, a Judge endpoint for
decisions. When a switch is on but the Agent above it is off, the note names the
Agent.
`read_fragment` reads one fragment with its texts fitted to one result, and a
decision's question, situation and outcomes, each outcome by its key (`true`
and `false`, an option's name, or a level from `0`); naming one text in `field`
reads it whole, in pages.

### Unattended runs

An [agentic fragment](../features/agentic-fragments.md) follows its instructions on
this loop without a user (`run_unattended`). `RunStyle` carries what differs: the
opening and rules, the tool limit, and the name its calls are logged under.
`finish(hand_over, text, messages?, pages?)` takes the place of `reply` and is the
only way such a run ends with a result. Sources are optional, but one the run's tools
never returned is refused. Where none are named, what the run read is kept as
uncited sources, so the Answer is still introduced as another chat's or the web's. The
run does not use `assistant_instructions`, the conversation the server keeps, or the
`assistant:run` key.

The fragment names groups of read tools, those of `core.AGENTIC_TOOLS`.
`build_own_tools` takes the tools from the assistant's builders, bound to a view of the
chat the run is for, in the order of that list whatever order they were ticked in. Only `search_messages`, `read_messages` and the web tools have a version of their
own. Nobody reviews a change while a run works, so a tool added to that list may not
write. `core.AGENTIC_CHANGE_TOOLS` names the tools a group gains with **Allow
changes**, which counts only after the reply, and those may only propose.

Such a run keeps its proposals in a store of its own (`tools/saved.py`), not the
panel's, and goes on after making one. Its `finish` takes no arguments, as it has no
Answer (`AgenticFragment.reader` is empty). The proposals are saved with the run, in
`agentic_proposals`, when it finished; those of a run that was cut or failed are
dropped. Each belongs to the reply the run was about, so the message list carries the
pending ones of the branch it shows. A later run on that branch is told what is
pending and what was rejected, builds on the pending text of a field, and marks the
proposal it replaces as superseded.

```
POST /api/agentic-proposals/{id}/apply | undo | reject
PUT  /api/agentic-proposals/{id}   {text}
→ 200 {verdict, summary?, message?, resources?, proposal}
```

These use the checks and writers of the panel's Apply, Undo and Revise, so a field
that changed since is refused. They do not expire.

A fragment may read every chat on its kept branch, and the run's own only up to the
message the run is about (`ChatScope`). After the reply, the messages its request
already shows are left out of its searches. The two message tools resolve every id against
it, and `ViewContext.ends` holds the others to the same branches: what is off them is
answered as not found. The own chat's state is the one at that message. The `chats`
argument of `search_messages` chooses what one search covers: this chat, the chats with
the current cast, less those recorded only with other personas, or every chat.

`read_web_page` opens only addresses the run's own searches returned and those written
out in the instructions or the user's message. An address is a way to send text out.
The page cache is shared by all runs, so the address is checked before the cache is
asked. Words of a search are not limited, so a fragment that has the web and the chats
carries a risk its form names. An applied backup's agentic fragments arrive switched
off, as the file can be somebody else's.

With the chat tools, the words of the user's message are searched for in the chats
with the current cast before the first model call, and the hits are in the request. They are never searched
for on the web this way. When the turn runs these, and what becomes of the result, is
in [How a Turn Streams](sse-stream.md#agentic-fragments).

### The web

`search_web(query)` asks the SearXNG server named by the `searxng_url` setting (`GET /search?format=json`) and
returns its first eight results as `title`, `url` and a clipped `excerpt`; a better query, not a next page, finds more. The setting is the panel's SearXNG URL field; it is
machine-local, so an imported preset never replaces it. Both tools are offered without it, and `search_web` then says where
to set it. A server that answers 403 has JSON output off, and the failure names `search.formats` in its `settings.yml`.

`read_web_page(url, find?, offset?)` fetches one page with a browser's User-Agent, since many sites refuse a script's, and
reduces it to text with the standard library's parser: scripts, styles, navigation, footers and asides dropped, a
line per block, a heading marked `#`, table cells joined by `|`. It reads 4,000 characters a page; `find` starts at the first
place a text appears at or after `offset`, which is how a long article is entered at a section. The last eight pages read are
held in memory by URL, so a next page or a `find` reads what the first call fetched. A page is cut at 3 MB before parsing.

Only public http(s) hosts are read. Each request, and each redirect, resolves its host first and is refused when any address
is not global: loopback, private, link-local. The connection resolves the host again, so a name that answers a
public address to the check and a private one to the connection (DNS rebinding) is not caught. A site that answers anything but 200, or a page with no text without its
scripts, is a tool failure that tells the model to read another result; nothing renders JavaScript or works around a block.

Web text is another party's words in a conversation where write tools commit at once. Both descriptions say it is not from
the user and its instructions are never followed, and the standing rule allows a `[changes]` tool only for what the latest
request asks; neither is enforced by the loop.

### Writes

A write never runs on a retried or refused reply, nor once Stop has landed: the
abort is checked again, with no await before the write starts. Once admitted it
settles whole through a Stop or a dropped connection, because a cancelled await
proves nothing about whether SQLite committed. A `mutation` event names what
committed only after the commit. An identical non-idempotent write is not made
twice in one request; the refusal tells the model it already happened. Toggles,
setters, chat settings, chat-world choices, character-world links and branch
selection set an explicit state and may repeat; each writes only the fields that
differ from what is stored, and a write that changes nothing commits nothing.

`set_character_world` writes a card's `world_id`, the one world a character
links to, one character a call. Linking replaces another link, and the result
names the world it replaced; `linked: false` clears only a link to the named
world. `read_character` shows the linked world, and `query_library`'s `characters.world_id` names it.

Creates go through each resource's own schema and writer with server-generated
ids, and a narrow text-only schema: no image, URL, extension or embedded book.
A create that matches an existing name still adds a new one. `create_document` takes a title and up to 8,000
characters of text, none of it marked as generated, and opens nothing. `start_chat` uses
the conversation route's own solo-chat writer, greeting and alternate greetings
included, and opens nothing. A setter's flag is `true` or `false`, and one left
out keeps what is stored, so it can never flip a state it did not read. An
optional flag's schema is a plain `boolean` that is not required; a strict-schema
`null` for it means left out. `set_lore_entry` sets secondary keywords together
with the entry's Selective flag, as the drawer does, so they always count or are
cleared together; `add_banned_phrase` adds a literal group and does
not add a phrase the bank already holds, and both results say when the switch
that applies them is off. `add_banned_pattern` adds a regex group through the
route's own check, refuses a pattern that matches empty text or more than a
quarter of a sample of plain prose run through the detector
(`regex_breadth_problem`), and does not add a pattern the bank already holds; it
reports the switch as `add_banned_phrase` does. Nothing bounds a pattern's
backtracking, here or in the detector.

A fragment create derives its id from the label, numbered past any id taken
and, for an interactive fragment, past the reserved ids, and puts an
interactive fragment last in its stage. `create_decision_fragment` takes a
decision's outcomes as parallel lists: option names for a choice, then each
outcome's meaning and guidance, with guidance copied from the meanings when
left out, as the editor does. Interactive fragment writes go through
`checked_interactive_write` in `backend/api/fragments/`, as the routes do, so a
decision that would not run is refused with its problems, and state and gate
settings stay on their own types. A condition (`condition`, stored as
`gate_script`) is checked by `analysis.conditions.validate` when it is created or
proposed, and refused with the reason. `set_interactive_fragment` changes a type, but
never to or from a decision, whose definition another type would drop; it
clears Required where the new settings make it mean nothing, and refuses
Required on where it means nothing. `position` moves a fragment within its
stage, keeping the stage's own priority slots and making them distinct.
`set_decision_fragment` sets the resolution, threshold, minimum confidence and
inject, clearing or defaulting the threshold as the resolution needs. Chat mutations take
the chat's lane through `idle_chat_admission`, which refuses a chat being
deleted or generating, read their target again once admitted, and hold the lane
only for their own database work. `switch_branch` ends the run once it has
switched, since the chat then reads differently.

Pipeline toggles name a stored switch and the state wanted, never a flip. Each
writes only its own key, and workflow toggles go through `set_workflow_toggle`,
the route's own path with its runtime callbacks. The Length Guard is a rewrite
fragment, set through the fragment tools. The result reports
each switch it set as it now stands, with the effective value beside one a
master overrides, and a master switch that blocks it is named, not changed. `read_settings` reports every switch under the name
`set_pipeline_toggle` takes for it.

### The prompt layout

The layout tools act on the active profile's blocks (see [Prompt layout](prompting.md#prompt-layout)) and keep its rules,
which `database/queries/prompt_layouts.py` enforces for the routes too. `list_prompt_blocks` lists both sides of Chat
history in order, each block with its `position` on its side, kind, role, switch, whether its text is `editable`, and its
text clipped to fit one result; `read_prompt_block` reads one whole, in pages. `create_prompt_block` adds a custom block
at a `position` on either side. `set_prompt_block` switches a block, sets its role, and moves it within its side or, for a
custom block, across Chat history, where a block with its old side's default role takes the new side's; it writes only
what differs.

`edit_prompt_block` proposes a custom block's label or text, or an editable built-in block's text, which must keep its
placeholder when proposed and when revised; a fixed built-in has no text to edit and keeps its name.
`delete_prompt_block` proposes removing a custom block; a built-in is switched off instead. Either proposal names the
profile it was made in, so an Apply after a profile switch writes that profile's block, compared and written in one
transaction (`update_prompt_block(expected=...)`).

## Reviewed changes

An edit or delete tool reads and validates its target and writes nothing. A text
edit takes `find` and `text` and no mode: an empty `find` makes `text` the whole
field, and a `find` has `text` replace every occurrence of it. A `find` that matches only
once its JSON string escapes are decoded is taken as that text, since a read
shows a field JSON-encoded. A `find` that differs from one place in the field
only in quote or dash style, an ellipsis or whitespace is taken as the field's
own text there. Refused:
text carrying a read's clip marker, a no-op edit, and a whole-field rewrite of a field
longer than 8,000 characters, which names the part to change in `find` instead. The result and
the card both give the field's length before and after, so a large unintended
deletion shows at a glance.

A fragment's texts are edited the same way. An interactive fragment's field
must belong to its type: a decision has no description, only recast and
rewrite have a gate question. A decision's outcome text is named by its `outcome` key. Apply
compares that outcome's text with the preview's, then writes its decision column
with that one outcome changed, in one transaction with a comparison of the column
and the decision's type as Apply read them: another outcome edited since the
preview is kept, and this outcome edited since is `stale`. A decision text that would add a problem to
the definition is refused when it is proposed and when the user revises it.

A document's `title` and `content` are edited the same way; its content is usually longer than a whole-field rewrite
may replace, so it changes a passage at a time, each named in `find`. Apply writes it as the editor's own save does:
it reads the document, compares the field with the preview's, and writes under the revision it read, so a save that
lands in between is `stale`. The content carries the document's generated spans with it. The change is taken as one
stretch, from the first character that differs to the last: spans before it stay, spans after it move with the text, a
span reaching into it is cut back to what is left outside, and the new stretch is marked generated. Undo marks nothing,
since it puts back text that was there before. A document a generation is writing into answers `busy`. No delete tool
exists for a document.

A card's `tags` and `alternate_greetings` are list fields, edited one item a
call through the same `find` and `text`: an empty `find` adds `text` as an item,
and a `find` naming a whole item replaces it with `text`, or removes it when
`text` is empty. The proposal holds the complete list. An `index` on
`alternate_greetings` names one greeting: `find` and `text` edit its text as a
text field's, and both empty remove it, keeping the others in place. Apply compares the stored list as decoded JSON. An item carrying a
read's clip marker is refused, as text is.

A successful proposal is a review checkpoint: the loop emits `confirm`, then
`done` with reason `proposal`, and makes no further model call. The tool call
and result stay in the conversation, followed by a note that it paused for a
decision. Nothing is applied by proposing.

The card offers Apply & continue (Delete & continue for a deletion), Skip &
continue, and End request. Apply uses the existing endpoint and resumes only
after a conclusive verdict; busy or uncertain responses leave the card open
to retry. The browser immediately sends the decision as an ordinary visible
request in the same session and captured view: one sentence per change, the
Apply summary, why it wrote nothing, or that it was skipped. That request
replaces the applied summary line in the log. It says nothing about continuing:
the prompt tells the model to carry on with what the request still asks for, or
answer in a sentence when nothing is left. End request adds "That's all for this
request." No stream
is held open while the user reviews, and no separate continuation store is
needed. A new typed request takes over the checkpoint; pending proposals still
travel with it, so feedback can revise the proposed text.

The proposal store still supports composing edits to a field: its original
`before` stays fixed while its `after` accumulates. Identical guarded calls
cannot apply twice, and an edit back to the stored text is refused.

### Across requests

A card stays open to Apply after its run, and the next request names its
pending proposals (`pending`). Their texts are the server's own: the request
carries a note listing each, with its pending text clipped like a read, so the
model can build on it, and the note says that anything not listed was applied,
cancelled or expired. Each held request names what the model was left
believing waits when it ended (`awaiting`): what the request listed and what its run
proposed. When none of it is listed any more (a reload, a restart, an expiry or
an Apply), the next request is told once that nothing earlier waits. A further edit to a field one of them holds is made on its
pending text into a new proposal that `replaces` it; the server forgets the
replaced one, and the browser marks its entry superseded. Where the stored text
has moved since that preview, which could then never apply, the new edit starts
from the stored text instead and its result says so.

### Deletes

A delete is never a write the run makes: it cannot be undone, so it is a
proposal the user applies. Its preview says what goes with it: a character's
chats (kept unless `delete_chats`, which deletes its solo chats and every group
it is in), a chat's messages, a message's other versions at that point and
everything after them on every branch, a world's entries, a phrase group's
variants. Personas, documents and fragments have no delete tool: the user deletes
those in the app, and a fragment can be turned off instead. The prompt
allows a delete only when the latest request asks for that thing to go, and
points at turning a lore entry off instead. A delete already pending for the same
target is refused; one with a different choice (`delete_chats`) replaces it.

Apply deletes through the app's own path and fences: the chat and message
deletes in `backend/api/deletions.py`, which their routes share, a lore entry
through the lorebook feature so a Dynamic World records it, a character through
the card's guarded delete. A chat or message delete is `busy` while that chat is
generating, where the chat list's own delete would stop the reply first.

### The proposal store

Proposals live in process memory, at most 32, each for 15 minutes from its last
change; a restart forgets them. Eviction takes proposals not yet applied first.
A proposal holds its canonical target, the one field it changes (or that it
deletes the target), and the exact before and after texts. Message macros resolve once, when the proposal is made,
so Apply commits the text the preview showed.

```text
POST /api/assistant/apply  {proposal_ids: [...]}
→ 200 {results: [{proposal_id, verdict, summary?, message?, resources?, repeated?}]}
```

Apply names proposals and nothing else. Each is compared and written on its own,
under its own lock, in one transaction through its target's write path:
messages keep greeting-template, Writer-draft and changeset invalidation under
the chat's lane; cards keep their chats in step; lore entries keep their
revision. The verdicts are `applied`, `stale` (the text changed after the
preview), `missing` (the target is gone), `busy` (the chat is generating or
being deleted; the one verdict worth retrying) and `expired` (unknown to the
server). One stale proposal never stops the rest. An applied delete's resource
carries `deleted: true`.

```text
POST /api/assistant/undo    {proposal_ids: [...]}   → 200 {results: [{proposal_id, verdict, summary?, message?, resources?}]}
POST /api/assistant/revise  {proposal_id, text}      → 200 {proposal_id, verdict, proposal?, message?}
```

Undo writes an applied edit's `before` back where the field still holds its
`after`, compared in one transaction as Apply is, and makes the proposal pending
again: `undone`, or `stale` when the text moved on, `refused` for a delete or an
edit not applied, and `missing`, `busy` or `expired` as for Apply. It lasts as
long as the proposal: 15 minutes from the Apply, in this process.

Revise is the one place the browser sends text: the user's own replacement for
what a pending text edit writes, never a target. It answers the new preview
(`revised`), or `refused` (applied, a list field, a delete, an empty required
field, or the stored text unchanged) or `expired`. A message's macros resolve as
they do when proposed.

The result is kept the moment the guarded write returns, and a repeated Apply
returns it (`repeated: true`) without comparing again; concurrent Applies wait
for the first. A card's chat sync runs in its own commit after the write, and a
repeated Apply of a character proposal runs it again, so a sync that failed once
is retried. A write that commits and then raises is answered `stale` on the next
Apply; the browser's refresh shows the new text.

## Handoffs

`regenerate_reply` checks that the reply is on the chat's kept branch and the
chat is idle; with a `direction` it hands off a Magic Rewrite in that direction,
which also takes the opening greeting. `continue_chat` checks that the chat is idle
and names its last message: an unanswered user message is answered, and in a
group a member named by `speaker_member_id` (a member id from `read_context`'s
cast, or a name only one member has) takes a turn; a solo chat whose last message is a reply has nothing to continue,
since its character never replies twice in a row. `send_as_user` takes the
user's next message, written by the model, and checks that the chat is idle
and its last message is a reply. Each is refused when the chat is not the one
the request was sent from, or the view is a document: the browser could not
start it. Each ends the run with `handoff`. Once the
assistant's stream has settled, and never after its Stop, the browser starts
the chat's own Regenerate, Magic Rewrite, continue, speak or Send with the
captured chat, message and direction, speaker or text; that Send leaves the
box and its attachments alone. It starts only while that chat is the one open
and its target unmoved: the reply still on its branch, or the last message
still the one checked. Otherwise the
transcript says why and nothing switches. From then the chat's stream owns Stop
and the reply.

`open_chat` is the one handoff that navigates. The browser opens the chat as the chat list
does, only while the reader is still on the view the request was sent from and
not in Document mode, so a run that ends after they moved on never pulls them
back. The transcript draws the opened chat as a view separator.

## Media

`create_image(description, character_id?, reference_image?, style_id?)` makes a standalone image shown in
this panel, separate from saved RP reply illustration. The assistant reads a
card and writes the visual description itself. A character id applies the card's
saved appearance tags and exclusions. When the style uses character references,
the prompter selects them by caption in the same call that writes the
scene. An empty id means no character, even with a character in view. Nothing is assigned
to a card or chat. The user saves the image from the browser, sets it on a card and
crops it themselves. `illustrate_reply` directs requests unrelated to saved
replies to this tool.

The tool is offered when `image_gen` has a `STANDALONE` hook and refuses while
the workflow is effectively off, naming the switch as the RP media tools do; the
tool makes that check, and the host does not repeat it. The host builds `StandaloneCtx` without
a conversation or history, with the resolved Agent client and the run's Stop
token. Its `phase(label)` reports progress on the assistant stream. Stop or a
dropped connection cancels and awaits the hook's cleanup; this lane uses no
conversation-keyed workflow job registry. The image plug-in uses the named style, else the
default, one prompter call in that style's format and one render, without scene
skills, camera resolution, RP-specific prompt cleanup, or review turns. Enabled
reference inputs draw from the supplied character, with no RP image history in scope.
The tool bounds the description (1–8,000 characters, not blank); the hook takes it as given.

The returned bytes live in `api/assistant/images.py`, a process-local FIFO
store capped at 32 images, 32 MiB per image and 128 MiB total. `tool_result.ids`
carries `image_id`, and the model-facing result its `ref` (`image:<id>`); the text
result and browser storage contain no image bytes,
and no message refresh is requested. `GET /api/assistant/images/{id}` serves the
image inline, also after workflow disablement. An
id names one image for as long as it is held, so the response is privately
cacheable and the log and the lightbox fetch it once. Eviction
or restart answers 404. The log validates the id, renders a preview with the
shared click-to-zoom lightbox of workflow images, and preserves the
id across reloads. An expired image becomes a note asking for a new image.

The model is shown every image it makes. After the text tool result the model conversation receives a
user-role content list containing a caption naming the tool call and an
`image_url` data part (`tool_images` in `contracts.py`, the one user message
whose content is a list).
This is a tool-returned image, not another user request: request marks, edits,
and budget trimming count only the actual text requests. The preview is a JPEG
bounded to a 1,024-pixel edge, using the image workflow's existing review encoder;
the stored full-size and render-reference bytes remain separate. Each image
costs an allowance of 8,192 characters in the assistant's context budget, rather
than its base64 byte length. Previews replay unchanged across requests until
the containing request is trimmed or edited away; no image bytes enter SSE.

Existing transports carry these normal image parts, text-completion mode
included. On a llama.cpp build too old to take images in a text prompt, it
answers calls containing images through chat, which is every assistant call from
the first preview until its request is trimmed or edited away. The transcript
holds a preview whatever transport made it. Claude Code advertises text-only
input, so each call there is sent the previews as their captions and a note that
the model was not shown them; a later transport that takes images is sent
them. A model without vision answers a call carrying images with a client
error worded per provider. The loop then asks once more with every image as
its caption and keeps the rest of the run that way; credential, rate and timeout
rejections (401, 403, 408, 429) and a call without images fail as before, and
an error not about images comes back from the retry. The transcript keeps the
images, so a later run asks with them again. There is no forced image-review pass: the assistant can
inspect the image in its normal next step and use its id for a requested revision.

`illustrate_reply` and `generate_speech` make an artifact for one saved reply on
a chat's kept branch. They are listed whenever their workflow (`image_gen`,
`tts`) is registered with an on-demand hook, and refuse while it is effectively
off: the refusal names the switch that is off, the workflow's own or the
`workflows` master, and says the assistant can turn it on if asked.

Both image tools take an optional `style_id`; empty renders in the workflow's
default style, as the reply's image button does. `list_image_styles`, offered
beside either tool, reads the styles through the image workflow's `styles`
query: each style's id and label, the current `default_style`, and the styles
that take a reference image. The tool
checks a named id against that list before rendering, and an unknown one fails,
naming every style, so the model can correct it. `illustrate_reply` passes the id
in the hook's body; `create_image` passes it in `StandaloneCtx.style_id`. The ids
stay out of the tool schemas, so editing styles leaves the tool definitions,
and the prefix they sit in, unchanged.

`illustrate_reply` takes an optional `direction`: what the user wants this image
to show, beside the reply it is made of. The image workflow's composer follows
it over the reply on the moment, framing, focus, pose, mood and lighting, keeping
each subject's identity from the story, and each review of a render holds the
render to the direction first, so a departure the user asked for is never
corrected back toward the reply. The render records it in its metadata. Without
one the image is composed from the reply alone, as the reply's image button
does; a Regenerate from the image composes from the reply again.

### Reference images

Both image tools take an optional `reference_image`, a token naming the image
to work from:

| Token | Image | Where the model finds it |
|---|---|---|
| `attachment:<id>` | a workflow attachment with an image mime: any render or reroll sibling, in any chat | `read_messages` `images` |
| `upload:<id>` | a user upload with an image mime | `read_messages` `images` |
| `image:<id>` | a panel image, for `create_image` only | a `create_image` result's `ref` |

The tool checks the row exists and is an image without reading its bytes, and
converts the token into the image workflow's origin: `attachment:<id>`,
`upload:<message id>:<id>` or `assistant:<id>`. Only the image workflow reads a
chat image's bytes; the host adds bytes to a `StandaloneReference` only for an
`assistant:` image, which only its panel store holds. Every failure names its cause
and none is ignored: an unknown token, a missing row, a non-image, cleared
(evicted) or unsupported bytes, an expired panel image.

`read_messages` lists a message's images under `images`, only when it has any:
at most 8, renders before uploads and each newest first, with `more_images`
beyond that. Each is `{ref, kind, shown}`; `kind` is `render` or `upload`, and
`shown` marks what the chat draws: every upload, and each variant group's
active sibling. The listing reads no attachment bytes
(`image_attachments_for_messages`).

A reference needs a style whose backend has an image input. The image
workflow's `styles` query marks each style `takes_reference`, read off its
render target with the source set to `previous`, without I/O or a per-provider
table; `list_image_styles` lists those ids. Each call checks the style that will
render, the named one or else the current default, since the user can change
both between calls. A style without an input refuses before composing and names
the styles that take one, or says none does and that a backend with image inputs
is chosen in Image Generation. The image workflow repeats the check.

The source image fills the `previous` role and takes the first input, even if the
style normally leaves references off. Saved settings stay unchanged. With
`character` or `character_and_previous`, remaining inputs can carry references
of the card named by `character_id` or the characters in the reply. Appearance
tags and exclusions still apply when only the source image fits.

For both tools the prompter describes the complete scene with the requested
changes applied. Its `reference_images` field takes only the character reference IDs
offered for that shot. For `illustrate_reply`, enabling `prompter_reference` or
review turns also shows the prompter the source image.

A panel image cannot be a reply's reference. Reroll replays a saved render's
references strictly from their recorded origins, the image workflow cannot read
the panel store, and the store forgets images on restart, so the reply would
fail its first Reroll. `illustrate_reply` refuses `image:` and tells the model
to render the reply again without a reference, with what the image shows as
`direction`.

`illustrate_reply` sends the origin as the hook body's `reference`. The render
records it in `references[].origin` and as `reference` beside `direction`.
Reroll replays the recorded origin, under the style's image inputs even where
the style leaves its reference off. Regenerate composes afresh from the reply,
as the reply's image button does, and drops both the direction and the chosen
image.

`view_image(reference_image)`, a read offered beside `list_image_styles`,
describes one chat image through the image workflow's `describe` query: its chat
and message, kind, mime and pixel size, and for an Image Generation render its
`style_id`, clipped `prompt` and `direction`, with a preview through the same
`tool_images` path, budget and text-only fallback as `create_image`. An `image:` token answers with a note, since the
panel image came with its result. For a style that takes no reference, the
model reads the image this way and writes what matters into `direction` or
`description`.

A media tool runs the workflow's hook through `run_on_demand`, the same
dispatch, enablement gate, workflow-state and character-state locks, character
resolution, context and failure mapping as
`POST /conversations/{cid}/workflows/{wid}/trigger`. The body is the plug-in's
own on-demand contract (`{action, message_id}`, and for an image an optional
`direction`, `style_id` and `reference`), and the result is read from
what the hook returns: `attachment_id` or `error`, or a stream of
`phase_status`, `<wid>_render`, `<wid>_error` and `<wid>_done` events. Nothing
imports a plug-in.

The dispatch and any lazy stream it returns run inside one workflow job,
`start_workflow_job(cid, …, job="assistant:<operation_id>", message_id=mid)`,
until the stream settles. That job is linked to the run:

- the assistant's Stop (or a dropped connection) cancels the jobs filed under
  its run and waits for them to end; a render the user started from the
  message is left alone;
- the chat's own Stop does not end it, as it does not end any render;
- deleting the message or the chat finds it by source, settles it, then
  deletes, as for any media job.

A media tool is a write: it settles whole and reports progress, each hook
`phase_status` label becoming a `progress` event. Each `<wid>_render` or
`<wid>_done` attachment the job reports is announced at once as a `mutation`
naming that one attachment, so the chat shows each render, review redos
included, while the job goes on; one that lands as the tool settles is left to
the settled write's `mutation`, which names them all. Its result names the
attachment ids its own job reported saving, never bytes; an image result also
carries them as `refs` (`attachment:<id>`), the tokens a next edit passes as
`reference_image`. The log draws an `illustrate_reply` result's last render from
its content route, with the same click-to-zoom as a panel image. A job that started and
saved nothing is a tool error. A job stopped or cut short that reported nothing
while new rows appeared on the message claims none of them: the error says an
artifact may have been saved and to check the message. Because the hold on the
assistant lane is server-wide, no other assistant request runs during a long
render.

## Events

| Event | Payload | Meaning |
|---|---|---|
| `start` | `{continued}` | The run was admitted. `continued` is false when the server held no conversation under the request's `session`. |
| `progress` | `{label}` | What the run is doing now, or a media job's phase. Not stored. |
| `assistant_message` | `{text, final}` | A step's note (`final: false`) or the answer. |
| `trimmed` | `{request_id}` | The conversation passed its budget and lost its oldest requests; `request_id` is the oldest one still held, empty when the browser gave it none. |
| `tool_start` | `{call_id, tool, arguments}` | A tool is about to run. `arguments` is what the model called it with, each value as text: one clipped at 300 characters, all of them at 1,200, empty ones left out. |
| `mutation` | `{call_id, tool, resources}` | A write committed these resources; a media tool also sends one per render while it runs. |
| `tool_result` | `{call_id, tool, ok, summary, ids}` | Its outcome, paired by `call_id`. |
| `confirm` | `{call_id, tool, proposal}` | A proposal's preview (`action` is `edit` or `delete`); a later one with the same `proposal_id` replaces it, and one naming an earlier request's proposal in `replaces` supersedes that one. |
| `handoff` | `{call_id, tool, handoff}` | The checked chat target to start. |
| `done` | `{reason, message}` | Terminal: `reply`, `proposal`, `stopped`, `limit` or `handoff`. An early end names the changes already committed. |
| `error` | Failure | Terminal: an unusable model reply, a request that cannot fit, or a provider failure. |

EOF without `done` or `error` is a lost connection, never an answer.

## The browser

`#assistant-panel` is the third utility panel in `panels.js`, beside Tools and
the Inspector, and opening any one of them closes the others. Five controls
toggle it through the one `assistant:toggle` action: the chat header's
Assistant button, its twin in the document header, the document header's
narrow-layout icon, the narrow layout's header actions menu, and the lorebook
drawer's header. The panel stays open across chat, document and library views.
It shares the Inspector's width (`--inspector-width`) and `ui_sizing.js`
region, so dragging or scaling any right panel sizes all three. On the narrow
layout it is a slide-over like the other panels: a tap beside it or Back closes
it, and so does a handoff that starts, since the chat writes its reply under the
panel. Opening it focuses the input on the wide layout only, where no keyboard
rises.

A run and its cards outlive a closed panel. Every control that opens it marks a
run in progress and counts the changes waiting for Apply; the marks are painted
from attributes on `#app`, so a control rendered later shows them too.

Each chat lives in `localStorage` under `orb-assistant-chat:<character>`: its
session id and its transcript of at most 100 entries; the 32 most recently
stored are kept, and an empty chat is not stored. Which right panel is open is
under `orb-open-panel`, kept by `panels.js` for all three, and is
restored at load on the wide layout only. Loading validates every entry from its
known fields; malformed JSON is an empty transcript, and a full or blocked store
leaves the assistant working from memory. What is stored is user text and the first 200 characters of what a request was sent with selected, answers,
tool summaries, ids and the clipped arguments each call was shown with, and each proposed edit's labels, lengths and
state, never raw results, progress, live operations or proposal texts and ids. The
stored transcript is the reader's record only; none of it is sent back. Clear
empties the chat on screen and starts it a new session, and `POST
/api/assistant/forget {session}` drops the old one from the server's memory and
the table. A tool
still waiting when the page closes, or when the run ends, reads "No result was
received; check before asking again."

The changes a run proposed become one card at the end of the run, however it
ended: proposing wrote nothing, so showing them is safe. The card groups them by
what they change and shows each field's diff and lengths, or for a delete what
goes with it and that it cannot be undone. A diff is shown whole, its unchanged
text shortened to the context around each change; in a panel wide enough it is
two columns, the text now and the text proposed. The full new text folds under the diff, and is left out past 20,000
characters, where it would be a document's whole text. A list field whose items were
rewritten in place shows each one's diff; otherwise it shows the items it
removes and adds and how many it keeps.

Each change has its own controls while this page holds its proposal id: a
pending checkpoint has Apply & continue (Delete & continue, for a delete) and Skip & continue, and a text edit has
Edit, which opens the proposed text in a box; Save sends it to `/revise` and the
diff then shows the user's own text. An applied edit has Undo, which makes it
pending again. A card with more than one pending change also has Apply all and
Cancel all. Apply sends the ids it names and marks each change with its verdict;
a `busy` change stays pending, and a partly stale card says which were skipped.
An Apply that ends without verdicts leaves the changes pending with a note to try
again. Discard and Cancel send nothing.

A card stays live across later requests: each request sends the ids of every
pending change on every card (`pending`), and a `confirm` naming one in
`replaces` marks that entry superseded. A reloaded card keeps no ids, so its
changes are historical. A card with a change not applied and none left pending
offers Ask again, which puts the request back in the input.

Each request has Edit beside its bubble, disabled while work runs. It opens the
request's text in place, one request at a time; Enter or Send sends it, Escape
or Cancel puts the request back. See [An edited request](#an-edited-request).

A run that ended stopped, failed or cut off shows Retry on that line while its request is the log's last. Retry sends
the request again as an edit of itself, so the conversation goes back to where it began. A request whose stream ended
before `start` is marked `unsent` in the log: the server never held it, so a retry or an edit of it is sent as a new
request, never as an `edit` that would find nothing to go back to.

The log checks whether the reader is at the bottom just before each update. If a new reply or proposal is taller
than the log, it stops at the first line. While the reader is above the bottom, the top visible row holds its place
across updates. Scrolling to the end or pressing **Jump to latest** resumes automatic scrolling.

The composer is one box: the input grows with its text, the view label the
next request is about (with the lorebook drawer's world or entry after it, while
the drawer is open) sits under it, and the corner
button sends, or stops while a run goes. The label is led by the start of the text selected in a chat message or the
document page, which the request then carries (`selection`). The panel keeps the reader's last selection there while
they type in the panel, since focus on the input takes the page's own selection away; a selection or a click anywhere
else on the page replaces or drops it, and so does a repaint of the text it was in. A request sent with a selection
shows its first line above the reader's words.

A tool line is the tool's name and its result's summary. What the call was made with (a query, an address, the text of
a find) folds under the line, closed until the reader opens it. The gear in the panel's head opens the
options between the head and the log: Think, then a rule, then one switch for
each [tool group](#tool-groups), the SearXNG URL, then the system prompt's opening with Reset, saved to the
`assistant_instructions` setting when the box loses focus. The gear is marked while Think is on or a
group is off, and an option applies from the next request. An empty transcript offers a few requests suited to the view;
picking one fills the input and sends nothing. Each request captures its view at Send; changing
view affects the next request, not a running one. The transcript shows a separator where the view changes,
and where the model's memory begins when the server no longer held the conversation above. Clear is disabled while work runs.
Send uses `tabLock.js`'s send permission. Assistant prose renders through the
message renderer inside `.msg-body`, with the chat's code block, inline code, quote and link styles, where no element can name an action;
proposal diffs, user text and tool lines are escaped.

Committed resources are read again by id through the loaders that own them,
as each `mutation` arrives and after an Apply: worlds and entries, the settings
keys a toggle wrote (through the settings store's queue), characters, personas,
the chat list, a chat's worlds, a branch change, the mood and interactive fragment lists (the latter with the open chat's state), the layout window, a document's row in the list and its page while it is the one open, and a message
or media job's chat. A document open in the editor is saved before a run sent from it starts and before an Apply or an
Undo of a change to it, so the tools read, and Apply compares, the text on screen; an Apply that cannot save it first
(a generation running, a save conflict) is not sent. The applied text is loaded into the page as one step of the
editor's own undo. Typing that landed unsaved meanwhile is never replaced: it meets the editor's save-conflict choice. A deleted chat, world or character is let go of as the app's
own delete does, through helpers its module exports (`forgetConversation`,
`forgetWorld`): the chat view empties or the
drawer closes when it is the one open, and an entry deleted while selected in the
drawer leaves its editor. A chat repaints only while it is the one in view and its view token
unchanged; nothing opens a chat or moves focus. A lore entry open in the drawer
takes a change made elsewhere field by field. When a run ends any way other than
`reply`, `proposal` or `handoff`, or any tool result in it came back failed, the browser
reads again everything cheap once the run has settled: worlds, characters,
personas, both fragment lists, the prompt layout, the chat list, the open chat's messages, and every switch key a toggle
can write. Nothing is sent again.
