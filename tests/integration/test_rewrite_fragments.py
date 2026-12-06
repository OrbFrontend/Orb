"""Conversation-turn coverage for rewrite interactive fragments."""

import backend.database as dbmod
from backend.pipeline import handle_turn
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


async def test_the_length_guard_condition_rewrites_only_a_long_draft_and_asks_the_judge_only_then(
    client, llm_mock, monkeypatch
):
    cid = "conv-condition"
    await dbmod.create_conversation(cid, "condition", "Bot", "a scenario")
    await client.put("/api/settings", json={"enable_agent": True})
    await _configure_judge(client)
    judge = _Judge(monkeypatch, 0.9)
    await client.put_checked(
        "/api/interactive-fragments/length_guard",
        json={"enabled": True, "gate_script": "words > 5", "gate_question": "Does the reply ramble?"},
    )

    llm_mock.enqueue_writer("Short reply.")
    short = await _drain(handle_turn(cid, "hello"))

    # A condition that does not hold skips the fragment before the Judge is asked, and says why in the Inspector.
    assert judge.states == []
    assert not any(call["pass"] == "editor" for call in llm_mock.captured)
    assert _records(short, "fragment_condition") == [
        {
            "fragment_id": "length_guard",
            "label": "Length Guard",
            "condition": "words > 5",
            "values": {"words": "2"},
            "passed": 0,
        }
    ]

    llm_mock.enqueue_writer("She walked in, looked around, and sat down slowly.")
    llm_mock.enqueue_editor(_rewrite("She sat."))
    long = await _drain(handle_turn(cid, "again"))

    assert len(judge.states) == 1
    [editor_call] = [call for call in llm_mock.captured if call["pass"] == "editor"]
    prompt = editor_call["messages"][-1]["content"]
    assert "Shorten it to the word limit shown below and use at most 4 paragraphs.\nwords > 5 (words = 9)" in prompt
    assert "Preserve the author's voice, vocabulary, creative word choices and all key story beats." in prompt
    assert [record["passed"] for record in _records(long, "fragment_condition")] == [1]
    assistant = [message for message in await dbmod.get_messages(cid) if message["role"] == "assistant"][-1]
    assert assistant["content"] == "She sat."


async def test_a_feedback_fragment_whose_condition_fails_leaves_the_live_view(client, llm_mock):
    cid = "conv-feedback-condition"
    await dbmod.create_conversation(cid, "feedback", "Bot", "a scenario")
    await client.put("/api/settings", json={"enable_agent": True})
    await client.put_checked(
        "/api/interactive-fragments/suggested_actions", json={"enabled": True, "gate_script": "words > 100"}
    )
    await client.post_checked(
        "/api/interactive-fragments",
        json={
            "id": "weather_note",
            "label": "Weather",
            "injection_label": "Weather",
            "description": "Name the weather; it matched {{condition}}.",
            "field_type": "feedback",
            "gate_script": 'contains("rain")',
        },
    )
    llm_mock.enqueue_writer("Rain hammered the roof.")
    llm_mock.enqueue_feedback(
        [{"type": "function", "function": {"name": "give_feedback", "arguments": {"weather_note": "Wet."}}}]
    )

    events = await _drain(handle_turn(cid, "hello"))

    [feedback_call] = [call for call in llm_mock.captured if call["pass"] == "feedback"]
    prompt = feedback_call["messages"][-1]["content"]
    assert 'it matched contains("rain") (contains("rain") = true).' in prompt
    assert "suggested_actions" not in prompt
    # The shared tools blob still offers every defined feedback fragment, so the cached prefix is unchanged.
    feedback_tool = next(tool for tool in feedback_call["tools"] if tool["function"]["name"] == "give_feedback")
    assert "suggested_actions" in feedback_tool["function"]["parameters"]["properties"]
    assert [(record["fragment_id"], record["passed"]) for record in _records(events, "fragment_condition")] == [
        ("suggested_actions", 0),
        ("weather_note", 1),
    ]


async def test_an_invalid_condition_is_refused_with_its_reason(client):
    response = await client.put("/api/interactive-fragments/length_guard", json={"gate_script": 'matches("(")'})
    assert response.status_code == 422 and response.json()["detail"].startswith("Condition: Bad pattern")
    response = await client.put("/api/interactive-fragments/length_guard", json={"gate_script": "__import__('os')"})
    assert response.status_code == 422 and "Unknown function" in response.json()["detail"]
