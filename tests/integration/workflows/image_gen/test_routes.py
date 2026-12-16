import json
import re

import pytest

import backend.api.workflow_dispatch as workflow_dispatch
from backend.database import (
    add_message,
    create_character_card,
    create_conversation,
    get_workflow_attachment_by_id,
    get_workflow_attachments_for_message,
    set_active_leaf,
)
from backend.inference import KVCacheTracker, LLMClient
from backend.pipeline.workflow_bridge import run_post_pipeline
from backend.workflows import get_workflow_config, set_workflow_character_state, set_workflow_config
from backend.workflows.image_gen.composer import SkillSelection, _sheets
from backend.workflows.image_gen.config import CONFIG_DEFAULTS, active_style, normalize_config
from backend.workflows.image_gen.engine import ImageGenerationError, ImageResult, health
from backend.workflows.image_gen.engine.adapters.external_comfy import ExternalComfyAdapter


def _avatar(red: int = 30) -> str:
    """A real 64x64 PNG, base64'd: a card avatar is the reference fallback, and the
    slot policy re-encodes it, which needs bytes PIL can actually open."""
    import base64
    import io

    from PIL import Image

    buf = io.BytesIO()
    Image.new("RGB", (64, 64), (red, 30, 40)).save(buf, format="PNG")
    return base64.b64encode(buf.getvalue()).decode()


_AVATAR = _avatar()
_OTHER_AVATAR = _avatar(90)


def _image(**info) -> ImageResult:
    return ImageResult(
        image_bytes=b"\x89PNG\r\n\x1a\nimage",
        mime="image/png",
        backend_info={"source": "external_comfy", "workflow_id": "user_a", **info},
    )


async def _status(client) -> dict:
    return await client.post_json("/api/workflows/image_gen/query", json={"action": "status"})


@pytest.fixture(autouse=True)
def _forget_health():
    health.forget()
    yield
    health.forget()


def _stub(monkeypatch, scene: str = "1girl, standing", negative: str = "", **image_info) -> dict:
    """Stub the composer and renderer; return what each was called with."""
    captured: dict = {}

    async def fake_compose(**kwargs):
        captured["compose"] = kwargs
        return scene, negative, "single_call", ()

    async def fake_render(adapter, request, **kwargs):
        captured["request"] = request
        return _image(**image_info)

    monkeypatch.setattr("backend.workflows.image_gen.hooks.compose_scene", fake_compose)
    monkeypatch.setattr("backend.workflows.image_gen.hooks.resolve_and_generate", fake_render)
    return captured


async def _solo(cid: str, config: dict | None = None, *, card: str | None = None, text="She turns toward the door.") -> int:
    if card:
        await create_character_card({"id": card, "name": "Iris"})
    await create_conversation(cid, "Images", "Iris", "A quiet room", character_card_id=card)
    mid, _ = await add_message(cid, "assistant", text, 0)
    await set_active_leaf(cid, mid)
    if config is not None:
        await set_workflow_config("image_gen", config)
    return mid


async def _generate(client, cid: str, mid: int, **body):
    return await client.post_checked(
        f"/api/conversations/{cid}/workflows/image_gen/trigger", json={"action": "generate", "message_id": mid, **body}
    )


_COMFY = {"source": "external_comfy", "default_style": "anime", "external_comfy": {"api_url": "http://127.0.0.1:8188"}}


async def _attachment_from(response) -> dict:
    match = re.search(r'"attachment_id":(\d+)', response.text)
    assert match
    attachment = await get_workflow_attachment_by_id(int(match.group(1)))
    assert attachment is not None
    return attachment


async def test_manifest_and_status_report_the_active_source_and_its_capabilities(client):
    manifest = await client.get_json("/api/workflows")
    assert next(w for w in manifest if w["id"] == "image_gen")["display_name"] == "Image Generation"

    status = await _status(client)
    assert status["source"] == "external_comfy"
    assert status["capabilities"] == {
        "can_generate": True,
        "can_list_models": True,
        "can_install_curated_models": False,
        "managed_runtime": False,
        # Per-graph in practice, so the static answer is "this backend can express all of them" and the RenderTarget says what
        # one graph will honour -- including the size, now that a graph can map `width`/`height` slots.
        "supports_negative_prompt": True,
        "supports_seed": True,
        "supports_dimensions": True,
        "supports_references": True,
    }
    # The source picker, the provider dropdown and the capability line come from one
    # payload, so a backend the router knows about can never be missing here.
    assert {source["id"] for source in status["sources"]} == {"external_comfy", "cloud"}
    assert any(provider["id"] == "xai" for provider in status["providers"])
    # The preset table *projected*: no configured credential may enter this payload.
    assert not any("api_key" in provider for provider in status["providers"])

    styles = (await client.post_json("/api/workflows/image_gen/query", json={"action": "styles"}))["styles"]
    # Structure, not prompt copy-text: the tag strings live in config to be edited.
    assert [s["id"] for s in styles] == ["realistic", "anime"]
    assert styles[0]["prompt"]


