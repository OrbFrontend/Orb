"""Fragment conditions: the expression language, and migration 0105 folding the Length Guard into a rewrite fragment."""

import importlib
import json
import sqlite3

import pytest

from backend.analysis.conditions import ConditionInputs, condition_report, evaluate, validate
from backend.database.schema import CREATE_TABLES_SQL

_DRAFT = (
    'She just smiled. "Justice is just a word," she said—softly.\n\n'
    "Her gaze held. Her gaze dropped. Gaze, gaze, and the rain kept on."
)


def _run(src: str, **inputs):
    return evaluate(
        src, ConditionInputs(inputs.pop("draft", _DRAFT), **inputs), expand=lambda text: text.replace("{{char}}", "Mara")
    )


def test_metrics_scopes_and_count_boundaries():
    # "just" is a word, not part of "Justice"; a needle of punctuation matches without word boundaries.
    assert _run('count("just") > 0').values == (('count("just")', "2"),)
    assert _run('count("—") == 1').passed
    assert _run('count("very", "gaze") == 4').passed
    result = _run("max_repeat > 3 and paragraphs == 2")
    assert result.passed and result.values == (("max_repeat", '4 ("gaze")'), ("paragraphs", "2"))
    # Dialogue is the quoted part only; prev and user are their own texts; x / 0 is 0.
    assert _run("dialogue.words == 5 and dialogue.words + narration.words == words").passed
    assert _run("words > 2 * prev.words", previous=("One two three.",)).passed
    assert not _run("words / prev.words > 1").passed
    assert _run('not user.contains("ooc")', user="Walk on.").passed
    assert not _run('not user.contains("OOC")', user="(ooc: pause)").passed
    assert _run('ends_with("KEPT ON.") and starts_with("she")').passed
    # and/or short-circuit, so the report lists only what was read.
    assert _run('words > 1 or count("rain") > 0').values == (("words", "23"),)
    assert condition_report("words  >  1", _run("words > 1")) == "words > 1 (words = 23)"


def test_echo_replies_and_edges_past_markup():
    draft = '*She tilts her head.* "The rain kept falling on the old roof. Coming?"'
    echo = _run("prev.echo > 5", draft=draft, previous=("Outside, the rain kept falling on the old roof all night.",))
    # The report quotes the shared run, so {{condition}} tells the Editor what was copied.
    assert echo.passed and echo.values == (("prev.echo", '8 ("the rain kept falling on the old roof")'),)
    assert _run("user.echo == 0 and prev.echo == 0", draft=draft).passed
    # replies counts the chat, not a text; % by zero gives 0 like /.
    assert _run("replies % 3 == 1 and replies % 0 == 0", draft=draft, replies=7).passed
    # starts_with and ends_with look past quote marks, emphasis and brackets, and still match them as written.
    assert _run('ends_with("?") and ends_with("!", "coming?") and starts_with("she")', draft=draft).passed
    assert _run(r'ends_with("?\"") and starts_with("*")', draft=draft).passed
    assert not _run('ends_with("?")', draft='"Coming?" she asks.').passed


def test_prev_n_reads_the_last_replies_as_one_text():
    # Newest first; prev(n) joins the last n oldest first, so a count or echo reaches any of them but prev does not.
    previous = ("Night fell. Coming?", "The rain kept falling on the old roof. Ready?", "She just waited. Done?")
    draft = "The rain kept falling on the old roof again. Well?"
    assert _run('prev(3).count("just") == 1 and prev.count("just") == 0', draft=draft, previous=previous).passed
    assert _run("prev(3).paragraphs == 3 and prev(2).words == 12", draft=draft, previous=previous).passed
    assert _run("prev(2).echo == 8 and prev.echo == 0", draft=draft, previous=previous).values[0][0] == "prev(2).echo"
    # No echo spans two replies: "ready night" is not a run, as replies are joined oldest first.
    assert _run("prev(2).echo == 1", draft="ready night", previous=previous).passed
    # starts_with and ends_with hold only when each of the n replies does, so a streak needs n replies.
    assert _run('prev(3).ends_with("?") and not prev(3).starts_with("the")', draft=draft, previous=previous).passed
    assert not _run('prev(4).ends_with("?")', draft=draft, previous=previous).passed
    assert not _run('prev.ends_with("?")', draft=draft).passed


