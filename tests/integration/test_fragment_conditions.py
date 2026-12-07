"""Fragment conditions: the expression language, and migration 0105 folding the Length Guard into a rewrite fragment."""

import importlib
import json
import sqlite3

import pytest

from backend.analysis.conditions import ConditionInputs, condition_report, condition_vocabulary, describe, evaluate, validate
from backend.database.schema import CREATE_TABLES_SQL

_DRAFT = (
    'She just smiled. "Justice is just a word," she said—softly.\n\n'
    "Her gaze held. Her gaze dropped. Gaze, gaze, and the rain kept on."
)


def _run(src: str, draft: str = _DRAFT, messages=()):
    return evaluate(src, ConditionInputs(draft, messages), expand=lambda text: text.replace("{{char}}", "Mara"))


def test_metrics_parts_and_count_boundaries():
    # "just" is a word, not part of "Justice"; a needle of punctuation matches without word boundaries.
    assert _run('ai(0).count("just") > 0').values == (('ai(0).count("just")', "2"),)
    assert _run('ai(0).count("—") == 1').passed
    assert _run('ai(0).count("very", "gaze") == 4').passed
    result = _run("ai(0).max_repeat > 3 and ai(0).paragraphs == 2")
    assert result.passed and result.values == (("ai(0).max_repeat", '4 ("gaze")'), ("ai(0).paragraphs", "2"))
    # Dialogue is the quoted part only; x / 0 is 0, so a ratio to a message that is not there never fires.
    assert _run("ai(0).dialogue.words == 5 and ai(0).dialogue.words + ai(0).narration.words == ai(0).words").passed
    assert not _run("ai(0).words / ai(1).words > 1").passed
    assert _run('ai(0).ends_with("KEPT ON.") and ai(0).starts_with("she")').passed
    # and/or short-circuit, so the report lists only what was read.
    assert _run('ai(0).words > 1 or ai(0).count("rain") > 0').values == (("ai(0).words", "23"),)
    assert condition_report("ai(0).words  >  1", _run("ai(0).words > 1")) == "the draft has more than 1 word (found 23)"


@pytest.mark.parametrize(
    ("src", "said"),
    [
        ("240 < ai(0).words", "this reply has more than 240 words"),
        ("0 < ai(0).words < 100", "this reply has more than 0 and fewer than 100 words"),
        ("-(ai(0).words + 1) < -1_000", "-(the word count for this reply + 1) is less than -1000"),
        (
            "ai(0).dialogue.words < 0.15 * ai(0).words",
            "the word count for the dialogue in this reply is less than 0.15 times the word count for this reply",
        ),
        (
            "(ai(0).words - ai(1).words) * 2 > 10",
            "(the word count for this reply - the word count for the previous reply) times 2 is more than 10",
        ),
        ("replies % 4 + 1 > 2", "(the remainder after dividing the number of earlier replies by 4) + 1 is more than 2"),
        ("ai(1, 3).sentences >= 5", "the combined text of the previous 3 replies has at least 5 sentences"),
        ("max(ai(0).each_paragraph.words) > 150", "the longest paragraph in this reply has more than 150 words"),
        ("min(ai(0).each_sentence.words) < 3", "the shortest sentence in this reply has fewer than 3 words"),
        ("any(ai(0).each_paragraph.words > 150)", "a paragraph of this reply has more than 150 words"),
        (
            'count(ai(0).each_paragraph.starts_with("She")) > 2',
            'more than 2 paragraphs of this reply start with "She"',
        ),
        (
            "any(ai(0).each_paragraph.first_words(3) in ai(1, 5).each_paragraph.first_words(3))",
            "a paragraph of this reply opens with the same 3 words as a paragraph of the previous 5 replies",
        ),
        (
            "any(ai(0).each_paragraph.dialogue.words < 0.1 * ai(0).each_paragraph.words)",
            "the word count for the dialogue in a paragraph of this reply is less than 0.1 times the word count for that paragraph",
        ),
        ("ai(0).max_repeat > 4", "the most-used content word in this reply appears more than 4 times"),
        ('ai(0).count("{{char}}") > 3', '"{{char}}" appears more than 3 times in this reply'),
        ('ai(1, 5).count("a", "b") > 1', 'the combined count of "a" and "b" in the previous 5 replies is more than 1'),
        (r'ai(0).count_pattern(r"\bword\b") >= 2', r'the pattern r"\bword\b" matches at least 2 times in this reply'),
        ("ai(1).narration.echo > 2", "this reply shares more than 2 words in a row with the narration in the previous reply"),
        (
            "user(0).dialogue.echo > 4",
            "this reply shares more than 4 words in a row with the dialogue in the latest user message",
        ),
        (
            "ai(1, 3).echo == 5",
            "the longest sequence of words this reply shares with any of the previous 3 replies is exactly 5 words long",
        ),
        ('all(ai(0, 3).each_message.ends_with("?"))', 'this reply and the previous 3 replies all end with "?"'),
        ('not any(ai(1, 2).each_message.ends_with("?", "!"))', 'none of the previous 2 replies ends with "?" or "!"'),
        ('all(ai(1, 2).each_message.dialogue.ends_with("?"))', 'the previous 2 replies all end their dialogue with "?"'),
        # not is pushed inward, so the English never says "not" over a clause it can negate.
        ('not user(0, 2).contains("OOC")', 'the combined text of the last 3 user messages does not contain "OOC"'),
        (
            'not (ai(0).words > 5 or ai(2).contains("x", "y"))',
            'this reply has at most 5 words and the 2nd reply before this one does not contain any of "x" or "y"',
        ),
        # A group joined the other way keeps its parentheses, also once negation flips it.
        (
            "ai(0).words > 1 and replies > 2 or replies % 4 == 0",
            "(this reply has more than 1 word and the chat has more than 2 earlier replies) "
            "or the number of earlier replies is divisible by 4",
        ),
        (
            "replies > 2 and not (ai(1).words > 1 and 0 < ai(2).words < 9)",
            "the chat has more than 2 earlier replies and (the previous reply has at most 1 word "
            "or the 2nd reply before this one has at most 0 or at least 9 words)",
        ),
    ],
)
def test_describe_says_the_condition_in_english(src, said):
    assert describe(src) == said


