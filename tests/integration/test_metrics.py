"""Completion accounting and authenticated Prometheus exposition."""

import asyncio
from contextlib import aclosing, asynccontextmanager

import httpx
import pytest
from prometheus_client import CONTENT_TYPE_LATEST
from prometheus_client.parser import text_string_to_metric_families

from backend.inference import CachedBase, LLMClient, RetryPolicy
from backend.inference import metrics as metrics_module


@pytest.fixture
def metrics(client, monkeypatch):
    collector = metrics_module.GenerationMetrics()
    monkeypatch.setattr(metrics_module, "_metrics", collector)
    return collector


def sample(metrics, name, **labels):
    return metrics.registry.get_sample_value(name, labels)


@pytest.mark.parametrize("mode", ["chat", "text"])
@pytest.mark.parametrize("role", ["writer", "director", "editor"])
async def test_shared_completion_attributes_role_without_sending_it_to_provider(metrics, monkeypatch, mode, role):
    client = LLMClient("http://provider.invalid/v1", completion_mode=mode)
    calls = []

    async def transport(*args, **params):
        calls.append(params)
        yield {"type": "done", "message": {"content": "reply"}, "usage": {"prompt_tokens": 11, "completion_tokens": 3}}

    monkeypatch.setattr(client, f"_complete_{mode}", transport)
    base = CachedBase(prefix=(), tools=(), model="private-model")
    reply = {}
    async for _ in base.complete_into(client, reply, label="private diagnostic", metrics_role=role, trailing=[]):
        pass
    assert reply == {"content": "reply"}
    assert len(calls) == 1
    assert "metrics_role" not in calls[0]
    assert sample(metrics, "orb_generations_total", role=role, outcome="ok") == 1
    assert sample(metrics, "orb_generation_duration_seconds_count", role=role) == 1
    assert sample(metrics, "orb_tokens_total", role=role, direction="in") == 11
    assert sample(metrics, "orb_tokens_total", role=role, direction="out") == 3


@pytest.mark.parametrize(
    "usage,expected",
    [
        ({"input_tokens": 5, "cache_read_input_tokens": 7, "cache_creation_input_tokens": 2, "output_tokens": 3}, (14, 3)),
        ({"prompt_tokens": 12, "prompt_tokens_details": {"cached_tokens": 8}, "completion_tokens": 4}, (12, 4)),
        ({"input_tokens": 9, "output_tokens": 2}, (9, 2)),
        (None, (0, 0)),
        ({"prompt_tokens": -1, "completion_tokens": "invalid"}, (0, 0)),
    ],
)
async def test_provider_usage_counts_cache_once_and_tolerates_missing_or_bad_usage(metrics, monkeypatch, usage, expected):
    client = LLMClient("http://provider.invalid/v1")

    async def transport(*args, **params):
        yield {"type": "done", "message": {}, "usage": usage}

    monkeypatch.setattr(client, "_complete_chat", transport)
    async for _ in client.complete([], "model", metrics_role="writer"):
        pass
    assert tuple(sample(metrics, "orb_tokens_total", role="writer", direction=d) for d in ("in", "out")) == expected


@pytest.mark.parametrize("ending", ["error", "abort", "skip", "close", "task_cancel", "eof", "admission_abort"])
async def test_incomplete_streams_settle_once(metrics, monkeypatch, ending):
    client = LLMClient("http://provider.invalid/v1", retry=RetryPolicy(count=0))
    started = asyncio.Event()
    skip_scope_id: int | None = None

    async def transport(*args, **params):
        if ending == "error":
            raise httpx.ReadError("broken stream")
        if ending == "abort":
            client.abort()
            return
        if ending == "skip":
            assert skip_scope_id is not None
            client.abort_token.skip(skip_scope_id)
            return
        if ending == "eof":
            return
        if ending == "task_cancel":
            started.set()
            await asyncio.Event().wait()
        yield {"type": "content", "delta": "partial"}

    if ending == "admission_abort":

        @asynccontextmanager
        async def lease(*args, **kwargs):
            client.abort()
            yield False

        monkeypatch.setattr("backend.inference.gpu_swap.llm_lease", lease)
    monkeypatch.setattr(client, "_complete_chat", transport)

    async def consume():
        async with aclosing(client.complete([], "model", metrics_role="director")) as events:
            async for _ in events:
                if ending == "close":
                    break

    if ending == "error":
        with pytest.raises(httpx.ReadError):
            await consume()
    elif ending == "skip":
        with client.abort_token.skippable("director", "Moods") as scope:
            skip_scope_id = scope.id
            await consume()
    elif ending == "task_cancel":
        task = asyncio.create_task(consume())
        await started.wait()
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
    else:
        await consume()
    outcome = "error" if ending in {"error", "eof"} else "cancelled"
    assert sample(metrics, "orb_generations_total", role="director", outcome=outcome) == 1
    assert sample(metrics, "orb_generation_duration_seconds_count", role="director") == 1
    assert sample(metrics, "orb_tokens_total", role="director", direction="out") == 0


