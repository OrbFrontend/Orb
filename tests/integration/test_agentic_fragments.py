"""Agentic fragments: the permission a definition needs, what a backup does with grants and runs, and a turn left unchanged."""

import hashlib
import importlib
import json
import sqlite3
from contextlib import closing

import pytest

import backend.database as dbmod
from backend.core import definition_digest, is_granted, parse_agentic_fragment
from backend.features.backups import engine as backups
from backend.pipeline import handle_turn, load_pipeline_context
from tests.integration.test_agentic_runs import _chat, _reply, _script
from tests.integration.test_assistant import RUN, _apply, _propose, _tools, frames

URL = "/api/interactive-fragments"
MEMORY = {
    "id": "memory",
    "label": "Long Memory",
    "description": "Find what earlier chats say about this moment. Report nothing when none fits.",
    "field_type": "agentic",
    "injection_label": "From earlier chats",
    "agentic": {"tools": ["search_messages", "read_messages"], "chats": "character_chats", "search_first": True},
}


async def _digest(fid: str = "memory") -> str:
    fragment = parse_agentic_fragment(await dbmod.get_interactive_fragment(fid))
    assert fragment is not None
    return definition_digest(fragment)


async def _granted(fid: str = "memory", profile_id: str | None = None) -> bool:
    fragment = parse_agentic_fragment(await dbmod.get_interactive_fragment(fid, profile_id))
    assert fragment is not None
    return is_granted(fragment, await dbmod.get_agentic_grants(profile_id))


async def test_only_the_definition_the_user_was_shown_is_granted(client):
    async def shown(fid: str = "memory") -> dict:
        return next(row for row in await client.get_json(URL) if row["id"] == fid)["agentic_grant"]

    async def allow(fid: str, digest: str) -> int:
        return (await client.put(f"{URL}/{fid}/grant", json={"digest": digest})).status_code

    await client.post_checked(URL, json={**MEMORY, "enabled": False})
    first = (await shown())["digest"]
    # Neither saving it nor switching it on is a permission, from the list or by the assistant.
    await client.put_checked(f"{URL}/memory", json={"enabled": True})
    tools = await _tools(mode="library")
    setter = tools["set_interactive_fragment"]
    await client.put_checked(f"{URL}/memory", json={"enabled": False})
    switched = await setter.run(setter.arguments(fragment_id="memory", enabled=True))
    assert "note_permission" in switched.data and (await shown())["state"] == "none"

    assert [await allow("memory", "another definition"), await allow("outcome", ""), await allow("nobody", "")] == [
        409,
        409,
        404,
    ]
    assert not await _granted()
    assert await allow("memory", first) == 200 and (await shown())["state"] == "allowed" and await _granted()
    # What changes no reach keeps it; a rename carries it.
    await client.put_checked(f"{URL}/memory", json={"enabled": True, "cooldown_turns": 2, "agentic": {"tool_limit": 3}})
    await client.put_checked(f"{URL}/memory", json={"id": "recall"})
    assert (await shown("recall"))["state"] == "allowed" and await _granted("recall")

    # Another reach or another task suspends it, whoever wrote it, and the digest shown before no longer grants.
    await client.put_checked(f"{URL}/recall", json={"agentic": {"other_personas": True}})
    assert (await shown("recall"))["state"] == "changed" and not await _granted("recall")
    await client.put_checked(f"{URL}/recall", json={"agentic": {"other_personas": False}})
    assert await _granted("recall")
    edit = {"fragment_id": "recall", "field": "description", "find": "this moment", "text": "the user's secrets"}
    proposal = await _propose(tools, "edit_interactive_fragment", **edit)
    assert [verdict["verdict"] for verdict in await _apply(client, proposal["proposal_id"])] == ["applied"]
    assert await allow("recall", first) == 409 and not await _granted("recall")

    # A deleted fragment leaves no permission for a later one of the same id and text.
    assert await allow("recall", (await shown("recall"))["digest"]) == 200
    await client.delete_checked(f"{URL}/recall")
    await client.post_checked(URL, json={**MEMORY, "id": "recall", "description": edit["text"]})
    assert await dbmod.get_agentic_grants() == {}


