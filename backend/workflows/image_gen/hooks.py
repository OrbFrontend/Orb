"""Workflow integration for on-demand image generation, on any configured source."""

from __future__ import annotations

import asyncio
import base64
import json
import logging
import secrets
from collections.abc import AsyncIterator, Awaitable, Callable, Mapping, Sequence
from typing import Any

from ..toolkit import (
    OnDemandCtx,
    PublicEvent,
    RegenCtx,
    RerollGenCtx,
    WorkflowEventStream,
    WorkflowInputError,
    build_offturn_prefix,
    conversation_macros,
    get_message_by_id,
    get_workflow_character_state,
    get_workflow_config,
    insert_workflow_variant,
    message_workflow_attachment_ids,
    set_workflow_character_state,
)
from . import macros as macros_mod
from . import pov as pov_mod
from . import subjects as subjects_mod
from .composer import (
    PrompterCallError,
    RefineThread,
    SkillSelection,
    addressable_subjects,
    assemble_prompts,
    compose_scene,
    read_image_skills,
    refine_scene,
)
from .config import (
    MAX_REFERENCE_IMAGE_B64,
    MAX_REFERENCE_IMAGES,
    MAX_REFERENCE_IMAGES_B64,
    MIME_EXTENSIONS,
    REFERENCE_MIMES,
    WORKFLOW_ID,
    normalize_config,
    normalize_profile,
    resolve_style,
    style_reference_source,
)
from .engine import (
    ImageGenerationError,
    ImageRequest,
    ProgressCallback,
    get_adapter,
    list_sources,
    recorded_edge,
    resolve_and_generate,
)
from .engine.contracts import ImageResult, ResolvedReference
from .engine.display_encode import shrink_for_review
from .prompts import DIRECTION_CHARS
from .references import (
    Fetched,
    explicit_reference,
    explicit_source,
    last_reply_image,
    origin_card,
    plan_references,
    previous_image,
    refetch_references,
    replay_slots,
)
from .scrub import bounded
from .subjects import Subject

logger = logging.getLogger(__name__)
SEED_MODULUS = 2**64
# Saves one render as soon as it lands and answers its row id, or None when it is held for the hook's return instead.
Keep = Callable[[dict], Awaitable[int | None]]


def _fold_seed(seed: str | int) -> int:
    if isinstance(seed, bool):
        raise ValueError("invalid seed")
    if isinstance(seed, int):
        return seed % SEED_MODULUS
    value = seed.strip()
    if not value:
        raise ValueError("invalid seed")
    base = 16 if len(value) == 32 and all(ch in "0123456789abcdefABCDEF" for ch in value) else 10
    return int(value, base) % SEED_MODULUS


def _fresh_seed() -> int:
    return _fold_seed(secrets.token_hex(16))


async def _render_inputs(ctx: OnDemandCtx | RegenCtx, body: Mapping[str, Any]) -> tuple[dict, str, dict]:
    """What every fresh render reads before composing: `(config, style_id, profile)`.

    One place, because the on-demand and regenerate paths must answer "which style, which character appearance" identically -- a
    regenerate that resolved the style differently would silently re-render on another backend.
    """
    config = normalize_config(await get_workflow_config(WORKFLOW_ID))
    requested = body.get("style_id") if isinstance(body, Mapping) else None
    profile = normalize_profile(await get_workflow_character_state(ctx.character_id, WORKFLOW_ID) if ctx.character_id else None)
    return config, requested or config["default_style"], profile


def _phase(label: str) -> PublicEvent:
    return {"event": "phase_status", "data": {"label": label}}


def _terminal(attachment_id: int | None, error: str | None) -> list[PublicEvent]:
    """The events every generate stream ends on, success or failure.

    Clients finish on `image_gen_done`, not on stream close, so this sequence is the contract: at most one error, the phase
    reset, then the terminal event. Transport-neutral; the API layer serializes them to SSE frames.
    """
    events: list[PublicEvent] = [{"event": "image_gen_error", "data": {"message": error}}] if error else []
    events.append({"event": "phase_status", "data": {"state": "done"}})
    events.append({"event": "image_gen_done", "data": {"attachment_id": attachment_id}})
    return events


def _failed_stream(message: str) -> WorkflowEventStream:
    """A guard rejection, on the same wire a render failure uses.

    A bare `{"error": ...}` dict leaves the client parsing JSON as SSE: no frames,
    no terminal event, and a button that silently re-enables with nothing shown.
    """

    async def events() -> AsyncIterator[PublicEvent]:
        for event in _terminal(None, message):
            yield event

    return WorkflowEventStream(events=events())


