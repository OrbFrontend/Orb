"""Run real image-gen select/compose calls beside a chat turn, stubbing rendering only.

Seed persona and constant lore so teardown can detect off-turn prefix drift.
"""

import base64
import io
import json

from PIL import Image

from backend.database import (
    create_lorebook_entry,
    create_user_persona,
    create_world,
    get_messages,
    get_workflow_attachment_by_id,
    update_settings,
)
from backend.workflows import set_workflow_character_state, set_workflow_config
from backend.workflows.image_gen.config import DEFAULT_SCENE_SKILLS
from backend.workflows.image_gen.engine import ImageResult


def _tc(name: str, args: dict) -> list[dict]:
    return [{"id": "t1", "type": "function", "function": {"name": name, "arguments": json.dumps(args)}}]


def _enqueue(llm_mock, name: str, **args) -> None:
    llm_mock.enqueue_workflow({"tool_calls": _tc(name, args)})


_DONE_REVIEW = {"critique": "", "done": True, "reseed": False, "scene": None, "unwanted": None}


async def _configure(**extra) -> None:
    await set_workflow_config(
        "image_gen",
        {"source": "external_comfy", "default_style": "anime", "external_comfy": {"api_url": "http://127.0.0.1:8188"}, **extra},
    )


async def _last_reply(cid: str) -> int:
    return next(m["id"] for m in reversed(await get_messages(cid)) if m["role"] == "assistant")


def _attachment_id(response) -> int:
    return int(response.text.partition('"attachment_id":')[2].partition("}")[0])


async def _armed_conversation(client, llm_mock) -> tuple[str, str]:
    """A conversation with one genuine chat turn on a writer lane and a separate agent lane.

    Returns ``(conversation_id, card_id)``.
    """
    writer_endpoint = await client.post_checked("/api/endpoints", json={"url": "http://writer.local", "api_key": "writer-key"})
    writer_config_id = writer_endpoint.json()["active_model_config_id"]
    await client.put_checked(f"/api/models/{writer_config_id}", json={"model_name": "writer-model"})

    agent_endpoint = await client.post_checked("/api/endpoints", json={"url": "http://agent.local", "api_key": "agent-key"})
    agent_config_id = agent_endpoint.json()["agent_active_model_config_id"]
    await client.put_checked(f"/api/models/{agent_config_id}", json={"model_name": "agent-model", "reasoning_effort": "high"})

    resp = await client.put_checked(
        "/api/settings",
        json={
            "active_endpoint_id": writer_endpoint.json()["id"],
            "enable_agent": True,
            "agent_same_as_writer": False,
            "agent_endpoint_id": agent_endpoint.json()["id"],
            "enabled_tools": {"direct_scene": True, "editor_apply_patch": True},
        },
    )

    # Prefix-shaping state the off-turn builder must reproduce byte-for-byte.
    persona = await create_user_persona({"name": "Chi", "description": "A curious visitor."})
    await update_settings({"active_persona_id": persona["id"]})
    world = await create_world({"name": "Archive"})
    await create_lorebook_entry(world["id"], {"name": "Canon", "content": "The moon is shattered.", "constant": True})

    card_id = await client.create(
        "/api/characters",
        json={
            "name": "Iris",
            "description": "{{char}} is a tired librarian who guards {{user}}.",
            "first_mes": "The archive is quiet tonight, {{user}}.",
            "scenario": "A rainy archive.",
        },
    )
    cid = await client.create("/api/conversations", json={"character_card_id": card_id})

    # One genuine chat turn establishes the conversation's cached prefix.
    llm_mock.enqueue_writer("She sits by the rain-streaked window.")
    llm_mock.enqueue_editor(None)
    resp = await client.post_checked(f"/api/conversations/{cid}/send", json={"content": "I step inside.", "attachments": []})
    _ = resp.text
    return cid, card_id


async def _fake_render(adapter, request, **kwargs):
    return ImageResult(
        image_bytes=b"\x89PNG\r\n\x1a\nimage",
        mime="image/png",
        backend_info={"source": "external_comfy", "workflow_id": "user_a", "backend_model": "a.safetensors"},
    )