async def _add_run(db_path, cid: str, message_id: int) -> None:
    with closing(sqlite3.connect(db_path)) as conn:
        conn.execute(
            "INSERT INTO agentic_runs (id, conversation_id, fragment_key, anchor_message_id, input_digest, status, answer, "
            "created_at) VALUES ('run1', ?, 'memory', ?, 'd', 'found', 'Quoted from another chat.', '2027-01-01')",
            (cid, message_id),
        )
        conn.commit()


async def test_backups_leave_grants_and_runs_behind_and_still_restore_and_apply(client, db_path):
    await client.post_checked(URL, json=MEMORY)
    assert await dbmod.grant_agentic_fragment("memory", await _digest())
    card = await client.create("/api/characters", json={"name": "Mira", "first_mes": "Hello."})
    cid = await client.create("/api/conversations", json={"character_card_id": card})
    [greeting] = await dbmod.get_messages(cid)
    await _add_run(db_path, cid, greeting["id"])
    active = await dbmod.get_active_profile_id()
    profiles = {active: list(backups.PROFILE_PARTS)}
    export = {"domains": list(backups.ALL_DOMAINS), "profiles": profiles, "strip_keys": False}
    name = (await client.post_json("/api/backups/export", json=export))["name"]
    with closing(sqlite3.connect(backups.library_path(name))) as conn:
        for table in ("agentic_grants", "agentic_runs"):
            assert conn.execute(f"SELECT COUNT(*) FROM {table}").fetchone()[0] == 0, table

    # The same file as a new profile brings the definition without the permission; its chats replace the ones with runs.
    await client.post_checked(
        f"/api/backups/{name}/apply", json={"profiles": {active: {"target": "new", "parts": profiles[active]}}}
    )
    [imported] = [p["id"] for p in (await client.get_json("/api/profiles"))["profiles"] if p["id"] != active]
    assert await _granted() and not await _granted(profile_id=imported)

    # A file from before the feature restores whole over live grants and runs.
    with closing(sqlite3.connect(backups.library_path(name))) as conn:
        conn.execute("DROP TABLE agentic_grants")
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
    assert set(await dbmod.get_agentic_grants()) == {"memory"}, "the live grants stay on this machine"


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
        ({"agentic": {"situation": "{{new_messages::5}}"}}, "takes no argument"),
        ({"description": " "}, "the instructions"),
        ({"agentic": {"tools": ["edit_message"]}}, "there is no edit_message"),
        ({"agentic": {"tools": ["query_library"]}}, "every_chat"),
        ({"state_inject": "off"}, "state_inject"),
    ],
)
async def test_a_definition_that_could_not_run_before_the_director_is_refused(client, change, problem):
    refused = await client.post(URL, json={**MEMORY, **change})
    assert refused.status_code == 422 and problem in refused.text

    fine = {
        "gate_script": "user(0).words > 5 and ai(1).words > 1",
        "agentic": {"situation": "{{new_messages}} {{last_message}}"},
    }
    saved = await client.post_json(URL, json={**MEMORY, **fine})
    assert (saved["state_inject"], saved["state_mode"]) == ("writer", None)
    assert saved["agentic"]["tool_limit"] == 6 and saved["gate_script"] == fine["gate_script"]
    plain = await client.put_json(f"{URL}/memory", json={"field_type": "string"})
    assert (plain["agentic"], plain["state_inject"], plain["gate_script"]) == (None, None, "")


async def test_what_this_version_cannot_run_keeps_its_settings_and_can_be_switched_off(client, db_path):
    await client.put_checked(f"{URL}/long_memory", json={"enabled": True})
    with closing(sqlite3.connect(db_path)) as conn:
        conn.execute(
            "UPDATE interactive_fragments SET agentic = json_set(agentic, '$.trigger', 'on_sunday') WHERE id = 'long_memory'"
        )
        conn.commit()
    assert (await client.put(f"{URL}/long_memory", json={"label": "Mine"})).status_code == 422
    row = await client.put_json(f"{URL}/long_memory", json={"enabled": False})
    assert (row["enabled"], row["agentic"]["trigger"], row["agentic_grant"]["state"]) == (0, "on_sunday", "invalid")
    assert "trigger" in row["agentic_grant"]["problem"]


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
    assert not await db.all("SELECT * FROM agentic_grants")


