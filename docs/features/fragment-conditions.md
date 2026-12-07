# Fragment Conditions

A **Condition gate** decides whether a recast, rewrite or feedback fragment runs on a
reply. It is a short expression over the reply's text, such as
`words > 240` or `count("just") > 3`. The fragment runs only when the expression
is true; an empty condition means it runs every turn.

A condition is exact and costs no model call, unlike the Judge's
[Judge gate](recast-fragments.md#gating) question. Use it for checks with a
yes-or-no answer in the text itself. A recast or rewrite fragment can have
both: the condition is checked first, and the Judge is asked only when it
holds.

The [Length Guard](length-guard.md) is a rewrite fragment with the condition
`words > 240`.

## Use cases

**Length and shape**

| Condition | Runs when |
|---|---|
| `words > 240` | The reply is too long (the Length Guard) |
| `words < 80` | The reply is too short |
| `longest_paragraph > 150` | One paragraph is a wall of text |
| `paragraphs > 4` | There are too many paragraphs |
| `words > 1.5 * prev.words` | Replies keep getting longer |
| `words > 4 * user.words` | A short message got a long reply |
| `dialogue.words < 0.15 * words` | There is too little dialogue |

**Lexical tics**

| Condition | Runs when |
|---|---|
| `count("just") > 3` | One word is overused |
| `count("very", "really", "quite") > 5` | A word family is overused |
| `count("—") > 2` | There are too many em dashes |
| `count("{{char}}") > 6` | The character's name is repeated |
| `matches(r"\b\w+ly\b") > 8` | There are too many adverbs |
| `max_repeat > 4` | Any content word is overused; the value names it |
| `count("?") > 2` | The reply asks too many questions |

**Echoes and pacing**

| Condition | Runs when |
|---|---|
| `prev.echo > 8` | The reply copies a run of 8 words from the previous reply; the value quotes it |
| `prev(5).echo > 8` | The reply copies a run of 8 words from any of the last 5 replies |
| `user.echo > 6` | The reply parrots the user's message |
| `prev(3).ends_with("?") and ends_with("?")` | Four replies in a row end on a question |
| `count("just") + prev(4).count("just") > 8` | A tic is mild in each reply but heavy across them |
| `replies > 10` | The chat is past its opening |
| `replies % 4 == 0` | Every fourth reply |

**Leaks and format**

| Condition | Runs when |
|---|---|
| `matches(r"\p{Han}") > 0` | Chinese characters leak into the reply |
| `matches(r"(?m)^[#-]+ ") > 0` | The reply has Markdown headings or bullets |
| `ends_with("?")` | The reply ends on a question |
| `narration.count("{{user}}") > 0` | The narration names the user's character |
| `contains("\n{{user}}")` | A line starts with the user's character's name |

**Cheaper Judge use.** Set the condition `contains("{{user}}")` and the Judge
question *"Does the reply control {{user}}?"*. The Judge is asked only about
replies that name the user's character.

**Skip on OOC.** `not user.contains("OOC")` skips the fragment when the user's
message is out of character.

## The language

A condition is written in Python expression syntax, but it is not Python: Orb
reads it with its own evaluator, and only the parts below are allowed.

- Numbers, `+ - * / %`, comparisons `< <= > >= == !=` (they chain, as in
  `0 < words < 100`), `and`, `or`, `not` and parentheses.
- The condition, and each side of `and`, `or` and `not`, is a check: a
  comparison, or `contains`, `starts_with` or `ends_with`. A number on its own
  is refused: write `count("just") > 0`, not `count("just")`. A condition that
  reads no metric or function, such as `1 < 2`, is refused too.
- Dividing by zero gives 0, so `words / prev.words > 1.5` does not run the
  fragment before there is a previous reply. `%` by zero gives 0 too.
- Text in quotes is allowed only as a function's argument. In plain quotes,
  `\n` is a line break and `\t` a tab; `\\` and `\"` write a backslash and a
  quote. A pattern with any other backslash goes in `r"..."`, as in
  `matches(r"\bjust\b")`. `count`, `contains`, `starts_with` and `ends_with`
  look for text, not a pattern, so they refuse `r"..."` with a backslash in
  it: write `contains("\n{{user}}")`, not `contains(r"\n{{user}}")`.

### Texts

A bare name reads the reply as it stands when the fragment's turn comes: after
the Output Auditor, the subject fixation edit and every earlier recast or
rewrite fragment. A prefix reads another text:

| Prefix | Text |
|---|---|
| (none) | The reply |
| `prev.` | The previous reply, or empty before the first. In a group chat it is the previous reply, whoever spoke it |
| `prev(n).` | The last n replies, up to 20, read as one text joined by blank lines; fewer before there are n. `prev` is `prev(1)` |
| `user.` | The user's message for this turn |
| `dialogue.` | The quoted parts of the reply; in a reply that does not quote its speech, the parts outside its `*action*` blocks |
| `narration.` | The rest of the reply |

### Metrics

Every text has these:

| Metric | Value |
|---|---|
| `words` | Words, counted as the Compress History preview counts them: each Han or kana character is one word |
| `chars` | Characters, without leading or trailing whitespace |
| `paragraphs` | Paragraphs, split on blank lines |
| `sentences` | Sentences |
| `longest_paragraph` | The longest paragraph's words |
| `max_repeat` | How often the most repeated content word appears (common words such as "the" and "she" do not count, nor do the words of `{{char}}`'s and `{{user}}`'s names; `count("{{char}}")` counts the name) |

Two more read something other than one text:

| Metric | Value |
|---|---|
| `prev.echo`, `user.echo` | The most words in a row the reply shares with the previous reply or the user's message, ignoring case and punctuation; `prev(n).echo` with any of the last n replies. The value quotes the run. Only `prev` and `user` take it |
| `replies` | How many replies come before this one on the chat's branch, the greeting included; in a group chat, every speaker's. It takes no prefix |

### Functions

A function reads the reply, or the text its prefix names, as in
`user.contains("OOC")`.

| Function | Value |
|---|---|
| `count("a", "b", ...)` | How many times the texts appear, ignoring case. A text that starts or ends with a letter or digit matches only whole words there, so `"just"` does not count "justice"; `"—"` counts every dash. A Han or kana character has no word edge, so `"好き"` counts inside a sentence |
| `contains("a", "b", ...)` | Whether any of the texts appears, by the same rule |
| `matches(r"pattern")` | How many times the regular expression matches. Case counts unless the pattern says `(?i)` |
| `starts_with("a", ...)`, `ends_with("a", ...)` | Whether the text, without surrounding whitespace, starts or ends with any of them, ignoring case. They also look past quote marks, `*`, `_` and brackets at the edge, so `ends_with("?")` holds for a reply ending `"Coming?"`, and `ends_with("*")` still sees the asterisk. On `prev(n)` they hold only when each of the n replies does, so they never hold before there are n |

Curly and straight quotes count as the same: `’` and `‘` as `'`, `“` and `”` as `"`, in
every function except `matches`.

### Macros

Macros such as `{{char}}` and `{{user}}` are filled in quoted text after the
condition is read, so a name with quotes in it cannot change the condition.
Inside a pattern a macro matches its text literally.

## `{{condition}}` in a Description

In a fragment's Description, `{{condition}}` becomes the condition and the
values it read this turn:

```text
The draft is too long. It tripped this length check, which fires when a draft runs over the word limit:
words > 240 (words = 312)

Shorten it to that word limit or fewer and use at most 4 paragraphs.
```

The condition says when the fragment runs, not what the reply should become, so
word the Description around it as a check the draft failed.

The limit then lives only in the Condition: changing it changes what the Editor
is told. In a fragment without a condition, `{{condition}}` is empty.

## Limits and errors

A condition is at most 500 characters and reads at most 32 metrics and
functions. All its patterns share 50 ms of matching per check.

The form checks a condition as you type and shows why it cannot run, and it
refuses to save one that cannot. Typing a name suggests the metrics,
functions and texts that fit there; Tab or Enter takes one. A condition
from a character card is stored as written; if it cannot run, or a pattern runs
out of time, the fragment is skipped for that turn and the Inspector record
says why. A broken condition never runs the fragment.

## In the Inspector

Each condition adds a `fragment_condition` entry under **Tool Calls**, before
any `fragment_gate` entry of the same fragment:

```json
{"fragment_id":"length_guard","label":"Length Guard","condition":"words > 240",
 "values":{"words":"312"},"passed":1}
```

`values` lists what the condition read, in the order it read them; `and` and
`or` stop reading once the answer is known. A condition that could not run
adds `error`.

Feedback fragments are checked together before the feedback step, on the
final reply. Fragments whose conditions fail are left out of the step, and the
step is skipped when none is left.