async def test_generate_trigger_streams_terminal_event_and_persists_image(client, monkeypatch):
    mid = await _solo("ig-conv", _COMFY, card="ig-char", text="Iris sits beside the rain-streaked window.")
    await set_workflow_character_state("ig-char", "image_gen", {"appearance_prompt": "long silver hair"})

    lane: dict = {}
    resolve_agent_lane = workflow_dispatch.agent_lane_from_settings

    def capture_agent_lane(settings, *, writer_client=None, abort_token=None):
        resolved = resolve_agent_lane(settings, writer_client=writer_client, abort_token=abort_token)
        lane["writer_client"] = writer_client
        lane["agent_client"], lane["agent_model_name"] = resolved
        return resolved

    monkeypatch.setattr(workflow_dispatch, "agent_lane_from_settings", capture_agent_lane)
    captured = _stub(
        monkeypatch, "1girl, long silver hair, sitting, window, rain, night", "day", backend_model="anime.safetensors"
    )
    response = await _generate(client, "ig-conv", mid, style_id="anime")
    assert "event: image_gen_done" in response.text

    # Count anchor leads and the style follows immediately (see assemble_prompts).
    anime = CONFIG_DEFAULTS["styles"][1]
    assert captured["request"].prompt.startswith(f"1girl, {anime['prompt']}, long silver hair")
    assert captured["request"].prompt.endswith("sitting, window, rain, night")
    assert lane["agent_client"] is lane["writer_client"]
    compose = captured["compose"]
    assert compose["client"] is lane["writer_client"]
    assert compose["model_name"] == lane["agent_model_name"]
    assert compose["prompt_format"] == "hybrid"
    # A solo chat is one subject, resolved through the same reader a group's is, and
    # carrying the per-character profile the reference slots draw from.
    assert [(s.card_id, s.name) for s in compose["subjects"]] == [("ig-char", "Iris")]
    assert compose["style_prompt"] == anime["prompt"]
    assert compose["style_negative_prompt"] == anime["negative_prompt"]
    assert compose["profile_negative_prompt"] == ""

    attachment = await _attachment_from(response)
    assert attachment["mime_type"] == "image/png"
    assert attachment["seed"]
    assert json.loads(attachment["generation_metadata"])["backend_model"] == "anime.safetensors"


async def test_saved_style_and_appearance_macros_resolve_against_this_conversation(client, monkeypatch):
    mid = await _solo(
        "mac-conv",
        {
            "source": "external_comfy",
            "default_style": "macro",
            "external_comfy": {"api_url": "http://127.0.0.1:8188"},
            "styles": [
                {
                    "id": "macro",
                    "label": "Macro",
                    "prompt_format": "tags",
                    "prompt": "masterpiece, portrait of {{char}}",
                    "negative_prompt": "{{user}} in frame",
                    "extra_instructions": "<image1> is {{char}}, drawn for {{user}}.",
                    "workflow_id": "",
                }
            ],
        },
        card="mac-char",
        text="Iris turns from the window.",
    )
    await set_workflow_character_state(
        "mac-char",
        "image_gen",
        {"appearance_prompt": "{{char}} has long silver hair", "negative_prompt": "{{char}} wearing a hat"},
    )

    captured = _stub(monkeypatch, "1girl, silver hair, window, night", "daylight", backend_model="macro.safetensors")
    response = await _generate(client, "mac-conv", mid, style_id="macro")
    assert "event: image_gen_done" in response.text

    compose = captured["compose"]
    assert compose["extra_instructions"] == "<image1> is Iris, drawn for User."
    assert compose["style_prompt"] == "masterpiece, portrait of Iris"
    assert compose["style_negative_prompt"] == "User in frame"
    assert compose["profile_negative_prompt"] == "Iris wearing a hat"
    assert [(s.name, s.appearance) for s in _sheets(compose["subjects"])] == [("Iris", "Iris has long silver hair")]

    request = captured["request"]
    assert request.prompt.startswith("1girl, masterpiece, portrait of Iris")
    assert "{{" not in request.prompt
    assert request.negative_prompt == "Iris wearing a hat, daylight, User in frame"

    stored = json.loads((await _attachment_from(response))["generation_metadata"])
    assert stored["prompt"] == request.prompt
    assert stored["negative_prompt"] == request.negative_prompt