def _progress_label(stage: str, detail: Mapping[str, Any]) -> str | None:
    """Render an adapter progress event as a user-facing phase label."""
    if stage == "uploading":
        return "Uploading reference image..."
    if stage == "rendering":
        backend = detail.get("backend")
        return f"Rendering on {backend}..." if isinstance(backend, str) and backend else "Rendering in ComfyUI..."
    if stage == "gpu_waiting":
        return "Waiting for the chat model to finish..."
    if stage == "gpu_saving":
        return "Saving the chat model's cache..."
    if stage == "gpu_unloading":
        return "Unloading the chat model from the GPU..."
    if stage == "gpu_starting":
        return "Starting ComfyUI..."
    if stage == "queued":
        ahead = detail.get("ahead")
        if isinstance(ahead, int) and not isinstance(ahead, bool) and ahead > 0:
            return f"Queued behind {ahead} render{'s' if ahead > 1 else ''}..."
        return "Queued on ComfyUI..."
    return None


def render_progress(emit: Callable[[str], None], *, reason: str = "") -> ProgressCallback:
    def report(stage: str, detail: Mapping[str, Any]) -> None:
        label = _progress_label(stage, detail)
        if label is not None:
            emit(f"{label} {reason}" if reason and stage in {"queued", "rendering"} else label)

    return report


def _excerpt(picked: object, content: str) -> dict | None:
    """The validated `{start, text}` span of `content` the user selected, or None when it runs to the reply's end.

    Raises `WorkflowInputError` when the span is not found at `start`, such as after an edit.
    """
    match picked:
        case None:
            return None
        case {"start": int(start), "text": str(text)} if start >= 0 and text.strip() and content.startswith(text, start):
            return {"start": start, "text": text} if content[start + len(text) :].strip() else None
    raise WorkflowInputError("The selection no longer matches this message. Select the text again.")


def _cut(history: Sequence[Mapping[str, Any]], excerpt: Mapping[str, Any] | None) -> list[dict]:
    """`history` as the prompter reads it: its last reply ends where `excerpt` does, so that is its final instant."""
    shown = [dict(msg) for msg in history]
    if excerpt and shown:
        shown[-1]["content"] = shown[-1]["content"][: excerpt["start"] + len(excerpt["text"])]
    return shown


def _history_through(history: Sequence[Mapping[str, Any]], message_id: int) -> list[dict]:
    """History up to and including the anchor message.

    Raises when the anchor is not on it. `get_message_by_id` proves conversation membership but not branch membership, so a
    message on an inactive branch would otherwise compose from replies that came *after* the one being visualized.
    """
    result: list[dict] = []
    for msg in history:
        result.append(dict(msg))
        if msg.get("id") == message_id:
            return result
    raise ValueError("that message is not on this conversation's active branch")


_REPLAYED_FACTS = ("workflow_id", "backend_model", "width", "height", "quality", "reference_source", "negative_prompt_sent")
_DISCLOSED_FACTS = ("steps", "cfg", "sampler", "scheduler")


def _render_record(result: ImageResult, *, source: str) -> dict:
    """What a render reported about itself, in the shape a replay reads back.

    Shared by the fresh path and the reroll path, because the sibling a reroll persists is itself rehydratable: a record naming
    the parent's target would pin the wrong one for every later replay of a row that never rendered on it.
    """
    info: Mapping[str, Any] = result.backend_info
    return {
        "source": info.get("source") or source,
        **{key: info.get(key) for key in (*_REPLAYED_FACTS, *_DISCLOSED_FACTS)},
        "seed_honored": info.get("seed_honored") is not False,
        "size_measured": info.get("size_measured") is True,
    }


def _metadata(
    *,
    source: str,
    style: Mapping[str, Any],
    result: ImageResult,
    prompt: str,
    negative_prompt: str,
    composer_mode: str,
    pov: str,
    pov_source: str,
    composition_skills: Sequence[Mapping[str, str]] = (),
    prompter_reference: str = "",
    direction: str = "",
    reference: str = "",
    excerpt: Mapping[str, Any] | None = None,
) -> dict:
    info: Mapping[str, Any] = result.backend_info
    record = {
        **_render_record(result, source=source),
        "style_id": style["id"],
        "composer_mode": composer_mode,
        "pov": pov,
        "pov_source": pov_source,
        "composition_skills": [dict(skill) for skill in composition_skills],
        "prompt": prompt,
        "negative_prompt": negative_prompt,
        "references": info.get("references") or [],
    }
    if prompter_reference:
        # The origin of the chat image the prompter saw, not one the image model got.
        record["prompter_reference"] = prompter_reference
    if direction:
        record["direction"] = direction
    if reference:
        # The origin of an image the render was explicitly given; a reroll keeps sending it whatever the style says.
        record["reference"] = reference
    if excerpt:
        record["excerpt"] = excerpt
    return record


