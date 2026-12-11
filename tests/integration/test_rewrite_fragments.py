"""Conversation-turn coverage for rewrite interactive fragments."""

import backend.database as dbmod
from backend.pipeline import handle_magic_rewrite, handle_turn
from backend.pipeline.passes.editor.prompts import draft_bounds
from tests.integration.test_recast_fragments import _configure_judge, _Judge


def test_draft_bounds_quote_exact_bounded_source_excerpts():
    assert draft_bounds("  Một\n  hai.  ") == "`Một\n  hai.`"
    assert draft_bounds("a b c d e f g h i j k") == "`a b c d e...g h i j k`"
    draft = "「雨が降る。」" * 200
    assert draft_bounds(draft) == f"`{draft[:48]}...{draft[-48:]}`"


async def _drain(agen) -> list[dict]:
    return [event async for event in agen]


async def _create_fragment(client, fid: str, field_type: str, sort_order: int) -> None:
    await client.post_checked(
        "/api/interactive-fragments",
        json={
            "id": fid,
            "label": fid,
            "injection_label": fid.replace("_", " ").title(),
            "description": f"Do the {fid} edit.",
            "field_type": field_type,
            "required": False,
            "enabled": True,
            "sort_order": sort_order,
        },
    )


def _find_replace(find: str, replace: str) -> list[dict]:
    patches = [{"find": find, "replace": replace}]
    return [{"id": find, "type": "function", "function": {"name": "editor_find_replace", "arguments": {"patches": patches}}}]


def _rewrite(text: str) -> dict:
    call = {"id": "rw", "type": "function", "function": {"name": "editor_rewrite", "arguments": {"rewritten_text": text}}}
    return {"role": "assistant", "content": "", "tool_calls": [call]}


async def test_rewrite_runs_between_recasts_in_sort_order_and_replaces_the_draft(client, llm_mock):
    cid = "conv-rewrite"
    await dbmod.create_conversation(cid, "rewrite", "Bot", "a scenario")
    await client.put("/api/settings", json={"enable_agent": True})
    await _create_fragment(client, "after_rewrite", "recast", 3)
    await _create_fragment(client, "present_tense", "rewrite", 2)
    await _create_fragment(client, "before_rewrite", "recast", 1)

    llm_mock.enqueue_writer("She walked in. She sat down.")
    llm_mock.enqueue_recast(_find_replace("walked in", "strode in"))
    # Padded: the rewrite is stripped before it replaces the draft.
    llm_mock.enqueue_editor(_rewrite("  She strides in and sits.\n"))
    llm_mock.enqueue_recast(_find_replace("sits", "takes a seat"))

    events = await _drain(handle_turn(cid, "hello"))

    edit_calls = [call for call in llm_mock.captured if call["pass"] in ("recast", "editor")]
    writer_call = next(call for call in llm_mock.captured if call["pass"] == "writer")
    assert [call["tool_choice"]["function"]["name"] for call in edit_calls] == [
        "editor_find_replace",
        "editor_rewrite",
        "editor_find_replace",
    ]
    # Forcing editor_rewrite rides the Writer's tools blob unchanged.
    assert all(call["tools"] == writer_call["tools"] for call in edit_calls)
    # Each fragment sees the draft the one before it left.
    assert [call["messages"][-2]["content"] for call in edit_calls] == [
        "She walked in. She sat down.",
        "She strode in. She sat down.",
        "She strides in and sits.",
    ]
    assert "editor_rewrite" in edit_calls[1]["messages"][-1]["content"]
    assert "## Present Tense" in edit_calls[1]["messages"][-1]["content"]

    assert [event["data"]["step"] for event in events if event.get("event") == "step_start"] == [
        "director",
        "writer",
        "recast",
        "rewrite",
        "recast",
    ]
    [editor_done] = [event for event in events if event.get("event") == "editor_done"]
    assert [call["name"] for call in editor_done["data"]["tool_calls"]] == [
        "editor_find_replace",
        "editor_rewrite",
        "editor_find_replace",
    ]
    assistant = [message for message in await dbmod.get_messages(cid) if message["role"] == "assistant"][-1]
    assert assistant["content"] == "She strides in and takes a seat."


