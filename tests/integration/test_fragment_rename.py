"""Renaming a fragment id carries every chat record that names it."""

import backend.database as dbmod
from backend.api.work_registry import work_registry


async def _active_state(cid: str) -> dict[str, list[str]]:
    path = await dbmod.get_messages(cid)
    view = await dbmod.fold_path_state(cid, [m["id"] for m in path])
    return {fid: [entry.text for entry in view.active(fid)] for fid in view.entries}


async def test_interactive_rename_carries_state_cooldowns_and_decision_records(client, db):
    await client.post_checked(
        "/api/interactive-fragments",
        json={
            "id": "threads",
            "label": "Threads",
            "description": "Track threads.",
            "field_type": "state",
            "state_mode": "entries",
            "state_update": "manual",
            "injection_label": "Threads",
        },
    )
    other = await dbmod.create_profile("Other", copy_from=await dbmod.get_active_profile_id())
    assert other is not None
    cid = "conv-rename"
    await dbmod.create_conversation(cid, "rename", "Bot", "")
    records = {
        "version": 2,
        "evaluations": [{"fragment_id": "threads", "point": "threads", "point_label": "Threads", "guidance": "ü"}],
        "skipped": [{"fragment_id": "threads"}],
    }
    await dbmod.add_message(
        cid,
        "assistant",
        "Greeting.",
        0,
        fragment_cooldowns={"threads": 2, "keep": 1},
        decision_evaluations=records,
        decision_cooldowns={"threads": 1},
        advance_leaf=True,
    )
    await client.post_checked(f"/api/conversations/{cid}/state", json={"fragment_id": "threads", "op": "add", "text": "x"})

    renamed = await client.put_json("/api/interactive-fragments/threads", json={"id": "plot_threads", "label": "Plot"})

    assert (renamed["id"], renamed["label"]) == ("plot_threads", "Plot")
    assert await dbmod.get_interactive_fragment("threads", other["id"]) is None
    assert await dbmod.get_interactive_fragment("plot_threads", other["id"]) is not None
    assert await _active_state(cid) == {"plot_threads": ["x"]}
    message = (await dbmod.get_messages(cid))[0]
    assert message["fragment_cooldowns"] == {"keep": 1, "plot_threads": 2}
    assert message["decision_cooldowns"] == {"plot_threads": 1}
    stored = dbmod.decision_evaluations_of(message)
    assert stored["evaluations"] == [{**records["evaluations"][0], "fragment_id": "plot_threads", "point": "plot_threads"}]
    assert stored["skipped"] == [{"fragment_id": "plot_threads"}]


async def test_refused_rename_changes_nothing(client, db):
    base = {"description": "d", "field_type": "string", "injection_label": "X"}
    await client.post_checked("/api/interactive-fragments", json={"id": "alpha", "label": "A", **base})
    await client.post_checked("/api/fragments", json={"id": "beta", "label": "B", "prompt_text": "p", "description": ""})

    for new_id in ("beta", "retire"):
        await client.put_checked("/api/interactive-fragments/alpha", json={"id": new_id, "label": "Z"}, expected_status=400)
    await client.put_checked("/api/fragments/beta", json={"id": "alpha"}, expected_status=400)
    stream = await work_registry.begin_stream("conv-running", None, None)
    try:
        await client.put_checked("/api/interactive-fragments/alpha", json={"id": "gamma", "label": "Z"}, expected_status=409)
    finally:
        work_registry.finish_stream("conv-running", stream)

    assert (await dbmod.get_interactive_fragment("alpha"))["label"] == "A"
    assert await dbmod.get_mood_fragment("beta") is not None


async def test_mood_rename_carries_active_moods_and_random_picks(client, db):
    await client.post_checked("/api/fragments", json={"id": "calm", "label": "Calm", "prompt_text": "p", "description": ""})
    cid = "conv-mood-rename"
    await dbmod.create_conversation(cid, "rename", "Bot", "")
    await dbmod.update_director_state(cid, ["calm"], macro_choices={"mood:calm:{{random::a::b}}:0": "a", "other": "b"})

    await client.put_checked("/api/fragments/calm", json={"id": "serene"})

    state = await dbmod.get_director_state(cid)
    assert state["active_moods"] == ["serene"]
    assert state["macro_choices"] == {"mood:serene:{{random::a::b}}:0": "a", "other": "b"}