async def test_composer_forced_calls_ride_the_turn_prefix(client, llm_mock, monkeypatch):
    cid, card_id = await _armed_conversation(client, llm_mock)

    await _configure(scene_skills_enabled=True, prompter_reasoning=True)  # both forced calls (select + compose) must fire
    await set_workflow_character_state(card_id, "image_gen", {"appearance_prompt": "long silver hair"})

    monkeypatch.setattr("backend.workflows.image_gen.hooks.resolve_and_generate", _fake_render)

    _enqueue(llm_mock, "read_image_skills", **{"skill_ids": ["first_person_hug"], "visible_subjects": ["Iris"]})
    _enqueue(
        llm_mock,
        "compose_image_prompt",
        **{"scene": "1girl, sitting, window, rain, night", "unwanted": "", "visible_subjects": ["Iris"]},
    )

    resp = await _generate(client, cid, await _last_reply(cid))
    assert "event: image_gen_done" in resp.text
    attachment = await get_workflow_attachment_by_id(_attachment_id(resp))
    generation = json.loads(attachment["generation_metadata"])
    consumption = json.loads(attachment["consumption_metadata"])
    # Read the label off the shipped library rather than restating it: the recorded
    # metadata must track the seeded skill, and the wording is retuned often.
    hug = next(skill for skill in DEFAULT_SCENE_SKILLS if skill["id"] == "first_person_hug")
    expected_skills = [{"id": hug["id"], "label": hug["label"]}]
    assert generation["composition_skills"] == expected_skills
    assert consumption["composition_skills"] == expected_skills

    # Vacuity guards: the forced calls really reached the client boundary, ship the workflow's own tools blob and force via
    # tool_choice (the pipeline pattern -- a chat model needs the real tool, not tools=None), and share the conversation identity
    # the teardown invariant groups by -- so system-prefix parity with the chat turn is enforced there for every off-turn call
    # site.
    wf = [c for c in llm_mock.captured if c["pass"] == "workflow"]
    assert len(wf) == 2, "composer must issue select + compose through the real forced-call stack"
    history = wf[0]["messages"][:-1]
    assert wf[1]["messages"][:-1] == history
    assert all(c["params"]["cache_prefix_len"] == len(history) for c in wf)
    writer = next(c for c in llm_mock.captured if c["pass"] == "writer")
    agent_pass = next(c for c in llm_mock.captured if c["pass"] == "director")
    assert writer["endpoint"] == "http://writer.local"
    assert writer["model"] == "writer-model"
    blobs = set()
    for c in wf:
        names = [t["function"]["name"] for t in (c["tools"] or [])]
        assert names == ["read_image_skills", "compose_image_prompt", "refine_image_prompt"], (
            "off-turn calls must ship the workflow's own tools blob, not tools=None — "
            "most chat models won't reliably call a tool they were never given"
        )
        assert isinstance(c["tool_choice"], dict), "the off-turn call forces its tool via tool_choice"
        assert c["endpoint"] == "http://agent.local"
        assert c["model"] == "agent-model"
        assert c["messages"][0] == agent_pass["messages"][0]
        assert c["messages"][0] == writer["messages"][0]
        assert c["params"]["reasoning"] == {"enabled": True}
        assert c["params"]["thinking"] == {"type": "enabled"}
        blobs.add(json.dumps(c["tools"], sort_keys=True))
        assert c["messages"][1] == agent_pass["messages"][1], (
            "off-turn call lost the conversation's history head — the teardown invariant would "
            "silently group it apart from the chat turn instead of comparing prefixes"
        )
    assert len(blobs) == 1, "select and compose must ship the byte-identical blob so they reuse each other's prefix"