async def test_merged_editor_calls_run_every_rewrite_then_every_recast(client, llm_mock):
    cid = "conv-rewrite-merged"
    await dbmod.create_conversation(cid, "merged", "Bot", "a scenario")
    await client.put("/api/settings", json={"enable_agent": True, "editor_individual_fragments": False})
    await _create_fragment(client, "after_rewrite", "recast", 3)
    await _create_fragment(client, "present_tense", "rewrite", 2)
    await _create_fragment(client, "before_rewrite", "recast", 1)
    await _create_fragment(client, "shout", "rewrite", 4)

    llm_mock.enqueue_writer("She walked in. She sat down.")
    llm_mock.enqueue_editor(_rewrite("She strides in and sits."))
    llm_mock.enqueue_recast([*_find_replace("strides", "storms"), *_find_replace("sits", "takes a seat")])

    events = await _drain(handle_turn(cid, "hello"))

    edit_calls = [call for call in llm_mock.captured if call["pass"] in ("recast", "editor")]
    assert [call["tool_choice"]["function"]["name"] for call in edit_calls] == ["editor_rewrite", "editor_find_replace"]
    rewrite_prompt, recast_prompt = (call["messages"][-1]["content"] for call in edit_calls)
    # Each call carries every fragment of its kind, in sort_order, under its own heading.
    assert "tasks below" in rewrite_prompt and rewrite_prompt.index("## Present Tense") < rewrite_prompt.index("## Shout")
    assert recast_prompt.index("## Before Rewrite") < recast_prompt.index("## After Rewrite")
    assert edit_calls[1]["messages"][-2]["content"] == "She strides in and sits."

    assert [event["data"]["step"] for event in events if event.get("event") == "step_start"] == [
        "director",
        "writer",
        "rewrite",
        "recast",
    ]
    assistant = [message for message in await dbmod.get_messages(cid) if message["role"] == "assistant"][-1]
    assert assistant["content"] == "She storms in and takes a seat."


async def test_post_writer_fragments_off_skips_every_fragment_after_the_writer(client, llm_mock):
    cid = "conv-editor-off"
    await dbmod.create_conversation(cid, "editor off", "Bot", "a scenario")
    await client.put("/api/settings", json={"enable_agent": True, "editor_reply_edits_enabled": False})
    await _create_fragment(client, "present_tense", "rewrite", 1)
    await _create_fragment(client, "tidy", "recast", 2)
    await _create_fragment(client, "critique", "feedback", 3)
    await client.post_checked(
        "/api/interactive-fragments",
        json={
            "id": "threads",
            "label": "Threads",
            "description": "Open threads.",
            "field_type": "state",
            "state_mode": "entries",
            "state_update": "after_reply",
            "injection_label": "Threads",
        },
    )
    llm_mock.enqueue_writer("She walked in.")

    await _drain(handle_turn(cid, "hello"))

    assert not [call for call in llm_mock.captured if call["pass"] in ("recast", "editor", "feedback", "state")]
    assistant = [message for message in await dbmod.get_messages(cid) if message["role"] == "assistant"][-1]
    assert assistant["content"] == "She walked in."


async def test_structural_repetition_rewrites_without_the_length_guard(client, llm_mock):
    cid = "conv-structural"
    await dbmod.create_conversation(cid, "structural", "Bot", "a scenario")
    # The audit runs with its patch tool on and a phrase bank present; the seeded Length Guard fragment stays off.
    await client.put("/api/settings", json={"enable_agent": True, "enabled_tools": {"editor_apply_patch": True}})
    await dbmod.add_phrase_group(["a sharp intake of breath"])
    # Different words, same layout: a narration paragraph, then a line of dialogue.
    earlier = 'Mara crossed the yard and counted the lamps.\n\n"Who left the gate open?" she asked.'
    draft = 'Rain hammered the mill roof while Tomas waited.\n\n"Anyone inside?" he called.'
    user, _ = await dbmod.add_message(cid, "user", "Then?", 0)
    reply, _ = await dbmod.add_message(cid, "assistant", earlier, 1, parent_id=user)
    await dbmod.set_active_leaf(cid, reply)

    llm_mock.enqueue_writer(draft)
    llm_mock.enqueue_editor(_rewrite("Lamps lit the yard one by one as she walked it, and the gate stopped her."))

    await _drain(handle_turn(cid, "And after?"))

    [editor_call] = [call for call in llm_mock.captured if call["pass"] == "editor"]
    assert editor_call["tool_choice"]["function"]["name"] == "editor_rewrite"
    prompt = editor_call["messages"][-1]["content"]
    assert "Use `editor_rewrite` to rewrite the whole draft." in prompt
    assert "limits" not in prompt
    assistant = [message for message in await dbmod.get_messages(cid) if message["role"] == "assistant"][-1]
    assert assistant["content"] == "Lamps lit the yard one by one as she walked it, and the gate stopped her."