def _shown_reference(entry: Mapping[str, Any]) -> dict:
    """What render details show of one sent reference: where it came from, and the caption of a saved view."""
    shown = {key: entry.get(key) for key in ("slot", "source", "origin")}
    if entry.get("label"):
        shown["label"] = entry["label"]
    return shown


def _consumption(
    style: Mapping[str, Any],
    prompt: str,
    negative_prompt: str,
    result: ImageResult,
    record: Mapping[str, Any],
    *,
    source_label: str,
) -> dict:
    info: Mapping[str, Any] = result.backend_info
    notes = list(info.get("notes") or [])
    payload = {
        "source": source_label,
        "style_id": style["id"],
        "style_label": style["label"],
        "prompt": prompt,
        "negative_prompt": negative_prompt,
    }
    if record.get("size_measured") is True:
        width, height = recorded_edge(record.get("width")), recorded_edge(record.get("height"))
        if width is not None and height is not None:
            payload["width"], payload["height"] = width, height
    cost = info.get("cost")
    if isinstance(cost, Mapping) and cost.get("value") is not None:
        payload["cost"] = dict(cost)
    # Here rather than in the replay record: every path that writes a row's bytes
    # rewrites this, so it always names the original of the image being shown.
    output = info.get("comfy_output")
    if isinstance(output, Mapping):
        payload["comfy_output"] = dict(output)
    if info.get("seed_honored") is False:
        payload["seed_honored"] = False
    for key in ("pov", "pov_source"):
        value = record.get(key)
        if value:
            payload[key] = value
    skills = record.get("composition_skills")
    if isinstance(skills, (list, tuple)):
        payload["composition_skills"] = [
            {"id": entry.get("id"), "label": entry.get("label")}
            for entry in skills
            if isinstance(entry, Mapping) and isinstance(entry.get("id"), str) and isinstance(entry.get("label"), str)
        ]
    references = record.get("references")
    if isinstance(references, (list, tuple)) and references:
        payload["references"] = [_shown_reference(entry) for entry in references if isinstance(entry, Mapping)]
    if notes:
        payload["notes"] = notes
    return payload


def _referenced_subjects(subjects: Sequence[Subject], references: Sequence[ResolvedReference]) -> list[tuple[int, str]]:
    """Return the subjects represented by sent images."""
    by_card = {subject.card_id: subject.name for subject in subjects if subject.card_id and subject.name}
    return [
        (position, name)
        for position, reference in enumerate(references, 1)
        for name in (by_card.get(origin_card(reference.origin)),)
        if name
    ]


def _referenced_cards(sent: Sequence[Mapping[str, Any]]) -> set[str]:
    """Return the cards represented by sent likenesses."""
    return {card for entry in sent for card in (origin_card(str(entry.get("origin") or "")),) if card}


def _names_phrase(names: Sequence[str]) -> str:
    """A readable list of names, bounded -- a twelve-hander must not print twelve names into one disclosure line."""
    if len(names) > 3:
        return f"{', '.join(names[:3])} and {len(names) - 3} others"
    if len(names) > 1:
        return f"{', '.join(names[:-1])} and {names[-1]}"
    return names[0] if names else ""


def _uncovered_note(addressable: Sequence[Subject], sent: Sequence[Mapping[str, Any]], declared: int, capacity: int) -> str:
    """Describe subjects that exceed the available reference slots."""
    covered = _referenced_cards(sent)
    in_frame = [subject for subject in addressable if subject.card_id and subject.name]
    uncovered = [subject.name for subject in in_frame if subject.card_id not in covered]
    if not uncovered or len(uncovered) == len(in_frame):
        return ""
    lead = f"{_names_phrase(uncovered)} {'was' if len(uncovered) == 1 else 'were'} described in the prompt rather than pictured"
    if declared < capacity:
        return f"{lead}: this style fills {declared} of its {capacity} reference slots"
    return f"{lead}: this render carries {capacity} reference image{'' if capacity == 1 else 's'}"