@pytest.mark.parametrize(("literal", "passed"), [(r'"\\bcat\\b"', True), (r'r"\\bcat\\b"', False)])
def test_regex_description_preserves_literal(literal, passed):
    src = f"ai(0).count_pattern({literal}) > 0"
    assert _run(src, "cat").passed is passed
    assert describe(src) == f"the pattern {literal} matches more than 0 times in this reply"


def test_character_count_includes_the_separator_between_messages():
    src = "ai(0, 1).chars == 4"
    result = _run(src, "a", [("assistant", "b")])
    assert result.passed
    assert (
        condition_report(src, result)
        == "the combined text of the draft and the previous reply has exactly 4 characters (found 4)"
    )


def test_every_name_in_the_vocabulary_has_english():
    vocab = condition_vocabulary()
    for metric in vocab["metrics"]:
        assert "the previous reply" in describe(f"ai(1).{metric} > 1")
    for function in vocab["functions"]:
        if function in ("first_words", "last_words"):
            src = f"ai(0).{function}(3) == ai(1).{function}(3)"
        else:
            src = f'ai(0).{function}("x") > 0' if function in ("count", "count_pattern") else f'ai(0).{function}("x")'
        assert "this reply" in describe(src)
    for unit in vocab["units"]:
        for aggregate in vocab["aggregates"]:
            src = f"{aggregate}(ai(1, 3).{unit}.words{' > 1' if aggregate in ('any', 'all', 'count') else ''}) >= 0"
            said = describe(src.removesuffix(" >= 0") if aggregate in ("any", "all") else src)
            assert "the previous 3 replies" in said and "ai(" not in said


def test_report_shows_each_value_once_beside_what_it_measures():
    messages = [("assistant", "Outside, the rain kept on falling.")]
    src = "ai(0).words > 1.5 * ai(1).words or ai(0).words > 2 and ai(1).echo > 2"
    report = condition_report(src, _run(src, "Gaze. The rain kept on.", messages))
    assert report == (
        "the word count for the draft (5) is more than 1.5 times the word count for the previous reply (6) or "
        '(the draft has more than 2 words and the draft shares more than 2 words in a row with the previous reply (found 4, "the rain kept on"))'
    )


