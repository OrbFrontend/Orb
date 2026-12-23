"""Pass-shaped calls through real LLMClient protocol adapters.

The normal integration mock replaces ``LLMClient.complete`` wholesale. This test stubs httpx one seam lower so
Director/Writer/Editor request shapes and stream translation run for OpenAI, Anthropic, and Gemini transports.
"""

import hashlib
import json
from unittest.mock import patch

import httpx
import pytest

from backend.core.llm_types import PrefixBoundary
from backend.inference import anthropic, prompt_cache
from backend.inference import client as llm_mod
from backend.inference.client import LLMClient, parse_tool_calls
from backend.inference.ledger import LEDGER
from backend.prompting.tool_catalog import BUILTIN_TOOL_ORDER, enabled_schemas


def _tool(name: str) -> dict:
    return {
        "type": "function",
        "function": {
            "name": name,
            "description": name,
            "parameters": {"type": "object", "properties": {"value": {"type": "string"}}, "required": ["value"]},
        },
    }


TOOLS = [_tool("direct_scene"), _tool("editor_apply_patch")]
DIRECTOR = {"type": "function", "function": {"name": "direct_scene"}}
EDITOR = {"type": "function", "function": {"name": "editor_apply_patch"}}


class _Response:
    status_code = 200

    def __init__(self, lines):
        self.lines = lines

    async def __aenter__(self):
        return self

    async def __aexit__(self, *_args):
        return False

    async def aiter_lines(self):
        for line in self.lines:
            yield line


class _Transport:
    def __init__(self, scripts):
        self.scripts = list(scripts)
        self.requests = []

    async def __aenter__(self):
        return self

    async def __aexit__(self, *_args):
        return False

    def stream(self, method, url, json=None, headers=None):
        self.requests.append({"url": url, "body": dict(json or {}), "headers": dict(headers or {})})
        return _Response(self.scripts.pop(0))


def _data(payload: dict) -> str:
    return f"data: {json.dumps(payload)}"


def _openai_tool(name: str, arguments: dict | None = None) -> list[str]:
    call = {
        "index": 0,
        "id": f"call-{name}",
        "function": {"name": name, "arguments": json.dumps(arguments if arguments is not None else {"value": "ok"})},
    }
    return [_data({"choices": [{"delta": {"tool_calls": [call]}, "finish_reason": "tool_calls"}]}), "data: [DONE]"]


def _openai_text() -> list[str]:
    return [_data({"choices": [{"delta": {"content": "draft"}, "finish_reason": "stop"}]}), "data: [DONE]"]


def _anthropic_tool(name: str, arguments: dict | None = None) -> list[str]:
    return [
        _data(
            {
                "type": "content_block_start",
                "index": 0,
                "content_block": {"type": "tool_use", "id": f"call-{name}", "name": name, "input": {}},
            }
        ),
        _data(
            {
                "type": "content_block_delta",
                "index": 0,
                "delta": {
                    "type": "input_json_delta",
                    "partial_json": json.dumps(arguments if arguments is not None else {"value": "ok"}),
                },
            }
        ),
        _data({"type": "message_delta", "delta": {"stop_reason": "tool_use"}}),
        _data({"type": "message_stop"}),
    ]


def _anthropic_text() -> list[str]:
    return [
        _data({"type": "content_block_delta", "index": 0, "delta": {"type": "text_delta", "text": "draft"}}),
        _data({"type": "message_delta", "delta": {"stop_reason": "end_turn"}}),
        _data({"type": "message_stop"}),
    ]


async def _complete(client: LLMClient, model: str, choice: dict | str) -> list[dict]:
    return [
        event
        async for event in client.complete(
            [{"role": "system", "content": "system"}, {"role": "user", "content": "turn"}],
            model,
            tools=TOOLS,
            tool_choice=choice,
            max_tokens=100,
        )
    ]