def _records(events: list[dict], name: str) -> list[dict]:
    calls = [call for event in events if event.get("event") == "editor_done" for call in event["data"]["tool_calls"]]
    return [call["arguments"] for call in calls if call["name"] == name]


async def test_a_feedback_fragment_whose_condition_fails_leaves_the_live_view(client, llm_mock):
    cid = "conv-feedback-condition"
    await dbmod.create_conversation(cid, "feedback", "Bot", "a scenario")
    await client.put("/api/settings", json={"enable_agent": True})
    await client.put_checked(
        "/api/interactive-fragments/suggested_actions", json={"enabled": True, "gate_script": "ai(0).words > 100"}
    )
    await client.post_checked(
        "/api/interactive-fragments",
        json={
            "id": "weather_note",
            "label": "Weather",
            "injection_label": "Weather",
            "description": "Name the weather. The fragment ran because {{condition}}.",
            "field_type": "feedback",
            "gate_script": 'ai(0).contains("rain")',
        },
    )
    llm_mock.enqueue_writer("Rain hammered the roof.")
    llm_mock.enqueue_feedback(
        [{"type": "function", "function": {"name": "give_feedback", "arguments": {"weather_note": "Wet."}}}]
    )

    events = await _drain(handle_turn(cid, "hello"))

    [feedback_call] = [call for call in llm_mock.captured if call["pass"] == "feedback"]
    prompt = feedback_call["messages"][-1]["content"]
    assert 'The fragment ran because the reply contains "rain".' in prompt
    assert "suggested_actions" not in prompt
    # The shared tools blob still offers every defined feedback fragment, so the cached prefix is unchanged.
    feedback_tool = next(tool for tool in feedback_call["tools"] if tool["function"]["name"] == "give_feedback")
    assert "suggested_actions" in feedback_tool["function"]["parameters"]["properties"]
    assert [(record["fragment_id"], record["passed"]) for record in _records(events, "fragment_condition")] == [
        ("suggested_actions", 0),
        ("weather_note", 1),
    ]


async def test_a_steered_regenerate_condition_reads_the_original_message_before_the_steering(client, llm_mock):
    cid = "conv-steered-condition"
    await dbmod.create_conversation(cid, "steered", "Bot", "a scenario")
    await client.put("/api/settings", json={"enable_agent": True})
    await client.put_checked("/api/interactive-fragments/suggested_actions", json={"enabled": False})
    await client.post_checked(
        "/api/interactive-fragments",
        json={
            "id": "branch_note",
            "label": "Branch",
            "injection_label": "Branch",
            "description": "Add a note.",
            "field_type": "feedback",
            "gate_script": 'user(0).contains("shorter") and user(1).contains("lantern") and ai(1).contains("greeting")',
        },
    )
    greeting, _ = await dbmod.add_message(cid, "assistant", "The greeting.", 0)
    asked, _ = await dbmod.add_message(cid, "user", "Light the lantern?", 1, parent_id=greeting)
    replaced, _ = await dbmod.add_message(cid, "assistant", "The replaced reply.", 2, parent_id=asked)
    await dbmod.set_active_leaf(cid, replaced)
    llm_mock.enqueue_writer("A new reply.")
    llm_mock.enqueue_feedback(
        [{"type": "function", "function": {"name": "give_feedback", "arguments": {"branch_note": "Noted."}}}]
    )

    events = await _drain(handle_magic_rewrite(cid, replaced, "shorter"))

    # user(0) is the steering, user(1) the message the replaced reply answered, and ai(1) skips the replaced reply.
    [record] = _records(events, "fragment_condition")
    assert record["passed"] == 1, record