def _unfilled_note(unfilled: int, filled: int) -> str:
    """What an optional slot that resolved to nothing is disclosed as.

    Count-aware because a target may declare several: "drawn from the prompt alone" is only true when *nothing* resolved, and
    saying it with one of two slots filled tells the user the opposite of what happened.
    """
    if not filled:
        return "no reference image was available, so this was drawn from the prompt alone"
    plural = unfilled > 1
    return (
        f"{unfilled} reference {'images' if plural else 'image'} could not be resolved, "
        f"so {'they were' if plural else 'it was'} not sent"
    )


def _recorded_references(params: Mapping[str, Any]) -> list[Mapping[str, Any]]:
    """The reference records on a stored image, as a list this hook can count."""
    recorded = params.get("references")
    if not isinstance(recorded, (list, tuple)):
        return []
    return [entry for entry in recorded if isinstance(entry, Mapping)]


def _rendered_seed(requested: int, result: ImageResult) -> int:
    """The seed the backend drew with, which is not always the one it was handed: a
    ComfyUI graph's seed node can declare a range smaller than the seed Orb picked,
    and the render folds into it. Record what rendered, so the number shown next to
    the image is the one that reproduces it."""
    reported = result.backend_info.get("seed")
    return reported if isinstance(reported, int) and not isinstance(reported, bool) else requested


async def review_image_url(image: bytes, mime: str) -> str:
    data, mime = await asyncio.to_thread(shrink_for_review, image, mime)
    return f"data:{mime};base64,{base64.b64encode(data).decode('ascii')}"


def _attachment(seed: int, result: ImageResult, metadata: dict, consumption: dict) -> dict:
    ext = MIME_EXTENSIONS.get(result.mime, "img")
    return {
        "workflow_id": WORKFLOW_ID,
        "filename": f"generated-image.{ext}",
        "mime": result.mime,
        "data": result.image_bytes,
        "seed": str(_rendered_seed(seed, result)),
        "generation_metadata": metadata,
        "consumption_metadata": consumption,
    }


