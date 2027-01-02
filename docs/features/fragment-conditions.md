# Fragment Conditions

A **Condition gate** decides whether a recast, rewrite or feedback fragment runs on a
reply. It is a short expression over the chat's messages, such as
`ai(0).words > 240` or `ai(0).count("just") > 3`. The fragment runs only when the
expression is true; an empty condition means it runs every turn.

A condition is exact and costs no model call, unlike the Judge's
[Judge gate](recast-fragments.md#gating) question. Use it for checks with a
yes-or-no answer in the text itself. A recast or rewrite fragment can have
both: the condition is checked first, and the Judge is asked only when it
holds.

The [Length Guard](length-guard.md) is a rewrite fragment with the condition
`ai(0).words > 240`.

Orb checks an [agentic fragment's](agentic-fragments.md) **Condition gate** when the
fragment would run. With **Run** set to **Before the Writer**, you can reference your
latest message (`user(0)`) and earlier replies (`ai(1)` and further back). The
current reply (`ai(0)`) is available only with **After the reply**.

## Use cases

**Length and shape**

| Condition | Runs when |
|---|---|
| `ai(0).words > 240` | The reply is too long (the Length Guard) |
| `ai(0).words < 80` | The reply is too short |
| `max(ai(0).each_paragraph.words) > 150` | One paragraph is a wall of text |
| `ai(0).paragraphs > 4` | There are too many paragraphs |
| `ai(0).words > 1.5 * ai(1).words` | Replies keep getting longer |
| `ai(0).words > 4 * user(0).words` | A short message got a long reply |
| `ai(0).dialogue.words < 0.15 * ai(0).words` | There is too little dialogue |
| `any(ai(0).each_paragraph.dialogue.words > 0.8 * ai(0).each_paragraph.words)` | A paragraph is almost all dialogue |
| `min(ai(0).each_sentence.words) < 3` | A sentence is a fragment of one or two words |

**Lexical tics**

| Condition | Runs when |
|---|---|
| `ai(0).count("just") > 3` | One word is overused |
| `ai(0).count("very", "really", "quite") > 5` | A word family is overused |
| `ai(0, 4).count("just") > 8` | A word is mild in each reply but heavy across the last five |
| `ai(0).count("—") > 2` | There are too many em dashes |
| `ai(0).count("{{char}}") > 6` | The character's name is repeated |
| `ai(0).count_pattern(r"\b\w+ly\b") > 8` | There are too many adverbs |
| `ai(0).max_repeat > 4` | Any content word is overused; the value names it |
| `ai(0).count("?") > 2` | The reply asks too many questions |
| `count(ai(0).each_paragraph.starts_with("She", "{{char}}")) > 2` | Too many paragraphs start the same way |

**Echoes and pacing**

| Condition | Runs when |
|---|---|
| `ai(1).echo > 8` | The reply shares more than 8 words in a row with the previous reply |
| `ai(1, 5).echo > 8` | The reply shares more than 8 words in a row with any of the previous five replies |
| `user(0).echo > 6` | The reply parrots the user's message |
| `user(0).dialogue.echo > 4` | The reply repeats the user's spoken lines back |
| `all(ai(0, 3).each_message.ends_with("?"))` | Four replies in a row end on a question |
| `any(ai(0).each_paragraph.first_words(3) in ai(1, 5).each_paragraph.first_words(3))` | A paragraph opens with the same three words as a paragraph of one of the previous five replies |
| `ai(0).first_words(3) in ai(1, 5).each_message.first_words(3)` | The reply opens like one of the previous five |
| `count(ai(1, 5).each_message.echo > 8) > 1` | The reply copies runs of words from more than one of the previous five replies |
| `replies > 10` | The chat is past its opening |
| `replies % 4 == 0` | The number of earlier replies is divisible by four (including zero) |

**Leaks and format**

| Condition | Runs when |
|---|---|
| `ai(0).count_pattern(r"\p{Han}") > 0` | Chinese characters leak into the reply |
| `ai(0).count_pattern(r"(?m)^[#-]+ ") > 0` | The reply has Markdown headings or bullets |
| `ai(0).narration.count("{{user}}") > 0` | The narration names the user's character |
| `ai(0).contains("\n{{user}}")` | A line starts with the user's character's name |

**Cheaper Judge use.** Set the condition `ai(0).contains("{{user}}")` and the Judge
question *"Does the reply control {{user}}?"*. The Judge is asked only about
replies that name the user's character.

**Skip on OOC.** `not user(0).contains("OOC")` skips the fragment when the user's
message is out of character; `not user(0, 2).contains("OOC")` skips it for
two turns after one.

## The language

A condition is written in Python expression syntax, but it is not Python: Orb
reads it with its own evaluator, and only the parts below are allowed.

- Numbers, `+ - * / %`, comparisons `< <= > >= == !=` (they chain, as in
  `0 < ai(0).words < 100`), `in` and `not in` (see [Lists](#lists)), `and`,
  `or`, `not` and parentheses.
- The condition, and each side of `and`, `or` and `not`, is a check: a
  comparison, `contains`, `starts_with`, `ends_with`, `any(...)` or
  `all(...)`. A number on its own
  is refused: write `ai(0).count("just") > 0`, not `ai(0).count("just")`. A
  check is not a number either, so it cannot be compared or added: write
  `ai(0).contains("just")`, not `ai(0).contains("just") > 0`; to count, use
  `count`. `True` and `False` are not part of the language. A condition that
  reads no metric or function, such as `1 < 2`, is refused too.
- Dividing by zero gives 0, so `ai(0).words / ai(1).words > 1.5` does not run
  the fragment before there is a previous reply. `%` by zero gives 0 too.
- Text in quotes is allowed only as a function's argument. In plain quotes,
  `\n` is a line break and `\t` a tab; `\\` and `\"` write a backslash and a
  quote. A pattern with any other backslash goes in `r"..."`, as in
  `count_pattern(r"\bjust\b")`. `count`, `contains`, `starts_with` and `ends_with`
  look for text, not a pattern, so they refuse `r"..."` with a backslash in
  it: write `contains("\n{{user}}")`, not `contains(r"\n{{user}}")`.

### Messages

Every read names its messages the same way, then what it measures:
`speaker(depth).metric`, `speaker(depth).function(...)`, or either after a part,
as in `user(0).dialogue.words`. A list read splits the messages first, as in
`ai(0).each_paragraph.dialogue.words`; see [Lists](#lists).

| Name | Messages |
|---|---|
| `ai(d)` | The reply `d` back: `ai(0)` is the reply being checked, as it stands when the fragment's turn comes (after the Output Auditor, the subject fixation edit and every earlier recast or rewrite fragment); `ai(1)` is the reply before it. In a group chat every speaker's replies count |
| `user(d)` | The user's message `d` back: `user(0)` is the newest, normally this turn's; `user(1)` is the one before it |
| `ai(a, b)`, `user(a, b)` | Depths `a` through `b`, read as one text joined by blank lines, as in `ai(1, 5)`. What reads a start or an end reads one message: see `.each_message` under [Lists](#lists) |

Depths run from 0 to 20. A message that is not there yet reads as empty, and a
range early in the chat holds the messages there are.

A part narrows any of them:

| Part | Text |
|---|---|
| `.dialogue` | The quoted parts; in a message that does not quote its speech, the parts outside its `*action*` blocks |
| `.narration` | The rest |

### Metrics

Every message, range and part has these:

| Metric | Value |
|---|---|
| `words` | Words, counted as the Compress History preview counts them: each Han or kana character is one word |
| `chars` | Characters after trimming outer whitespace. A range includes the two newline characters between consecutive nonempty texts |
| `paragraphs` | Paragraphs, split on blank lines |
| `sentences` | Sentences |
| `max_repeat` | How often the most repeated content word appears (common words such as "the" and "she" do not count, nor do the words of `{{char}}`'s and `{{user}}`'s names; `count("{{char}}")` counts the name) |

Two more compare or count rather than measure:

| Metric | Value |
|---|---|
| `echo` | The most words in a row the reply, `ai(0)`, shares with the messages named, ignoring case and punctuation, as in `ai(1).echo`; over a range, with any one of them. The value quotes the run. A part narrows only the messages named: `user(0).dialogue.echo` compares the whole reply with the user's spoken lines. It does not read `ai(0)` itself, so a range for it starts at `ai(1)` |
| `replies` | How many replies come before this one on the chat's branch, the greeting included; in a group chat, every speaker's. It names no message and is written on its own |

### Functions

A function reads the messages it is called on, as in `user(0).contains("OOC")`.

| Function | Value |
|---|---|
| `count("a", "b", ...)` | How many times the texts appear, ignoring case. A text that starts or ends with a letter or digit matches only whole words there, so `"just"` does not count "justice"; `"—"` counts every dash. A Han or kana character has no word edge, so `"好き"` counts inside a sentence |
| `contains("a", "b", ...)` | Whether any of the texts appears, by the same rule |
| `count_pattern(r"pattern")` | How many times the regular expression matches. Case counts unless the pattern says `(?i)` |
| `starts_with("a", ...)`, `ends_with("a", ...)` | Whether the text, without surrounding whitespace, starts or ends with any of them, ignoring case. Like `count`, they match whole words at a letter or digit, so `starts_with("She")` does not hold for "Shelly". They also look past quote marks, `*`, `_` and brackets at the edge, so `ends_with("?")` holds for a reply ending `"Coming?"`, and `ends_with("*")` still sees the asterisk. They read one message or list item: a range has no single start or end, so check each of its messages, as `all(ai(0, 3).each_message.ends_with("?"))` checks for four replies in a row ending in a question mark |
| `first_words(n)`, `last_words(n)` | The first or last `n` words (1 to 50) of one message or list item, ignoring case and punctuation, as `echo` reads them. They are compared only with each other, by `==`, `!=` or `in`, and only with the same `n`. A text with fewer than `n` words has none: it equals nothing and is in nothing, so two one-word paragraphs such as "Yes." never match. A range has no single opening: look among its messages', as in `ai(0).first_words(3) in ai(1, 5).each_message.first_words(3)` |

Curly and straight quotes count as the same: `’` and `‘` as `'`, `“` and `”` as `"`, in
every function except `count_pattern`.

### Lists

A list works like a column in a spreadsheet. `.each_paragraph` after the
messages turns one read into one value per paragraph, as
`ai(0).each_paragraph.words` gives the word count of every paragraph of the
reply. A list cannot stand on its own: wrap it in one of the functions below,
which turn the column back into one answer, as `COUNTIF` or `MAX` would.

| Unit | One item for each |
|---|---|
| `.each_message` | Message the depths ask for: `ai(1, 5).each_message` is always five items, and a reply not there yet is an empty one |
| `.each_paragraph` | Paragraph of every message named |
| `.each_sentence` | Sentence of every message named |

A part comes after the unit, as in `ai(0).each_sentence.dialogue.words`: each
sentence's share of the message's dialogue, so a quote that runs across two
sentences counts in both. Every metric and function works on an item, and
`ai(1, 5).each_message.echo` compares the reply with each of the five.

| Function | Answer |
|---|---|
| `any(check)` | Whether the check holds for at least one item |
| `all(check)` | Whether it holds for every item |
| `count(check)` | How many items it holds for; `count(ai(0).each_sentence)` counts the items |
| `max(number)`, `min(number)`, `sum(number)` | The largest, smallest or total of a number read from each item |

Over no items, `any` and `all` are false and the rest are 0. So
`all(ai(0, 3).each_message.ends_with("?"))` does not hold before there are four
replies.

Inside these functions an item's value can be combined with single values, as
in `any(ai(0).each_paragraph.words > 0.5 * ai(0).words)`. Reads of the same list
(same speaker, depths and unit, any part) go along it together, row by row:
`any(ai(0).each_paragraph.dialogue.words < 0.1 * ai(0).each_paragraph.words)`
compares each paragraph's dialogue with that same paragraph. A function goes over
one list: reading `ai(1).each_paragraph` inside an `any` over
`ai(0).each_paragraph` is refused, except with `in`.

`in` looks for an item's opening or closing words among a whole list, as a
lookup would. `ai(0).first_words(3) in ai(1, 5).each_message.first_words(3)`
holds when the reply opens like one of the previous five. On the left can be
one value, or the list the surrounding function goes over:
`any(ai(0).each_paragraph.first_words(3) in ai(1, 5).each_paragraph.first_words(3))`.
When both sides are the same list, each item is compared with the others, so
`any(ai(0).each_paragraph.first_words(3) in ai(0).each_paragraph.first_words(3))`
holds when two paragraphs of the reply open alike. One function cannot go inside
another.

### Macros

Macros such as `{{char}}` and `{{user}}` are filled in quoted text after the
condition is read, so a name with quotes in it cannot change the condition.
Inside a pattern a macro matches its text literally.

## `{{condition}}` in a Description

In a fragment's Description, `{{condition}}` becomes the condition in plain
English, with the values it read this turn beside what they measure. It calls
`ai(0)` the draft, or the reply in a feedback fragment, as the Editor's request
around it does:

```text
The length check triggered because the draft has more than 240 words (found 312).

Shorten it to that word limit or fewer and use at most 4 paragraphs.
```

`ai(1).words > 1.5 * ai(0).words` reads `the word count for the previous reply (250)
is more than 1.5 times the word count for the draft (160)`. The values for `echo`
and `max_repeat` quote the matching text. For example, an echo might show
`(found 8, "the rain kept falling on the old roof")`. A list function names the
item its answer rests on, with a short quote: the first item that held for `any`,
the first that failed for `all`, the one with the value for `max` and `min`.
`any(ai(0).each_paragraph.words > 150)` reads `a paragraph of the draft has more
than 150 words (found: paragraph 2, 183, "she looks up at the …")`.
`max(ai(0).each_paragraph.words) > 150` reads `the longest paragraph in the draft
has more than 150 words (paragraph 2 has 183)`. Only values
the condition read appear in the description.

The condition says when the fragment runs, not what the reply should become, so
word the Description around it as a check the draft failed.

The limit then lives only in the Condition: changing it changes what the Editor
is told. In a fragment without a condition, `{{condition}}` is empty. A
[strict](recast-fragments.md#strict) recast or rewrite fragment reads the
condition again after each edit, so each retry is told the values its last edit
left.

## Limits and errors

All of a condition's patterns share 500 ms of matching per check.

The form checks a condition as you type. It shows the condition in plain
English, as in *Runs when this reply has more than 240 words.*, or why it
cannot run, and it refuses to save one that cannot. Typing a name suggests the speakers,
list functions, units, parts, metrics and functions that fit there; Tab or Enter takes one. A condition
from a character card is stored as written; if it cannot run, or a pattern runs
out of time, the fragment is skipped for that turn and the Inspector record
says why. A broken condition never runs the fragment.

## In the Inspector

Each condition adds a `fragment_condition` entry under **Tool Calls**, before
any `fragment_gate` entry of the same fragment:

```json
{"fragment_id":"length_guard","label":"Length Guard","condition":"ai(0).words > 240",
 "values":{"ai(0).words":"312"},"passed":1}
```

`values` lists what the condition read, in the order it read them; `and` and
`or` stop reading once the answer is known. A list function is one value,
with the item it rests on, such as
`"any(ai(0).each_paragraph.words > 150)": "true (paragraph 2, 183, \"she looks up at the …\")"`;
the items' own reads are not listed. A condition that could not run adds `error`.
A strict fragment's re-checks add an entry each, marked with their `attempt`.

Feedback fragments are checked together before the feedback step, on the
final reply. Fragments whose conditions fail are left out of the step, and the
step is skipped when none is left.
