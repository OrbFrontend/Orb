"""Shared completion entry point and cached prompt base."""

from __future__ import annotations

import logging
from collections.abc import AsyncIterator, Callable, Mapping, Sequence
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any

from ..core import mark_call_start, reasoning_delta_event
from ..core.llm_types import CompletionEvent, CompletionMessage, ReasoningDelta
from .client import lane_history_params
from .metrics import GenerationRole

if TYPE_CHECKING:
    from .client import LLMClient
    from .kv_tracker import KVCacheTracker

logger = logging.getLogger(__name__)


def _render_tail(tail: Sequence[Mapping[str, Any]]) -> str:
    """Flatten the per-call tail messages for the console log.

    Only the tail is logged: the prefix is byte-identical across every pass of the turn, so printing it once per call is noise.
    Multimodal parts render as their text, non-text parts as a ``[type]`` marker -- never the base64 blob.
    """
    out = []
    for m in tail:
        content = m.get("content")
        if isinstance(content, list):
            content = "\n".join(p.get("text") or f"[{p.get('type', 'part')}]" for p in content)
        out.append(f"--- {m.get('role')} ---\n{content}")
    return "\n".join(out)


async def cached_complete(
    client: LLMClient,
    *,
    label: str,
    metrics_role: GenerationRole | None = None,
    messages: Sequence[Mapping[str, Any]],
    model: str,
    tools: list[dict] | None = None,
    tool_choice: dict | str | None = None,
    kv_tracker: KVCacheTracker | None = None,
    record: bool = True,
    shape: str = "",
    **params: Any,
) -> AsyncIterator[CompletionEvent]:
    """Run ``client.complete`` and snapshot the KV tracker from the same args.

    Every pass funnels through here so the tracker sees exactly what was sent. ``record=True`` snapshots before the call, and
    provider usage from ``done`` is attached to the latest entry. The first reasoning delta is marked with the call boundary
    used by downstream buffers. ``metrics_role`` is explicit attribution, independent of the diagnostic label and model.
    """
    if kv_tracker is not None and record:
        # The client's server is half the lane key: two endpoints have independent
        # KV caches even when they answer to the same model name.
        kv_tracker.record(label, messages, tools, model=model, endpoint=getattr(client, "base_url", ""), shape=shape)
    async for event in mark_call_start(
        client.complete(
            messages=messages,
            model=model,
            tools=tools,
            tool_choice=tool_choice,
            metrics_role=metrics_role,
            **params,
        )
    ):
        if event["type"] == "done" and kv_tracker is not None:
            kv_tracker.record_usage(label, event.get("usage"))
        yield event


async def _relay_reasoning(stream: AsyncIterator[CompletionEvent], reply: CompletionMessage) -> AsyncIterator[ReasoningDelta]:
    """Forward *stream*'s reasoning deltas; collect its ``done`` message in *reply*."""
    async for event in stream:
        if event["type"] == "reasoning":
            yield reasoning_delta_event(event)
        elif event["type"] == "done":
            reply.update(event["message"])


@dataclass(frozen=True)
class CachedBase:
    """Frozen prompt base shared by calls on one server."""

    prefix: tuple[Mapping[str, Any], ...]
    tools: tuple[dict, ...]
    model: str
    # Transforms the whole stack, prefix included, on every call.
    resolve: Callable[[Sequence[Mapping[str, Any]]], Sequence[Mapping[str, Any]]] | None = None
    # Transforms only each call's trailing messages: the prefix goes out as built, the bytes every other call on it sends.
    resolve_trailing: Callable[[Sequence[Mapping[str, Any]]], Sequence[Mapping[str, Any]]] | None = None
    # The lane renders text-mode prompts with thinking on (see ``lane_template_thinking``).
    template_thinking: bool = False
    # The tracker's lane shape for a prefix that is intentionally one of several on the same server (see ``KVCacheTracker``).
    shape: str = ""

    def complete(
        self,
        client: LLMClient,
        *,
        label: str,
        metrics_role: GenerationRole | None = None,
        trailing: Sequence[Mapping[str, Any]],
        tool_choice: dict | str | None = None,
        kv_tracker: KVCacheTracker | None = None,
        record: bool = True,
        **params: Any,
    ) -> AsyncIterator[CompletionEvent]:
        """Issue one completion extending this base with *trailing*.

        The cached bottom (prefix + tools + model) comes from ``self``; only *trailing* and *tool_choice* vary per call.
        *trailing* is resolved via ``self.resolve_trailing`` and the stack via ``self.resolve``, each if set, then handed to
        :func:`cached_complete`. The prefix length rides along so the client can mark the base's end for providers that cache
        only at marked positions.
        """
        if self.resolve_trailing is not None:
            trailing = self.resolve_trailing(trailing)
        messages: Sequence[Mapping[str, Any]] = [*self.prefix, *trailing]
        if self.resolve is not None:
            messages = self.resolve(messages)
        logger.info("Pass %s tail:\n%s", label, _render_tail(messages[len(self.prefix) :]))
        return cached_complete(
            client,
            label=label,
            metrics_role=metrics_role,
            messages=messages,
            model=self.model,
            tools=list(self.tools) or None,
            tool_choice=tool_choice,
            kv_tracker=kv_tracker,
            record=record,
            shape=self.shape,
            cache_prefix_len=len(self.prefix),
            **({"template_thinking": True} if self.template_thinking else {}),
            **lane_history_params(params, template_thinking=self.template_thinking),
        )

    def complete_into(
        self,
        client: LLMClient,
        reply: CompletionMessage,
        *,
        label: str,
        metrics_role: GenerationRole | None = None,
        trailing: Sequence[Mapping[str, Any]],
        tool_choice: dict | str | None = None,
        kv_tracker: KVCacheTracker | None = None,
        record: bool = True,
        **params: Any,
    ) -> AsyncIterator[ReasoningDelta]:
        """:meth:`complete`, demuxed the way every agentic pass consumes it.

        Yields only the reasoning deltas -- for the pass to forward onto its own event stream -- and collects the terminal
        assembled message into *reply*. *reply* is filled in place rather than returned because an async generator cannot return
        a value; it stays ``{}`` when the call produced no message, which is the "model skipped" shape the passes already
        handle.
        """
        return _relay_reasoning(
            self.complete(
                client,
                label=label,
                metrics_role=metrics_role,
                trailing=trailing,
                tool_choice=tool_choice,
                kv_tracker=kv_tracker,
                record=record,
                **params,
            ),
            reply,
        )