async def test_an_invalid_condition_is_refused_with_its_reason(client):
    response = await client.put("/api/interactive-fragments/length_guard", json={"gate_script": 'ai(0).count_pattern("(")'})
    assert response.status_code == 422 and response.json()["detail"].startswith("Condition: Bad pattern")
    response = await client.put("/api/interactive-fragments/length_guard", json={"gate_script": "__import__('os')"})
    assert response.status_code == 422 and "Unknown function" in response.json()["detail"]


async def _strict_turn(
    client, llm_mock, cid: str, rewrites: list[str], gates: dict | None = None
) -> tuple[list[dict], list[dict]]:
    await dbmod.create_conversation(cid, "strict", "Bot", "a scenario")
    await client.put("/api/settings", json={"enable_agent": True})
    await client.post_checked(
        "/api/interactive-fragments",
        json={
            "id": "shorten",
            "label": "Shorten",
            "injection_label": "Shorten",
            "description": "Too long: {{condition}}",
            "field_type": "rewrite",
            **(gates or {"gate_script": "ai(0).words > 3", "gate_script_strict": True}),
        },
    )
    llm_mock.enqueue_writer("one two three four five six")
    for text in rewrites:
        llm_mock.enqueue_editor(_rewrite(text))
    events = await _drain(handle_turn(cid, "hello"))
    return events, [call for call in llm_mock.captured if call["pass"] == "editor"]


async def test_a_strict_rewrite_edits_again_until_its_condition_stops_holding(client, llm_mock):
    events, edit_calls = await _strict_turn(client, llm_mock, "conv-strict", ["one two three four five", "one two"])

    # The retry sees its own last edit, and {{condition}} reads that edit's values.
    assert [call["messages"][-2]["content"] for call in edit_calls] == [
        "one two three four five six",
        "one two three four five",
    ]
    assert "(found 5)" in edit_calls[1]["messages"][-1]["content"]
    records = _records(events, "fragment_condition")
    assert [(record["passed"], record.get("attempt")) for record in records] == [(1, None), (1, 2), (0, 3)]
    assert not _records(events, "fragment_strict")
    assistant = [m for m in await dbmod.get_messages("conv-strict") if m["role"] == "assistant"][-1]
    assert assistant["content"] == "one two"


async def test_a_strict_rewrite_stops_after_its_retries(client, llm_mock):
    long = ["one two three four five", "one two three four", "a b c d e", "w x y z"]
    events, edit_calls = await _strict_turn(client, llm_mock, "conv-strict-cap", [*long, "never used"])

    assert len(edit_calls) == 4
    assert _records(events, "fragment_strict") == [
        {"fragment_id": "shorten", "label": "Shorten", "edits": 4, "reason": "edit_limit"}
    ]
    assistant = [m for m in await dbmod.get_messages("conv-strict-cap") if m["role"] == "assistant"][-1]
    assert assistant["content"] == "w x y z"


async def test_a_strict_judge_gate_retries_while_the_lenient_condition_still_holds(client, llm_mock, monkeypatch):
    await _configure_judge(client)
    judge = _Judge(monkeypatch, 0.9)
    gates = {"gate_script": "ai(0).words > 3", "gate_question": "Is it long?", "gate_question_strict": True}
    # The second edit changes nothing, so it is not judged again; the fourth leaves the condition unmet, which ends it.
    rewrites = ["a b c d e", "a b c d e", "a b c d", "a b"]
    events, edit_calls = await _strict_turn(client, llm_mock, "conv-strict-judge", rewrites, gates)

    assert len(edit_calls) == 4 and len(judge.states) == 3
    records = _records(events, "fragment_condition")
    assert [(record["passed"], record.get("attempt")) for record in records] == [(1, None), (1, 2), (1, 4), (0, 5)]
    # Each edit is told the values the draft it edits has.
    found = ["(found 6)", "(found 5)", "(found 5)", "(found 4)"]
    assert all(text in call["messages"][-1]["content"] for text, call in zip(found, edit_calls, strict=True))
    assert not _records(events, "fragment_strict")
    assistant = [m for m in await dbmod.get_messages("conv-strict-judge") if m["role"] == "assistant"][-1]
    assert assistant["content"] == "a b"