@pytest.mark.parametrize(
    ("provider", "endpoint", "model"),
    [
        ("openai", "https://openai.test/v1/chat/completions", "openai-model"),
        ("anthropic", "https://api.anthropic.com/v1/messages", "claude-haiku-4-5"),
        ("gemini", "https://generativelanguage.googleapis.com/v1beta/openai", "gemini-3-pro"),
    ],
)
async def test_director_writer_editor_calls_cross_protocol_boundary(provider, endpoint, model):
    LEDGER.reset()
    if provider == "anthropic":
        scripts = [_anthropic_tool("direct_scene"), _anthropic_text(), _anthropic_tool("editor_apply_patch")]
    elif provider == "gemini":
        # Gemini forced calls use strict response_format, whose JSON content is
        # re-synthesized into Orb's ordinary tool-call message.
        scripts = [
            [_data({"choices": [{"delta": {"content": '{"value":"ok"}'}, "finish_reason": "stop"}]}), "data: [DONE]"],
            _openai_text(),
            [_data({"choices": [{"delta": {"content": '{"value":"ok"}'}, "finish_reason": "stop"}]}), "data: [DONE]"],
        ]
    else:
        scripts = [_openai_tool("direct_scene"), _openai_text(), _openai_tool("editor_apply_patch")]

    transport = _Transport(scripts)
    client = LLMClient(endpoint, "secret")
    with patch.object(llm_mod.httpx, "AsyncClient", lambda *args, **kwargs: transport):
        director = await _complete(client, model, DIRECTOR)
        writer = await _complete(client, model, "none")
        editor = await _complete(client, model, EDITOR)

    assert parse_tool_calls(director[-1]["message"])[0]["name"] == "direct_scene"
    assert writer[-1]["message"]["content"] == "draft"
    assert parse_tool_calls(editor[-1]["message"])[0]["name"] == "editor_apply_patch"
    assert len(transport.requests) == 3

    bodies = [request["body"] for request in transport.requests]
    if provider == "anthropic":
        assert [body["tool_choice"] for body in bodies] == [
            {"type": "tool", "name": "direct_scene"},
            {"type": "none"},
            {"type": "tool", "name": "editor_apply_patch"},
        ]
        assert all(body["tools"][0]["strict"] is True for body in bodies)
    elif provider == "gemini":
        assert "response_format" in bodies[0] and "response_format" in bodies[2]
        assert "tools" not in bodies[1] and "tool_choice" not in bodies[1]
    else:
        assert [body["tool_choice"] for body in bodies] == [DIRECTOR, "none", EDITOR]


async def test_replay_breakpoint_keeps_the_history_and_yields_to_a_recap():
    LEDGER.reset()
    transport = _Transport([_openai_text()] * 3)
    client = LLMClient("https://openai.test/v1/chat/completions", "secret")
    system = {"role": "system", "content": "System"}
    history = {"role": "assistant", "content": "Previous reply"}
    request = {"role": "user", "content": "Writer request"}
    with patch.object(llm_mod.httpx, "AsyncClient", lambda *args, **kwargs: transport):
        for recap, draft in (([], "First"), ([], "Edited"), ([{"role": "user", "content": PrefixBoundary("Recap")}], "Edited")):
            base = [system, *recap, history]
            messages = [*base, request, {"role": "assistant", "content": draft}, {"role": "user", "content": "Audit"}]
            async for _ in client.complete(
                messages, "m", tools=TOOLS, tool_choice=EDITOR, cache_prefix_len=len(base), cache_replay_len=1
            ):
                pass
            assert messages[-3]["content"] == "Writer request"

    bodies = [call["body"] for call in transport.requests]
    assert all("cache_replay_len" not in body and "cache_prefix_len" not in body for body in bodies)
    first, second, rolled = [body["messages"] for body in bodies]
    assert first[:-2] == second[:-2]
    assert first[-3]["content"] == [{"type": "text", "text": "Writer request", "cache_control": {"type": "ephemeral"}}]
    assert first[-2]["content"] == "First" and second[-2]["content"] == "Edited"
    # The recap occupies the fourth slot. Keep the system, recap, history and final instruction marked.
    assert rolled[-3]["content"] == "Writer request"
    assert rolled[-2]["content"] == "Edited"
    assert [m["content"][0]["cache_control"].get("ttl") for m in [*rolled[:3], rolled[-1]]] == ["1h", "1h", "1h", None]