def test_every_message_is_read_the_same_way_at_any_depth():
    # The chat in order, ending in this turn's user message; ai(0) is the reply being checked.
    messages = [
        ("assistant", "Night fell. Coming?"),
        ("user", "OOC: slower, please."),
        ("assistant", "The rain kept falling on the old roof. Ready?"),
        ("user", '*I nod.* "Lead on."'),
    ]
    draft = "The rain kept falling on the old roof again. Well?"
    assert _run("replies == 2 and ai(1).words == 9 and ai(1, 2).words == 12", draft, messages).passed
    assert _run(
        'user(0).dialogue.words == 2 and user(1).contains("ooc") and not user(0).contains("ooc")', draft, messages
    ).passed
    # A range is one text: a count or echo reaches any of its messages, and the reply can be part of it.
    assert _run('ai(0, 2).count("rain") == 2 and user(0, 1).contains("ooc")', draft, messages).passed
    echo = _run("ai(1, 2).echo == 8 and ai(2).echo == 0", draft, messages)
    assert echo.passed and echo.values[0] == ("ai(1, 2).echo", '8 ("the rain kept falling on the old roof")')
    # No echo spans two messages: "ready night" is not a run of ai(1, 2), which reads oldest first.
    assert _run("ai(1, 2).echo == 1", "night ready", messages).passed
    assert not _run('ai(1).ends_with("?")', draft).passed


def test_a_streak_needs_every_message():
    streak = 'all(ai(0, 3).each_message.ends_with("?"))'
    replies = [("assistant", "Coming?"), ("assistant", "Ready?")]
    # Each depth asked is one item, empty before the chat has it, so four questions need four replies.
    assert not _run(streak, "Well?", replies).passed
    assert _run(streak, "Well?", [("assistant", "Now?"), *replies]).passed
    assert not _run(streak, "Well?", [("assistant", "Now."), *replies]).passed


def test_empty_aggregates():
    assert not _run("all(ai(0).each_paragraph.words > 0)", "").passed
    assert _run("count(ai(0).each_sentence) == 0 and max(ai(0).each_paragraph.words) == 0", "").passed


def test_a_paragraph_that_opens_like_a_recent_one():
    src = "any(ai(0).each_paragraph.first_words(3) in ai(1, 5).each_paragraph.first_words(3))"
    earlier = [("assistant", "Rain fell.\n\nShe looks up, startled."), ("user", "She looks up at me.")]
    draft = "The door opens.\n\n*She looks up* at the sky."
    result = _run(src, draft, earlier)
    # Case, punctuation and emphasis do not count; the user's message is not one of ai's.
    assert result.passed
    assert condition_report(src, result) == (
        "a paragraph of the draft opens with the same 3 words as a paragraph of the previous 5 replies "
        '(found: paragraph 2, "she looks up")'
    )
    assert not _run(src, "The door opens.\n\nShe looks down.", earlier).passed
    # A paragraph shorter than 3 words has no opening 3 words, so "Yes." never matches "Yes.".
    assert not _run(src, "Yes.\n\nNo.", [("assistant", "Yes.\n\nNo.")]).passed
    assert _run("ai(0).first_words(3) != ai(1).first_words(3)", "Yes.", [("assistant", "Yes.")]).passed
    # Over its own list, in looks among the other items.
    own = "any(ai(0).each_paragraph.first_words(2) in ai(0).each_paragraph.first_words(2))"
    assert not _run(own, "She looks.\n\nHe waits.").passed
    assert _run(own, "She looks.\n\nHe waits.\n\nShe looks again.").passed


def test_scalar_lookup_in_an_aggregate_searches_every_row():
    src = "count(ai(0).each_paragraph.words > 0 and user(0).first_words(1) in ai(0).each_paragraph.first_words(1)) == 2"
    assert _run(src, "Rain fell.\n\nShe waited.", [("user", "Rain again.")]).passed
    assert "as a paragraph of this reply" in describe(src)


def test_longest_paragraph_reports_the_winning_paragraph():
    maximum = "max(ai(0).each_paragraph.words) > 2"
    assert (
        condition_report(maximum, _run(maximum, "Wait.\n\nShe looks up."))
        == "the longest paragraph in the draft has more than 2 words (paragraph 2 has 3)"
    )


@pytest.mark.parametrize("aggregate", ["any", "all"])
async def test_single_message_negation_in_preview_and_report(client, aggregate):
    src = f'not {aggregate}(ai(0).each_message.contains("owl"))'
    response = await client.post("/api/interactive-fragments/condition-check", json={"script": src})
    assert response.json() == {"problem": "", "meaning": 'this reply does not contain "owl"'}
    result = _run(src, "Rain fell.")
    assert result.passed and condition_report(src, result).startswith('the draft does not contain "owl"')
    assert not _run(src, "An owl.").passed


