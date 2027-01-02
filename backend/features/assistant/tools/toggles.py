"""The assistant's pipeline switches: the table of stored switches, the tool that sets one, and the summary that reports
them all."""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass
from typing import Any, Literal

from pydantic import Field, create_model

from ....core.settings import Settings
from ....database import get_settings, set_enabled_tool, update_settings
from ..contracts import AssistantTool, ToolArguments, ToolOutput, ToolSet
from .host import WorkflowSwitches


def _gated(stored: object, master: bool) -> dict[str, bool] | bool:
    """A stored switch, or both values when it is stored on but a master switch above it is off."""
    return bool(stored) if master or not stored else {"stored": True, "effective": False}


def switch_summary(settings: Settings, host: WorkflowSwitches) -> dict[str, Any]:
    """Pipeline switches under the names set_pipeline_toggle takes, with the effective value beside any a master overrides.

    The audit checks and the agent's other tools are stored values; each group says once when its master keeps it from running.
    """
    table = _switch_table(host)
    agent_on = table["agent"].read(settings)
    auditor_on = _effective("output_auditor", table, settings)
    named = {switch.item for switch in table.values() if switch.key == "enabled_tools"}
    checks = {name: bool(on) for name, on in (settings.get("editor_audit_toggles") or {}).items()}
    agent_tools = {name: bool(on) for name, on in (settings.get("enabled_tools") or {}).items() if name not in named}
    return {
        **{
            name: _gated(switch.read(settings), switch.gate is None or _effective(switch.gate, table, settings))
            for name, switch in table.items()
        },
        "prevent_prompt_overrides": bool(settings.get("prevent_prompt_overrides")),
        # The audit checks run only inside the Output Auditor, which runs only with the Agent on.
        "editor_audit_checks": checks,
        **({} if auditor_on or not any(checks.values()) else {"editor_audit_checks_in_effect": False}),
        "agent_tools": agent_tools,
        **({} if agent_on or not any(agent_tools.values()) else {"agent_tools_in_effect": False}),
    }


@dataclass(frozen=True)
class _Switch:
    """One stored pipeline switch: its label, the settings key it lives in (and its flag's key in a map there), its master."""

    label: str
    key: str
    gate: str | None = None
    item: str = ""
    default: bool = False

    def read(self, settings: Settings) -> bool:
        stored = settings.get(self.key, int(self.default))
        if self.item:
            stored = (stored if isinstance(stored, dict) else {}).get(self.item, self.default)
        return bool(stored)

    async def write(self, on: bool, host: WorkflowSwitches) -> None:
        if self.key == "enabled_tools":
            # One key of the map, so a concurrent change to another tool's flag is kept.
            await set_enabled_tool(self.item, on)
        elif self.key == "workflow_enabled":
            # The workflow route's own path, runtime callbacks included.
            await host.set_workflow_enabled(self.item, on)
        elif self.key == "workflows_globally_enabled":
            await host.set_workflows_enabled(on)
        else:
            # The settings route's own writer: one column, so a concurrent change to any other key is untouched.
            await update_settings({self.key: int(on)})


def _switch_table(host: WorkflowSwitches) -> dict[str, _Switch]:
    """Every toggle name with one stored switch behind it, in a stable order; workflow names follow the registry."""
    table = {
        "agent": _Switch("Main Workflows", "enable_agent", default=True),
        "pre_writer": _Switch("Pre-Writer Fragments", "enabled_tools", "agent", item="direct_scene"),
        "director_individual_fragments": _Switch(
            "Individual fragment processing", "director_individual_fragments", "pre_writer"
        ),
        "post_writer": _Switch("Post-Writer Fragments", "editor_reply_edits_enabled", "agent", default=True),
        "editor_individual_fragments": _Switch(
            "Editor individual fragment processing", "editor_individual_fragments", "post_writer", default=True
        ),
        "output_auditor": _Switch("Output Auditor", "enabled_tools", "agent", item="editor_apply_patch"),
        "output_auditor_after_fragments": _Switch(
            "Output Auditor after fragments", "editor_audit_after_fragments", "output_auditor"
        ),
        "agentic_lorebook": _Switch("Agentic Lorebook", "agentic_lorebook_enabled", "agent"),
        "workflows": _Switch("Secondary Workflows", "workflows_globally_enabled", default=True),
    }
    for workflow in host.workflows():
        name = f"{workflow.display_name} workflow"
        table[f"workflow:{workflow.id}"] = _Switch(name, "workflow_enabled", "workflows", item=workflow.id, default=True)
    return table


def _effective(name: str, table: Mapping[str, _Switch], settings: Settings) -> bool:
    switch = table[name]
    return switch.read(settings) and (switch.gate is None or _effective(switch.gate, table, settings))


def build_toggle_tools(host: WorkflowSwitches) -> list[AssistantTool]:
    """The one tool that sets a pipeline switch."""
    tools = ToolSet()

    table = _switch_table(host)
    toggle_names: Any = Literal[tuple(table)]
    _ToggleArgs = create_model(
        "_ToggleArgs",
        __base__=ToolArguments,
        toggle=(toggle_names, ...),
        enabled=(bool, Field(description="true to turn it on, false to turn it off.")),
    )

    description = (
        "Turn one pipeline switch on or off, only when the user asks for it to change; read_settings shows whether one is "
        "on. "
        "agent is the master of pre_writer, post_writer, Output Auditor and Agentic Lorebook. pre_writer runs the fragments "
        "before the Writer: the Director's moods and scene fields, decisions (the Judge) and state set before the Writer. "
        "post_writer runs the fragments after it: feedback, recast and rewrite (the Length Guard is a rewrite fragment) and "
        "state updated after the reply. workflows (secondary workflows) is the "
        "master of each workflow:<id>. A master that is off keeps the switches under it from taking effect; it is reported, "
        "not changed. director_individual_fragments: the Director fills each fragment in its own call. "
        "editor_individual_fragments: the Editor runs each recast and rewrite fragment in its own call; off, it runs all "
        "rewrites in one call, then all recasts in one. output_auditor_after_fragments: the Output Auditor runs after the "
        "recast and rewrite fragments instead of before them. agentic_lorebook: the agent picks the lore entries to use."
    )

    @tools.add("write", _ToggleArgs, description, idempotent=True)
    async def set_pipeline_toggle(args: Any) -> ToolOutput:
        name, on = args.toggle, args.enabled
        switch = table[name]
        before = await get_settings()
        changed = switch.read(before) != on
        if changed:
            await switch.write(on, host)
        after = await get_settings() if changed else before
        master_on = switch.gate is None or _effective(switch.gate, table, after)
        wanted = "on" if on else "off"
        summary = f"Turned {switch.label} {wanted}." if changed else f"{switch.label} was already {wanted}."
        data: dict[str, Any] = {"changed": [name] if changed else [], "switches": {name: _gated(switch.read(after), master_on)}}
        if name == "output_auditor" and not on:
            data["note"] = "Feedback, recast and rewrite fragments still run under the post_writer switch."
        if on and switch.gate and not master_on:
            master = table[switch.gate].label
            summary += f" It has no effect while {master} is off."
            data["note_gates"] = f"{master} is off, so this has no effect yet. Tell the user; turn it on only if they ask."
        keys = [switch.key] if changed else []
        committed = ({"kind": "settings", "keys": keys},) if keys else ()
        return ToolOutput(data, summary, {"toggle": name, "keys": keys}, committed=committed)

    return tools