async def test_composition_skill_prose_resolves_but_its_id_stays_addressable(client, monkeypatch):
    mid = await _solo(
        "skill-conv",
        {
            "source": "external_comfy",
            "default_style": "anime",
            "external_comfy": {"api_url": "http://127.0.0.1:8188"},
            "scene_skills_enabled": True,
            "scene_skills": [
                {
                    "id": "over_shoulder",
                    "label": "Over the shoulder",
                    "description": "Use when someone stands behind {{char}}.",
                    "instructions": "Frame from behind {{char}}.",
                    "enabled": True,
                }
            ],
        },
        card="skill-char",
        text="Iris turns from the window.",
    )
    captured: dict = {}

    async def fake_select(**kwargs):
        captured["select"] = kwargs
        return SkillSelection((dict(kwargs["skills"][0]),), ("Iris",), True)

    async def fake_compose(**kwargs):
        captured["compose"] = kwargs
        return "1girl, from behind", "", "scene_skills", ()

    async def fake_render(adapter, request, **kwargs):
        return _image(backend_model="anime.safetensors")

    monkeypatch.setattr("backend.workflows.image_gen.hooks.read_image_skills", fake_select)
    monkeypatch.setattr("backend.workflows.image_gen.hooks.compose_scene", fake_compose)
    monkeypatch.setattr("backend.workflows.image_gen.hooks.resolve_and_generate", fake_render)

    response = await _generate(client, "skill-conv", mid, style_id="anime", direction="From behind, full body.")

    # The picker reads the user's ask too: picked from the reply alone, a skill can fight the framing the user asked for.
    assert captured["select"]["direction"] == "From behind, full body."
    offered = captured["select"]["skills"][0]
    assert offered["id"] == "over_shoulder"
    assert offered["description"] == "Use when someone stands behind Iris."
    assert offered["instructions"] == "Frame from behind Iris."
    assert captured["compose"]["selected_skills"][0]["instructions"] == "Frame from behind Iris."
    assert json.loads((await _attachment_from(response))["generation_metadata"])["composition_skills"] == [
        {"id": "over_shoulder", "label": "Over the shoulder"}
    ]


async def _stream_generate(client, monkeypatch, render, conv_id):
    """Drive one generate stream against a stubbed composer and renderer."""
    mid = await _solo(conv_id, _COMFY)
    _stub(monkeypatch)
    monkeypatch.setattr("backend.workflows.image_gen.hooks.resolve_and_generate", render)
    return (await _generate(client, conv_id, mid)).text


async def test_generate_stream_relays_queue_position_while_the_render_runs(client, monkeypatch):
    async def render(adapter, request, *, progress=None, **kwargs):
        assert progress is not None, "the hook must pass a progress callback to the adapter"
        progress("queued", {"number": 7, "ahead": 2})
        progress("rendering", {"number": 7, "ahead": 0})
        return _image()

    body = await _stream_generate(client, monkeypatch, render, "ig-queued")
    assert re.findall(r'"label":"([^"]+)"', body) == [
        "Composing image prompt...",
        "Queued behind 2 renders...",
        "Rendering in ComfyUI...",
    ]
    # Every phase label precedes the terminal frame rather than trailing the work.
    assert body.index("Rendering in ComfyUI") < body.index("image_gen_done")


async def test_render_phase_is_reported_by_the_adapter_not_assumed(client, monkeypatch):
    async def render(adapter, request, *, progress=None, **kwargs):
        return _image()

    body = await _stream_generate(client, monkeypatch, render, "ig-silent")
    # A silent adapter yields no render phase; the label is never synthesized after
    # the fact, which is what made it arrive a full render too late.
    assert re.findall(r'"label":"([^"]+)"', body) == ["Composing image prompt..."]
    assert "event: image_gen_done" in body


async def test_config_round_trips_through_the_workflow_normalizer(client):
    """`config_schema` is UI metadata and enforces nothing, so the write path has to
    normalize. Otherwise the panel keeps listing a workflow the render path silently
    drops on read -- a setting that appears to have taken effect.

    Which values normalize to what is `test_config`'s subject; this is only that the
    route runs the normalizer at all, on both ends."""
    oversized = {
        "id": "user_big",
        "label": "Too big",
        "graph": {str(i): {"class_type": "CLIPTextEncode", "inputs": {"text": "x" * 200}} for i in range(4_000)},
        "slots": {"positive": ["0", "text"], "seed": ["0", "text"], "output": ["0", "text"]},
    }
    response = await client.put_json(
        "/api/workflows/image_gen/config",
        json={"config": {"external_comfy": {"api_url": "http://comfy.test:8188", "user_graphs": [oversized]}}},
    )

    stored = response["config"]
    assert stored["external_comfy"]["user_graphs"] == []
    # And the read path agrees, so reopening settings shows what will be used.
    assert (await client.get_json("/api/workflows/image_gen/config"))["config"] == stored


_OVERRIDE_GRAPH = {
    "id": "user_override",
    "label": "Override",
    "graph": {
        "0": {"class_type": "CLIPTextEncode", "inputs": {"text": ""}},
        "s": {"class_type": "KSampler", "inputs": {"seed": 0}},
        "m": {"class_type": "CheckpointLoaderSimple", "inputs": {"ckpt_name": ""}},
        "o": {"class_type": "SaveImage", "inputs": {"images": ["0", 0]}},
    },
    # A model-override graph: the checkpoint slot marks the input Orb replaces.
    "slots": {"positive": ["0", "text"], "seed": ["s", "seed"], "output": ["o", "images"], "checkpoint": ["m", "ckpt_name"]},
}
# The same graph carrying its own loaders, which needs no checkpoint from Orb.
_SELF_CONTAINED = {
    **_OVERRIDE_GRAPH,
    "id": "user_self",
    "label": "Self",
    "slots": {k: v for k, v in _OVERRIDE_GRAPH["slots"].items() if k != "checkpoint"},
}


