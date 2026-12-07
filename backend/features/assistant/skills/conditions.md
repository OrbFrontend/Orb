The condition language of recast, rewrite and feedback fragments: syntax, what it can measure in the chat's messages, quoting, and {{condition}} in a fragment's description
before writing or fixing a condition, or when explaining what makes a recast, rewrite or feedback fragment run or skip

A condition is an exact check on a reply's text that costs no model call. Only recast, rewrite and feedback fragments have one. The fragment runs only when it is true; an empty condition runs every turn. It is checked before any gate_question, so the Judge is asked only when it holds. A condition that cannot run never runs the fragment, nor does one whose patterns run out of time: every pattern in it shares 50 ms per check.

A fragment is checked at all only while it is enabled, the Agent switch is on (list_fragments notes when it is off), and it is not resting from cooldown_turns after it last fired. These tools cannot see what a condition read on a past turn: the Inspector's Tool Calls show it as a fragment_condition entry, with the values read, whether it passed, and any error.

Syntax: Python expression syntax, but only numbers, + - * / %, < <= > >= == != (they chain: 0 < ai(0).words < 100), and, or, not, and parentheses. The condition, and each side of and, or and not, must be a check (a comparison, or contains, starts_with or ends_with): write ai(0).count("just") > 0, not ai(0).count("just"). A condition that reads no metric or function is refused. Dividing (or %) by zero gives 0, so ai(0).words / ai(1).words > 1.5 is false before there is a previous reply. Quoted text is allowed only as a function's argument. At most 500 characters, and at most 32 uses of the metrics and functions below.

What it reads: every read names its messages, then a metric or function (both below), as ai(0).words or user(0).contains("..."); nothing is read bare.
- ai(d): the reply d back. ai(0) is the reply being checked, as it stands at the fragment's turn, after the Editor's earlier edits (a feedback fragment reads the final reply); ai(1) is the reply before it. Every group speaker's replies count.
- user(d): the user's message d back. user(0) is the newest, normally this turn's; user(1) the one before.
- ai(a, b), user(a, b): depths a through b (0 to 20, nearer first) as one text: ai(0, 4).count("just") counts across five replies. Over a range, starts_with and ends_with hold only when each message does, so never before there are that many.
A message not there yet reads as empty. A part narrows any of them: .dialogue is the quoted parts (without quotes, the parts outside *action* blocks), .narration the rest, as in user(0).dialogue.words.

Metrics: words (each Han or kana character is one), chars (trimmed), paragraphs (split on blank lines), sentences, longest_paragraph (its words), max_repeat (uses of the most repeated content word, which its value names; words like "the" and "she" do not count, nor do the words of {{char}}'s and {{user}}'s names).

Two more: echo is the most words in a row ai(0) shares with the messages named (any one, over a range), ignoring case and punctuation; the value quotes the run. A part narrows only the messages named, never ai(0). It cannot name ai(0) itself: ai(1, 5).echo. replies is how many replies precede this one on the chat's branch, the greeting and every group speaker included; it is written on its own.

Functions:
- count("a", "b", ...): how often the texts appear, up to 16, ignoring case. A text that starts or ends with a letter or digit matches only whole words there: "just" skips "justice"; "—" counts every dash. A Han or kana character has no word edge, so "好き" counts inside a sentence.
- contains("a", ...): whether any appears, by the same rule.
- matches(r"pattern"): how often a regular expression matches. Case counts unless the pattern begins with (?i). \p{Han} works.
- starts_with("a", ...), ends_with("a", ...): whether the trimmed text starts or ends with any of them, ignoring case, also looking past quote marks, *, _ and brackets at the edge: ends_with("?") holds for a reply ending "Coming?".
count, contains, starts_with and ends_with treat curly quotes as straight ones (’ ‘ as ', “ ” as "); matches does not.

Quoting: plain quotes take \n (line break), \t, \\, \" and \'. A pattern with any other backslash goes in r"...": matches(r"\bjust\b"). count, contains, starts_with and ends_with look for text, not a pattern, and refuse r"..." with a backslash: write contains("\n{{user}}"), not contains(r"\n{{user}}").

Macros: {{char}}, {{user}} and others in quoted text are filled after the condition is read, so a name with quotes cannot break it. In a pattern a macro matches its text literally.

{{condition}}: in the fragment's description it becomes the condition and the values it read this turn, as ai(0).words > 240 (ai(0).words = 312); empty without a condition. The condition says when the fragment runs, not what the reply should become, so word the description as a check the reply failed: "The reply tripped this length check: {{condition}} Shorten it to that limit." Keep the number only in the condition; changing it then changes what the Editor is told.

Examples, goal then condition:
- Too long: ai(0).words > 240
- Replies keep growing: ai(0).words > 1.5 * ai(1).words
- Too little dialogue: ai(0).dialogue.words < 0.15 * ai(0).words
- A word is mild in each reply but heavy across five: ai(0, 4).count("just") > 8
- Copies any recent reply: ai(1, 5).echo > 8
- Parrots the user: user(0).echo > 6
- Four replies in a row end on a question: ai(0, 3).ends_with("?")
- Every fourth reply, once the chat is underway: replies > 8 and replies % 4 == 0
- The narration names the user's character: ai(0).narration.count("{{user}}") > 0
- Ends on a question, unless the user went out of character lately: ai(0).ends_with("?") and not user(0, 2).contains("OOC")
- Ask the Judge "Does the reply control {{user}}?" only when it names them: ai(0).contains("{{user}}")
