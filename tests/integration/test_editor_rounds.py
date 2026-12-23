"""How many model calls the Output Auditor spends on a reply, and what its lane tells the chat template."""

import pytest

from backend.analysis.audit import AUDIT_TYPES
from backend.database import create_conversation, get_messages

_FLAGGED = [f"{who} was barely a whisper." for who in ("Her voice", "His answer", "The reply")]


def _call(name: str, **arguments) -> dict:
    return {"tool_calls": [{"id": "edit", "type": "function", "function": {"name": name, "arguments": arguments}}]}


async def _turn(client, llm_mock, cid: str, draft: str, edits: list[dict], **settings) -> list[dict]:
    await client.put_checked(
        "/api/settings",
        json={
            "enable_agent": True,
            "enabled_tools": {"direct_scene": False, "editor_apply_patch": True},
            "editor_audit_toggles": {key: key == "banned_phrases" for key in AUDIT_TYPES},
            **settings,
        },
    )
    llm_mock.enqueue_writer(draft)
    for edit in edits:
        llm_mock.enqueue_editor(edit)
    await client.post_checked(f"/api/conversations/{cid}/send", json={"content": "Hi", "attachments": []})
    return [call for call in llm_mock.captured if call["pass"] == "editor"]


async def _conversation() -> str:
    await create_conversation("rounds", "Rounds", "Iris", "A rainy archive.")
    return "rounds"


async def test_the_last_issue_still_gets_another_round(client, llm_mock):
    cid = await _conversation()
    edits = [
        _call("editor_apply_patch", patches=[{"id": 1, "replace": "She whispers."}, {"id": 2, "replace": "He nods."}]),
        # The follow-up report numbers what is left from 1 again.
        _call("editor_apply_patch", patches=[{"id": 1, "replace": "Nobody replies."}]),
    ]
    editor = await _turn(client, llm_mock, cid, " ".join(_FLAGGED), edits)

    assert len(editor) == 2
    assert (await get_messages(cid))[-1]["content"] == "She whispers. He nods. Nobody replies."


@pytest.mark.parametrize("writer_reasons", [False, True])
async def test_every_call_on_a_lane_renders_history_alike(client, llm_mock, writer_reasons):
    """Off everywhere, the empty thought stays in history so the Editor reuses the draft. With one pass reasoning, no call
    asks for it: the reasoning-off calls would otherwise render another history than the reasoning one."""
    cid = await _conversation()
    await _turn(
        client,
        llm_mock,
        cid,
        _FLAGGED[0],
        [_call("editor_apply_patch", patches=[{"id": 1, "replace": "She whispered."}])],
        reasoning_enabled_passes={"director": False, "writer": writer_reasons, "editor": False},
    )

    assert {"writer", "editor"} <= {call["pass"] for call in llm_mock.captured}
    asked = [call["params"]["chat_template_kwargs"].get("preserve_thinking") for call in llm_mock.captured]
    assert set(asked) == {None if writer_reasons else True}