async def test_status_reports_why_the_style_that_will_render_cannot(client):
    """Readiness follows the *default* style, not the whole list. Auditing every
    style was right while ComfyUI was the only backend; it now reads as a
    permanently stuck "Setup required" the moment a cloud style exists, since a
    cloud style has no workflow and never will."""
    styles = [{"id": "a", "label": "A"}, {"id": "b", "label": "B"}]
    graphs = [_OVERRIDE_GRAPH, _SELF_CONTAINED]

    async def store(**external) -> dict:
        await set_workflow_config("image_gen", {"external_comfy": {"styles": styles, **external}})
        return await _status(client)

    # External mode ships no default graph, so nothing pinned is reported first.
    assert (await store())["reason"] == "no_workflow"

    # Pinned, but it overrides the model and no checkpoint is chosen.
    for s in styles:
        s["workflow"] = "user_override"
    assert (await store(user_graphs=graphs))["reason"] == "no_checkpoint"

    # One style on the self-contained graph, one with a checkpoint: both can render.
    styles[0]["workflow"] = "user_self"
    styles[1]["checkpoint"] = "anime.safetensors"
    ready = await store(user_graphs=graphs)
    assert ready["ready"] is True
    assert ready["style_count"] == 2

    # A half-finished style, or one rendering somewhere else entirely, does not take the whole card offline...
    styles.append({"id": "cloud_style", "label": "Grok", "connection": "xai"})
    styles.append({"id": "half_done", "label": "New style"})
    still_ready = await store(user_graphs=graphs)
    assert still_ready["ready"] is True
    assert still_ready["source"] == "external_comfy"

    # ...but pointing the config at the unfinished one names that style, rather than a generic "assign one to each".
    await set_workflow_config(
        "image_gen", {"default_style": "half_done", "external_comfy": {"styles": styles, "user_graphs": graphs}}
    )
    unfinished = await _status(client)
    assert unfinished["reason"] == "no_workflow"
    assert "New style" in unfinished["detail"]


async def test_a_cloud_style_is_never_asked_for_a_comfyui_workflow(client):
    """Workflows are a ComfyUI concept. Selecting a style that renders on a cloud
    connection routes readiness to that connection's adapter, which knows nothing
    about graphs -- the two backends' prerequisites never mix. There are no
    user_graphs here at all, which under the ComfyUI adapter is `no_workflow`."""

    async def store(api_key: str) -> dict:
        await set_workflow_config(
            "image_gen",
            {
                "default_style": "grok",
                "styles": [{"id": "grok", "label": "Grok", "connection": "xai"}],
                "cloud": {"providers": {"xai": {"api_key": api_key, "model": "grok-imagine-image"}}},
            },
        )
        return await _status(client)

    ready = await store("k")
    assert ready["source"] == "cloud"
    assert ready["ready"] is True
    # The cloud adapter's own prerequisites still apply, and they are its own.
    assert (await store(""))["reason"] == "no_api_key"


async def test_a_reference_image_the_normalizer_drops_is_reported_not_swallowed(client):
    """`normalize_profile` drops an image it cannot accept rather than truncating it
    -- half a base64 payload is not a smaller image. Answering a bare "ok" let the
    settings form preview the image, report a successful save, and show it gone on
    the next open with nothing to explain why."""
    await create_character_card({"id": "ig-drop", "name": "Iris"})
    await create_conversation("ig-drop-conv", "Images", "Iris", "A room", character_card_id="ig-drop")

    async def save(profile: dict) -> dict:
        response = await client.post_checked(
            "/api/conversations/ig-drop-conv/workflows/image_gen/trigger", json={"action": "set_profile", "profile": profile}
        )
        return response.json()

    # A GIF is `image/*` and is not one of the three mimes Orb declares; the PNG beside it still saves.
    rejected = await save(
        {
            "appearance_prompt": "silver hair",
            "reference_images": [
                {"id": "gif", "caption": "front", "image_b64": "Ym9ndXM=", "mime": "image/gif"},
                {"id": "back", "caption": "back view", "image_b64": "Ym9ndXM=", "mime": "image/png"},
            ],
        }
    )
    assert [image["id"] for image in rejected["profile"]["reference_images"]] == ["back"]
    assert "1 reference image was not saved" in rejected["warning"]
    # The rest of the profile still saved, so the warning is about the image alone.
    assert rejected["profile"]["appearance_prompt"] == "silver hair"

    accepted = await save({"reference_images": [{"caption": "back view", "image_b64": "Ym9ndXM=", "mime": "image/png"}]})
    assert accepted["profile"]["reference_images"][0]["image_b64"] == "Ym9ndXM="
    assert accepted["profile"]["reference_images"][0]["caption"] == "back view"
    assert "warning" not in accepted
    # And a save that carries no image at all is not accused of losing one.
    assert "warning" not in await save({"appearance_prompt": "silver hair"})


