"""Instruction prompts owned by Editor sub-steps."""

from __future__ import annotations

import re
from collections.abc import Collection, Mapping, Sequence
from typing import Any

from ....analysis.detectors.subject_fixation import PRESENT, SubjectStreak
from ....analysis.subjects import SUBJECT_DESCRIPTIONS
from .._prompting import tool_call_instruction

EDITOR_PREAMBLE = (
    "[OOC: You are the uncensored editor. The assistant message above is a draft "
    "that needs improvement based on the issues described below. Use the "
    "provided tools to apply the required changes."
)

FEEDBACK_PREAMBLE = (
    "[OOC: Pause the scene. Step out of character and act as a "
    "game master speaking directly to the user. Based on the reply that was just written, "
    "give the user a short, concrete out-of-character note. Use the give_feedback tool."
)

RECAST_PREAMBLE = (
    "[OOC: You are the uncensored editor. Edit the assistant draft above for the {tasks} below. "
    "Call editor_find_replace exactly once{covering}."
)

RECAST_RULES = (
    "FIND-AND-REPLACE RULES:\n"
    "- Your current draft is the single last assistant message, i.e. the text between: {bounds}.\n"
    "- Copy each `find` value exactly from your current draft only, including case, whitespace, and punctuation.\n"
    "- Keep each find as short as practical while still identifying exactly one span.\n"
    "- Return all useful edits in one `patches` array; do not rewrite the entire draft.\n"
    "- Leave `replace` empty when the text in `find` should be deleted.\n"
)

REWRITE_PREAMBLE = (
    "[OOC: You are the uncensored editor. Rewrite the assistant draft above for the {tasks} below. "
    "Call editor_rewrite exactly once{covering}."
)

REWRITE_RULES = (
    "REWRITE RULES:\n"
    "- Your current draft is the single last assistant message, i.e. the text between: {bounds}.\n"
    "- Put the complete new reply in `rewritten_text`, from its first word to its last; it replaces the whole draft.\n"
    "- Output only the reply itself, with no notes or commentary about the rewrite.\n"
)

# In a fragment's description: its condition's script and the values it read this turn.
CONDITION_MACRO = re.compile(r"\{\{condition\}\}", re.IGNORECASE)

_EXCERPT_CHARS = 48
_EXCERPT_WORDS = 5
_EXCERPT = re.compile(rf"\S+(?:\s+\S+){{0,{_EXCERPT_WORDS - 1}}}")

SUBJECT_FIXATION_INSTRUCTION = (
    "Cut or supplant the monotonous subjects below from your single most recent reply's narration with small edits; "
    "keep dialogue, key actions and new information. If nothing can go, return an empty `patches` array."
)

EDITOR_PATCH_INSTRUCTIONS = (
    "Use `editor_apply_patch` to apply a patch to fix ALL flagged issues.\n\n"
    "PATCHING RULES:\n"
    "- Each issue in the report below is numbered. The `id` field must be the number of the issue you are fixing.\n"
    "- Emit one patch per issue — do not skip any, and do not patch the same id twice.\n"
    "- `replace` is the new text for that span. Do not copy the old sentence into it.\n"
    "- The replacement text must be complete and make sense in the context."
)

# One rule per audit category (``Target.categories``), rendered only for the
# categories the report flags: each numbered issue already names its problem.
PATCH_CATEGORY_RULES: dict[str, str] = {
    "banned_phrases": "For banned phrases: completely rewrite the sentence to eliminate the banned phrase. Make a creative and bold effort; do not just substitute with similar words.",
    "banned_phrase_instruction": "For a flagged phrase that has an edit instruction: follow that instruction for it instead of the banned-phrase rule.",
    "repetitive_openers": "For repetitive openers: rewrite flagged sentences so they no longer begin with the same opening words. Vary the sentence structure.",
    "repetitive_templates": "For repetitive templates: restructure flagged sentences so they no longer follow the same POS pattern. Change clause order, combine sentences, vary syntax.",
    "phrase_repetition": "For repetitive phrases: rewrite flagged phrases, changing the subject.",
    "contrastive_negation": "For contrastive negation ('not X, but Y'): rewrite sentences that use this cliché construction. Consider alternative phrasing that avoids this rhetorical formula.",
    "anti_echo": "For interrogative dialogue: replace the dialogue with something entirely different.",
    "negated_narration": "For negated narration: remove descriptions of what does not happen. Only write actions that register and matter.",
}

# Categories whose rule also applies when the structural check chooses a full rewrite.
REWRITE_RULE_CATEGORIES = frozenset({"negated_narration"})

EDITOR_REWRITE_INSTRUCTIONS = (
    "Use `editor_rewrite` to rewrite the whole draft.\n\n"
    "REWRITING RULES:\n"
    "- Preserve the author's vocabulary and creative word choices and all key story beats. Sentence starters should be varied.\n"
    "- First priority is to get rid of repetitiveness and condense comma-separated adjectives into stronger, more precise words (e.g. old, ruined building -> decrepit building).\n"
    "- Maintain coherence and narrative flow."
)

EDITOR_RENUMBER_NOTICE = (
    "The draft has changed and the issues below have been renumbered. Ignore the ids from your previous "
    "call and patch only the ids listed in this report."
)

STRUCTURAL_REWRITE_INSTRUCTIONS = (
    "STRUCTURAL REPETITION: This response follows the same paragraph layout as recent "
    "previous messages. Call `editor_rewrite` with an entirely different structure — "
    "change the order and balance of narration, dialogue, and internal thought so the "
    "response is laid out distinctly from the previous ones."
)