async def test_each_review_extends_the_thread_before_it(client, llm_mock, monkeypatch):
    """Refinement is one growing thread on the agent lane: a review must resend every
    earlier call byte for byte and add only its own turn, or each review re-bills the
    renders before it. Each replayed call is answered by exactly one tool result, which
    says when the render came from a new seed but never which seed."""
    cid, card_id = await _armed_conversation(client, llm_mock)
    await _configure(refine_turns=2)
    await set_workflow_character_state(card_id, "image_gen", {"appearance_prompt": "long silver hair"})
    seeds: list[int] = []

    async def render(adapter, request, **kwargs):
        seeds.append(request.seed)
        return await _fake_render(adapter, request, **kwargs)

    monkeypatch.setattr("backend.workflows.image_gen.hooks.resolve_and_generate", render)
    _enqueue(
        llm_mock,
        "compose_image_prompt",
        **{"scene": "1girl, sitting, window, rain", "unwanted": "", "visible_subjects": ["Iris"]},
    )
    _enqueue(
        llm_mock,
        "refine_image_prompt",
        **{
            "critique": "no rain visible",
            "done": False,
            "reseed": True,
            "scene": "1girl, sitting, window, heavy rain",
            "unwanted": None,
        },
    )
    _enqueue(llm_mock, "refine_image_prompt", **_DONE_REVIEW)

    assert (await _generate(client, cid, await _last_reply(cid))).text.count("event: image_gen_render") == 2

    wf = [c for c in llm_mock.captured if c["pass"] == "workflow"]
    assert [c["tool_choice"]["function"]["name"] for c in wf] == [
        "compose_image_prompt",
        "refine_image_prompt",
        "refine_image_prompt",
    ]
    assert len({json.dumps(c["tools"], sort_keys=True) for c in wf}) == 1
    history_len = len(wf[0]["messages"]) - 1
    results = []
    for earlier, later in zip(wf, wf[1:], strict=False):
        sent = earlier["messages"]
        assert later["messages"][: len(sent)] == sent, "a review must extend the call before it, byte for byte"
        assert later["params"]["cache_prefix_len"] == history_len
        assert later["params"]["cache_replay_len"] == len(sent) - history_len
        call, result, image = later["messages"][len(sent) :]
        assert call["role"] == "assistant" and result["role"] == "tool" and image["role"] == "user"
        assert result["tool_call_id"] == call["tool_calls"][0]["id"]
        results.append(result["content"])
        assert image["content"][0]["image_url"]["url"].startswith("data:image/")
    assert len(set(seeds)) == 2, "the first review asked for a new seed"
    assert ["new seed" in text for text in results] == [False, True]
    assert not any(str(seed) in text for seed in seeds for text in results)
    ids = [m["tool_calls"][0]["id"] for m in wf[-1]["messages"] if m.get("tool_calls")]
    assert ids == ["imgcall00", "imgcall01"], "synthesized ids must be nine alphanumerics; Mistral rejects any other shape"


def _png() -> bytes:
    """A real image: the prompter's copy is re-encoded, so fake bytes would not decode."""
    buffer = io.BytesIO()
    Image.new("RGB", (8, 8), (200, 40, 40)).save(buffer, "PNG")
    return buffer.getvalue()


async def _png_render(adapter, request, **kwargs):
    return ImageResult(image_bytes=_png(), mime="image/png", backend_info={"source": "external_comfy"})


def _generate(client, cid: str, mid: int):
    return client.post(
        f"/api/conversations/{cid}/workflows/image_gen/trigger",
        json={"action": "generate", "message_id": mid, "style_id": "anime"},
    )