async def test_a_group_addresses_one_cast_member_s_appearance_at_a_time(client):
    """A group names no character, so the panel says which member it is editing.
    Without that the route falls back to whoever spoke last -- a reading of the
    history rather than a choice, and unaddressable before anyone has spoken."""
    conv, members = await _group(client, {"name": "Aria"}, {"name": "Kael"})
    aria = members[0]["character_card_id"]

    async def profile(action: str, member: dict, **body) -> dict:
        response = await client.post_checked(
            f"/api/conversations/{conv['id']}/workflows/image_gen/trigger",
            json={"action": action, "speaker_member_id": member["id"], **body},
        )
        return response.json()

    await profile("set_profile", members[0], profile={"appearance_prompt": "silver hair"})
    await profile("set_profile", members[1], profile={"appearance_prompt": "scarred jaw"})

    # Each member keeps its own appearance, and each is reachable by name rather than by being the last one to speak.
    assert (await profile("get_profile", members[0]))["profile"]["appearance_prompt"] == "silver hair"
    assert (await profile("get_profile", members[1]))["profile"]["appearance_prompt"] == "scarred jaw"
    assert (await profile("get_profile", members[0]))["character_id"] == aria


async def _group(client, *cards: dict) -> tuple[dict, list[dict]]:
    members = [{"character_card_id": await client.create("/api/characters", json=card)} for card in cards]
    conv = await client.post_json("/api/conversations", json={"kind": "group", "title": "Campfire", "members": members})
    return conv, await client.get_json(f"/api/conversations/{conv['id']}/members")


async def _two_hander(client, *, source, connection="comfy"):
    """A two-`Load Image` scene: Kael answers, then Aria, in one exchange.

    Returns the ids the assertions need. Both replies are on the branch, so a test can
    anchor on either and say what the difference is worth.
    """
    conv, members = await _group(client, {"name": "Aria", "avatar_b64": _AVATAR}, {"name": "Kael", "avatar_b64": _OTHER_AVATAR})
    aria, kael = (member["character_card_id"] for member in members)
    await set_workflow_character_state(aria, "image_gen", {"appearance_prompt": "silver hair"})
    await set_workflow_character_state(kael, "image_gen", {"appearance_prompt": "scarred jaw"})
    ask, _ = await add_message(conv["id"], "user", "Who goes first?", 0, exchange_id="exchange-1")
    first, _ = await add_message(
        conv["id"], "assistant", "Kael shrugs.", 1, parent_id=ask, speaker_member_id=members[1]["id"], exchange_id="exchange-1"
    )
    last, _ = await add_message(
        conv["id"],
        "assistant",
        "Aria steps forward.",
        2,
        parent_id=first,
        speaker_member_id=members[0]["id"],
        exchange_id="exchange-1",
    )
    await set_active_leaf(conv["id"], last)
    await set_workflow_config(
        "image_gen",
        {
            "default_style": "cast",
            "styles": [
                {
                    "id": "cast",
                    "label": "Cast",
                    "connection": connection,
                    "workflow": "g",
                    "model": "grok-imagine-image",
                    "reference_source": source,
                }
            ],
            "external_comfy": {
                "user_graphs": [
                    {
                        "id": "g",
                        "label": "Cast",
                        "graph": {
                            "0": {"class_type": "CLIPTextEncode", "inputs": {"text": ""}},
                            "s": {"class_type": "KSampler", "inputs": {"seed": 0}},
                            "o": {"class_type": "SaveImage", "inputs": {"images": ["0", 0]}},
                            "r": {"class_type": "LoadImage", "inputs": {"image": "a.png"}},
                            "r2": {"class_type": "LoadImage", "inputs": {"image": "b.png"}},
                        },
                        "slots": {
                            "positive": ["0", "text"],
                            "seed": ["s", "seed"],
                            "output": ["o", "images"],
                            "references": [
                                {"slot": ["r", "image"], "label": "Load Image (#r)"},
                                {"slot": ["r2", "image"], "label": "Load Image (#r2)"},
                            ],
                        },
                    }
                ]
            },
        },
    )
    return {"conv": conv["id"], "aria": aria, "kael": kael, "first": first, "last": last}


async def test_a_comfy_graph_carries_one_image_per_person_in_the_round(client, monkeypatch):
    """Two round speakers and two mapped Load Image nodes produce two references in
    reply-first order, just like a cloud reference array."""
    ids = await _two_hander(client, source="character")
    captured = _stub(monkeypatch, "2girls, standing")
    assert "event: image_gen_error" not in (await _generate(client, ids["conv"], ids["last"])).text
    assert [(r.slot, r.origin) for r in captured["request"].references] == [
        (("r", "image"), f"character:{ids['aria']}"),
        (("r2", "image"), f"character:{ids['kael']}"),
    ]
    assert len({r.digest for r in captured["request"].references}) == 2
    assert captured["compose"]["referenced_subjects"] == [(1, "Aria"), (2, "Kael")]
    assert [s.name for s in captured["compose"]["subjects"]] == ["Aria", "Kael"]