def test_reads_of_one_list_pair_up_item_by_item():
    draft = '"Come here," she says. "Now."\n\nShe waits by the door for a long, long while.'
    src = "any(ai(0).each_paragraph.dialogue.words < 0.1 * ai(0).each_paragraph.words)"
    result = _run(src, draft)
    assert result.passed and result.values == ((src, 'true (paragraph 2, 0, "she waits by the door …")'),)
    assert not _run(src, '"Come here," she says.\n\n"Now," he says.').passed
    assert _run("count(ai(0).each_paragraph.words > 0.5 * ai(0).words) == 1", draft).passed


def test_echo_and_edges_past_markup():
    draft = '*She tilts her head.* "The rain kept falling on the old roof. Coming?"'
    echo = _run("ai(1).echo > 5", draft, [("assistant", "Outside, the rain kept falling on the old roof all night.")])
    # The report quotes the shared run, so {{condition}} tells the Editor what was copied.
    assert echo.passed and echo.values == (("ai(1).echo", '8 ("the rain kept falling on the old roof")'),)
    assert _run("user(0).echo == 0 and ai(1).echo == 0 and replies % 0 == 0", draft).passed
    # starts_with and ends_with look past quote marks, emphasis and brackets, and still match them as written.
    assert _run('ai(0).ends_with("?") and ai(0).ends_with("!", "coming?") and ai(0).starts_with("she")', draft).passed
    assert _run(r'ai(0).ends_with("?\"") and ai(0).starts_with("*")', draft).passed
    assert not _run('ai(0).ends_with("?")', '"Coming?" she asks.').passed
    # Like count, they match whole words at a letter or digit.
    assert not _run('ai(0).starts_with("She") or ai(0).ends_with("ling")', "Shelly is smiling").passed
    assert _run('ai(0).starts_with("Shelly") and ai(0).ends_with("smiling")', "Shelly is smiling").passed
    # "_" marks emphasis, not a word: _She_ starts with "She" and counts as one.
    assert _run('ai(0).starts_with("she") and ai(0).ends_with("now") and ai(0).count("she") == 1', "_She_ waits _now_").passed


def test_macros_fill_text_arguments_after_parsing():
    assert _run('ai(0).count("{{char}}") == 1', "Mara waits.").passed
    # Inside a pattern a macro stands for its text, escaped.
    assert _run('ai(0).count_pattern("{{char}}.") == 0', "Mara waits.").passed is False
    assert _run(r'ai(0).count_pattern(r"\p{Han}") == 2', "漢字 here").passed
    # "\n" in plain quotes is a line break, so a text can say where a name stands.
    assert _run(r'ai(0).contains("\n{{char}}") and ai(0).count("\n{{char}}") == 1', "She waits.\nMara nods. Mara.").passed
    assert not _run(r'ai(0).contains("\n{{char}}")', "Mara waits.").passed
    quoted = evaluate('ai(0).count("{{char}}") == 1', ConditionInputs('Mara") or ("x'), expand=lambda text: 'Mara") or ("x')
    assert quoted.passed and not quoted.error


def test_count_names_and_quotes_as_a_reader_would():
    # Han and kana run on without spaces, so their edges are no word boundary; curly quotes count as straight ones.
    assert _run('ai(0).count("漢") == 2 and ai(0).contains("好き")', "漢字が好き。漢は").passed
    assert _run("""ai(0).count('"') == 2""", "“Hi,” she said.").passed
    # max_repeat leaves out the names a reply keeps repeating, which count("{{char}}") still sees.
    draft = "Mara looked up. Mara smiled. Mara walked to the door, and Mara paused at the door."
    assert _run('ai(0).max_repeat == 2 and ai(0).count("{{char}}") == 4', draft).values[0] == ("ai(0).max_repeat", '2 ("door")')


def test_slow_metrics_do_not_spend_the_regex_budget():
    # A low-vocabulary echo is slow to find, but only regex matching spends the 500 ms.
    draft, previous = ("a b c d " * 800).strip(), ("d c b a " * 800).strip()
    result = _run('ai(1).echo > 0 and ai(0).count("a") > 0', draft, [("assistant", previous)])
    assert result.passed and not result.error


def test_parts_preserve_separators_without_padding():
    draft = 'The watchman muttered "Hush." and peered through the window. "Wait."\n\n"Now." Then he stepped outside.'
    dialogue = '"Hush." "Wait."\n\n"Now."'
    narration = "The watchman muttered and peered through the window.\n\nThen he stepped outside."
    assert _run(f"ai(0).dialogue.chars == {len(dialogue)} and ai(0).narration.chars == {len(narration)}", draft).passed
    assert _run(
        r"""ai(0).dialogue.count_pattern(r'"Wait\."\n\n"Now\."') == 1 and ai(0).narration.contains("muttered and peered")""",
        draft,
    ).passed
    assert _run("ai(0).dialogue.paragraphs == 2 and ai(0).narration.paragraphs == 2", draft).passed


