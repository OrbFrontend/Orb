"""Skip cuts the step a turn is running and the turn goes on; Stop still ends the turn.

A Skip names one open scope by id. It cuts that scope and the ones nested in it, never a call started outside it, and a Skip
that names a scope already closed changes nothing.
"""

import asyncio

import backend.database as dbmod
from backend.inference import AbortToken, until_aborted
from backend.pipeline import handle_turn

REPLY = "Her voice was barely a whisper."


async def _stream(chunks: list[str], started: asyncio.Event | None = None, hold: asyncio.Event | None = None):
    for chunk in chunks:
        yield chunk
        if started is not None:
            started.set()
        if hold is not None:
            await hold.wait()


async def test_a_skip_cuts_only_the_open_scope_it_names_and_a_stale_id_changes_nothing():
    token = AbortToken()
    started, hold = asyncio.Event(), asyncio.Event()
    outside = asyncio.ensure_future(token.wait_cut())  # bound to Stop: no scope is open

    with token.skippable("director") as stage:
        with token.skippable("director", "Mood") as call:
            assert [target["id"] for target in token.skip_targets()] == [stage.id, call.id]
            got: list[str] = []

            async def consume() -> None:
                async for chunk in until_aborted(_stream(["a", "b"], started, hold), token):
                    got.append(chunk)

            task = asyncio.ensure_future(consume())
            await started.wait()
            assert token.skip(call.id)
            await asyncio.wait_for(task, 1)
            assert got == ["a"]  # the cut call ends; nothing after the cut is seen
            assert call.interruption() == "skipped" and token.is_cut and not token.is_aborted
            assert not token.skip(call.id)  # already cut
            assert [target["id"] for target in token.skip_targets()] == [stage.id]
        # The enclosing stage carries on uncut, and its next call runs to the end.
        assert not token.is_cut and not stage.cut
        with token.skippable("director", "Plan") as later:
            assert [chunk async for chunk in until_aborted(_stream(["c", "d"]), token)] == ["c", "d"]
        assert not later.cut
    # Closed scopes are gone: a late Skip that names one never reaches a later step.
    assert not token.skip(call.id) and not token.skip(stage.id)
    with token.skippable("writer", armed=False) as writer:
        assert token.skip_targets() == []
        assert not token.skip(writer.id)  # not skippable before it arms
        writer.arm()
        assert token.skip(writer.id)
    assert not outside.done()  # no Skip reaches a call started outside every scope

    # A stage Skip cuts the calls nested in it, and ones opened in it afterwards start cut.
    with token.skippable("editor") as editor:
        with token.skippable("recast") as fragment:
            assert token.skip(editor.id)
            assert fragment.interruption() == "skipped"
        with token.skippable("rewrite") as after:
            assert after.cut
    # Stop is turn-wide: it ends every wait, and a scope opened after it starts cut.
    token.abort()
    await asyncio.wait_for(outside, 1)
    with token.skippable("feedback") as late:
        assert late.cut and late.interruption() == "stopped"
    assert token.skip_targets() == []


async def test_the_skip_route_refuses_a_conversation_with_no_running_turn(client):
    response = await client.post("/api/conversations/nothing-running/skip", json={"scope_id": 1})
    assert response.status_code == 200
    assert response.json() == {"ok": True, "skipped": False}


async def _directed_conversation(client, llm_mock, cid: str) -> AbortToken:
    await dbmod.create_conversation(cid, "skip", "Bot", "a scenario")
    await client.put("/api/settings", json={"enable_agent": True, "enabled_tools": {"direct_scene": True}})
    token = AbortToken()
    llm_mock.abort_token = token  # The shared test client bypasses constructor token wiring.
    return token


async def _run_skipping(cid: str, token: AbortToken, gate, step: str, *, whole: bool = False) -> list[dict]:
    """Run a turn, and once the gated *step* call is in flight skip it (or with *whole* its outermost enclosing scope)."""
    turn = asyncio.ensure_future(_collect(handle_turn(cid, "hello", abort_token=token)))
    await asyncio.wait_for(gate.reached.wait(), 5)
    targets = token.skip_targets()
    assert targets and targets[-1]["step"] == step, targets
    assert token.skip(targets[0 if whole else -1]["id"])
    gate.release.set()
    return await asyncio.wait_for(turn, 5)


async def _collect(events) -> list[dict]:
    return [event async for event in events]


def _timing(log: dict, phase: str) -> list[tuple[str, str]]:
    return [(row["label"], row["status"]) for row in log["latency_breakdown"] if row["phase"] == phase]


