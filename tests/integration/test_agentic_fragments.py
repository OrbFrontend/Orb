"""Agentic fragments: what a backup does with them and their runs, and a turn left unchanged."""

import json
import sqlite3
from contextlib import closing

import pytest

import backend.database as dbmod
from backend.features.backups import engine as backups
from backend.pipeline import handle_turn, load_pipeline_context

URL = "/api/interactive-fragments"
MEMORY = {
    "id": "memory",
    "label": "Long Memory",
    "description": "Find what earlier chats say about this moment. Report nothing when none fits.",
    "field_type": "agentic",
    "injection_label": "From earlier chats",
    "agentic": {"tools": ["chats"]},
}


async def _add_run(db_path, cid: str, message_id: int) -> None:
    with closing(sqlite3.connect(db_path)) as conn:
        conn.execute(
            "INSERT INTO agentic_runs (id, conversation_id, fragment_key, anchor_message_id, input_digest, status, answer, "
            "created_at) VALUES ('run1', ?, 'memory', ?, 'd', 'found', 'Quoted from another chat.', '2027-01-01')",
            (cid, message_id),
        )
        conn.commit()


async def test_backups_leave_runs_behind_and_an_applied_fragment_waits_to_be_switched_on(client, db_path):
    async def on(profile_id: str | None = None) -> bool:
        row = await dbmod.get_interactive_fragment("memory", profile_id)
        assert row is not None
        return bool(row["enabled"])

    await client.post_checked(URL, json=MEMORY)
    card = await client.create("/api/characters", json={"name": "Mira", "first_mes": "Hello."})
    cid = await client.create("/api/conversations", json={"character_card_id": card})
    [greeting] = await dbmod.get_messages(cid)
    await _add_run(db_path, cid, greeting["id"])
    active = await dbmod.get_active_profile_id()
    profiles = {active: list(backups.PROFILE_PARTS)}
    export = {"domains": list(backups.ALL_DOMAINS), "profiles": profiles, "strip_keys": False}
    name = (await client.post_json("/api/backups/export", json=export))["name"]
    with closing(sqlite3.connect(backups.library_path(name))) as conn:
        assert conn.execute("SELECT COUNT(*) FROM agentic_runs").fetchone()[0] == 0

    # Somebody else's file must not start reading chats by being applied, as a new profile or over one that is here.
    await client.post_checked(
        f"/api/backups/{name}/apply", json={"profiles": {active: {"target": "new", "parts": profiles[active]}}}
    )
    [imported] = [p["id"] for p in (await client.get_json("/api/profiles"))["profiles"] if p["id"] != active]
    assert await on() and not await on(imported)
    await client.post_checked(f"/api/backups/{name}/apply", json={})
    assert not await on()
    # A restore is the user's way back to what the file has.
    await client.post_checked(f"/api/backups/{name}/restore", json={})
    assert await on()

    # A file from before the feature restores whole over live runs.
    with closing(sqlite3.connect(backups.library_path(name))) as conn:
        conn.execute("DROP TABLE agentic_runs")
        conn.execute("DELETE FROM interactive_fragments WHERE id = 'memory'")
        conn.execute("ALTER TABLE interactive_fragments DROP COLUMN agentic")
        conn.execute("ALTER TABLE conversation_logs DROP COLUMN agentic_report")
        assert conn.execute("DELETE FROM schema_migrations WHERE id LIKE '0115%'").rowcount == 1
        conn.commit()
    [message] = await dbmod.get_messages(cid)
    await _add_run(db_path, cid, message["id"])
    await client.post_checked(f"/api/backups/{name}/restore", json={})
    assert await dbmod.get_interactive_fragment("memory") is None


async def test_an_agentic_fragment_leaves_the_turns_tools_and_judge_points_alone(client, db, llm_mock):
    await dbmod.update_settings({"enable_agent": 1, "enabled_tools": {"direct_scene": True}})
    await client.put_checked(f"{URL}/outcome", json={"enabled": True})

    async def turn() -> list:
        cid = await client.create("/api/conversations", json={"title": "T"})
        start = len(llm_mock.captured)
        llm_mock.enqueue_director([{"type": "function", "function": {"name": "direct_scene", "arguments": {}}}])
        llm_mock.enqueue_writer("A reply.")
        events = [event["event"] async for event in handle_turn(cid, "Go on.")]
        assert "error" not in events
        ctx = await load_pipeline_context(cid)
        assert ctx is not None
        calls = llm_mock.captured[start:]
        return [json.dumps([(call["pass"], call["tools"], call["messages"]) for call in calls]), ctx.judge_plan]

    plain = await turn()
    await client.post_checked(URL, json=MEMORY)
    ids = [row["id"] for row in await client.get_json(URL)]
    assert ids.index("memory") < ids.index("user_intent"), "it runs before the Director, so it is listed ahead of its fields"
    await client.put_checked(f"{URL}/reorder", json={"ids": ["memory", "outcome"]})
    assert await turn() == plain