async def test_workflow_marks_history_without_extending_its_ttl_even_on_tool_retry():
    from backend.database.seeds import DEFAULT_SETTINGS
    from backend.workflows.image_gen.composer import compose_scene

    LEDGER.reset()
    prefix = [
        {"role": "system", "content": "System"},
        {"role": "user", "content": PrefixBoundary("Recap")},
        {"role": "assistant", "content": "Previous reply"},
    ]
    transport = _Transport([_openai_tool("read_image_skills"), _openai_tool("compose_image_prompt", {"scene": "rain"})])
    with patch.object(llm_mod.httpx, "AsyncClient", lambda *args, **kwargs: transport):
        await compose_scene(
            client=LLMClient("https://workflow.test/v1", "secret"),
            model_name="m",
            prefix=prefix,
            settings=DEFAULT_SETTINGS,
            reasoning_on=False,
        )
    first, retry = [request["body"] for request in transport.requests]
    assert len(first["tools"]) == 3 and len(retry["tools"]) == 1
    assert first["messages"] == retry["messages"]
    assert not {"cache_prefix_len", "cache_short_prefix", "cache_replay_len"} & (first.keys() | retry.keys())
    assert [m["content"][0]["cache_control"].get("ttl") for m in first["messages"]] == ["1h", None, None, None]
    assert prefix[-1]["content"] == "Previous reply"


@pytest.mark.parametrize("provider", ["openai", "anthropic"])
async def test_builtin_tool_order_reaches_raw_http_transport_byte_exact(provider):
    """Pin object-key and tool-array order at the actual HTTP request boundary."""
    LEDGER.reset()
    model = "claude-haiku-4-5" if provider == "anthropic" else "openai-model"
    endpoint = "https://api.anthropic.com/v1/messages" if provider == "anthropic" else "https://openai.test/v1/chat/completions"
    messages = [{"role": "system", "content": "system"}, {"role": "user", "content": "turn"}]
    tools = enabled_schemas({name: True for name in BUILTIN_TOOL_ORDER})
    choice = {"type": "function", "function": {"name": "direct_scene"}}
    captured: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        captured.append(request.content.decode())
        lines = _anthropic_tool("direct_scene") if provider == "anthropic" else _openai_tool("direct_scene")
        return httpx.Response(200, content="\n".join(lines), headers={"content-type": "text/event-stream"})

    transport_client = httpx.AsyncClient(transport=httpx.MockTransport(handler))
    client = LLMClient(endpoint, "secret")
    with patch.object(llm_mod.httpx, "AsyncClient", lambda *args, **kwargs: transport_client):
        async for _ in client.complete(messages, model, tools=tools, tool_choice=choice, max_tokens=100):
            pass

    openai_body = {
        "model": model,
        # The wire carries the cache breakpoints; the caller's messages do not.
        "messages": prompt_cache.mark_cache_breakpoints(messages, None),
        "stream": True,
        "max_tokens": 100,
        "tools": tools,
        "tool_choice": choice,
        "stream_options": {"include_usage": True},
    }
    expected = anthropic.build_request_body(openai_body, endpoint, model) if provider == "anthropic" else openai_body
    assert captured == [json.dumps(expected, separators=(",", ":"), ensure_ascii=False)]
    expected_bytes = {
        "openai": (6006, "af4fa3cf07dddf8d037e096beefd7dc80defd82f252e45b2aadba5363d05eec1"),
        "anthropic": (6303, "da2d22d7f441f41e6fd0df59bc5fbc19e3b1e902be5e5d91e78494dc6244b43b"),
    }
    assert (len(captured[0]), hashlib.sha256(captured[0].encode()).hexdigest()) == expected_bytes[provider]