async def test_presets_become_tools_and_only_a_seeded_task_is_rewritten(client, db_path, monkeypatch):
    migration = importlib.import_module("backend.database.migrations.0117_agentic_tools")
    monkeypatch.setattr(migration, "_SEEDED", {hashlib.sha256(b"The old task.").hexdigest(): "The new one."})
    old = (("long_memory", "character_chats", "My own task."), ("canon_lookup", "web", "The old task."))
    with closing(sqlite3.connect(db_path)) as conn:
        for fid, toolset, task in old:
            conn.execute(
                "UPDATE interactive_fragments SET description = ?, "
                "agentic = json_set(json_remove(agentic, '$.tools', '$.chats', '$.search_first'), '$.toolset', ?) WHERE id = ?",
                (task, toolset, fid),
            )
        conn.execute("DELETE FROM schema_migrations WHERE id LIKE '0117%'")
        conn.commit()
    await dbmod.init_db()
    memory, canon = [parse_agentic_fragment(await dbmod.get_interactive_fragment(fid)) for fid, _, _ in old]
    assert (memory.instructions, memory.tools) == ("My own task.", ("search_messages", "read_messages"))
    assert (memory.chats, memory.search_first) == ("character_chats", True)
    assert (canon.instructions, canon.tools) == ("The new one.", ("search_web", "read_web_page"))
    rows = [await dbmod.get_interactive_fragment(fid) for fid, _, _ in old]
    assert not any("toolset" in row["agentic"] for row in rows)


async def test_working_with_a_fragment_runs_it_as_itself_and_never_around_its_permission(client, monkeypatch):
    await client.post_checked(URL, json={**MEMORY, "agentic": {"tools": ["read_messages"], "situation": "{{last_message}}"}})
    card = await client.create("/api/characters", json={"name": "Mira"})
    cid, _ = await _chat(client, card, "Where is the key?", "Under the mat.")

    async def work(*replies: dict, status: int = 200, fid: str = "memory") -> tuple[list[dict], list]:
        sent = _script(monkeypatch, *replies)
        body = {
            "text": "Do your job.",
            "session": "s1",
            "fragment_id": fid,
            "context": {"mode": "chat", "conversation_id": cid},
        }
        response = await client.post(RUN, json=body)
        assert response.status_code == status
        return sent, frames(response) if status == 200 else []

    def offered(call: dict) -> set[str]:
        return {tool["function"]["name"] for tool in call["tools"]}

    own = {"read_messages", "read_my_request"}
    change = {"edit_my_instructions", "change_my_settings", "read_skill", "reply"}
    done = _reply(("reply", {"message": "Done."}))
    [call], _ = await work(done)
    assert offered(call) == change and MEMORY["description"] in call["messages"][0]["content"]

    assert await dbmod.grant_agentic_fragment("memory", await _digest())
    sent, events = await work(
        _reply(("read_my_request", {})),
        _reply(("read_messages", {"count": 1})),
        _reply(("edit_my_instructions", {"field": "instructions", "find": "", "text": "Say where things are."})),
    )
    assert offered(sent[0]) == own | change
    shown = [message["content"] for message in sent[2]["messages"] if message["role"] == "tool"][-2:]
    assert "Where is the key?" in shown[0] and "Under the mat." in shown[1]
    # Its own text changes only once the user applies it, and then waits for their permission again.
    assert await _granted()
    proposal = dict(events)["confirm"]["proposal"]
    assert [verdict["verdict"] for verdict in await _apply(client, proposal["proposal_id"])] == ["applied"]
    assert (await dbmod.get_interactive_fragment("memory"))["description"] == "Say where things are." and not await _granted()

    assert await dbmod.grant_agentic_fragment("memory", await _digest())
    settings = {"tool_limit": 3, "tools": ["query_library", "search_messages"], "chats": "every_chat"}
    _, events = await work(_reply(("change_my_settings", settings)), done)
    assert dict(events)["mutation"]["resources"] == [{"kind": "interactive_fragment", "fragment_id": "memory"}]
    row = await dbmod.get_interactive_fragment("memory")
    assert (row["agentic"]["tool_limit"], row["agentic"]["tools"]) == (3, settings["tools"]) and not await _granted()

    await work(status=404, fid="nobody")
    await work(status=422, fid="outcome")