async def test_a_cards_agentic_fragment_is_skipped_and_kept_in_the_card(client):
    entries = [{**MEMORY, "id": "card_memory"}, {"id": "card_pace", "label": "Pace", "description": "d"}]
    extensions = {"orb": {"fragments": {"interactive": entries}}}
    card = await client.create("/api/characters", json={"name": "Mira", "extensions": extensions})
    ctx = await load_pipeline_context(await client.create("/api/conversations", json={"character_card_id": card}))
    assert ctx is not None and ctx.defined_fragments is not None
    ids = {row["id"] for row in ctx.defined_fragments}
    assert "card_pace" in ids and "card_memory" not in ids
    stored = await dbmod.get_character_card(card)
    assert stored is not None and stored["extensions"]["orb"]["fragments"]["interactive"] == entries


@pytest.mark.parametrize(
    ("change", "problem"),
    [
        ({"gate_script": "ai(0).words > 5"}, "not written yet"),
        ({"gate_script": "user(0).echo > 5"}, "not written yet"),
        ({"agentic": {"situation": "{{scene_guidance}}"}}, "before the Director"),
        ({"agentic": {"situation": "{{last_message::5}}"}}, "takes no argument"),
        ({"description": " "}, "Instructions are required"),
        ({"agentic": {"tools": ["edit_message"]}}, "Unsupported tool groups (edit_message)"),
        ({"agentic": {"tools": []}}, "Select at least one tool"),
        ({"state_inject": "off"}, "Set Inject"),
    ],
)
async def test_a_definition_that_could_not_run_before_the_director_is_refused(client, change, problem):
    refused = await client.post(URL, json={**MEMORY, **change})
    assert refused.status_code == 422 and problem in refused.text

    fine = {
        "gate_script": "user(0).words > 5 and ai(1).words > 1",
        "agentic": {"situation": "{{recent_history::4}} {{last_message}}"},
    }
    saved = await client.post_json(URL, json={**MEMORY, **fine})
    assert (saved["state_inject"], saved["state_mode"]) == ("writer", None)
    assert saved["agentic"]["wait_seconds"] == 10 and saved["gate_script"] == fine["gate_script"]
    plain = await client.put_json(f"{URL}/memory", json={"field_type": "string"})
    assert (plain["agentic"], plain["state_inject"], plain["gate_script"]) == (None, None, "")


async def test_what_this_version_cannot_run_keeps_its_settings_and_can_be_switched_off(client, db_path):
    await client.put_checked(f"{URL}/long_memory", json={"enabled": True})
    with closing(sqlite3.connect(db_path)) as conn:
        conn.execute(
            "UPDATE interactive_fragments SET agentic = json_set(agentic, '$.tools[1]', 'telepathy') WHERE id = 'long_memory'"
        )
        conn.commit()
    assert (await client.put(f"{URL}/long_memory", json={"label": "Mine"})).status_code == 422
    row = await client.put_json(f"{URL}/long_memory", json={"enabled": False})
    assert (row["enabled"], row["agentic"]["tools"]) == (0, ["chats", "telepathy"]) and "telepathy" in row["agentic_problem"]


async def test_existing_profiles_gain_the_seeds_beside_the_users_own_fragments(client, db, db_path):
    other = (await client.post_json("/api/profiles", json={"name": "Second"}))["id"]
    with closing(sqlite3.connect(db_path)) as conn:
        conn.execute("DELETE FROM interactive_fragments WHERE id IN ('long_memory', 'canon_lookup')")
        conn.execute("DELETE FROM schema_migrations WHERE id LIKE '0116%'")
        conn.execute(
            "INSERT INTO interactive_fragments (profile_id, id, label, description, field_type, injection_label) "
            "VALUES (?, 'long_memory', 'Mine', 'My own.', 'string', 'Mine')",
            (other,),
        )
        conn.commit()
    await dbmod.init_db()
    rows = await db.all(
        "SELECT profile_id = ?, id, label, field_type, enabled FROM interactive_fragments "
        "WHERE id IN ('long_memory', 'canon_lookup') ORDER BY 1, 2",
        (other,),
    )
    assert [tuple(row) for row in rows] == [
        (0, "canon_lookup", "Canon Lookup", "agentic", 0),
        (0, "long_memory", "Long Memory", "agentic", 0),
        (1, "canon_lookup", "Canon Lookup", "agentic", 0),
        (1, "long_memory", "Mine", "string", 1),
    ]
