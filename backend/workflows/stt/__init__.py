"""Speech-to-text workflow declaration."""

from __future__ import annotations

from ..toolkit import HookType, Workflow, subscription
from . import hooks
from .config import CONFIG_DEFAULTS, CONFIG_SCHEMA, normalize_config

WORKFLOW = Workflow(
    id="stt",
    display_name="Speech-to-Text",
    config_schema=CONFIG_SCHEMA,
    config_defaults=CONFIG_DEFAULTS,
    config_normalizer=normalize_config,
    subscriptions=[subscription(HookType.QUERY, hooks.query)],
)
