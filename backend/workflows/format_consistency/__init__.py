"""Workflow declaration for deterministic format normalization."""

from __future__ import annotations

from ..toolkit import HookType, Workflow, subscription
from . import hooks
from .config import (
    CONFIG_DEFAULTS,
    CONFIG_SCHEMA,
    VOICE_REWRITE_LENGTH_RULE,
    VOICE_REWRITE_TOOL,
    VOICE_REWRITE_TOOL_NAME,
    WORKFLOW_ID,
    normalize_config,
)

WORKFLOW = Workflow(
    needs_history_bytes=False,
    id=WORKFLOW_ID,
    display_name="Format Consistency",
    tools=[VOICE_REWRITE_TOOL],
    config_schema=CONFIG_SCHEMA,
    config_defaults=CONFIG_DEFAULTS,
    config_normalizer=normalize_config,
    profile_config_keys=("voice_consistency",),
    profile_enabled=True,
    # Fix voice and markup before Prose Rewriter (-10) polishes the result.
    # Artifact hooks (0+) then consume the final prose without another voice call.
    subscriptions=[subscription(HookType.POST_PIPELINE, hooks.post_pipeline, priority=-20)],
)
