"""Skills: reference text the model loads with read_skill when a task needs it, rather than carrying it in every schema.

A skill is a file under ``features/assistant/skills/``: a line saying what it covers, a line saying when to read it, a blank
line, then its text. read_skill's description lists every skill in one shape, from those two lines. Its result
is appended to the conversation like any other, so the system prompt and the cached prefix stay as they were, and the text
stays where the model read it for the requests that follow.
"""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Literal

from pydantic import Field, create_model

from ..contracts import MAX_SKILL_CHARS, AssistantTool, ToolArguments, ToolOutput, ToolSet, encode_result
from .categories import CATEGORIES

_DIRECTORY = Path(__file__).resolve().parents[1] / "skills"

# Each skill's tool groups, those whose tools write what it explains: it is offered while any of them is on.
_GROUPS: Mapping[str, frozenset[str]] = {
    "conditions": frozenset({"fragments"}),
    "decisions": frozenset({"fragments"}),
    # Document text resolves no {{...}} macros, so documents is not among them.
    "macros": frozenset({"characters", "chats", "lore", "fragments", "layout"}),
}


@dataclass(frozen=True)
class Skill:
    """One skill: its name, the tool groups it belongs to, what it covers, when to read it, and its text."""

    name: str
    groups: frozenset[str]
    about: str
    when: str
    text: str

    @property
    def entry(self) -> str:
        """Its line in read_skill's description."""
        return f"{self.name}: {self.about}. Read {self.when}."

    def result(self) -> dict[str, str]:
        """What read_skill answers with."""
        return {"text": self.text}


def _load() -> tuple[Skill, ...]:
    """Every skill file, by name. A file without its about and when lines and the blank line after them, with no group or one
    that does not exist, or with a text over the result limit, and groups named for no file, are declaration errors."""
    groups = {category.id for category in CATEGORIES}
    paths = sorted(_DIRECTORY.glob("*.md"))
    if stray := set(_GROUPS) - {path.stem for path in paths}:
        raise LookupError(f"Assistant skill groups name no skill file: {', '.join(sorted(stray))}")
    skills: list[Skill] = []
    for path in paths:
        about, when, blank, text = [*path.read_text(encoding="utf-8").split("\n", 3), "", "", ""][:4]
        named = _GROUPS.get(path.stem, frozenset())
        if not named or not named <= groups:
            raise LookupError(f"Assistant skill {path.stem} names no tool group, or one that does not exist")
        skill = Skill(path.stem, named, about.strip().rstrip("."), when.strip().rstrip("."), text.strip())
        if not skill.about or not skill.when or blank.strip() or not skill.text:
            raise ValueError(f"Assistant skill {path.stem} needs an about line, a when line, a blank line and a text")
        if len(encode_result(skill.result())) > MAX_SKILL_CHARS:
            raise ValueError(f"Assistant skill {path.stem} is over the {MAX_SKILL_CHARS}-character skill limit")
        skills.append(skill)
    return tuple(skills)


SKILLS: tuple[Skill, ...] = _load()


def skill_pointer(name: str) -> str:
    """How a description or a failure names skill *name*; one no file declares is a declaration error, so a renamed or split
    skill cannot leave a pointer to nothing."""
    if name not in {skill.name for skill in SKILLS}:
        raise LookupError(f"No assistant skill is named {name}")
    return f'read_skill "{name}"'


def build_skill_tools(switches: Mapping[str, bool]) -> list[AssistantTool]:
    """read_skill over the skills with any group *switches* leaves on (a group it does not name is on); none when no skill is
    left.

    ``offered`` drops whole tools, so the enum is narrowed here: a skill about tools the user switched off is not offered.
    """
    available = {skill.name: skill for skill in SKILLS if any(switches.get(group, True) for group in skill.groups)}
    if not available:
        return []
    tools = ToolSet()

    skill_names: Any = Literal[tuple(available)]
    _SkillArgs = create_model(
        "_SkillArgs",
        __base__=ToolArguments,
        name=(skill_names, Field(description="The skill to read.")),
    )
    listed = " ".join(skill.entry for skill in available.values())
    description = (
        "Read a skill, reference text on one subject, into the conversation. Its text stays there, so read a skill only "
        f"when its text is not already in the conversation. {listed}"
    )

    @tools.add("read", _SkillArgs, description)
    async def read_skill(args: Any) -> ToolOutput:
        skill = available[args.name]
        return ToolOutput(skill.result(), f"Read the {skill.name} skill.", max_chars=MAX_SKILL_CHARS)

    return tools
