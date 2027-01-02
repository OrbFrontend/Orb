"""Mood-fragment and interactive-fragment CRUD routes."""

from __future__ import annotations

from collections.abc import Awaitable, Callable
from typing import Any, Literal

from fastapi import APIRouter, HTTPException

from ...analysis import condition_vocabulary, describe_condition, validate_condition
from ...core import DECISION_COLUMNS, RESERVED_FRAGMENT_IDS
from ...database import (
    FragmentIdTaken,
    InteractiveFragmentReorderLaneMismatch,
    create_interactive_fragment,
    create_mood_fragment,
    delete_interactive_fragment,
    delete_mood_fragment,
    get_interactive_fragment,
    get_interactive_fragments,
    get_mood_fragment,
    get_mood_fragments,
    grant_agentic_fragment,
    rename_interactive_fragment,
    rename_mood_fragment,
    reorder_interactive_fragments,
    update_interactive_fragment,
    update_mood_fragment,
)
from ...features.assistant.tools import retarget_fragment
from ..deps import profile_change_fence
from ..fragments import DecisionProblems, checked_interactive_write, with_grants
from ..schemas import (
    AgenticGrant,
    FragmentConditionCheck,
    InteractiveFragmentCreate,
    InteractiveFragmentReorder,
    InteractiveFragmentUpdate,
    MoodFragmentCreate,
    MoodFragmentUpdate,
)

router = APIRouter()


def _checked(payload: dict, existing: dict[str, Any] | None = None) -> dict:
    try:
        return checked_interactive_write(payload, existing)
    except DecisionProblems as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from None


async def _renamed(
    fid: str,
    new_id: str | None,
    rename: Callable[[str, str], Awaitable[None]],
    kind: Literal["mood_fragment", "interactive_fragment"],
) -> str:
    if not new_id or new_id == fid:
        return fid
    with profile_change_fence():
        try:
            await rename(fid, new_id)
        except FragmentIdTaken as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from None
        retarget_fragment(kind, fid, new_id)
    return new_id


# Mood Fragments --


@router.get("/api/fragments")
async def api_list_mood_fragments():
    return await get_mood_fragments()


@router.post("/api/fragments")
async def api_create_mood_fragment(data: MoodFragmentCreate):
    existing = await get_mood_fragment(data.id)
    if existing:
        raise HTTPException(status_code=400, detail="Mood fragment with this ID already exists")
    return await create_mood_fragment(data.model_dump())


@router.put("/api/fragments/{fid}")
async def api_update_mood_fragment(fid: str, data: MoodFragmentUpdate):
    if not await get_mood_fragment(fid):
        raise HTTPException(status_code=404, detail="Mood fragment not found")
    fid = await _renamed(fid, data.id, rename_mood_fragment, "mood_fragment")
    result = await update_mood_fragment(fid, data.model_dump(exclude_none=True, exclude={"id"}))
    if not result:
        raise HTTPException(status_code=404, detail="Mood fragment not found")
    return result


@router.delete("/api/fragments/{fid}")
async def api_delete_mood_fragment(fid: str):
    if not await delete_mood_fragment(fid):
        raise HTTPException(status_code=404, detail="Mood fragment not found or is built-in")
    return {"ok": True}


# Interactive Fragments --


@router.get("/api/interactive-fragments")
async def api_list_interactive_fragments():
    return await with_grants(await get_interactive_fragments())


@router.post("/api/interactive-fragments")
async def api_create_interactive_fragment(data: InteractiveFragmentCreate):
    if data.id in RESERVED_FRAGMENT_IDS:
        raise HTTPException(status_code=400, detail=f"'{data.id}' is a reserved fragment ID")
    existing = await get_interactive_fragment(data.id)
    if existing:
        raise HTTPException(status_code=400, detail="Interactive fragment with this ID already exists")
    result = await create_interactive_fragment(_checked(data.model_dump()))
    if not result:
        raise HTTPException(status_code=500, detail="Failed to create interactive fragment")
    return (await with_grants([result]))[0]


@router.get("/api/interactive-fragments/condition-vocabulary")
async def api_condition_vocabulary():
    return condition_vocabulary()


@router.post("/api/interactive-fragments/condition-check")
async def api_check_fragment_condition(data: FragmentConditionCheck):
    """Why a fragment condition would not run, for the form's live check, ``""`` when it would; and what it means."""
    problem = validate_condition(data.script, before_reply=data.before_reply)
    return {"problem": problem, "meaning": "" if problem else describe_condition(data.script)}


@router.put("/api/interactive-fragments/reorder")
async def api_reorder_interactive_fragments(data: InteractiveFragmentReorder):
    try:
        placed = await reorder_interactive_fragments(data.ids)
    except InteractiveFragmentReorderLaneMismatch as error:
        raise HTTPException(status_code=422, detail=str(error)) from error
    if placed is None:
        raise HTTPException(status_code=404, detail="One or more interactive fragments no longer exist")
    return {"sort_orders": placed}


@router.put("/api/interactive-fragments/{fid}")
async def api_update_interactive_fragment(fid: str, data: InteractiveFragmentUpdate):
    existing = await get_interactive_fragment(fid)
    if not existing:
        raise HTTPException(status_code=404, detail="Interactive fragment not found")
    # For legacy fields, null means "not supplied". Decision fields use null to
    # clear values such as the threshold when switching to roll mode.
    payload = {
        key: value
        for key, value in data.model_dump(exclude_unset=True, exclude={"id"}).items()
        if value is not None or key in DECISION_COLUMNS
    }
    payload = _checked(payload, dict(existing))
    if data.id != fid and data.id in RESERVED_FRAGMENT_IDS:
        raise HTTPException(status_code=400, detail=f"'{data.id}' is a reserved fragment ID")
    fid = await _renamed(fid, data.id, rename_interactive_fragment, "interactive_fragment")
    result = await update_interactive_fragment(fid, payload)
    if not result:
        raise HTTPException(status_code=404, detail="Interactive fragment not found")
    return (await with_grants([result]))[0]


@router.put("/api/interactive-fragments/{fid}/grant")
async def api_allow_agentic_fragment(fid: str, data: AgenticGrant):
    """Let an agentic fragment run as the definition the user was shown. Nothing else gives this permission."""
    if not await grant_agentic_fragment(fid, data.digest):
        if not await get_interactive_fragment(fid):
            raise HTTPException(status_code=404, detail="Interactive fragment not found")
        raise HTTPException(status_code=409, detail="This fragment has changed since it was shown. Check it again.")
    row = await get_interactive_fragment(fid)
    if not row:
        raise HTTPException(status_code=404, detail="Interactive fragment not found")
    return (await with_grants([row]))[0]


@router.delete("/api/interactive-fragments/{fid}")
async def api_delete_interactive_fragment(fid: str):
    if not await delete_interactive_fragment(fid):
        raise HTTPException(status_code=404, detail="Interactive fragment not found")
    return {"ok": True}