async def test_a_cloud_array_carries_one_image_per_person_in_the_round(client, monkeypatch):
    """The other shape: a homogeneous array, so the slots are derived from who is in the
    image. One image each and never the same person twice -- and the prompt is told
    which array position is whom, since a provider handed an array is told nothing.
    """
    ids = await _two_hander(client, source="character", connection="xai")
    captured = _stub(monkeypatch, "2girls, standing")
    assert "event: image_gen_error" not in (await _generate(client, ids["conv"], ids["last"])).text
    assert [(r.slot, r.origin) for r in captured["request"].references] == [
        (("cloud", "image_0"), f"character:{ids['aria']}"),
        (("cloud", "image_1"), f"character:{ids['kael']}"),
    ]
    assert captured["compose"]["referenced_subjects"] == [(1, "Aria"), (2, "Kael")]


async def test_visualizing_the_first_reply_of_a_round_needs_no_other_speaker(client, monkeypatch):
    """A render reads the branch only up to the reply being visualized -- a stated invariant of `_history_through`. That used to
    decide which cast member a slot drew, and a first reply with nobody else in the round could not fill one at all.

    It cannot fail that way any more: the likeness is the speaker's own, and the speaker is always there. The cut still shapes
    the *prompt* -- Kael is not described into the first reply of a round he has not spoken in yet -- which is the part worth
    keeping.
    """
    ids = await _two_hander(client, source="character")
    captured = _stub(monkeypatch, "1boy, standing")
    assert "event: image_gen_error" not in (await _generate(client, ids["conv"], ids["first"])).text
    assert [r.origin for r in captured["request"].references] == [f"character:{ids['kael']}"] * 2
    assert [s.name for s in captured["compose"]["subjects"]] == ["Kael"]


async def test_two_members_with_one_name_are_still_told_apart_in_the_prompt(client, monkeypatch):
    """`display_name` has no uniqueness constraint, so two members really can both be
    "Guard" -- and then the roster names one person twice and the saved appearance ends
    up on whichever the model matched first. The names leave `subjects.resolve` distinct.
    """
    ids = await _two_hander(client, source="character")
    members = await client.get_json(f"/api/conversations/{ids['conv']}/members")
    await client.put(
        f"/api/conversations/{ids['conv']}/members",
        json={
            "members": [
                {"id": member["id"], "character_card_id": member["character_card_id"], "display_name": "Guard"}
                for member in members
            ]
        },
    )
    captured = _stub(monkeypatch, "2girls, standing")
    assert "event: image_gen_error" not in (await _generate(client, ids["conv"], ids["last"])).text
    assert [s.name for s in captured["compose"]["subjects"]] == ["Guard", "Guard 2"]
    # The numbered roster attributes each image, so the two must not collapse onto one name or one card.
    assert captured["compose"]["referenced_subjects"] == [(1, "Guard"), (2, "Guard 2")]


async def test_a_cloud_reference_that_resolves_to_nothing_renders_anyway_and_says_so(client, monkeypatch):
    """A ComfyUI graph built around a `LoadImage` cannot render without one. A cloud
    provider can -- the same model has a plain generations endpoint one field away --
    so refusing would make turning reference images on break every new conversation
    until an image exists in it."""
    mid = await _solo(
        "ig-optional",
        {
            "default_style": "grok",
            "styles": [{"id": "grok", "label": "Grok", "connection": "xai"}],
            "cloud": {"providers": {"xai": {"api_key": "k", "model": "grok-imagine-image", "reference_source": "previous"}}},
        },
    )
    captured = _stub(monkeypatch, source="cloud")
    response = await _generate(client, "ig-optional", mid)
    assert "event: image_gen_error" not in response.text

    assert captured["request"].references == ()
    # The composer is told there is no reference, so it still describes identity.
    assert captured["compose"]["has_references"] is False
    attachment = await _attachment_from(response)
    assert any("no reference image was available" in note for note in json.loads(attachment["consumption_metadata"])["notes"])


async def test_the_query_surface_reports_its_own_failures_in_band(client):
    """A bad request shape or an unknown action answers 200 + `{"error"}` like the
    rest of the query surface, so the caller degrades rather than treating it as a
    transport failure. Only a missing QUERY *binding* is a route-level 404."""
    bad_shape = await client.post_json(
        "/api/workflows/image_gen/query", json={"action": "node_types", "class_types": "KSampler"}
    )
    assert "class_types" in bad_shape["error"]

    unknown = await client.post_json("/api/workflows/image_gen/query", json={"action": "does_not_exist"})
    assert "unknown action" in unknown["error"]

    # An unregistered workflow and a registered one with no QUERY binding are
    # indistinguishable, and both 404 at the route before any hook.
    assert (await client.post("/api/workflows/nope/query", json={"action": "status"})).status_code == 404
    assert (await client.post("/api/workflows/format_consistency/query", json={"action": "status"})).status_code == 404