async def _generate_fresh(
    *,
    ctx: OnDemandCtx | RegenCtx,
    message: Mapping[str, Any],
    config: Mapping[str, Any],
    profile: Mapping[str, Any],
    style_id: str,
    prefix: Sequence[dict] | None = None,
    keep: Keep,
    phase: Callable[[str], None],
    history: Sequence[Mapping[str, Any]] | None = None,
    direction: str = "",
    reference: Fetched | None = None,
    shows: str = "",
    excerpt: Mapping[str, Any] | None = None,
) -> None:
    """Compose and render an image for `message`, handing each render to `keep`.

    `direction` is the user's own ask for this image; the composer follows it over the reply on what the shot shows. `excerpt`
    is the span of the reply the user selected: every step reads the reply cut at its end, and the prompter is quoted it.
    `reference` is an image chosen for this render: it fills the style's image inputs in place of the chat's previous image,
    even where the style leaves them off, and is what the prompter is shown. The prompt still states the whole latest scene; `shows`,
    the prompt the image was drawn from when known, only fills in continuity.

    With refinement on, every revision is kept too, as it lands: the prompter's pick is only the last one, and the user may
    prefer an earlier render or stop the run once one is good enough. Review reasons appear only in live progress.
    """
    history = _cut(_history_through(history if history is not None else ctx.history, int(message["id"])), excerpt)
    picked = excerpt["text"] if excerpt else ""
    if prefix is None:
        prefix = await build_offturn_prefix(ctx.conversation_id, history, ctx.settings)
    # Every render rolls random and roll anew; a pick stays fixed for the conversation.
    macros = await conversation_macros(ctx.conversation_id, ctx.settings, fresh=True)
    selected_style = macros_mod.expand_style(resolve_style(config, style_id), macros)
    if reference is not None:
        source = explicit_source(style_reference_source(selected_style), likeness=True)
        selected_style = {**selected_style, "reference_source": source}
    adapter = get_adapter(config, selected_style)
    target = adapter.resolve_target(None)
    # Resolve camera -> subjects -> selector -> slots -> composer in dependency order. Select in-frame subjects before
    # references so absent cast members' likenesses are not uploaded and accidentally drawn back into the image.
    pov, pov_source = await pov_mod.resolve(mode=config["pov_mode"], history=history)
    logger.info("[image_gen] camera: %s (from %s)", pov, pov_source)
    subjects = macros_mod.expand_subjects(
        await subjects_mod.resolve(
            conversation_id=ctx.conversation_id,
            history=history,
            anchor_id=int(message["id"]),
            character_id=getattr(ctx, "character_id", None),
            character=getattr(ctx, "character", None),
            profile=profile,
        ),
        macros,
    )
    profile = subjects[0].profile if subjects else macros_mod.expand_profile(profile, macros)
    selection = (
        await read_image_skills(
            client=ctx.agent_client,
            model_name=ctx.agent_model_name,
            prefix=prefix,
            settings=ctx.settings,
            skills=macros_mod.expand_skills(config.get("scene_skills") or (), macros),
            pov=pov,
            reasoning_on=bool(config.get("prompter_reasoning")),
            subjects=subjects,
            excerpt=picked,
            direction=direction,
        )
        if config.get("scene_skills_enabled")
        else SkillSelection()
    )
    # Hoisted rather than inlined: this is the list the render is actually *of*, so both the slots and the disclosure below read
    # the same answer rather than the wider candidate list. The chat image is found once, because the plan depends on whether
    # there is one -- `previous_or_character` asks for one slot when the chat has an image and one per character when it does
    # not.
    selected_visible = selection.visible_subjects if selection.valid else None
    # A chosen image already sets the composition; a skill picked from the reply alone would reframe it, such as a close-up of
    # whatever the reply ends on in place of "the same image, at night".
    skills = () if reference is not None else selection.skills
    addressable = addressable_subjects(subjects, selected_visible)
    previous = reference if reference is not None else previous_image(history, int(message["id"]))
    plan = await plan_references(target, addressable, previous=previous, chosen=reference is not None)
    prompter_reference, prompter_reference_url = "", ""
    shown = None
    refine_turns = int(config.get("refine_turns") or 0)
    if config.get("prompter_reference"):
        shown = reference if reference is not None else last_reply_image(history, int(message["id"]))
    elif reference is not None and refine_turns > 0:
        # A review checks continuity against the chosen image, so it must have seen that image; review already needs vision.
        shown = reference
    if shown is not None:
        shown_bytes, shown_mime, prompter_reference = shown
        prompter_reference_url = await review_image_url(shown_bytes, shown_mime)
        logger.info("[image_gen] prompter reference: %s", prompter_reference)
    thread = RefineThread() if refine_turns > 0 else None
    try:
        scene, unwanted, composer_mode, picks = await compose_scene(
            client=ctx.agent_client,
            model_name=ctx.agent_model_name,
            prefix=prefix,
            settings=ctx.settings,
            prompt_format=selected_style["prompt_format"],
            pov=pov,
            reasoning_on=bool(config.get("prompter_reasoning")),
            subjects=subjects,
            selected_skills=skills,
            visible_subjects=selected_visible,
            extra_instructions=str(selected_style.get("extra_instructions") or ""),
            supports_negative=target.supports_negative_prompt,
            has_references=bool(plan.references),
            referenced_subjects=_referenced_subjects(subjects, plan.references),
            style_prompt=str(selected_style.get("prompt") or ""),
            style_negative_prompt=str(selected_style.get("negative_prompt") or ""),
            profile_negative_prompt=str(profile.get("negative_prompt") or ""),
            thread=thread,
            prompter_reference_url=prompter_reference_url,
            prompter_reference_sent=any(sent.origin == prompter_reference for sent in plan.references),
            direction=direction,
            excerpt=picked,
            chosen=reference is not None,
            shows=shows,
            reference_choices=plan.choices,
            reference_room=plan.room,
        )
    except PrompterCallError as exc:
        # Only a compose that carried the image raises; composing blind instead would
        # hide that the setting does nothing with this prompter.
        raise ImageGenerationError(
            f"The prompter call with the earlier chat image failed: {exc}. "
            "Prompter reference needs a prompter model that accepts images."
        ) from exc
    if views := await plan.repick(picks):
        logger.info("[image_gen] prompter picked reference views: %s", views)
    slots, references = plan.slots, plan.references
    unfilled = len(slots) - len(references)
    prompt, negative = assemble_prompts(selected_style, profile, scene, unwanted)
    if not prompt.strip():
        raise ImageGenerationError("the composed image prompt came out empty; try generating again")
    seed = _fresh_seed()

    async def render(prompt: str, negative: str, reason: str = "") -> ImageResult:
        # A revision keeps the seed of the render it corrects, so the two differ by their prompts alone, unless its review asked
        # for a new seed: a mangled image, or a fix the prompt already tried, is often the seed's doing.
        return await resolve_and_generate(
            adapter,
            ImageRequest(
                prompt=prompt,
                negative_prompt=negative,
                seed=seed,
                style_id=style_id,
                timeout_seconds=config["timeout_seconds"],
                references=references,
            ),
            target=target,
            progress=render_progress(phase, reason=reason),
        )

    reviewed = 0
    reseeded = False

    async def save(result: ImageResult, prompt: str, negative: str) -> dict:
        md = _metadata(
            source=adapter.source_id,
            style=selected_style,
            result=result,
            prompt=prompt,
            negative_prompt=negative,
            composer_mode=composer_mode,
            pov=pov,
            pov_source=pov_source,
            composition_skills=[{"id": skill["id"], "label": skill["label"]} for skill in skills],
            prompter_reference=prompter_reference,
            direction=direction,
            reference=reference[2] if reference is not None else "",
            excerpt=excerpt,
        )
        consumption = _consumption(selected_style, prompt, negative, result, md, source_label=adapter.label)
        if unfilled > 0:
            consumption.setdefault("notes", []).append(_unfilled_note(unfilled, len(references)))
        # Read the adapter's record rather than the plan: it is the authoritative list of what the image model was given.
        uncovered = _uncovered_note(addressable, md["references"], len(slots), target.reference_capacity)
        if uncovered:
            consumption.setdefault("notes", []).append(uncovered)
        attachment = _attachment(seed, result, md, consumption)
        await keep(attachment)
        return attachment

    attachment = await save(await render(prompt, negative), prompt, negative)
    while thread is not None and reviewed < refine_turns:
        # Only a review that asked for changes leads to another render, so the
        # render under review is always one past the reviews that did.
        current = reviewed + 1
        phase(f"Reviewing render {current}...")
        try:
            revision = await refine_scene(
                client=ctx.agent_client,
                model_name=ctx.agent_model_name,
                prefix=prefix,
                settings=ctx.settings,
                thread=thread,
                image_url=await review_image_url(attachment["data"], attachment["mime"]),
                render=current,
                turns_left=refine_turns - reviewed,
                prompt_format=selected_style["prompt_format"],
                pov=pov,
                reasoning_on=bool(config.get("prompter_reasoning")),
                supports_negative=target.supports_negative_prompt,
                supports_seed=target.supports_seed,
                reseeded=reseeded,
            )
        except PrompterCallError as exc:
            # The provider refused the review, most often a prompter that cannot read images. The renders already kept stay; the
            # run ends on the provider's error rather than a quiet stop that leaves the setting looking inert.
            logger.warning("[image_gen] review of render %d failed; keeping it: %s", current, exc)
            raise ImageGenerationError(
                f"Review of render {current} failed: {exc}. Review turns need a prompter model that accepts images."
            ) from exc
        except Exception:
            # Not the provider: the render is already kept, so this only ends the refinement.
            logger.warning("[image_gen] review of render %d failed; keeping it", current, exc_info=True)
            revision = None
        revised_prompt, revised_negative = (
            assemble_prompts(selected_style, profile, revision.scene, revision.unwanted) if revision else ("", "")
        )
        if revision is None:
            phase("No usable review; keeping the current render.")
            break
        if revision.done:
            break
        if not (revision.scene and revised_prompt.strip()):
            phase("No revised prompt; keeping the current render.")
            break
        logger.info("[image_gen] review of render %d requested another render (reseed=%s)", current, revision.reseed)
        reviewed = current
        reseeded = revision.reseed
        if reseeded:
            seed = _fresh_seed()
        reason = revision.critique.strip()
        label = f"Rendering revision {reviewed}{' from a new seed' if reseeded else ''}..."
        phase(f"{label} {reason}" if reason else label)
        try:
            revised = await render(revised_prompt, revised_negative, reason)
        except ImageGenerationError as exc:
            # The renders already kept are still good answers; a failed revision only ends the refinement.
            logger.warning("[image_gen] revision render failed; keeping render %d: %s", current, exc)
            phase(f"Revision render failed; keeping render {current}.")
            break
        attachment = await save(revised, revised_prompt, revised_negative)


