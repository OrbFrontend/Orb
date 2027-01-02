The condition language of recast, rewrite, feedback and agentic fragments: syntax, what it can measure in the chat's messages, quoting, and {{condition}} in a fragment's description
before writing or fixing a condition, or when explaining what makes a recast, rewrite, feedback or agentic fragment run or skip

A condition is an exact check on the chat's text that costs no model call. Only recast, rewrite, feedback and agentic fragments have one. The fragment runs only when it is true; an empty condition runs every turn. It is checked before any gate_question, so the Judge is asked only when it holds. A condition that cannot run, or whose patterns run past their shared 500 ms, never runs the fragment.

A fragment is checked only while enabled, with the Agent switch on and the post_writer switch too (list_fragments notes when one is off), and not resting from cooldown_turns. What a condition read on a past turn is only in the Inspector's Tool Calls, as a fragment_condition entry with the values read, whether it passed, and any error.

An agentic fragment in the director stage is checked before the reply is written, so its condition cannot read ai(0) or use echo: start at user(0) and ai(1). It needs the pre_writer switch. One in the editor stage runs on the finished reply, reads ai(0) like the others and needs post_writer. {{condition}} does not work in its description, and the Inspector lists a skip under Agentic fragments.

Syntax: Python expression syntax, but only numbers, + - * / %, < <= > >= == != (they chain: 0 < ai(0).words < 100), in, not in, and, or, not, and parentheses. The condition, and each side of and, or and not, must be a check (a comparison, contains, starts_with, ends_with, any or all): ai(0).count("just") > 0, not ai(0).count("just"). A check is not a number: write ai(0).contains("just"), never ai(0).contains("just") > 0; there is no True or False. A condition that reads nothing is refused. x / 0 and x % 0 give 0. Quoted text is only a function's argument.

Every read names its messages, then a metric or function, as ai(0).words or user(0).contains("...").
- ai(d): the reply d back. ai(0) is the reply being checked, as it stands at the fragment's turn, after the Editor's earlier edits (a feedback fragment reads the final reply); ai(1) the one before. Every group speaker's replies count.
- user(d): the user's message d back; user(0) is the newest, normally this turn's; user(1) the one before.
- ai(a, b), user(a, b): depths a through b (0 to 20, nearer first) as one text, oldest first: ai(0, 4).count("just") counts across five replies.
A message not there yet reads as empty. A part narrows any of them: .dialogue is the quoted parts (without quotes, the parts outside *action* blocks), .narration the rest: user(0).dialogue.words.

Metrics: words (each Han or kana character is one), chars (trimmed), paragraphs (split on blank lines), sentences, max_repeat (uses of the most repeated content word, which its value names; not words like "the" or "she", nor {{char}}'s and {{user}}'s names). echo: the most words in a row ai(0) shares with the messages named (any one, over a range), ignoring case and punctuation; its value quotes the run. It cannot name ai(0) itself (ai(1, 5).echo), and a part narrows only the messages named. replies: how many replies precede this one on the branch, the greeting and every group speaker included; written on its own.

Functions:
- count("a", ...): how often the texts appear (up to 16), ignoring case. A text that starts or ends with a letter or digit matches only whole words there ("just" skips "justice"; "—" counts every dash); a Han or kana character has no word edge, so "好き" counts inside a sentence.
- contains("a", ...): whether any appears, by the same rule.
- count_pattern(r"pattern"): how often a regex matches; case counts unless it begins with (?i). \p{Han} works.
- starts_with("a", ...), ends_with("a", ...): whether the trimmed text starts or ends with any of them, ignoring case and looking past quote marks, *, _ and brackets; like count, a text matches whole words at a letter or digit, so "She" does not start "Shelly". They read one message or item, never a range: all(ai(0, 3).each_message.ends_with("?")) checks four replies in a row.
- first_words(n), last_words(n): the first or last n words (1 to 50) of one message or list item as echo reads them (not of a range: ai(1, 5).each_message.first_words(3)), compared only with each other (same n) by ==, != or in. A text with fewer than n words has none and matches nothing, so "Yes." never matches "Yes.".
count, contains, starts_with and ends_with read curly quotes as straight ones; count_pattern does not.

Lists, like a spreadsheet column: .each_message, .each_paragraph or .each_sentence (once, before any part) gives one value per item: ai(0).each_sentence.dialogue.words is each sentence's share of the dialogue. each_message is one item per depth asked, empty when not there yet. A list is valid only inside an aggregate: any(check), all(check), count(check), count(list) (its items), max(number), min(number), sum(number). Over no items they give false or 0, so all(ai(0, 3).each_message.ends_with("?")) is false before four replies. Inside, items combine with single values, and reads of the same list pair item by item, whatever their part: any(ai(0).each_paragraph.dialogue.words < 0.1 * ai(0).each_paragraph.words). A second list is refused, except after in; aggregates do not nest. X in LIST looks for first_words or last_words among a list's: ai(0).first_words(3) in ai(1, 5).each_message.first_words(3); over its own list, an item is compared only with the others. The value of any, all, max and min names the item it rests on.

Quoting: plain quotes take \n, \t, \\, \" and \'. A pattern with any other backslash goes in r"...": count_pattern(r"\bjust\b"). The other functions look for text and refuse r"..." with a backslash: contains("\n{{user}}"). Macros such as {{char}} are filled after parsing, so quotes in a name are safe; in a pattern a macro matches literally.

{{condition}}: in the fragment's description it becomes the condition in plain English with the values read this turn; empty without a condition. It says when the fragment runs, so word the description as a check the reply failed: "The reply tripped this check: {{condition}} Shorten it." Keep the number only in the condition.

Examples, goal then condition:
- Too long: ai(0).words > 240
- Replies keep growing: ai(0).words > 1.5 * ai(1).words
- Too little dialogue: ai(0).dialogue.words < 0.15 * ai(0).words
- A word is mild in each reply but heavy across five: ai(0, 4).count("just") > 8
- Copies a recent reply: ai(1, 5).echo > 8
- Parrots the user: user(0).echo > 6
- Every fourth reply, once the chat is underway: replies > 8 and replies % 4 == 0
- The narration names the user's character: ai(0).narration.count("{{user}}") > 0
- Four replies in a row end on a question: all(ai(0, 3).each_message.ends_with("?"))
- A wall of text: max(ai(0).each_paragraph.words) > 150
- A paragraph opens like one in the last five replies: any(ai(0).each_paragraph.first_words(3) in ai(1, 5).each_paragraph.first_words(3))
- Ends on a question unless the user went out of character lately: ai(0).ends_with("?") and not user(0, 2).contains("OOC")
- Ask the Judge "Does the reply control {{user}}?" only when it names them: ai(0).contains("{{user}}")
