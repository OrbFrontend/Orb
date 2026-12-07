The condition language of recast, rewrite and feedback fragments: syntax, what it can measure in a reply, quoting, and {{condition}} in a fragment's description
before writing or fixing a condition, or when explaining what makes a recast, rewrite or feedback fragment run or skip

A condition is an exact check on a reply's text that costs no model call. Only recast, rewrite and feedback fragments have one. The fragment runs only when it is true; an empty condition runs every turn. It is checked before any gate_question, so the Judge is asked only when it holds. A condition that cannot run never runs the fragment, nor does one whose patterns run out of time: every pattern in it shares 50 ms per check.

A fragment is checked at all only while it is enabled, the Agent switch is on (list_fragments notes when it is off), and it is not resting from cooldown_turns after it last fired. These tools cannot see what a condition read on a past turn: the Inspector's Tool Calls show it as a fragment_condition entry, with the values read, whether it passed, and any error.

Syntax: Python expression syntax, but only numbers, + - * / %, < <= > >= == != (they chain: 0 < words < 100), and, or, not, and parentheses. The condition, and each side of and, or and not, must be a check (a comparison, or contains, starts_with or ends_with): write count("just") > 0, not count("just"). A condition that reads no metric or function is refused. Dividing (or %) by zero gives 0, so words / prev.words > 1.5 is false before there is a previous reply. Quoted text is allowed only as a function's argument. At most 500 characters, and at most 32 uses of the metrics and functions below.

What it reads: without a prefix, a metric or function (both below) reads the reply as it stands at the fragment's turn, after the Editor's earlier edits; a feedback fragment reads the final reply. A prefix reads another text:
- prev. the previous reply; empty before the first; in a group chat, whoever spoke it
- prev(n). the last n replies (up to 20) read as one text: prev(4).count("just") counts across them, prev(5).echo finds a run copied from any of them. prev is prev(1). Only there, starts_with and ends_with hold when each of the n replies does, so they never hold before there are n
- user. the user's message this turn
- dialogue. the quoted parts of the reply; in a reply that does not quote its speech, the parts outside its *action* blocks
- narration. the rest of the reply
A prefix takes a metric or function: user.words, user.contains("OOC").

Metrics are numbers measured on a text: words (each Han or kana character is one), chars (trimmed), paragraphs (split on blank lines), sentences, longest_paragraph (its words), max_repeat (uses of the most repeated content word, which its value names; words like "the" and "she" do not count, nor do the words of {{char}}'s and {{user}}'s names).

Two more: prev.echo and user.echo are the most words in a row the reply shares with that text, ignoring case and punctuation, and the value quotes the run; only prev and user take echo. replies is how many replies precede this one on the chat's branch, the greeting and every group speaker included; it takes no prefix.

Functions:
- count("a", "b", ...): how often the texts appear, up to 16, ignoring case. A text that starts or ends with a letter or digit matches only whole words there: "just" skips "justice"; "—" counts every dash. A Han or kana character has no word edge, so "好き" counts inside a sentence.
- contains("a", ...): whether any appears, by the same rule.
- matches(r"pattern"): how often a regular expression matches. Case counts unless the pattern begins with (?i). \p{Han} works.
- starts_with("a", ...), ends_with("a", ...): whether the trimmed text starts or ends with any of them, ignoring case, also looking past quote marks, *, _ and brackets at the edge: ends_with("?") holds for a reply ending "Coming?".
count, contains, starts_with and ends_with treat curly quotes as straight ones (’ ‘ as ', “ ” as "); matches does not.

Quoting: plain quotes take \n (line break), \t, \\, \" and \'. A pattern with any other backslash goes in r"...": matches(r"\bjust\b"). count, contains, starts_with and ends_with look for text, not a pattern, and refuse r"..." with a backslash: write contains("\n{{user}}"), not contains(r"\n{{user}}").

Macros: {{char}}, {{user}} and others in quoted text are filled after the condition is read, so a name with quotes cannot break it. In a pattern a macro matches its text literally.

{{condition}}: in the fragment's description it becomes the condition and the values it read this turn, as words > 240 (words = 312); empty without a condition. The condition says when the fragment runs, not what the reply should become, so word the description as a check the reply failed: "The reply tripped this length check: {{condition}} Shorten it to that limit." Keep the number only in the condition; changing it then changes what the Editor is told.

Examples, goal then condition:
- Too long: words > 240
- A wall of text: longest_paragraph > 150
- Replies keep growing: words > 1.5 * prev.words
- A short message got a long reply: words > 4 * user.words
- Too little dialogue: dialogue.words < 0.15 * words
- A word family is overused: count("very", "really", "quite") > 5
- Too many questions: count("?") > 2
- Copies the previous reply: prev.echo > 8
- Copies any recent reply: prev(5).echo > 8
- Four replies in a row end on a question: ends_with("?") and prev(3).ends_with("?")
- Parrots the user: user.echo > 6
- Every fourth reply, once the chat is underway: replies > 8 and replies % 4 == 0
- Too many adverbs: matches(r"\b\w+ly\b") > 8
- The narration names the user's character: narration.count("{{user}}") > 0
- Ends on a question, unless the user went out of character: ends_with("?") and not user.contains("OOC")
- Ask the Judge "Does the reply control {{user}}?" only when it names them: contains("{{user}}")