async def test_retry_is_one_logical_call_and_success_survives_consumer_close(metrics, monkeypatch):
    client = LLMClient("http://provider.invalid/v1", retry=RetryPolicy(count=1, delay=0))
    attempts = 0

    async def transport(*args, **params):
        nonlocal attempts
        attempts += 1
        if attempts == 1:
            raise httpx.ConnectError("retry")
        yield {"type": "done", "message": {}, "usage": None}

    monkeypatch.setattr(client, "_complete_chat", transport)
    async with aclosing(client.complete([], "model", metrics_role="editor")) as events:
        assert (await anext(events))["type"] == "done"
        # The Writer also returns immediately on done, rather than exhausting the stream.
        assert sample(metrics, "orb_generations_total", role="editor", outcome="ok") == 1
    assert attempts == 2
    assert sample(metrics, "orb_generation_duration_seconds_count", role="editor") == 1
    assert sample(metrics, "orb_generations_total", role="editor", outcome="error") == 0
    assert sample(metrics, "orb_generations_total", role="editor", outcome="cancelled") == 0


async def test_metrics_endpoint_is_opt_in_and_contains_only_fixed_aggregate_labels(client, monkeypatch):
    from backend.api import build_app

    monkeypatch.delenv("ORB_METRICS_ENABLED", raising=False)
    monkeypatch.setattr(metrics_module, "_metrics", None)
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=build_app()), base_url="http://test") as scraper:
        assert (await scraper.get("/metrics")).status_code == 404
    monkeypatch.setenv("ORB_METRICS_ENABLED", "1")
    app = build_app()
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as scraper:
        response = await scraper.get("/metrics")
    assert response.status_code == 200
    assert response.headers["content-type"] == CONTENT_TYPE_LATEST
    assert response.headers["cache-control"] == "no-store"
    families = list(text_string_to_metric_families(response.text))
    assert {f.name for f in families} <= {
        "orb_generations",
        "orb_generation_duration_seconds",
        "orb_tokens",
        "orb_generations_created",
        "orb_generation_duration_seconds_created",
        "orb_tokens_created",
    }
    for family in families:
        for s in family.samples:
            assert set(s.labels) <= {"role", "outcome", "direction", "le"}
            assert s.labels["role"] in {"writer", "director", "editor"}


async def test_metrics_uses_existing_session_gate_and_ignores_basic_auth(client, monkeypatch):
    from backend.api import build_app

    monkeypatch.setenv("ORB_METRICS_ENABLED", "1")
    monkeypatch.setattr(metrics_module, "_metrics", None)
    app = build_app()
    await client.put_checked("/api/access/password", json={"password": "password"})
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as scraper:
        refused = await scraper.get("/metrics")
        other = await scraper.get("/api/settings")
        basic = await scraper.get("/metrics", auth=("orb", "password"))
        assert refused.status_code == other.status_code == basic.status_code == 401
        assert refused.content == other.content == basic.content
        assert "www-authenticate" not in refused.headers
        assert not scraper.cookies
        scraper.cookies.update(client.cookies)
        assert (await scraper.get("/metrics")).status_code == 200
        await client.put_checked("/api/access/password", json={"password": "new password"})
        assert (await scraper.get("/metrics")).status_code == 401