@pytest.mark.parametrize("provider", ["openai", "anthropic", "gemini"])
async def test_assistant_image_uses_existing_image_transport_after_its_tool_result(provider):
    from backend.database.seeds import DEFAULT_SETTINGS
    from backend.features.assistant import AssistantTool, ToolOutput, ViewContext, run_assistant
    from backend.features.assistant.contracts import NoArguments

    LEDGER.reset()
    step = {"tool": "image", "message": "Making an image."}
    reply = {"tool": "reply", "message": "I can see the image."}
    if provider == "anthropic":
        endpoint, model = "https://api.anthropic.com/v1/messages", "claude-haiku-4-5"
        scripts = [_anthropic_tool("assistant_step", step), _anthropic_tool("assistant_step", reply)]
    elif provider == "gemini":
        endpoint, model = "https://generativelanguage.googleapis.com/v1beta/openai", "gemini-3-pro"
        scripts = [
            [_data({"choices": [{"delta": {"content": json.dumps(args)}, "finish_reason": "stop"}]}), "data: [DONE]"]
            for args in (step, {**reply, "message": ""})
        ]
        scripts.append(_openai_text())
    else:
        endpoint, model = "https://openai.test/v1/chat/completions", "openai-model"
        scripts = [_openai_tool("assistant_step", step), _openai_tool("assistant_step", reply)]
    transport = _Transport(scripts)
    image = {"type": "image_url", "image_url": {"url": "data:image/png;base64,eA=="}}

    async def make_image(args):
        return ToolOutput({"image_id": "test-image"}, "Created an image.", images=(image,))

    client = LLMClient(endpoint, "secret")
    with patch.object(llm_mod.httpx, "AsyncClient", lambda *args, **kwargs: transport):
        events = [
            event
            async for event in run_assistant(
                client,
                model,
                settings=DEFAULT_SETTINGS,
                tools=[AssistantTool("image", "Make an image.", NoArguments, "write", make_image)],
                request="Make and inspect an image.",
                view=ViewContext("library"),
                single_call=False,
            )
        ]
    assert events[-1]["reason"] == "reply"
    body = transport.requests[1]["body"]
    if provider == "anthropic":
        blocks = body["messages"][-1]["content"]
        assert blocks[0]["type"] == "tool_result"
        assert blocks[-1] == {"type": "image", "source": {"type": "base64", "media_type": "image/png", "data": "eA=="}}
    else:
        assert body["messages"][-2]["role"] == "tool"
        assert body["messages"][-1]["role"] == "user"
        assert body["messages"][-1]["content"][-1] == image
    assert "base64" not in json.dumps(events)


class _Refusal(_Response):
    status_code = 400

    def __init__(self, message: str):
        super().__init__([])
        self.message = message

    async def aread(self):
        return json.dumps([{"error": {"code": 400, "message": self.message, "status": "INVALID_ARGUMENT"}}]).encode()


class _ScriptedTransport(_Transport):
    def stream(self, method, url, json=None, headers=None):
        self.requests.append({"url": url, "body": dict(json or {}), "headers": dict(headers or {})})
        script = self.scripts.pop(0)
        return script if isinstance(script, _Response) else _Response(script)


async def test_gemma_on_gemini_turns_reasoning_off_and_keeps_thoughts_out_of_the_reply():
    """Measured on AI Studio 2026-11-20: Gemma 4 refuses every thinking budget (``none``) and takes only minimal/high, and streams
    its thought as content flagged ``extra_content.google.thought`` inside ``<thought>`` tags."""
    from backend.inference.client import reasoning_cfg

    LEDGER.reset()
    endpoint, model = "https://generativelanguage.googleapis.com/v1beta/openai", "gemma-4-test"
    thought = {"google": {"thought": True}}
    transport = _ScriptedTransport(
        [
            _Refusal("Thinking budget is not supported for this model."),
            _openai_text(),
            _openai_text(),
            [
                _data({"choices": [{"delta": {"content": "<thought>plan", "extra_content": thought}}]}),
                _data({"choices": [{"delta": {"content": " more", "extra_content": thought}}]}),
                _data({"choices": [{"delta": {"content": "</thought>Hi there."}, "finish_reason": "stop"}]}),
                "data: [DONE]",
            ],
        ]
    )
    client = LLMClient(endpoint, "secret")
    messages = [{"role": "user", "content": "turn"}]

    async def run(on: bool) -> dict:
        events = [event async for event in client.complete(messages, model, max_tokens=100, **reasoning_cfg(on))]
        return events[-1]["message"]

    with patch.object(llm_mod.httpx, "AsyncClient", lambda *args, **kwargs: transport):
        assert (await run(False))["content"] == "draft"
        assert (await run(False))["content"] == "draft"
        reply = await run(True)

    bodies = [request["body"] for request in transport.requests]
    assert [body.get("reasoning_effort") for body in bodies] == ["none", "minimal", "minimal", None]
    # The surface refuses Orb's other reasoning dialects by name, so none is ever sent.
    assert not any({"reasoning", "thinking", "chat_template_kwargs"} & body.keys() for body in bodies)
    assert reply["content"] == "Hi there."
    assert reply["reasoning_content"] == "plan more"


