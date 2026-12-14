# Recast Fragments

A recast fragment is an Editor instruction that edits every generated
chat reply. It is useful for narrowly scoped touch-up passes and enforcing
the Director's will if the Writer missed something.

Create or edit an Interactive Fragment and choose **recast (edits
reply)** as its Field Type. The **Injection Label** becomes the Editor task
heading, and **Description** is the instruction the Editor follows.

The feature is active whenever the Agent, the **Post-Writer Fragments**
toggle in the Workflows panel, and at least one recast or rewrite fragment are enabled. It
does not depend on the Output Auditor.
Card-embedded fragments use the same fields and behavior.

## Pipeline placement

For each conversation reply, Orb runs recast fragments:

1. after the Writer, any Output Auditor edits, and the subject fixation edit
   (with the Output Auditor's **Run after Fragments** on, those two run after
   the recast and rewrite fragments instead);
2. once per enabled fragment, in `sort_order`, interleaved with any
   [rewrite fragments](rewrite-fragments.md);
3. before Feedback and all secondary workflows.

Each fragment receives the Writer request and the current evolving draft. Its
edits therefore compose with earlier fragments. The recast text is the
retained `writer_draft`; a selected secondary workflow can still change the
visible reply afterward.

A fragment's condition and gate, when it has them, are checked just before that
fragment runs; see [Gating](#gating).

A fragment with a **Cooldown** rests for that many turns after it changed the
draft; a turn where its edits changed nothing does not start it. In a group
chat the cooldown counts exchanges: every reply in an exchange reads the
cooldowns the exchange started with, so the fragment may run once per speaker.

### Merged calls

The Editor card's **Individual fragment processing** box, on by default, gives
each fragment its own call as above. Turned off, the Editor makes at most two
calls: one rewrite call carrying every rewrite fragment, then one recast call
carrying every recast fragment, each fragment under its own heading in
`sort_order`. The rewrite goes first because recast patches match exact text.
Mixed sort orders between the two kinds are not kept.

A merged call checks each fragment's condition and Judge gate on the same draft,
before the call, and carries only the fragments they let through; when none
pass, no call is made. After the edit, a merged call's strict fragments are
checked again as [below](#strict), and the retry carries only those still
triggering. A merged edit cannot be split by fragment, so when it changes the
draft every fragment it carried starts its cooldown. The call shows as one
*Rewrite fragments (combined)* or *Recast fragments (combined)* timing, and a
failed call skips all of its fragments.

This placement applies to the shared conversation pipeline: send, continue,
regenerate, fork-edit, Magic Rewrite, and every generated group-chat reply.
Document Mode is unchanged.

## Exact-match safety

The Editor returns the built-in `editor_find_replace` tool:

```json
{"patches":[{"find":"exact current text","replace":"replacement text"}]}
```

The keys sort in the order they are written, so a chat template that renders tool
parameters alphabetically still shows `find` before `replace`.

Patches are applied sequentially to the evolving draft. A patch runs only when
`find` is a non-empty string with exactly one case-sensitive match in the
current draft and `replace` is a string different from it. Empty replacements
delete the uniquely matched span and repair the seam it leaves: stranded
whitespace, emptied `**` or `""` pairs, a marker taken from a pair that keeps
other text, orphaned punctuation, a sentence end cut with its last clause, and
the capital of a word that now opens the sentence. Malformed, missing,
ambiguous, empty, and no-op patches are skipped while other valid patches still
apply. Orb does not retry a fragment unless it is [strict](#strict).

The tool schema is frozen into the per-turn tool list whenever the Agent is on,
so defining or toggling a fragment never rewrites it. In the built-in order it
follows `editor_rewrite` and precedes `give_feedback`, preserving the
Writer/Agent cache lanes.

## Gating

A fragment can have two checks. Its **Condition gate** is checked first: an exact
expression over the reply's text, such as `ai(0).words > 240`, that costs no model
call; see [Fragment Conditions](fragment-conditions.md). When it does not hold
the fragment is skipped and the Judge is not asked. A condition that cannot run
skips the fragment too.

A fragment can also have a **Judge gate** question, such as *"Do more than two
distinct actions happen in the reply?"*. Before the fragment runs, Orb asks the
**Judge** that question about the current draft. A yes runs the fragment; a no
skips it without an Editor call, so the draft and the cached prefix are
untouched. An empty question means the fragment runs every turn.

Gating needs a Judge endpoint in **Endpoints → Judge**, the same one decision
fragments use.

**What the Judge sees.** Who the user plays, the user's message, the draft, and
as many earlier replies as the fragment's **History** asks for (0 to 10,
default 0):

```text
The user plays <persona name>.

Previous reply:
<an earlier assistant reply, one block per History reply>

Current request:
<the user's message for this turn>

Reply:
<the draft as it stands>
```

With History at 0 the Judge sees nothing of the chat before this turn, so it
can only answer questions about the reply itself. Raise History when the answer
depends on what came before, such as whether a character could know something.
Start at 1 and go higher if the gate misses things that happened further back.
Earlier user messages are not included.

The draft is the evolving one: after Output Auditor and subject fixation edits
(unless they run after fragments) and after every earlier recast fragment. Each gate is judged on its own draft,
one at a time. In a group chat, every generated reply
has its own gates.

The question is sent as a yes/no (`noul`) question with fixed criteria: *"The
answer to the question is yes based on the reply."* and its no counterpart. The
gate text gets the same macros as the Description: `{{user}}`, `{{char}}`,
`{{cast}}`, `{{description}}` and `{{personality}}` are filled in, and inline
macros such as `{{roll}}` are not. The persona line is left out while the
persona is still named "User". It lets a question that names the user, such as
*"Does the reply speak for {{user}}?"*, recognize them in a reply that calls
them "you".

**Cutoff.** A probability of 0.5 or more is yes, so exactly 0.5 runs the
fragment. The cutoff is not configurable.

**Fail-open.** Anything that keeps the Judge from answering runs the fragment,
as if it had no gate:

| Reason | When |
|---|---|
| `not_configured` | No Judge endpoint or model is set |
| `oversized_input` | The previous replies, request and draft together are over 16 KiB, or the question plus criteria is over 8 KiB (UTF-8 bytes) |
| `budget_exhausted` | The turn's gates have used up their Judge-wait budget |
| `timeout` | The Judge did not answer within the remaining budget |
| `transport_failure` | The Judge could not be reached or returned an error |
| `invalid_answer` | The Judge's answer was missing or unusable |

The authoring form caps a question at 4,000 characters. Card-embedded questions
skip that cap, so the byte limits above are checked when the gate runs; an
oversized question is never truncated.

**Budget.** All gates in one recast step share six seconds of Judge
waiting. Editor calls do not count against it. Once the budget is spent, the
remaining gated fragments run without asking.

**Stop.** Stopping the turn cancels a pending gate request. Edits made before
the Stop are kept, and no later fragment, Feedback, or workflow starts.

**Skip.** Skip (Esc), on the status strip above the composer, cuts only the
fragment call that is running, with its gate and strict retries: it changes
nothing, and the next fragment still runs. Shift+click or Shift+Esc skips the
rest of the Editor instead.

### Strict

Each gate has its own **Strict** box. A strict gate does not let the draft
through while it still triggers: after each edit Orb checks it again, on the
edited draft, and the Editor edits again while every strict gate still holds.
A Judge gate that is not strict is asked only before the first edit. The
condition costs nothing to check, so every retry checks it, strict or not: a
draft it no longer holds on would not run the fragment, so that ends the
retries too. Its Strict box makes it drive the retries itself. With both gates
strict, the retries stop as soon as either one stops triggering.

For example, with the condition `ai(0).contains("{{user}}")` and a strict
Judge gate asking whether the reply controls {{user}}, an edit that drops
{{user}} from the draft ends the retries without asking the Judge again.

Each retry's Description gets a fresh `{{condition}}`, so the Editor sees the
values its last edit left, such as *the draft has more than 300 words (found
342)*.

An edit that leaves the draft unchanged, because the model declined or none of
its patches applied, is tried again without checking the gates again: the
answers would be the same.

A Strict box on an empty gate does nothing. The retries stop:

- when a strict gate or the condition no longer triggers, which is the
  normal end;
- after 3 retries (4 edits in all), keeping the last one and adding a
  `fragment_strict` entry (`"reason":"edit_limit"`) to the Inspector, so a
  model that cannot meet the gate does not edit forever;
- when the Judge cannot answer a strict re-check (any fail-open reason above),
  since there is no verdict to act on, unless a strict condition still
  triggers, which keeps the retries going;
- when an edit call fails, or on Stop.

A strict fragment's Judge re-checks share their own six-second allowance and
do not spend the step's budget, so a strict fragment cannot leave the later
fragments' gates without one, and a slow Judge adds at most six seconds to it.
Re-check entries in the Inspector carry `"attempt"`, 2 for the first re-check;
a lenient Judge gate adds no entry after the first. The fragment's cooldown
starts once, on its first change.

### In the Inspector

Each gate adds a `fragment_gate` entry under **Tool Calls**, before its
fragment's `editor_find_replace` call when that runs:

```json
{"fragment_id":"trim","label":"Trim","question":"Do more than two distinct actions happen in the reply?",
 "fired":0,"reason":"condition_not_met","probability":0.08}
```

`fired` is 1 when the fragment ran. A Judge verdict has reason
`condition_met` or `condition_not_met` and carries its `probability`. A gate
with History lists how many replies it sent as `previous_replies`. Any other
reason is a fail-open from the table above and has no probability; an
`oversized_input` entry also lists the byte sizes and limits.

### Wording check

The fixed criteria were chosen by asking the configured Judge
(`typesafe/jev-1.13`) *"Do more than two distinct physical actions happen in the
reply?"* about fixed drafts, twice each:

| Draft | Bare "Yes." / "No." | Fixed criteria above |
|---|---|---|
| One action ("Mara sat down at the corner table.") | 0.08 | 0.08–0.10 |
| One action, request asking for many | 0.07–0.08 | 0.04 |
| Two actions, no speech | 0.11 | 0.09 |
| Two actions plus speech | 0.48–0.50 | 0.36–0.46 |
| Five actions (two drafts) | 0.97–0.98 | 0.97–0.98 |

Both wordings put the clear cases on the right side of 0.5, and the request did
not sway the verdict. The bare wording put the borderline two-action draft on
the cutoff (0.50 fires); the fixed criteria kept a clear margin. A one-action
draft that also has speech and a glance scored 0.54–0.59 under both wordings.
Questions about counts should name what counts, such as "physical actions, not
speech".