async def test_completing_a_turn_produces_no_image_and_no_image_inference(client, monkeypatch):
    """The on-demand-only contract, asserted directly rather than inferred from the
    absence of a POST_PIPELINE binding -- a future binding added by accident is
    exactly what this is here to catch."""

    async def forbidden(*args, **kwargs):
        raise AssertionError("image generation ran inside a turn")

    monkeypatch.setattr("backend.workflows.image_gen.hooks.compose_scene", forbidden)
    monkeypatch.setattr("backend.workflows.image_gen.hooks.resolve_and_generate", forbidden)

    mid = await _solo("ig-turn")

    events = [
        event
        async for event in run_post_pipeline(
            draft="She turns toward the door.",
            conversation_id="ig-turn",
            character_id=None,
            card=None,
            history=[],
            effective_msg="draw her",
            director_output={},
            settings={"model_name": "test", "enabled_tools": {}, "reasoning_enabled_passes": {}},
            prefix=[{"role": "system", "content": "You are an assistant."}],
            enabled_tools={},
            turn_scratch={},
            client=LLMClient("http://localhost:9999"),
            kv_tracker=KVCacheTracker(),
            schema_overrides={},
        )
    ]

    assert not [att for att in events[-1].staged_attachments if att.get("workflow_id") == "image_gen"]
    assert await get_workflow_attachments_for_message(mid) == []


# Workflow probe behavior.


def _two_styles() -> dict:
    return {
        "default_style": "good",
        "external_comfy": {
            "styles": [
                {"id": "good", "label": "Perfectly OK style", "workflow": "user_self"},
                {"id": "bad", "label": "Broken style", "workflow": "user_self"},
            ],
            "user_graphs": [_SELF_CONTAINED],
        },
    }


async def _probe(client, style_id: str) -> dict:
    return await client.post_json("/api/workflows/image_gen/query", json={"action": "probe", "style_id": style_id})


async def test_a_workflow_that_cannot_run_here_is_reported_to_the_card(client, monkeypatch):
    await set_workflow_config("image_gen", _two_styles())

    async def missing_checkpoint(self, *, allow_cached=True):
        raise ImageGenerationError("The checkpoint 'sd.safetensors' is no longer on the ComfyUI server")

    monkeypatch.setattr(ExternalComfyAdapter, "validate_bound_style", missing_checkpoint)

    assert "sd.safetensors" in (await _probe(client, "good"))["failure"]["detail"]
    status = await _status(client)
    assert status["ready"] is True, "a broken workflow must not hide the controls that fix it"
    assert status["failure"]["style_label"] == "Perfectly OK style"


async def test_the_probe_judges_only_the_style_it_was_asked_about(client, monkeypatch):
    await set_workflow_config("image_gen", _two_styles())
    asked: list[str] = []

    async def only_the_bound_style(self, *, allow_cached=True):
        asked.append(self.style["id"])
        if self.style["id"] == "bad":
            raise ImageGenerationError("The checkpoint 'gone.safetensors' is no longer on the ComfyUI server")

    monkeypatch.setattr(ExternalComfyAdapter, "validate_bound_style", only_the_bound_style)

    assert (await _probe(client, "bad"))["failure"]["style_label"] == "Broken style"
    assert asked == ["bad"]
    assert (await _status(client))["failure"] is None


async def test_a_probe_that_passes_clears_a_standing_finding(client, monkeypatch):
    await set_workflow_config("image_gen", _two_styles())
    config = normalize_config(await get_workflow_config("image_gen"))
    health.record_failure(config, active_style(config), "checkpoint gone")
    assert (await _status(client))["failure"] is not None

    async def fine(self, *, allow_cached=True):
        return None

    monkeypatch.setattr(ExternalComfyAdapter, "validate_bound_style", fine)
    assert (await _probe(client, "good"))["failure"] is None
    assert (await _status(client))["failure"] is None


async def test_editing_the_style_retires_the_finding(client):
    await set_workflow_config("image_gen", _two_styles())
    config = normalize_config(await get_workflow_config("image_gen"))
    health.record_failure(config, active_style(config), "checkpoint gone")
    assert (await _status(client))["failure"] is not None

    repaired = _two_styles()
    repaired["external_comfy"]["styles"][0]["checkpoint"] = "restored.safetensors"
    await set_workflow_config("image_gen", repaired)

    assert (await _status(client))["failure"] is None


async def test_an_unreachable_server_is_no_verdict_on_the_style(client):
    config = _two_styles()
    config["external_comfy"]["api_url"] = "http://127.0.0.1:9"
    await set_workflow_config("image_gen", config)

    assert (await _probe(client, "good"))["failure"] is None
    assert (await _status(client))["failure"] is None
    models = await client.post_json("/api/workflows/image_gen/query", json={"action": "models"})
    assert models["unreachable"] is True