async def test_a_skipped_director_still_builds_the_writers_input_and_the_turn_goes_on(client, llm_mock):
    cid = "conv-skip-director"
    token = await _directed_conversation(client, llm_mock, cid)
    llm_mock.enqueue_director([{"type": "function", "function": {"name": "direct_scene", "arguments": {"moods": ["tense"]}}}])
    llm_mock.enqueue_writer(REPLY)
    gate = llm_mock.gate("director")

    events = await _run_skipping(cid, token, gate, "director", whole=True)

    # A Skip is not a Stop: nothing stop-only fired, the turn ended normally and saved its reply.
    assert not token.is_aborted
    assert events[-1]["event"] == "done"
    assert not [event for event in events if event["event"] in ("error", "warning")]
    announced = [event["data"]["scopes"] for event in events if event["event"] == "skippable"]
    assert [scope["step"] for scope in announced[0]] == ["director"]
    assert announced[-1] == []
    # The Director's cut call was discarded, but its deterministic tail still ran for the Writer.
    [director_done] = [event["data"] for event in events if event["event"] == "director_done"]
    assert director_done["active_moods"] == []
    assert any(name == "writer" for name, _ in llm_mock.calls)
    [reply] = [message for message in await dbmod.get_messages(cid) if message["role"] == "assistant"]
    assert reply["content"] == REPLY
    log = await client.get_json(f"/api/conversations/{cid}/messages/{reply['id']}/director-log")
    assert [status for _, status in _timing(log, "director")] == ["user_skipped"]


async def test_a_writer_skipped_mid_stream_keeps_its_draft_for_the_editor(client, llm_mock):
    cid = "conv-skip-writer"
    token = await _directed_conversation(client, llm_mock, cid)
    await client.post_checked(
        "/api/interactive-fragments",
        json={
            "id": "tighten",
            "label": "tighten",
            "injection_label": "Tighten",
            "description": "Tighten the prose.",
            "field_type": "recast",
            "required": False,
            "enabled": True,
            "sort_order": 1,
        },
    )
    llm_mock.enqueue_writer(REPLY)
    edit = {"patches": [{"find": "barely a whisper", "replace": "a low murmur"}]}
    llm_mock.enqueue_recast([{"id": "r1", "type": "function", "function": {"name": "editor_find_replace", "arguments": edit}}])
    events: list[dict] = []

    async for event in handle_turn(cid, "hello", abort_token=token):
        events.append(event)
        # The Writer is skippable only once its first visible token has streamed.
        if event["event"] == "token":
            assert token.skip_targets()[-1]["step"] == "writer"
        if event["event"] == "skippable" and [scope["step"] for scope in event["data"]["scopes"]] == ["writer"]:
            assert token.skip(event["data"]["scopes"][0]["id"])

    assert not token.is_aborted
    assert events[-1]["event"] == "done"
    # The cut Writer kept what it had streamed, and the Editor still edited it.
    assert [name for name, _ in llm_mock.calls if name in ("writer", "recast")] == ["writer", "recast"]
    [reply] = [message for message in await dbmod.get_messages(cid) if message["role"] == "assistant"]
    assert reply["content"] == "Her voice was a low murmur."
    log = await client.get_json(f"/api/conversations/{cid}/messages/{reply['id']}/director-log")
    assert _timing(log, "writer") == [("Writer", "user_skipped")]
    assert ("tighten", "completed") in _timing(log, "editor")


async def test_a_skipped_recast_fragment_leaves_the_next_one_to_run(client, llm_mock):
    cid = "conv-skip-recast"
    token = await _directed_conversation(client, llm_mock, cid)
    for order, fid in enumerate(("first_fix", "second_fix"), 1):
        await client.post_checked(
            "/api/interactive-fragments",
            json={
                "id": fid,
                "label": fid,
                "injection_label": fid,
                "description": "Tighten the prose.",
                "field_type": "recast",
                "required": False,
                "enabled": True,
                "sort_order": order,
            },
        )
    llm_mock.enqueue_writer(REPLY)
    # Only the second call answers: the first is cut before it reads its response.
    edit = {"patches": [{"find": "barely a whisper", "replace": "a low murmur"}]}
    llm_mock.enqueue_recast([{"id": "r2", "type": "function", "function": {"name": "editor_find_replace", "arguments": edit}}])
    gate = llm_mock.gate("recast")

    events = await _run_skipping(cid, token, gate, "recast")

    assert events[-1]["event"] == "done" and not token.is_aborted
    # The first fragment's cut call changed nothing; the second still ran on the Writer's draft.
    [reply] = [message for message in await dbmod.get_messages(cid) if message["role"] == "assistant"]
    assert reply["content"] == "Her voice was a low murmur."
    log = await client.get_json(f"/api/conversations/{cid}/messages/{reply['id']}/director-log")
    assert _timing(log, "editor") == [("first_fix", "user_skipped"), ("second_fix", "completed")]