async def test_googles_bare_400_is_learned_as_a_none_refusal_only_once_the_stepped_call_succeeds():
    """Google answers ``none`` on a model that cannot stop thinking with only "Request contains an invalid argument.", the same
    words it gives a request wrong for any other reason. Learning from the words alone would leave every later reasoning-off call
    thinking."""
    from backend.inference.client import reasoning_cfg
    from backend.inference.errors import LLMCallError

    LEDGER.reset()
    endpoint = "https://generativelanguage.googleapis.com/v1beta/openai"
    bare = "Request contains an invalid argument."
    transport = _ScriptedTransport(
        [
            # Something else is wrong with the request: the stepped call fails alike, then the unmarked retry.
            _Refusal(bare),
            _Refusal(bare),
            _Refusal(bare),
            _openai_text(),
            # This model does refuse none: the stepped call succeeds and the step is kept.
            _Refusal(bare),
            _openai_text(),
            _openai_text(),
        ]
    )
    client = LLMClient(endpoint, "secret")
    messages = [{"role": "user", "content": "turn"}]

    async def run(model: str) -> None:
        async for _ in client.complete(messages, model, max_tokens=100, **reasoning_cfg(False)):
            pass

    with patch.object(llm_mod.httpx, "AsyncClient", lambda *args, **kwargs: transport):
        with pytest.raises(LLMCallError):
            await run("gemini-bad-request")
        await run("gemini-bad-request")
        await run("gemini-lite-test")
        await run("gemini-lite-test")

    efforts = [request["body"].get("reasoning_effort") for request in transport.requests]
    assert efforts == ["none", "minimal", "none", "none", "none", "minimal", "minimal"]


async def test_a_refused_configured_effort_steps_both_fields_that_carry_it():
    """A configured effort rides in ``reasoning_effort`` and ``reasoning.effort``. A provider reading the nested one refuses the
    same level again unless both step together, and the next refusal then teaches a level the model never refused."""
    from backend.inference.client import reasoning_cfg

    LEDGER.reset()
    endpoint, model = "https://openrouter.ai/api/v1", "effort-test"
    transport = _ScriptedTransport(
        [_Refusal("reasoning_effort xhigh is not supported for this model"), _openai_text(), _openai_text()]
    )
    client = LLMClient(endpoint, "secret", reasoning_effort="xhigh")

    async def run() -> None:
        async for _ in client.complete([{"role": "user", "content": "turn"}], model, max_tokens=100, **reasoning_cfg(True)):
            pass

    with patch.object(llm_mod.httpx, "AsyncClient", lambda *args, **kwargs: transport):
        await run()
        await run()

    bodies = [request["body"] for request in transport.requests]
    assert [(body["reasoning_effort"], body["reasoning"]["effort"]) for body in bodies] == [
        ("xhigh", "xhigh"),
        ("high", "high"),
        ("high", "high"),
    ]
    assert all(body["reasoning"]["enabled"] is True for body in bodies)
    assert LEDGER.peek(endpoint, model).effort_refused == {"xhigh"}


@pytest.mark.parametrize(
    ("endpoint", "refusal"),
    [
        # Measured on NanoGPT 2026-11-29: Muse Spark refuses reasoning.enabled=false and thinking.type=disabled alike.
        (
            "https://nano-gpt.com/api/v1",
            "Muse Spark does not support disabling reasoning. Use reasoning.exclude=true to hide reasoning output.",
        ),
        # Measured on OpenRouter 2026-12-14: Mistral Large 4's refusal of the none level reasoning.enabled=false maps to, passed
        # through as the raw upstream error.
        (
            "https://openrouter.ai/api/v1",
            'Provider returned error: {"object":"error","message":"reasoning_effort none is not supported for this model, '
            "supported values: [<ReasoningEffort.high: 'high'>, <ReasoningEffort.low: 'low'>]\"}",
        ),
    ],
)
async def test_an_always_reasoning_model_learns_to_drop_every_reasoning_off_switch(endpoint: str, refusal: str):
    """An endpoint that always reasons refuses the reasoning-off objects; the call goes through once both are gone."""
    from backend.inference.client import reasoning_cfg

    LEDGER.reset()
    transport = _ScriptedTransport([_Refusal(refusal), _openai_text(), _openai_text()])
    client = LLMClient(endpoint, "secret")

    async def run() -> None:
        async for _ in client.complete(
            [{"role": "user", "content": "turn"}], "muse-test", max_tokens=100, **reasoning_cfg(False)
        ):
            pass

    with patch.object(llm_mod.httpx, "AsyncClient", lambda *args, **kwargs: transport):
        await run()
        await run()

    bodies = [request["body"] for request in transport.requests]
    assert len(bodies) == 3
    assert {"reasoning", "thinking"} <= bodies[0].keys()
    assert not any({"reasoning", "thinking"} & body.keys() for body in bodies[1:])