@pytest.mark.parametrize(
    ("src", "message"),
    [
        ('"".__class__', "name the messages first"),
        ("ai(0).words.__class__", "name the messages first"),
        ("open('x')", "Unknown function 'open'"),
        ("__import__('os').system('x')", "Unknown function"),
        ("lambda: 1", "Unsupported syntax"),
        ("[w for w in ai(0).words]", "Unsupported syntax"),
        ("foo > 1", "Unknown name 'foo'"),
        ('"a" > 1', "only a function's argument"),
        ("ai(0).count(words)", "takes text in quotes"),
        ('ai(0).count_pattern("(")', "Bad pattern"),
        (r'ai(0).count_pattern("\bjust\b")', 'goes in r"..."'),
        (r'ai(0).count("\bjust")', "as escapes"),
        (r'ai(0).contains(r"\nMara")', "looks for text, not a pattern"),
        ("ai(0).words >", "Syntax error"),
        ("ai(0).words ** 2", "Arithmetic is"),
        # Every read names its messages: no bare metric, function, part or speaker.
        ("words > 3", "name it, as in ai(0).words"),
        ('count("a") > 0', "call it on one"),
        ("dialogue.words > 3", "part of a message"),
        ("user.words > 3", "how far back"),
        ("ai(0) > 1", "ai(0) needs a metric"),
        ("ai(0).dialogue > 1", "needs a metric"),
        ("ai(0).dialogue.narration.words > 1", "name the messages first"),
        ("ai(21).words > 1", "depths run from 0 to 20"),
        ("ai(3, 1).words > 1", "the nearer first"),
        ("ai(n).words > 1", "how far back"),
        ("ai(0).echo > 3", "start at ai(1)"),
        # A list needs an aggregate around it, and one aggregate goes over one list.
        ("ai(0).each_paragraph.words > 150", "gives one number per paragraph: wrap it"),
        ("any(ai(0).each_paragraph.words > ai(1).each_paragraph.words)", "reads a different list"),
        ("ai(0).dialogue.each_sentence.words > 1", "comes before the part"),
        ("max(ai(0).each_paragraph.words > 3) > 1", "takes a number for each item"),
        ("ai(0).first_words(3) == ai(1).first_words(2)", "different numbers of words"),
        ("ai(0, 2).echo > 3", "start at ai(1)"),
        ("ai(0).replies > 3", "write it on its own"),
        ('ai(0).count("just")', "is a number, not a check"),
        ("ai(0).words > 1 and not ai(0).words", "is a number, not a check"),
        ("any((ai(0).each_paragraph.first_words(3) or ai(0).words) > 2)", "is words, not a check"),
        ("(not ai(0).words) == 0", "is a number, not a check"),
        # A check is true or false, not a number; contains is not count.
        ('ai(0).contains("just") > 2', "use ai(0).count(...)"),
        ("0 < (0 < replies < 3) <= 1", "is a check, true or false, not a number"),
        ("any(ai(0).each_paragraph.words > 9) + 1 > 1", "use count(...)"),
        ("ai(0).words > 3 == True", "True is not a value here"),
        # A range has no single start or end: each_message reads each one's.
        ("ai(0).first_words(3) == ai(1, 5).first_words(3)", "in ai(1, 5).each_message.first_words(3)"),
        ('ai(0, 3).dialogue.ends_with("?")', 'all(ai(0, 3).each_message.dialogue.ends_with("?"))'),
        ("ai(0).longest_paragraph > 150", "has no metric 'longest_paragraph'"),
        ("1 < 2", "reads nothing"),
        ('ai(0).ends_with(" ")', "skips whitespace"),
        ('ai(0).count("a" "b") > 0', "separate the texts with commas"),
    ],
)
def test_validation_rejects_what_the_language_does_not_have(src, message):
    assert message in validate(src)
    result = evaluate(src, ConditionInputs("text"))
    assert not result.passed and message in result.error


def test_a_runaway_pattern_fails_closed():
    result = evaluate('ai(0).count_pattern("(?:a|aa)+$") > 0', ConditionInputs("a" * 5000 + "b"))
    assert not result.passed and "ran past" in result.error
    assert validate("") == "" and evaluate("  ", ConditionInputs("x")).passed