def test_macros_fill_text_arguments_after_parsing():
    assert _run('count("{{char}}") == 1', draft="Mara waits.").passed
    # Inside a pattern a macro stands for its text, escaped.
    assert _run('matches("{{char}}.") == 0', draft="Mara waits.").passed is False
    assert _run(r'matches(r"\p{Han}") == 2', draft="漢字 here").passed
    # "\n" in plain quotes is a line break, so a text can say where a name stands.
    assert _run(r'contains("\n{{char}}") and count("\n{{char}}") == 1', draft="She waits.\nMara nods. Mara.").passed
    assert not _run(r'contains("\n{{char}}")', draft="Mara waits.").passed
    quoted = evaluate('count("{{char}}") == 1', ConditionInputs('Mara") or ("x'), expand=lambda text: 'Mara") or ("x')
    assert quoted.passed and not quoted.error


def test_count_names_and_quotes_as_a_reader_would():
    # Han and kana run on without spaces, so their edges are no word boundary; curly quotes count as straight ones.
    assert _run('count("漢") == 2 and contains("好き")', draft="漢字が好き。漢は").passed
    assert _run("""count('"') == 2""", draft="“Hi,” she said.").passed
    # max_repeat leaves out the names a reply keeps repeating, which count("{{char}}") still sees.
    draft = "Mara looked up. Mara smiled. Mara walked to the door, and Mara paused at the door."
    assert _run('max_repeat == 2 and count("{{char}}") == 4', draft=draft).values[0] == ("max_repeat", '2 ("door")')


def test_slow_metrics_do_not_spend_the_regex_budget():
    # A low-vocabulary echo is slow to find, but only regex matching spends the 50 ms.
    draft, previous = ("a b c d " * 800).strip(), ("d c b a " * 800).strip()
    result = _run('prev.echo > 0 and count("a") > 0', draft=draft, previous=(previous,))
    assert result.passed and not result.error


def test_scoped_text_preserves_separators_without_padding():
    draft = 'The watchman muttered "Hush." and peered through the window. "Wait."\n\n"Now." Then he stepped outside.'
    dialogue = '"Hush." "Wait."\n\n"Now."'
    narration = "The watchman muttered and peered through the window.\n\nThen he stepped outside."
    assert _run(f"dialogue.chars == {len(dialogue)} and narration.chars == {len(narration)}", draft=draft).passed
    assert _run(
        r"""dialogue.matches(r'"Wait\."\n\n"Now\."') == 1 and narration.contains("muttered and peered")""", draft=draft
    ).passed
    assert _run("dialogue.paragraphs == 2 and narration.paragraphs == 2", draft=draft).passed


@pytest.mark.parametrize(
    ("src", "message"),
    [
        ('"".__class__', "only prev, user, dialogue, narration have metrics"),
        ("words.__class__", "only prev, user, dialogue, narration have metrics"),
        ("open('x')", "Unknown function 'open'"),
        ("__import__('os').system('x')", "Unknown function"),
        ("lambda: 1", "Unsupported syntax"),
        ("[w for w in words]", "Unsupported syntax"),
        ("foo > 1", "Unknown name 'foo'"),
        ('"a" > 1', "only a function's argument"),
        ("count(words)", "takes text in quotes"),
        ('matches("(")', "Bad pattern"),
        (r'matches("\bjust\b")', 'goes in r"..."'),
        (r'count("\bjust")', "as escapes"),
        (r'contains(r"\nMara")', "looks for text, not a pattern"),
        ("words > " + "1" * 500, "at most 500 characters"),
        (" + ".join(["words"] * 33), "at most 32"),
        ("words >", "Syntax error"),
        ("words ** 2", "Arithmetic is"),
        ("echo > 3", "write prev.echo or user.echo"),
        ("dialogue.echo > 3", "write prev.echo or user.echo"),
        ("prev.replies > 3", "write it without prev"),
        ("prev(3) > 1", "prev(3) needs a metric"),
        ("prev(21).words > 1", "1 to 20"),
        ("prev(n).words > 1", "1 to 20"),
        ("user(2).words > 1", "Only prev takes a number"),
        ('count("just")', "is a number, not a check"),
        ("words > 1 and not words", "is a number, not a check"),
        ("1 < 2", "reads nothing"),
        ('ends_with(" ")', "skips whitespace"),
        ('count("a" "b") > 0', "separate the texts with commas"),
    ],
)
def test_validation_rejects_what_the_language_does_not_have(src, message):
    assert message in validate(src)
    result = evaluate(src, ConditionInputs("text"))
    assert not result.passed and message in result.error


def test_a_runaway_pattern_fails_closed():
    result = evaluate('matches("(?:a|aa)+$") > 0', ConditionInputs("a" * 5000 + "b"))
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
        ("b", "length_guard_2", "rewrite", 0, 5, "words > 500"),
        ("default", "length_guard", "rewrite", 1, 3, "words > 200"),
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
        "words > 500",
    )
    assert conn.execute("SELECT COUNT(*) FROM prompt_blocks WHERE kind = 'custom'").fetchone() == (0,)