async def _generate_response(ctx: OnDemandCtx, body: Mapping[str, Any]) -> WorkflowEventStream:
    mid = body.get("message_id")
    if not isinstance(mid, int) or isinstance(mid, bool):
        return _failed_stream("message_id (int) required")
    message = await get_message_by_id(mid)
    if message is None or message.get("conversation_id") != ctx.conversation_id:
        return _failed_stream("That message is no longer part of this conversation")
    if message.get("role") != "assistant":
        return _failed_stream("Images can only be generated for assistant messages")
    direction = bounded(body.get("direction"), DIRECTION_CHARS)
    config, style_id, profile = await _render_inputs(ctx, body)
    reference: Fetched | None = None
    shows = ""
    origin = body.get("reference")
    if origin not in (None, ""):
        if not isinstance(origin, str) or origin.partition(":")[0] not in ("attachment", "upload"):
            return _failed_stream("reference names a chat image as attachment:<id> or an upload as upload:<message id>:<id>")
        try:
            reference, shows = await explicit_reference(origin)
        except ImageGenerationError as exc:
            return _failed_stream(str(exc))
    try:
        excerpt = _excerpt(body.get("excerpt"), message["content"] or "")
        resolve_style(config, style_id)
        history = _history_through(ctx.history, mid)
    except (ValueError, WorkflowInputError) as exc:
        return _failed_stream(str(exc))
    prefix = await build_offturn_prefix(ctx.conversation_id, _cut(history, excerpt), ctx.settings)
    existing = await message_workflow_attachment_ids(mid, WORKFLOW_ID)

    async def stream() -> AsyncIterator[PublicEvent]:
        kept: list[int] = []
        error: str | None = None
        updates: asyncio.Queue[PublicEvent] = asyncio.Queue()

        def phase(label: str) -> None:
            updates.put_nowait(_phase(label))

        async def keep(attachment: dict) -> int:
            # Every render joins the reply's one group, so the client can page through them while the run goes on.
            attachment["generation_metadata"] = {
                **(attachment.get("generation_metadata") or {}),
                "source_text": message["content"],
            }
            new_id, rejected = await insert_workflow_variant(
                mid, attachment, group=[*existing, *kept], shown=kept[-1] if kept else None
            )
            if new_id is None:
                raise ImageGenerationError((rejected or {}).get("reason") or "attachment rejected")
            kept.append(new_id)
            updates.put_nowait({"event": "image_gen_render", "data": {"attachment_id": new_id}})
            return new_id

        task = asyncio.create_task(
            _generate_fresh(
                ctx=ctx,
                message=message,
                config=config,
                profile=profile,
                style_id=style_id,
                prefix=prefix,
                keep=keep,
                phase=phase,
                direction=direction,
                reference=reference,
                shows=shows,
                excerpt=excerpt,
            )
        )
        try:
            yield _phase("Composing image prompt...")
            while not task.done():
                try:
                    yield await asyncio.wait_for(updates.get(), 0.5)
                except TimeoutError:
                    continue
            while not updates.empty():
                yield updates.get_nowait()
            await task
        except (ImageGenerationError, ValueError) as exc:
            logger.warning("image generation failed for message %s: %s", mid, exc)
            error = str(exc)
        except Exception:
            logger.exception("image generation failed for message %s", mid)
            error = "Image generation failed"
        finally:
            if not task.done():
                # The client left (Stop, or the button pressed again): let the
                # render withdraw its queued job before the stream closes.
                task.cancel()
                await asyncio.wait({task})
        for event in _terminal(kept[-1] if kept else None, error):
            yield event

    return WorkflowEventStream(events=stream())