async def test_an_unfinished_style_is_not_probed_on_top_of_its_setup_prompt(client, monkeypatch):
    await set_workflow_config(
        "image_gen", {"default_style": "new", "external_comfy": {"styles": [{"id": "new", "label": "New style"}]}}
    )

    async def forbidden(self, *, allow_cached=True):
        raise AssertionError("an unfinished style must not be probed")

    monkeypatch.setattr(ExternalComfyAdapter, "validate_bound_style", forbidden)

    assert (await _probe(client, "new"))["failure"] is None
    assert (await _status(client))["reason"] == "no_workflow"


async def test_a_cloud_style_is_never_probed(client, monkeypatch):
    await set_workflow_config(
        "image_gen",
        {
            "default_style": "grok",
            "styles": [{"id": "grok", "label": "Grok", "connection": "xai"}],
            "cloud": {"providers": {"xai": {"api_key": "k"}}},
        },
    )

    def forbidden(self, *, allow_cached=True):
        raise AssertionError("a cloud style must not be probed")

    monkeypatch.setattr(ExternalComfyAdapter, "validate_bound_style", forbidden)
    assert (await _probe(client, "grok"))["failure"] is None


async def test_the_prompter_picks_a_saved_view_and_a_reroll_sends_the_same_one(client, monkeypatch):
    """A character with several captioned images is offered them while the prompt is composed; the pick replaces the default
    in the character's slot, a second pick takes the graph's surplus input instead of a repeat, and a reroll replays both
    views by their recorded ids rather than falling back to the default."""
    import base64

    views = [
        {"id": "front", "caption": "front view, full body", "image_b64": _avatar(10), "mime": "image/png"},
        {"id": "back", "caption": "back view", "image_b64": _avatar(120), "mime": "image/png"},
        {"id": "bare", "caption": "nude, body proportions", "image_b64": _avatar(200), "mime": "image/png"},
    ]
    graph = {
        "id": "g",
        "label": "Two inputs",
        "graph": {
            "0": {"class_type": "CLIPTextEncode", "inputs": {"text": ""}},
            "s": {"class_type": "KSampler", "inputs": {"seed": 0}},
            "o": {"class_type": "SaveImage", "inputs": {"images": ["0", 0]}},
            "r": {"class_type": "LoadImage", "inputs": {"image": "a.png"}},
            "r2": {"class_type": "LoadImage", "inputs": {"image": "b.png"}},
        },
        "slots": {
            "positive": ["0", "text"],
            "seed": ["s", "seed"],
            "output": ["o", "images"],
            "references": [{"slot": ["r", "image"], "label": "Load Image (#r)"}, {"slot": ["r2", "image"], "label": "B"}],
        },
    }
    style = {"id": "s", "label": "S", "connection": "comfy", "workflow": "g", "reference_source": "character"}
    mid = await _solo(
        "ig-views", {"default_style": "s", "styles": [style], "external_comfy": {"user_graphs": [graph]}}, card="ig-views"
    )
    await set_workflow_character_state("ig-views", "image_gen", {"reference_images": views})
    captured: dict = {}

    async def fake_compose(**kwargs):
        captured["compose"] = kwargs
        # A small model may copy the whole catalog row rather than the id alone.
        return "1girl, from behind", "", "single_call", ("ref2", "ref3 | Iris | alternate | nude, body proportions")

    async def fake_render(adapter, request, **kwargs):
        captured["request"] = request
        return _image(references=[reference.record() for reference in request.references])

    monkeypatch.setattr("backend.workflows.image_gen.hooks.compose_scene", fake_compose)
    monkeypatch.setattr("backend.workflows.image_gen.hooks.resolve_and_generate", fake_render)

    attachment = await _attachment_from(await _generate(client, "ig-views", mid))

    offered = captured["compose"]["reference_choices"]
    assert [(choice.key, choice.view, choice.default) for choice in offered] == [
        ("ref1", "front", True),
        ("ref2", "back", False),
        ("ref3", "bare", False),
    ]
    assert captured["compose"]["reference_room"] == 1
    assert captured["compose"]["referenced_subjects"] == [(1, "Iris")]
    sent = [(r.slot, r.origin) for r in captured["request"].references]
    assert sent == [(("r", "image"), "character:ig-views#back"), (("r2", "image"), "character:ig-views#bare")]
    assert captured["request"].references[0].data != base64.b64decode(views[0]["image_b64"])
    shown = json.loads(attachment["consumption_metadata"])["references"]
    assert [entry.get("label") for entry in shown] == ["back view", "nude, body proportions"]

    captured.clear()
    await client.post_checked(
        f"/api/conversations/ig-views/messages/{mid}/workflow-attachments/{attachment['id']}/reroll-gen", json={}
    )
    assert [r.origin for r in captured["request"].references] == ["character:ig-views#back", "character:ig-views#bare"]
