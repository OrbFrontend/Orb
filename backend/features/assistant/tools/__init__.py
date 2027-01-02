"""The assistant's tools over the library's readers and writers, the proposal store and Apply, bound to a host per request."""

from __future__ import annotations

from collections.abc import Sequence

from ....core.settings import Settings
from ..contracts import AssistantTool, ViewContext
from .actions import build_action_tools
from .categories import CATEGORIES, offered, withheld_labels
from .deletes import build_delete_tools
from .edits import build_edit_tools
from .fragments import build_fragment_tools
from .host import (
    AssistantHost,
    ChatUnavailable,
    CreatedImage,
    HostRefusal,
    ImageStyles,
    MediaOutcome,
    MediaRun,
    NamedWorkflow,
    SchemaName,
    ViewedImage,
    current_host,
    set_host,
)
from .layout import build_layout_tools
from .media import build_media_tools
from .proposals import (
    Proposal,
    apply_proposals,
    open_proposals,
    pending_note,
    retarget_fragment,
    revise_proposal,
    undo_proposals,
)
from .reads import build_read_tools
from .saved import decide_saved_proposal, proposal_card, revise_saved_proposal
from .setters import build_setter_tools
from .skills import build_skill_tools
from .targets import reply_target
from .toggles import build_toggle_tools, switch_summary
from .web import build_web_tools

__all__ = [
    "CATEGORIES",
    "AssistantHost",
    "ChatUnavailable",
    "CreatedImage",
    "HostRefusal",
    "ImageStyles",
    "MediaOutcome",
    "MediaRun",
    "NamedWorkflow",
    "Proposal",
    "SchemaName",
    "ViewedImage",
    "apply_proposals",
    "build_tools",
    "current_host",
    "decide_saved_proposal",
    "open_proposals",
    "pending_note",
    "proposal_card",
    "reply_target",
    "retarget_fragment",
    "revise_proposal",
    "revise_saved_proposal",
    "set_host",
    "switch_summary",
    "undo_proposals",
    "withheld_labels",
]


def build_tools(
    settings: Settings,
    view: ViewContext,
    host: AssistantHost,
    *,
    media: MediaRun | None = None,
    held: Sequence[Proposal] = (),
) -> list[AssistantTool]:
    """The assistant's tools, in their stable order, bound to the view the request was sent from and to *host*.

    *media* links the media tools to the run's Stop and progress; without it they are left out. *held* are the proposals
    earlier requests made that still wait for the user, which a further edit or delete of the same thing replaces. The groups the
    ``assistant_tool_groups`` setting switches off are left out.
    """
    tools = [
        *build_read_tools(settings, view, host),
        *build_skill_tools(settings["assistant_tool_groups"]),
        *build_toggle_tools(host),
        *build_setter_tools(view, host),
        *build_fragment_tools(host),
        *build_layout_tools(),
        *build_edit_tools(view, host, held),
        *build_delete_tools(view, host, held),
        *build_action_tools(view, host),
        *build_web_tools(settings),
        # Last: they are left out of a run without media, and nothing after them then moves.
        *build_media_tools(view, media, host),
    ]
    return offered(tools, settings["assistant_tool_groups"])