async def test_the_earlier_chat_image_rides_the_compose_tail_not_the_prefix(client, llm_mock, monkeypatch):
    """Prompter reference puts the chat's last generated image in front of the compose
    request, where each review already puts its render, without its saved prompts:
    the shared prefix the selector used stays byte-identical, and the first review
    re-sends the image-bearing tail."""
    cid, _card_id = await _armed_conversation(client, llm_mock)
    monkeypatch.setattr("backend.workflows.image_gen.hooks.resolve_and_generate", _png_render)
    await _configure(prompter_reference=True)
    greeting, reply = [m["id"] for m in await get_messages(cid) if m["role"] == "assistant"]

    _enqueue(llm_mock, "compose_image_prompt", **{"scene": "1girl, earlier_scene_marker", "unwanted": "earlier_avoid_marker"})
    first = await _generate(client, cid, greeting)
    assert "event: image_gen_done" in first.text
    first_id = _attachment_id(first)
    assert isinstance(llm_mock.captured[-1]["messages"][-1]["content"], str), "nothing came before the greeting"

    await _configure(prompter_reference=True, scene_skills_enabled=True, refine_turns=1)
    _enqueue(llm_mock, "read_image_skills", **{"skill_ids": [], "visible_subjects": ["Iris"]})
    _enqueue(llm_mock, "compose_image_prompt", **{"scene": "1girl, window, rain", "unwanted": ""})
    _enqueue(llm_mock, "refine_image_prompt", **_DONE_REVIEW)
    second = await _generate(client, cid, reply)
    assert "event: image_gen_done" in second.text

    select, compose, review = [c for c in llm_mock.captured if c["pass"] == "workflow"][-3:]
    assert isinstance(select["messages"][-1]["content"], str), "the selector stays text-only"
    assert compose["messages"][:-1] == select["messages"][:-1], "the image must not move into the shared prefix"
    image, request = compose["messages"][-1]["content"]
    assert image["type"] == "image_url" and image["image_url"]["url"].startswith("data:image/jpeg;base64,")
    assert "image from earlier in this chat" in request["text"]
    earlier = json.loads((await get_workflow_attachment_by_id(first_id))["generation_metadata"])
    assert "earlier_scene_marker" in earlier["prompt"]
    assert "earlier_avoid_marker" in earlier["negative_prompt"]
    assert "earlier_scene_marker" not in request["text"]
    assert "earlier_avoid_marker" not in request["text"]
    assert "Earlier prompt:" not in request["text"]
    assert "Earlier negative prompt:" not in request["text"]
    assert review["messages"][: len(compose["messages"])] == compose["messages"], "the review re-sends the tail byte for byte"
    generation = json.loads((await get_workflow_attachment_by_id(_attachment_id(second)))["generation_metadata"])
    assert generation["prompter_reference"] == f"attachment:{first_id}"


async def test_an_upload_is_not_sent_to_the_prompter_twice(client, llm_mock, monkeypatch):
    """A user's upload already reaches the prompter as pixels in the prefix."""
    cid, _card_id = await _armed_conversation(client, llm_mock)
    monkeypatch.setattr("backend.workflows.image_gen.hooks.resolve_and_generate", _png_render)
    await _configure(prompter_reference=True)
    llm_mock.enqueue_writer("She studies the map.")
    llm_mock.enqueue_editor(None)
    upload = {"b64": base64.b64encode(_png()).decode("ascii"), "mime": "image/png", "filename": "map.png"}
    _ = (await client.post_checked(f"/api/conversations/{cid}/send", json={"content": "Look.", "attachments": [upload]})).text
    reply = await _last_reply(cid)

    _enqueue(llm_mock, "compose_image_prompt", **{"scene": "1girl, map", "unwanted": ""})
    assert "event: image_gen_done" in (await _generate(client, cid, reply)).text

    assert isinstance([c for c in llm_mock.captured if c["pass"] == "workflow"][-1]["messages"][-1]["content"], str)


async def test_an_image_older_than_the_last_reply_is_not_sent_to_the_prompter(client, llm_mock, monkeypatch):
    """An image from before the last reply shows a scene the story has left."""
    cid, _card_id = await _armed_conversation(client, llm_mock)
    monkeypatch.setattr("backend.workflows.image_gen.hooks.resolve_and_generate", _png_render)
    await _configure(prompter_reference=True)
    greeting = next(m["id"] for m in await get_messages(cid) if m["role"] == "assistant")
    _enqueue(llm_mock, "compose_image_prompt", **{"scene": "1girl, archive", "unwanted": ""})
    assert "event: image_gen_done" in (await _generate(client, cid, greeting)).text
    llm_mock.enqueue_writer("She leaves the archive.")
    llm_mock.enqueue_editor(None)
    _ = (await client.post_checked(f"/api/conversations/{cid}/send", json={"content": "Go on."})).text
    latest = await _last_reply(cid)

    _enqueue(llm_mock, "compose_image_prompt", **{"scene": "1girl, street", "unwanted": ""})
    assert "event: image_gen_done" in (await _generate(client, cid, latest)).text

    compose = [c for c in llm_mock.captured if c["pass"] == "workflow"][-1]
    assert isinstance(compose["messages"][-1]["content"], str)
    assert "Earlier prompt" not in compose["messages"][-1]["content"]