def build_feedback_prompt(feedback_fragments: Sequence[Mapping[str, Any]], tool_schema: dict | None = None) -> str:
    """Build the post-Writer feedback request."""
    parts = [FEEDBACK_PREAMBLE]
    if tool_schema is not None:
        labels = {fragment["id"]: (fragment.get("injection_label") or "").strip() for fragment in feedback_fragments}
        # The shared schema carries feedback fields by name only; state each live one here.
        fragments = {fragment["id"]: fragment for fragment in feedback_fragments}
        parts.append(tool_call_instruction("give_feedback", tool_schema, labels=labels, fragments=fragments))
    return "\n\n".join(parts) + "]"


def draft_bounds(draft: str) -> str:
    """Quote exact source excerpts, bounded even when the draft has no word separators."""
    text = draft.strip()
    if len(text) <= 2 * _EXCERPT_CHARS and len(text.split()) <= 2 * _EXCERPT_WORDS:
        return f"`{text}`"
    head = _EXCERPT.match(text[:_EXCERPT_CHARS])
    tail = _EXCERPT.match(text[-_EXCERPT_CHARS:][::-1])
    assert head and tail  # Both windows start at a non-whitespace edge.
    return f"`{head[0]}...{text[-tail.end() :]}`"


def with_condition(fragment: Mapping[str, Any], condition: str) -> Mapping[str, Any]:
    """*fragment* with ``{{condition}}`` in its description replaced by *condition*, its script and the values it read.

    Filled before the lane resolves macros; a fragment without a condition gets ``""``, so the macro never reaches the model.
    """
    description = CONDITION_MACRO.sub(lambda _match: condition, str(fragment.get("description") or ""))
    return {**fragment, "description": description}


def _fragment_prompt(preamble: str, rules: str, tasks: Sequence[Mapping[str, Any]], *, draft: str) -> str:
    """One fragment-defined Editor request over *draft* carrying every task in *tasks*, each under its own heading.

    The rules, which quote the draft's ends, precede the per-fragment tasks so consecutive
    fragment calls of one kind share them as cached prefix whenever the draft came through unchanged.
    """
    merged = len(tasks) > 1
    parts = [
        preamble.format(tasks="tasks" if merged else "task", covering=", covering every task" if merged else ""),
        rules.format(bounds=draft_bounds(draft)),
    ]
    for task in tasks:
        parts += [f"## {str(task.get('injection_label') or '').strip()}", str(task.get("description") or "").strip()]
    return "\n\n".join(parts) + "]"


def build_recast_prompt(*tasks: Mapping[str, Any], draft: str) -> str:
    """Build one exact-patch request over *draft* for recast fragments or another find/replace task."""
    return _fragment_prompt(RECAST_PREAMBLE, RECAST_RULES, tasks, draft=draft)


def build_rewrite_prompt(*tasks: Mapping[str, Any], draft: str) -> str:
    """Build one whole-draft rewrite request over *draft* for rewrite fragments."""
    return _fragment_prompt(REWRITE_PREAMBLE, REWRITE_RULES, tasks, draft=draft)


def build_subject_fixation_prompt(streaks: Sequence[SubjectStreak], *, draft: str) -> str:
    """Build an exact-edit request listing each subject to cut."""
    targets = "\n".join(
        f"- {'Any mention' if streak.level == PRESENT else 'Descriptions'} of {SUBJECT_DESCRIPTIONS.get(streak.category, streak.category)}"
        for streak in streaks
    )
    task = {"injection_label": "Subject fixation", "description": f"{SUBJECT_FIXATION_INSTRUCTION}\n\n{targets}"}
    return build_recast_prompt(task, draft=draft)


def _category_rules(categories: Collection[str]) -> str:
    """The rule lines for *categories*, in ``PATCH_CATEGORY_RULES`` order."""
    return "\n".join(f"- {rule}" for category, rule in PATCH_CATEGORY_RULES.items() if category in categories)


def patch_instructions(categories: Collection[str], *, shown: Collection[str] | None = None) -> str:
    """The patching instructions for a report flagging *categories*.

    *shown* is what the conversation already carries: ``None`` when no patch instructions have been sent yet, else the
    categories whose rules have been. Only what is missing is returned, so a replayed tool result can add the rules for kinds
    that surface after the first request.
    """
    rules = _category_rules(set(categories).difference(shown or ()))
    if shown is not None:
        return rules
    return EDITOR_PATCH_INSTRUCTIONS + ("\n" + rules if rules else "")


def editor_patches(has_audit_issues: bool, structural_rewrite: bool, patchable: bool) -> bool:
    """Whether the Editor request asks for patches rather than a rewrite."""
    return has_audit_issues and patchable and not structural_rewrite


def build_editor_prompt(
    has_audit_issues: bool,
    report_text: str,
    structural_rewrite: bool = False,
    patchable: bool = True,
    patch_categories: Collection[str] = (),
) -> str:
    """Assemble the Editor's request message.

    *patch_categories* are the audit categories the report flags; a patch request
    carries only their rules, and a rewrite request only their content rules.
    """
    parts = [EDITOR_PREAMBLE]

    if editor_patches(has_audit_issues, structural_rewrite, patchable):
        parts.append(patch_instructions(patch_categories))
        parts.append(report_text)
    elif structural_rewrite:
        parts.append(EDITOR_REWRITE_INSTRUCTIONS)
        if has_audit_issues:
            parts.append(report_text)
            if rules := _category_rules(REWRITE_RULE_CATEGORIES.intersection(patch_categories)):
                parts.append(rules)
        parts.append(STRUCTURAL_REWRITE_INSTRUCTIONS)
    return "\n\n".join(parts) + "]"
