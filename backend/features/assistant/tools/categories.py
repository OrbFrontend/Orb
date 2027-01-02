"""The groups the assistant's tools are offered in, which the panel's options switch on and off."""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from dataclasses import dataclass

from ..contracts import AssistantTool


@dataclass(frozen=True)
class ToolCategory:
    """One group of tools. *id* is the name a request switches it by; *label* is what the model and the panel call it."""

    id: str
    label: str
    tools: frozenset[str]


# Offered whatever is switched off: where the user is, and a read-only search of the library.
ALWAYS_OFFERED = frozenset({"read_context", "query_library"})

# Listed with Think, above the tool groups proper. read_skill also narrows its skills to those with a group left on, and is
# not built when none is.
_SKILLS = ToolCategory("skills", "Skills", frozenset({"read_skill"}))

# In the order the panel lists them. Each tool is in exactly one, with the reads its group's writes depend on.
CATEGORIES: tuple[ToolCategory, ...] = (
    _SKILLS,
    ToolCategory(
        "characters",
        "Characters and personas",
        frozenset(
            {
                "read_character",
                "list_personas",
                "create_character",
                "create_persona",
                "set_active_persona",
                "edit_character",
                "edit_persona",
                "delete_character",
            }
        ),
    ),
    ToolCategory(
        "chats",
        "Chats and messages",
        frozenset(
            {
                "read_messages",
                "search_messages",
                "read_chat_state",
                "start_chat",
                "set_chat",
                "checkpoint_chat",
                "switch_branch",
                "edit_message",
                "delete_chat",
                "delete_message",
                "regenerate_reply",
                "continue_chat",
                "send_as_user",
                "open_chat",
            }
        ),
    ),
    ToolCategory(
        "lore",
        "Worlds and lore",
        frozenset(
            {
                "list_lore_entries",
                "list_active_lore_entries",
                "create_world",
                "create_lore_entry",
                "set_world",
                "set_lore_entry",
                "set_chat_world",
                "set_character_world",
                "edit_lore_entry",
                "delete_world",
                "delete_lore_entry",
            }
        ),
    ),
    ToolCategory(
        "fragments",
        "Fragments",
        frozenset(
            {
                "list_fragments",
                "read_fragment",
                "create_mood_fragment",
                "create_interactive_fragment",
                "create_decision_fragment",
                "set_mood_fragment",
                "set_interactive_fragment",
                "set_decision_fragment",
                "edit_mood_fragment",
                "edit_interactive_fragment",
            }
        ),
    ),
    ToolCategory(
        "layout",
        "Prompt layout",
        frozenset(
            {
                "list_prompt_blocks",
                "read_prompt_block",
                "create_prompt_block",
                "set_prompt_block",
                "edit_prompt_block",
                "delete_prompt_block",
            }
        ),
    ),
    ToolCategory(
        "settings",
        "Settings and phrase bank",
        frozenset(
            {
                "read_settings",
                "set_pipeline_toggle",
                "add_banned_phrase",
                "add_banned_pattern",
                "delete_banned_phrase",
            }
        ),
    ),
    ToolCategory("documents", "Documents", frozenset({"read_document", "create_document", "edit_document"})),
    ToolCategory(
        "media",
        "Images and speech",
        frozenset({"list_image_styles", "view_image", "create_image", "illustrate_reply", "generate_speech"}),
    ),
    ToolCategory("web", "Web", frozenset({"search_web", "read_web_page"})),
)

_CATEGORY_OF = {name: category.id for category in CATEGORIES for name in category.tools}


def offered(tools: Sequence[AssistantTool], switches: Mapping[str, bool]) -> list[AssistantTool]:
    """The tools of *tools* in the groups *switches* leaves on, in their order; a group it does not name is on.

    A tool in no group is a declaration error: it would stay offered whatever the user switched off.
    """
    for tool in tools:
        if tool.name not in ALWAYS_OFFERED and tool.name not in _CATEGORY_OF:
            raise LookupError(f"Assistant tool {tool.name} is in no category")
    return [tool for tool in tools if tool.name in ALWAYS_OFFERED or switches.get(_CATEGORY_OF[tool.name], True)]


def withheld_labels(switches: Mapping[str, bool]) -> list[str]:
    """The labels of the groups *switches* turns off, for the prompt to name. Skills is left out: no request needs it, and
    the prompt notes it apart when it is off."""
    return [category.label for category in CATEGORIES if category.id != _SKILLS.id and not switches.get(category.id, True)]