_MIGRATION = importlib.import_module("backend.database.migrations.0105_fragment_conditions")


def _pre_0105_database() -> sqlite3.Connection:
    """Two profiles before 0105: the active one guards at 200 words with Enforce on, the other has the guard off and its own
    fragment already named length_guard."""
    conn = sqlite3.connect(":memory:")
    conn.executescript(CREATE_TABLES_SQL)
    conn.execute("ALTER TABLE interactive_fragments DROP COLUMN gate_script")
    off = {"length_guard_enabled": 0, "length_guard_max_words": 500, "agentic_lorebook_enabled": 1}
    conn.executemany(
        "INSERT INTO profiles (id, name, config) VALUES (?, ?, ?)",
        [
            ("default", "Default", json.dumps({"settings": {"length_guard_enabled": 0}})),
            ("b", "B", json.dumps({"settings": off})),
        ],
    )
    conn.execute(
        "INSERT INTO settings (id, active_profile_id, length_guard_enabled, length_guard_enforce, length_guard_max_words, "
        "length_guard_max_paragraphs) VALUES (1, 'default', 1, 1, 200, 3)"
    )
    rows = [("default", "trim", "recast", 4), ("b", "length_guard", "string", 1), ("b", "tidy", "rewrite", 6)]
    conn.executemany(
        "INSERT INTO interactive_fragments (profile_id, id, label, description, field_type, injection_label, sort_order) "
        "VALUES (?, ?, ?, '', ?, ?, ?)",
        [(profile, fid, fid, kind, fid, order) for profile, fid, kind, order in rows],
    )
    blocks = [("main_prompt", "prefix", "system", 0), ("scene_guidance", "writer", "user", 1)]
    blocks += [("user_message", "writer", "user", 2), ("history_tail", "writer", "user", 3)]
    conn.executemany(
        "INSERT INTO prompt_blocks (profile_id, id, kind, role, region, sort_order) VALUES (?, ?, ?, ?, ?, ?)",
        [(profile, bid, bid, role, region, order) for profile in ("default", "b") for bid, region, role, order in blocks],
    )
    conn.commit()
    return conn


def test_migration_folds_each_profiles_length_guard_into_a_rewrite_fragment_and_its_enforce_block():
    conn = _pre_0105_database()

    _MIGRATION.migrate(conn)
    _MIGRATION.migrate(conn)

    fragments = conn.execute(
        "SELECT profile_id, id, field_type, enabled, sort_order, gate_script, description FROM interactive_fragments "
        "WHERE gate_script != '' ORDER BY profile_id"
    ).fetchall()
    assert [row[:6] for row in fragments] == [
        ("b", "length_guard_2", "rewrite", 0, 5, "ai(0).words > 500"),
        ("default", "length_guard", "rewrite", 1, 3, "ai(0).words > 200"),
    ]
    assert "{{condition}}" in fragments[1][6] and "at most 3 paragraphs" in fragments[1][6]
    order = conn.execute(
        "SELECT kind, role, content FROM prompt_blocks WHERE profile_id = 'default' ORDER BY sort_order"
    ).fetchall()
    assert order[2] == ("custom", "user", "**Keep your response under 200 words and 3 paragraphs.**")
    assert [kind for kind, *_ in order] == ["main_prompt", "scene_guidance", "custom", "user_message", "history_tail"]
    assert conn.execute("SELECT COUNT(*) FROM prompt_blocks WHERE profile_id = 'b' AND kind = 'custom'").fetchone() == (0,)
    configs = {pid: json.loads(raw)["settings"] for pid, raw in conn.execute("SELECT id, config FROM profiles")}
    assert configs == {"default": {}, "b": {"agentic_lorebook_enabled": 1}}


def test_partial_backup_uses_only_the_exported_profiles_own_guard():
    conn = _pre_0105_database()
    # The exporter removes the omitted profile and its library but keeps the settings singleton, including its active id.
    conn.execute("PRAGMA foreign_keys = ON")
    conn.execute("DELETE FROM profiles WHERE id = 'default'")
    conn.execute("CREATE TABLE orb_preset_meta (id INTEGER PRIMARY KEY)")

    _MIGRATION.migrate(conn)

    assert conn.execute("SELECT enabled, gate_script FROM interactive_fragments WHERE id = 'length_guard_2'").fetchone() == (
        0,
        "ai(0).words > 500",
    )
    assert conn.execute("SELECT COUNT(*) FROM prompt_blocks WHERE kind = 'custom'").fetchone() == (0,)
