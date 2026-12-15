"""Opt-in, process-local accounting for explicitly attributed HTTP completions."""

from __future__ import annotations

import asyncio
import time
from collections.abc import Callable, Iterator, Mapping
from contextlib import contextmanager
from typing import Any, Literal

from prometheus_client import CollectorRegistry, Counter, Histogram

GenerationRole = Literal["writer", "director", "editor"]
_ROLES = ("writer", "director", "editor")


def _token_count(value: Any) -> int | None:
    if isinstance(value, bool) or not isinstance(value, (int, float, str)):
        return None
    try:
        count = int(value)
    except (ValueError, OverflowError):
        return None
    return count if count >= 0 and (not isinstance(value, float) or value == count) else None


class GenerationMetrics:
    def __init__(self) -> None:
        self.registry = CollectorRegistry()
        self.generations = Counter(
            "orb_generations_total",
            "Logical HTTP completions by transport outcome.",
            ("role", "outcome"),
            registry=self.registry,
        )
        self.duration = Histogram(
            "orb_generation_duration_seconds",
            "HTTP completion duration including admission waits and retries.",
            ("role",),
            buckets=(0.1, 0.5, 1, 2.5, 5, 10, 30, 60, 120, 300, 600),
            registry=self.registry,
        )
        self.tokens = Counter(
            "orb_tokens_total",
            "Provider-reported tokens, including cached input when reported.",
            ("role", "direction"),
            registry=self.registry,
        )
        for role in _ROLES:
            for outcome in ("ok", "error", "cancelled"):
                self.generations.labels(role, outcome)
            self.duration.labels(role)
            for direction in ("in", "out"):
                self.tokens.labels(role, direction)

    def record_tokens(self, role: GenerationRole, usage: object) -> None:
        if not isinstance(usage, Mapping):
            return
        incoming = _token_count(usage.get("prompt_tokens"))
        if incoming is None:
            incoming = _token_count(usage.get("input_tokens"))
            if incoming is not None:
                # Anthropic reports the uncached tail separately from cache reads/writes.
                incoming += sum(
                    _token_count(usage.get(key)) or 0
                    for key in (
                        "cache_read_input_tokens",
                        "cache_creation_input_tokens",
                    )
                )
        outgoing = _token_count(usage.get("completion_tokens"))
        if outgoing is None:
            outgoing = _token_count(usage.get("output_tokens"))
        for direction, count in (("in", incoming), ("out", outgoing)):
            if count is not None:
                self.tokens.labels(role, direction).inc(count)


_metrics: GenerationMetrics | None = None


def configure_metrics(enabled: bool) -> GenerationMetrics | None:
    """Configure once at app construction; Orb runs one uvicorn process."""
    global _metrics
    _metrics = GenerationMetrics() if enabled else None
    return _metrics


class _Observation:
    def __init__(self, metrics: GenerationMetrics, role: GenerationRole) -> None:
        self.metrics = metrics
        self.role: GenerationRole = role
        self.started = time.monotonic()
        self.finished = False

    def finish(self, outcome: str, usage: object = None) -> None:
        if self.finished:
            return
        self.finished = True
        self.metrics.generations.labels(self.role, outcome).inc()
        self.metrics.duration.labels(self.role).observe(max(0, time.monotonic() - self.started))
        self.metrics.record_tokens(self.role, usage)


@contextmanager
def observe_generation(role: GenerationRole | None, stopped: Callable[[], bool]) -> Iterator[_Observation | None]:
    metrics = _metrics
    if metrics is None or role is None or role not in _ROLES:
        yield None
        return
    observation = _Observation(metrics, role)
    try:
        yield observation
    except (asyncio.CancelledError, GeneratorExit):
        observation.finish("cancelled")
        raise
    finally:
        # AbortToken can stop a stream by returning normally without a terminal event.
        observation.finish("cancelled" if stopped() else "error")