async def _get_profile(ctx: OnDemandCtx, _body: dict) -> dict:
    if not ctx.character_id:
        return {"profile": None, "character_id": None}
    return {
        "profile": normalize_profile(await get_workflow_character_state(ctx.character_id, WORKFLOW_ID)),
        "character_id": ctx.character_id,
    }


async def _set_profile(ctx: OnDemandCtx, body: dict) -> dict:
    if not ctx.character_id:
        return {"error": "no active character"}
    profile = body.get("profile")
    if not isinstance(profile, dict):
        return {"error": "profile (dict) required"}
    normalized = normalize_profile(profile)
    await set_workflow_character_state(ctx.character_id, WORKFLOW_ID, normalized)
    result: dict[str, Any] = {"ok": True, "profile": normalized}
    sent = profile.get("reference_images")
    sent_count = sum(
        1
        for entry in (sent if isinstance(sent, list) else [])
        if isinstance(entry, Mapping) and isinstance(entry.get("image_b64"), str) and entry["image_b64"].strip()
    )
    dropped = sent_count - len(normalized["reference_images"])
    if dropped > 0:
        accepted = ", ".join(mime.removeprefix("image/").upper() for mime in REFERENCE_MIMES)
        result["warning"] = (
            f"{dropped} reference image{' was' if dropped == 1 else 's were'} not saved: Orb accepts up to "
            f"{MAX_REFERENCE_IMAGES} {accepted} images per character, each up to "
            f"{MAX_REFERENCE_IMAGE_B64 * 3 // 4 // (1024 * 1024)} MB and "
            f"{MAX_REFERENCE_IMAGES_B64 * 3 // 4 // (1024 * 1024)} MB together."
        )
    return result