class _NanoGPTRefusal(_Refusal):
    def __init__(self, message: str, param: str = "tool_choice"):
        super().__init__(message)
        self.param = param

    async def aread(self):
        error = {
            "message": self.message,
            "type": "invalid_request_error",
            "param": self.param,
            "code": "unsupported_parameter",
        }
        return json.dumps({"error": error}).encode()


async def test_a_model_that_refuses_tool_choice_learns_to_send_tools_without_it():
    """Measured on NanoGPT 2026-12-12: Tencent Hy4 Flash refuses any tool_choice. Unlearned, every forced agent call failed twice
    (once more without cache markers) and its pass was skipped."""
    from backend.inference.endpoint_profiles import honors_forced_tool_choice, note_structured_output_ignored

    LEDGER.reset()
    endpoint, model = "https://nano-gpt.com/api/v1", "tencent/hy4-flash"
    # Demoted from structured output earlier in the session, so forced calls go out as native tool_choice.
    note_structured_output_ignored(endpoint, model)
    transport = _ScriptedTransport(
        [
            _NanoGPTRefusal("Tencent Hy4 Flash does not support tool_choice."),
            _openai_tool("direct_scene"),
            _openai_tool("editor_apply_patch"),
        ]
    )
    client = LLMClient(endpoint, "secret")

    with patch.object(llm_mod.httpx, "AsyncClient", lambda *args, **kwargs: transport):
        director = await _complete(client, model, DIRECTOR)
        editor = await _complete(client, model, EDITOR)

    bodies = [request["body"] for request in transport.requests]
    assert len(bodies) == 3
    assert bodies[0]["tool_choice"] == DIRECTOR
    assert all("tool_choice" not in body and body["tools"] for body in bodies[1:])
    assert [call["name"] for call in parse_tool_calls(director[-1]["message"])] == ["direct_scene"]
    assert [call["name"] for call in parse_tool_calls(editor[-1]["message"])] == ["editor_apply_patch"]
    assert not honors_forced_tool_choice(endpoint, model)


async def test_a_refused_field_is_learned_from_the_errors_param_and_does_not_support_wording():
    """NanoGPT words a refusal "does not support" with code ``unsupported_parameter``; neither was refusal wording, and the
    message need not name the key at all when ``param`` does."""
    LEDGER.reset()
    transport = _ScriptedTransport(
        [_NanoGPTRefusal("Tencent Hy4 Flash does not support this sampler.", param="top_k"), _openai_text(), _openai_text()]
    )
    client = LLMClient("https://nano-gpt.com/api/v1", "secret")

    async def run() -> None:
        async for _ in client.complete([{"role": "user", "content": "turn"}], "hy4-test", max_tokens=100, top_k=40):
            pass

    with patch.object(llm_mod.httpx, "AsyncClient", lambda *args, **kwargs: transport):
        await run()
        await run()

    assert ["top_k" in request["body"] for request in transport.requests] == [True, False, False]


async def test_a_forced_choice_refused_while_thinking_stays_forced_with_thinking_off():
    """DeepSeek and Anthropic's extended thinking take only auto/none while reasoning; learning the refusal for the whole model
    would cost its thinking-off calls their forced tool."""
    from backend.inference.client import reasoning_cfg

    LEDGER.reset()
    transport = _ScriptedTransport(
        [
            _Refusal("deepseek-test does not support tool_choice 'function' in thinking mode."),
            _openai_tool("direct_scene"),
            _openai_tool("direct_scene"),
            _openai_tool("direct_scene"),
        ]
    )
    client = LLMClient("https://openai.test/v1/chat/completions", "secret")

    async def run(on: bool) -> None:
        async for _ in client.complete(
            [{"role": "user", "content": "turn"}],
            "deepseek-test",
            tools=TOOLS,
            tool_choice=DIRECTOR,
            max_tokens=100,
            **reasoning_cfg(on),
        ):
            pass

    with patch.object(llm_mod.httpx, "AsyncClient", lambda *args, **kwargs: transport):
        await run(True)
        await run(False)
        await run(True)

    choices = [request["body"].get("tool_choice") for request in transport.requests]
    assert choices == [DIRECTOR, "auto", DIRECTOR, "auto"]


async def test_a_route_probed_onto_googles_surface_gets_its_dialect_on_the_first_call():
    """The dialect follows the route being called, not the configured URL, so the call that discovers the route already speaks
    it instead of sending the reasoning fields that surface refuses by name."""
    from backend.inference.client import reasoning_cfg

    LEDGER.reset()

    class _RouteMismatch(_Refusal):
        status_code = 404

        async def aread(self):
            return b"Cannot POST /chat/completions"

    transport = _ScriptedTransport(
        [_RouteMismatch(""), _RouteMismatch(""), _RouteMismatch(""), _RouteMismatch(""), _openai_text()]
    )
    client = LLMClient("https://gateway.test", "secret")
    with patch.object(llm_mod.httpx, "AsyncClient", lambda *args, **kwargs: transport):
        async for _ in client.complete(
            [{"role": "user", "content": "turn"}], "gemini-probed", max_tokens=100, **reasoning_cfg(False)
        ):
            pass

    probed = transport.requests[-1]
    assert probed["url"] == "https://gateway.test/v1beta/openai/chat/completions"
    assert probed["body"]["reasoning_effort"] == "none"
    assert not {"reasoning", "thinking", "chat_template_kwargs"} & probed["body"].keys()


def test_anthropic_strict_tools_stay_inside_the_request_caps():
    """A nullable enum ships as a null branch, and a tool set over strict mode's per-request caps goes out whole without it."""
    params = {
        "type": "object",
        "properties": {"kind": {"type": "string", "enum": ["all", "mood"]}, "limit": {"type": "integer", "maximum": 9}},
        "required": ["limit"],
    }
    tools = [{"type": "function", "function": {"name": f"tool_{i}", "parameters": params}} for i in range(17)]

    small = anthropic.build_request_body({"tools": tools[:2], "messages": []}, "https://api.anthropic.com", "claude")
    assert all(tool["strict"] is True for tool in small["tools"])
    assert small["tools"][0]["input_schema"]["properties"]["kind"] == {
        "anyOf": [{"type": "string", "enum": ["all", "mood"]}, {"type": "null"}]
    }

    large = anthropic.build_request_body({"tools": tools, "messages": []}, "https://api.anthropic.com", "claude")
    assert not any("strict" in tool for tool in large["tools"])
    assert all(tool["input_schema"] == params for tool in large["tools"])


def test_an_error_that_only_lists_preserve_thinking_refuses_the_field_it_names():
    from backend.inference.endpoint_profiles import _refused_body_field

    body = {"min_p": 0.1, "chat_template_kwargs": {"enable_thinking": False, "preserve_thinking": True}}
    listed = "Unknown field `min_p`, expected one of `temperature`, `top_p`, `seed`, `stop`, `preserve_thinking`"
    assert _refused_body_field(body, 400, listed) == "min_p"


@pytest.mark.parametrize(
    "wording", ["Unknown field: chat_template_kwargs.preserve_thinking", "preserve_thinking is not supported"]
)
async def test_a_refused_preserve_thinking_leaves_the_thinking_switch_in_place(wording):
    LEDGER.reset()
    transport = _ScriptedTransport([_Refusal(wording), _openai_text(), _openai_text()])
    client = LLMClient("https://strict.test/v1", "secret")
    sent = {"enable_thinking": False, "thinking": False, "preserve_thinking": True}

    with patch.object(llm_mod.httpx, "AsyncClient", lambda *args, **kwargs: transport):
        for _ in range(2):
            async for _event in client.complete([{"role": "user", "content": "turn"}], "m", chat_template_kwargs=sent):
                pass

    kwargs = [request["body"]["chat_template_kwargs"] for request in transport.requests]
    assert kwargs == [sent, *[{"enable_thinking": False, "thinking": False}] * 2]