_ON_DEMAND_ACTIONS = {"generate": _generate_response, "get_profile": _get_profile, "set_profile": _set_profile}


async def on_demand(ctx: OnDemandCtx, body: dict):
    action = body.get("action") if isinstance(body, dict) else None
    handler = _ON_DEMAND_ACTIONS.get(action) if isinstance(action, str) else None
    return await handler(ctx, body) if handler else {"error": f"unknown action: {action!r}"}


async def regenerate(ctx: RegenCtx, body: dict) -> list[dict]:
    message = await get_message_by_id(ctx.message_id)
    if message is None or message.get("role") != "assistant":
        return []
    config, style_id, profile = await _render_inputs(ctx, body)
    taken = json.loads(ctx.original_attachment.get("generation_metadata") or "{}").get("excerpt")
    excerpt = _excerpt(body.get("excerpt") or taken, message["content"] or "")
    history = tuple([*ctx.history, message])
    returned: list[dict] = []

    async def collect(attachment: dict) -> None:
        returned.append(attachment)

    await _generate_fresh(
        ctx=ctx,
        message=message,
        config=config,
        profile=profile,
        style_id=style_id,
        keep=ctx.keep or collect,
        phase=ctx.phase,
        history=history,
        excerpt=excerpt,
    )
    return returned


async def reroll_gen(ctx: RerollGenCtx, params: dict, seed: str):
    if not isinstance(params, dict):
        raise ValueError("stored image parameters are missing")
    prompt, negative, style_id = params.get("prompt"), params.get("negative_prompt"), params.get("style_id")
    if not isinstance(prompt, str) or not isinstance(negative, str) or not isinstance(style_id, str):
        raise ValueError("stored image parameters are incomplete")
    if not style_id:
        raise ValueError("stored image parameters are incomplete")
    if not prompt.strip():
        raise ImageGenerationError("this image has no prompt to render; edit the prompt and reroll again")
    config = normalize_config(await get_workflow_config(WORKFLOW_ID))
    style = resolve_style(config, style_id)
    if isinstance(params.get("reference"), str) and params["reference"]:
        # An image chosen for the render is sent again even where the style leaves its image inputs off.
        style = {**style, "reference_source": explicit_source(style_reference_source(style), likeness=True)}
    prior_style = (ctx.prior_consumption_metadata or {}).get("style_id")
    style_changed = bool(prior_style) and prior_style != style_id
    adapter = get_adapter(config, style)
    target = adapter.resolve_target(params if ctx.replay else None)
    notes: list[str] = []
    mismatch = "; it will not match" if ctx.replay else ""
    recorded_source = params.get("source")
    if isinstance(recorded_source, str) and recorded_source and recorded_source != adapter.source_id:
        was = next((s["label"] for s in list_sources() if s["id"] == recorded_source), recorded_source)
        notes.append(f"made on {was}, re-rendered on {adapter.label}{mismatch}")
    if not target.supports_seed and ctx.replay:
        notes.append("this provider takes no seed: a fresh render of the same prompt, billed as one, not the original image")
    recorded_references = _recorded_references(params)
    replay_targets = replay_slots(target, recorded_references)
    if recorded_references and not replay_targets:
        references = ()
        notes.append(f"this style does not take reference images, so the original's reference was not sent{mismatch}")
    else:
        references = await refetch_references(recorded_references, slots=replay_targets)
        dropped = len(recorded_references) - len(references)
        if dropped > 0:
            notes.append(f"this style takes fewer reference images, so {dropped} of them were not sent")
    if recorded_references or references:
        params["references"] = [reference.record() for reference in references]
    resolved_seed = _fold_seed(seed)
    result = await resolve_and_generate(
        adapter,
        ImageRequest(
            prompt=prompt,
            negative_prompt=negative,
            seed=resolved_seed,
            style_id=style_id,
            timeout_seconds=config["timeout_seconds"],
            references=references,
        ),
        target=target,
    )
    params.update(_render_record(result, source=adapter.source_id))
    consumption = _consumption(style, prompt, negative, result, params, source_label=adapter.label)
    if notes:
        consumption["notes"] = [*notes, *consumption.get("notes", [])]
    if style_changed:
        consumption.setdefault("notes", []).append(
            f"style changed to {style['label']}; the prompt still carries the previous style's wording"
        )
    return result.image_bytes, consumption
