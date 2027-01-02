from __future__ import annotations

import asyncio
import contextlib
import json
import logging
import re
from collections.abc import AsyncIterator, Callable, Mapping, Sequence
from types import MappingProxyType
from typing import Any, TypeVar, cast

import httpx

from ..core.domain_types import AgentLane
from ..core.llm_types import CompletionDone, CompletionEvent, CompletionMessage, ParsedToolCall, ReasoningReplay
from ..core.settings import Settings
from . import anthropic, endpoint_profiles, gpu_swap, prompt_cache, providers, text_completion
from . import reasoning_format as rf
from .abort import AbortToken, until_aborted
from .chat_stream import ChatStream, consume_openai
from .errors import EndpointConfigError, LLMCallError, PromptShapeError, classify, llm_call_error
from .gemma_tool_format import gemma_call_json, parse_gemma_tool_calls
from .ledger import LEDGER
from .metrics import GenerationRole, observe_generation
from .retry import RetryPolicy
from .schema import strictify_schema

logger = logging.getLogger(__name__)


_M = TypeVar("_M", bound=Mapping[str, Any])


# Marks where an open reply ends in a render that had to close it (see ``LLMClient._render_prompt``).
_REPLY_END = "[[orb-reply-end]]"


def reasoning_cfg(on: bool, prefill: str = "", *, preserve: bool = False) -> dict:
    """Return per-call reasoning parameters for model.

    *preserve* asks a template that drops reasoning before the latest user message to keep it on earlier tool-call turns, so a
    conversation that replays its reasoning renders the same bytes from one request to the next.
    """
    return (
        {
            "reasoning": {"enabled": True},
            "chat_template_kwargs": {
                "enable_thinking": True,
                "thinking": True,
                **({"preserve_thinking": True, "clear_thinking": False} if preserve else {}),
            },
            # Z.ai's API reads clear_thinking here rather than in the template's kwargs.
            "thinking": {"type": "enabled", **({"clear_thinking": False} if preserve else {})},
            **({"reasoning_prefill": prefill} if prefill else {}),
        }
        if on
        else {
            "reasoning": {"effort": "none", "enabled": False},
            "chat_template_kwargs": {"enable_thinking": False, "thinking": False},
            "thinking": {"type": "disabled"},
        }
    )


def lane_history_params(params: Mapping[str, Any], *, template_thinking: bool) -> dict[str, Any]:
    """*params* with the template told how the lane renders earlier replies.

    A reasoning-off reply opens with an empty thought that Qwen3.6 drops once a newer request follows, so a pass that replays
    the Writer's draft re-reads all of it. On a lane where no pass reasons (*template_thinking* off, see
    :func:`lane_template_thinking`) every call keeps it, a call with its own reasoning on included, so they share one history.
    """
    kwargs = params.get("chat_template_kwargs")
    if template_thinking or not isinstance(kwargs, Mapping):
        return dict(params)
    return {**params, "chat_template_kwargs": {**kwargs, "preserve_thinking": True}}


def lane_template_thinking(reasoning_passes: Mapping[str, Any], *, lane: AgentLane, separate_agent_lane: bool) -> bool:
    """Whether every text-mode call on *lane* renders the chat template with thinking on.

    Common templates rewrite their first bytes on the thinking flag, so passes sharing a server must render it alike: on when
    any pass on the lane reasons. A call with reasoning off then closes the thought at the tail instead of re-rendering.
    """
    if not separate_agent_lane:
        passes: tuple[str, ...] = ("director", "writer", "editor")
    else:
        passes = ("writer",) if lane == "writer" else ("director", "editor")
    return any(bool(reasoning_passes.get(name)) for name in passes)


def replay_reasoning(response: Mapping[str, Any]) -> ReasoningReplay:
    """Return the reasoning fields of a ``done`` message to copy onto its replayed assistant turn.

    The names are whatever the provider streamed, so the next request hands the reasoning back the way that server reads it. A
    server that refuses one of them is learned from the rejection (see ``endpoint_profiles``).
    """
    fields = {field: response[field] for field in endpoint_profiles.REASONING_REPLAY_FIELDS if response.get(field)}
    return cast(ReasoningReplay, fields)


def without_reasoning(message: _M) -> _M:
    """*message* without the reasoning :func:`replay_reasoning` copied onto it, for a request that sends no reasoning back."""
    if not any(field in message for field in endpoint_profiles.REASONING_REPLAY_FIELDS):
        return message
    return cast(_M, {key: value for key, value in message.items() if key not in endpoint_profiles.REASONING_REPLAY_FIELDS})


def _apply_reasoning_effort(body: dict, effort: str, param: str = "", value: str = "") -> None:
    """Apply per-model effort only to reasoning-enabled chat requests.

    Standard levels set reasoning_effort and reasoning.effort; custom uses its body key with JSON-decoded value or raw string.
    Apply before endpoint profiles so unsupported fields can be stripped.
    """
    if not effort:
        return
    reasoning = body.get("reasoning")
    if not (isinstance(reasoning, dict) and reasoning.get("enabled")):
        return
    if effort == "custom":
        if not param:
            return
        try:
            body[param] = json.loads(value)
        except json.JSONDecodeError:
            body[param] = value
        return
    body["reasoning_effort"] = effort
    body["reasoning"] = {**reasoning, "effort": effort}


# RFC 7230 token: the only characters a header name may contain. Must stay identical to the API-layer check in schemas.py, so a
# row saved through the API is never silently dropped here.
_HEADER_NAME_RE = re.compile(r"[A-Za-z0-9!#$%&'*+.^_`|~-]+")


def _parse_extra_headers(text: str) -> dict[str, str]:
    """Parse ``Name: value`` lines into a header dict.

    Blank lines and ``#`` comments are skipped; a malformed line is dropped with a warning rather than raised on. The API layer
    rejects malformed input at save time, so this tolerance only ever covers a row that predates that validation or was edited
    in the DB by hand -- such a row degrades to "send fewer headers" instead of killing every turn.
    """
    out: dict[str, str] = {}
    for raw in (text or "").splitlines():
        line = raw.strip()
        if not line or line.startswith("#"):
            continue
        name, sep, value = line.partition(":")
        name, value = name.strip(), value.strip()
        if not sep:
            logger.warning("Ignoring extra header line, no colon: %r", line)
            continue
        if not _HEADER_NAME_RE.fullmatch(name):
            logger.warning("Ignoring extra header line, name is not an HTTP token: %r", line)
            continue
        if not value.isascii() or any(ord(c) < 0x20 and c != "\t" for c in value):
            logger.warning("Ignoring extra header line, value is not printable ASCII: %r", line)
            continue
        out[name] = value
    return out


def _parse_extra_body(text: str) -> dict:
    """Parse a JSON object of extra body fields; ``{}`` when absent or unusable.

    Permissive for the same reason as :func:`_parse_extra_headers`.
    """
    text = (text or "").strip()
    if not text:
        return {}
    try:
        parsed = json.loads(text)
    except ValueError:
        logger.warning("Ignoring extra body: not valid JSON")
        return {}
    if not isinstance(parsed, dict):
        logger.warning("Ignoring extra body: expected a JSON object, got %s", type(parsed).__name__)
        return {}
    return parsed


def _text_message(
    content_parts: list[str], reasoning_parts: list[str], reasoning_key: str = "reasoning_content"
) -> CompletionMessage:
    """Assemble the free-decoded half of a ``done`` message from its deltas.

    Both transports build the same shape: content and reasoning are included only when non-empty, so a pass can test presence
    rather than emptiness. Reasoning is stored under *reasoning_key*, the name the provider streamed it under. Tool calls and
    ``finish_reason`` are transport-specific and layered on by the caller.
    """
    message: CompletionMessage = {}
    content = "".join(content_parts)
    if content:
        message["content"] = content
    reasoning = "".join(reasoning_parts)
    if reasoning:
        if reasoning_key == "reasoning":
            message["reasoning"] = reasoning
        else:
            message["reasoning_content"] = reasoning
    return message


def _done(label: str, message: CompletionMessage, usage: dict | None) -> CompletionDone:
    """Log the assembled completion and return the terminal ``done`` event."""
    logger.info(
        "LLM complete%s: assembled keys=%s, has_tool_calls=%s, content_len=%s, usage=%s",
        label,
        list(message.keys()),
        "tool_calls" in message,
        len(message.get("content", "") or "") if message.get("content") else "null",
        usage,
    )
    return {"type": "done", "message": message, "usage": usage}


async def _read_error_body(resp: httpx.Response, url: str) -> str:
    """Read and log an HTTP error response's body for upstream detail.

    Streaming responses aren't eagerly read, so ``raise_for_status()`` alone would log only the status line. Never raises -- an
    unreadable body degrades to a placeholder string.
    """
    try:
        err_text = (await resp.aread()).decode("utf-8", errors="replace")
    except Exception as read_err:
        err_text = f"<failed to read response body: {read_err!r}>"
    logger.error("LLM HTTP %d from %s: %s", resp.status_code, url, err_text)
    return err_text


# Trailing whitespace on a cut-off structured reply that marks it as padding rather than an honest truncation.
_PADDING_RUNAWAY_CHARS = 256


# How long the server's slot count may keep a turn waiting.
_SLOTS_TIMEOUT = 1.0
# What a server answers that has no ``/props``. Another error, as while a model loads, may pass.
_NO_PROPS = frozenset({404, 405, 501})


class LLMClient:
    # The transport accepts image parts; the selected model must still support vision.
    supports_image_inputs: bool = True

    def __init__(
        self,
        base_url: str,
        api_key: str = "",
        timeout: float = 120.0,
        abort_token: AbortToken | None = None,
        completion_mode: str = "chat",
        retry: RetryPolicy | None = None,
        proxy: str | None = None,
        reasoning_effort: str = "",
        reasoning_effort_param: str = "",
        reasoning_effort_value: str = "",
        extra_headers: str = "",
        extra_body: str = "",
    ):
        if type(self) is LLMClient and base_url.lower().startswith("claude-code:"):
            raise ValueError("Claude Code endpoints require the local CLI client and cannot use HTTP transport.")
        self.base_url = base_url.rstrip("/")
        self.api_key = api_key
        self.timeout = timeout
        # Per-model reasoning effort (see _apply_reasoning_effort): '' = provider
        # default, a level name, or 'custom' + the param/value pair to send.
        self.reasoning_effort = reasoning_effort
        self.reasoning_effort_param = reasoning_effort_param
        self.reasoning_effort_value = reasoning_effort_value
        # "chat" = OpenAI-compatible /chat/completions; "text" = llama.cpp's native /apply-template + /completion transport
        # (byte-level prompt control). See text_completion.py and _complete_text.
        self.completion_mode = completion_mode
        # Empty string (the settings default = "no proxy") normalizes to None so
        # httpx connects directly; httpx rejects "" as a proxy URL.
        self.proxy = proxy or None
        # Parsed once here rather than on every request.
        self.extra_headers = _parse_extra_headers(extra_headers)
        self.extra_body = _parse_extra_body(extra_body)
        # Shared across the turn's clients when passed in; otherwise a private
        # token so a standalone client (e.g. a workflow hook) is still abortable.
        self.abort_token = abort_token or AbortToken()
        # Transient-error retry, always on with sensible defaults. See retry.py.
        self.retry = retry or RetryPolicy()
        self._reasoning_profile: tuple[str, rf.ReasoningFormat] | None = None

    def abort(self) -> None:
        """Stop all ongoing completions and close their connections."""
        self.abort_token.abort()

    @property
    def is_aborted(self) -> bool:
        """Whether the turn was stopped (see :mod:`.abort`)."""
        return self.abort_token.is_aborted

    @property
    def is_cut(self) -> bool:
        """Whether the call running now must end: Stop, or a Skip of the step it runs in (see :mod:`.abort`)."""
        return self.abort_token.is_cut

    def request_headers(self) -> dict:
        """The auth and extra headers every native request carries."""
        return self._headers_for("bearer", self.base_url)

    def _headers_for(
        self, auth_family: endpoint_profiles.AuthFamily, url: str, defaults: Mapping[str, str] | None = None
    ) -> dict:
        """Return transport auth for *url* and *defaults* with case-insensitive user overrides.

        HTTP header names are case-insensitive but dict keys are not, so a base header the configured set respells is dropped: a
        lowercase 'authorization' override -- the form most provider docs use -- would otherwise send the key alongside it.
        Extra headers ride every transport, unlike extra_body.
        """
        base: dict[str, str] = dict(defaults or {})
        if self.api_key:
            if auth_family == "anthropic":
                base["x-api-key"] = self.api_key
            else:
                base.update(providers.resolve(url).auth_headers(url, self.api_key))
        if auth_family == "anthropic":
            base["anthropic-version"] = "2023-06-01"
        configured = {key.lower() for key in self.extra_headers}
        headers = {key: value for key, value in base.items() if key.lower() not in configured}
        headers.update(self.extra_headers)
        return headers

    async def list_models(self) -> list[str]:
        """Return model ids advertised by a compatible ``GET /models``.

        Explicit resource shapes have one sibling catalogue. For an ambiguous base, discovery walks the same bounded route/auth
        candidates as generation and caches the first catalogue that satisfies the shared ``data[].id`` contract. It uses a
        short finite timeout so failure still falls back to Orb's editable model-name field promptly.
        """
        routes = endpoint_profiles.endpoint_candidates(self.base_url)
        seen: set[tuple[str, endpoint_profiles.AuthFamily]] = set()
        contract_error: ValueError | None = None
        last_response: httpx.Response | None = None
        async with httpx.AsyncClient(timeout=20.0, proxy=self.proxy, follow_redirects=True) as client:
            for route in routes:
                candidate = (route.models_url, route.auth_family)
                if candidate in seen:
                    continue
                seen.add(candidate)
                response = await client.get(route.models_url, headers=self._headers_for(route.auth_family, route.url))
                if response.status_code >= 400:
                    last_response = response
                    continue
                try:
                    payload = response.json()
                except ValueError:
                    contract_error = ValueError("Endpoint returned a non-JSON models response")
                    continue

                data = payload.get("data") if isinstance(payload, dict) else None
                if not isinstance(data, list):
                    contract_error = ValueError("Endpoint models response does not contain a data list")
                    continue

                endpoint_profiles.note_successful_route(self.base_url, "", route)
                dialect = providers.resolve(route.url)
                model_ids: set[str] = set()
                for item in data:
                    model_id = item.get("id") if isinstance(item, dict) else None
                    if isinstance(model_id, str) and model_id.strip():
                        model_ids.add(dialect.normalize_model_id(model_id.strip()))
                return sorted(model_ids, key=str.casefold)

        if contract_error is not None:
            raise contract_error
        if last_response is not None:
            last_response.raise_for_status()
        raise ValueError("Endpoint did not expose a models response")

    def server_root(self) -> str:
        """Server root for llama.cpp native endpoints (/completion, /apply-template,
        /props), which sit beside the OpenAI-compat ``/v1`` surface. Strips a
        trailing ``/v1`` from ``base_url``."""
        b = self.base_url
        return b[:-3] if b.endswith("/v1") else b

    def _chat_tool_policy(self, model: str, *, tools_in_prompt: bool) -> tuple[bool, bool]:
        """Return ``(structured, sends_schemas)`` for one chat call.

        Both request construction and the pipeline-facing predicate consume this answer, so a future endpoint policy cannot
        change one side without the other. ``structured`` stays separate because forced calls still need the supplied tuple as
        the source of their ``response_format`` schema even when ``sends_schemas`` is false.
        """
        structured = endpoint_profiles.supports_structured_tool_calls(self.base_url, model)
        return structured, tools_in_prompt and not structured

    def sends_tool_schemas(self, messages: Sequence[Mapping[str, Any]], model: str, *, tools_in_prompt: bool = True) -> bool:
        """Whether this request sends tools on the wire, independent of tuple emptiness.

        Text transport never sends them, its chat fallbacks included. Provider
        templates may still narrow or omit supplied schemas.
        """
        if self.completion_mode == "text":
            return False
        _, sends_schemas = self._chat_tool_policy(model, tools_in_prompt=tools_in_prompt)
        return sends_schemas

    async def complete(
        self,
        messages: Sequence[Mapping[str, Any]],
        model: str,
        tools: list[dict] | None = None,
        tool_choice: dict | str | None = None,
        *,
        metrics_role: GenerationRole | None = None,
        **params: Any,
    ) -> AsyncIterator[CompletionEvent]:
        """Stream one completion and yield deltas followed by the assembled message.

        ``metrics_role`` is local attribution, consumed here rather than sent to the provider. Unattributed calls are not
        measured; retries belong to the same logical call.
        """
        # Transport choice and chat-only param scrubbing happen once, outside the
        # retry loop; each attempt re-opens a fresh stream from the same inputs.
        if self.completion_mode == "text":
            transport = self._complete_text
        else:
            # Chat transport: prefill (no render step) and raw GBNF grammar are text-mode concepts; drop them so such calls
            # degrade cleanly here. json_schema is NOT dropped: _complete_chat consumes it for structured forced calls (and
            # discards it otherwise).
            params.pop("prefill", None)
            params.pop("grammar", None)
            # Reasoning prefill needs byte control of the prompt; chat mode has no
            # such seam (the provider owns the reasoning channel).
            params.pop("reasoning_prefill", None)
            # The server renders the chat template, so the lane's thinking render is text mode's alone.
            params.pop("template_thinking", None)
            params.pop("prefill_thinking", None)
            params.pop("text_record", None)
            # n_probs is a llama.cpp /completion field, never part of an OpenAI-compat body.
            params.pop("n_probs", None)
            transport = self._complete_chat

        # Retry transient server failures via _with_retry, which re-opens a fresh transport stream per attempt.
        with observe_generation(metrics_role, lambda: self.is_cut) as observation:
            async with gpu_swap.llm_lease(self.server_root(), model, stop=self.abort_token.wait_cut) as admitted:
                if not admitted:
                    return
                async for event in self._with_retry(lambda: transport(messages, model, tools, tool_choice, **params)):
                    if event["type"] == "done" and observation is not None:
                        observation.finish("ok", event.get("usage"))
                    yield event

    async def _with_retry(self, open_stream: Callable[[], AsyncIterator[CompletionEvent]]) -> AsyncIterator[CompletionEvent]:
        """Retry fresh streams on transient failures only before the first yielded event.

        Race the entire attempt against Stop and a Skip of its step, including setup and template preparation.
        Keep already yielded deltas; cut calls have no result.
        """
        attempt = 0
        while not self.is_cut:
            produced = False
            try:
                async for event in until_aborted(open_stream(), self.abort_token):
                    produced = True
                    yield event
                return
            except httpx.HTTPError as exc:
                stream_event = isinstance(exc, LLMCallError) and exc.stream_event
                if produced or stream_event or self.is_cut or attempt >= self.retry.count or not self.retry.should_retry(exc):
                    raise
                attempt += 1
                detail = f"HTTP {exc.response.status_code}" if isinstance(exc, httpx.HTTPStatusError) else type(exc).__name__
                logger.warning("LLM retry %d/%d after %s; waiting %.1fs", attempt, self.retry.count, detail, self.retry.delay)
                if not await self._sleep_or_abort(self.retry.delay):
                    raise  # cut mid-wait: surface the real error, stop retrying

    async def _sleep_or_abort(self, delay: float) -> bool:
        """Wait up to *delay* seconds, returning early if the call is cut.

        Returns True if the full delay elapsed, False if cut first, so the retry loop drops out immediately on Stop (or a Skip of
        its step) instead of sleeping out its remaining attempts. Waiting on the token (rather than a bare ``asyncio.sleep``) is
        what makes the delay interruptible.
        """
        if delay <= 0:
            return not self.is_cut
        try:
            await asyncio.wait_for(self.abort_token.wait_cut(), timeout=delay)
            return False  # cut within the delay
        except TimeoutError:
            return True  # full delay elapsed, no cut

    def _audit_structured_reply(self, model: str, content: str, finish_reason: str | None) -> bool:
        """Record that a structured reply did not honor its requested schema, or could not finish under it."""
        if not content or self.abort_token.is_cut:
            return False
        if finish_reason == "length":
            # A plain cut-off proves nothing. One that spent its tail on whitespace does: the grammar wanted a key the model
            # would not write (strict mode makes every optional field required), whitespace was the only other legal token,
            # and the model padded to its budget. Observed on NanoGPT's Gemma 4 route on most calls with optional fields.
            if len(content) - len(content.rstrip()) < _PADDING_RUNAWAY_CHARS:
                return False
            endpoint_profiles.note_structured_output_ignored(self.base_url, model)
            logger.warning(
                "LLM structured output: %s padded a strict json_schema reply with whitespace to its token limit; "
                "demoting to tools+tool_choice for the rest of the session: %s",
                model,
                _preview(content),
            )
            return True
        try:
            decoded = json.loads(content)
        except json.JSONDecodeError:
            decoded = None
        # Every schema this path can carry describes an object -- a tool's `function.parameters`, or a caller override narrowing
        # it -- so a decoded scalar or array is as much proof as a decode failure.
        if not isinstance(decoded, dict):
            endpoint_profiles.note_structured_output_ignored(self.base_url, model)
            logger.warning(
                "LLM structured output: %s answered a strict json_schema with a non-object; "
                "demoting to tools+tool_choice for the rest of the session: %s",
                model,
                _preview(content),
            )
            return True
        return False

    async def _complete_chat(
        self,
        messages: Sequence[Mapping[str, Any]],
        model: str,
        tools: list[dict] | None = None,
        tool_choice: dict | str | None = None,
        **params: Any,
    ) -> AsyncIterator[CompletionEvent]:
        """The OpenAI-compatible ``/chat/completions`` transport (default)."""
        # Rewrite forced tool calls as strict response_format when the profile opts in
        # or tools_in_prompt=False. Use any caller json_schema override to narrow it.
        tools_in_prompt = params.pop("tools_in_prompt", True)
        schema_override = params.pop("json_schema", None)
        # How many leading messages every call on this base shares; the cache
        # breakpoint that carries reuse across passes and turns sits there.
        cache_prefix_len = params.pop("cache_prefix_len", None)
        cache_short_prefix = params.pop("cache_short_prefix", False)
        cache_replay_len = params.pop("cache_replay_len", 0)
        parallel_tool_calls: bool | None = params.pop("parallel_tool_calls", None)
        affinity = prompt_cache.affinity_headers(model, messages)

        def _plan() -> tuple[dict, str | None, bool]:
            """Resolve the current tool policy into ``(body, forced_name, structured)``.

            A closure rather than straight-line code because the policy it reads can change *between* the two issues below: a
            reply that disproves structured output demotes the pair mid-call, and the retry has to be shaped by the new answer,
            not the one that already failed.
            """
            structured, sends_schemas = self._chat_tool_policy(model, tools_in_prompt=tools_in_prompt)
            call_tools, call_choice = tools, tool_choice
            forced_name: str | None = None
            extra = dict(params)
            if isinstance(call_choice, dict) and (not tools_in_prompt or structured):
                name = (call_choice.get("function") or {}).get("name")
                schema = schema_override or text_completion.forced_schema(call_tools, call_choice)
                if name and schema:
                    forced_name = name
                    extra["response_format"] = {
                        "type": "json_schema",
                        "json_schema": {"name": name, "strict": True, "schema": strictify_schema(schema)},
                    }
                    call_choice = None
            # Withhold tools/tool_choice on every structured-output pass, preserving a shared schema-free prefix and preventing
            # native calls from bypassing strict argument keys. Tools still supplies the response_format schema; derivation
            # failure falls back to parse_tool_calls recovery without a tool blob.
            if not sends_schemas:
                call_tools = None
                call_choice = None

            body = {"model": model, "messages": messages, "stream": True, **extra}
            if call_tools:
                body["tools"] = call_tools
                # OpenAI's field, valid only beside ``tools``; some servers allow several calls only when asked. The Messages
                # translation is an allowlist and drops it, and an OpenAI-compatible server that refuses it by name is walked
                # past it by ``recover_refused_field``.
                if parallel_tool_calls is not None:
                    body["parallel_tool_calls"] = parallel_tool_calls
            if call_choice:
                body["tool_choice"] = call_choice
            # Requests usage in the terminal SSE chunk; servers that don't support it silently ignore this field.
            body.setdefault("stream_options", {"include_usage": True})

            _apply_reasoning_effort(body, self.reasoning_effort, self.reasoning_effort_param, self.reasoning_effort_value)

            logger.info(
                "LLM complete: model=%s, tools=%s, tool_choice=%s",
                model,
                json.dumps([t["function"]["name"] for t in call_tools]) if call_tools else "None",
                call_choice,
            )
            logger.debug(messages)
            return body, forced_name, structured

        # The body is re-derived on every recovery, auth retry and route probe, so its INFO lines would otherwise repeat once
        # per attempt. Keyed on the rendered line, not on "first attempt only": a recovery that learns a new quirk adds an
        # action, and that line is exactly the one worth surfacing.
        logged_lines: set[str] = set()

        def _log_once(line: str) -> None:
            if line not in logged_lines:
                logged_lines.add(line)
                logger.info("%s", line)

        def _outbound_body(body: dict, route: endpoint_profiles.EndpointRoute, *, cache_markers: bool) -> dict:
            """Copy the canonical OpenAI body into one route's wire dialect."""
            outbound = dict(body)
            if route.protocol == "openai" and self.extra_body:
                outbound.update(self.extra_body)
                _log_once(f"LLM extra body fields: {sorted(self.extra_body)}")
            for action in endpoint_profiles.prepare_request_body(self.base_url, model, outbound, route):
                _log_once(f"LLM profile: {action}")
            if cache_markers:
                outbound["messages"] = prompt_cache.mark_cache_breakpoints(
                    outbound["messages"], cache_prefix_len, cache_replay_len, short_prefix=cache_short_prefix
                )
            if route.protocol == "anthropic":
                return anthropic.build_request_body(outbound, self.base_url, model, self.extra_body)
            return outbound

        acc = ChatStream()

        async def _issue(body: dict, forced_name: str | None) -> AsyncIterator[CompletionEvent]:
            """Stream one request into a fresh ``acc``, replacing anything already there.

            Yielding is the reason this is a generator and not a coroutine: the content/reasoning deltas belong to the caller as
            they arrive. A second issue re-yields its own reasoning, so a retried call shows two thinking runs in the pass's box
            -- the honest picture of what was spent, and bounded to once per model per process.
            """
            nonlocal acc
            acc = ChatStream()

            # A top-level cache_control the user configured replaces the breakpoints.
            cache_markers = "cache_control" not in self.extra_body and endpoint_profiles.sends_cache_markers(
                self.base_url, model
            )
            markers_withdrawn = False
            routes = endpoint_profiles.endpoint_candidates(self.base_url, model)
            route_index = 0
            while route_index < len(routes):
                route = routes[route_index]
                recovery_count = 0
                auth_family = route.auth_family
                auth_retried = False
                while True:
                    outbound = _outbound_body(body, route, cache_markers=cache_markers)
                    headers = self._headers_for(auth_family, route.url, affinity)
                    # No read timeout on streaming calls: a long prefill silence
                    # is normal; abort and disconnect close the stream instead.
                    async with httpx.AsyncClient(timeout=httpx.Timeout(self.timeout, read=None), proxy=self.proxy) as client:
                        async with client.stream("POST", route.url, json=outbound, headers=headers) as resp:
                            if resp.status_code >= 400:
                                err_text = await _read_error_body(resp, route.url)
                                # One attempt per independent quirk class: the profile rules, a refused reasoning_effort level,
                                # refused replayed reasoning, Anthropic sampling controls, and the 4.6+ reasoning fields can
                                # each need their own rejection before a body this endpoint accepts is reached. No route reaches
                                # more than three of them -- reasoning_effort and replayed reasoning are OpenAI-body fields the
                                # Anthropic translation drops.
                                if recovery_count < 3:
                                    fix = endpoint_profiles.recover_from_error(
                                        self.base_url, model, outbound, resp.status_code, err_text, route
                                    )
                                    if fix is None and route.protocol == "anthropic":
                                        fix = anthropic.recover_sampling_error(
                                            self.base_url, model, outbound, resp.status_code, err_text
                                        ) or anthropic.recover_thinking_error(
                                            self.base_url, model, outbound, resp.status_code, err_text
                                        )
                                    if fix is not None:
                                        recovery_count += 1
                                        logger.warning("LLM recovery: %s", fix)
                                        continue
                                # Uncounted: each refusal sheds a key the body still carries, so a strict server that names
                                # one unknown field per rejection is walked to a body it takes. The Anthropic translation
                                # has its own sampling recovery above.
                                if route.protocol == "openai" and (
                                    fix := endpoint_profiles.recover_refused_field(
                                        self.base_url, model, outbound, resp.status_code, err_text
                                    )
                                ):
                                    logger.warning("LLM recovery: %s", fix)
                                    continue
                                auths = endpoint_profiles.auth_families(route, resp.status_code, err_text)
                                if not auth_retried and len(auths) > 1:
                                    auth_family = auths[1]
                                    auth_retried = True
                                    logger.warning("LLM auth recovery: retrying %s with %s auth", route.url, auth_family)
                                    continue
                                if route_index + 1 < len(routes) and classify(resp.status_code, err_text) == "unknown_route":
                                    logger.warning(
                                        "LLM endpoint probe: %s rejected the route; trying %s",
                                        route.url,
                                        routes[route_index + 1].url,
                                    )
                                    route_index += 1
                                    break
                                # Last resort before failing: one unmarked retry. A strict schema can refuse the markers'
                                # text-list shape without naming anything recognizable, so the refusal is learned only once that
                                # retry is accepted; a 400 the markers did not cause costs one round-trip, never the cache.
                                if cache_markers and resp.status_code in {400, 422}:
                                    cache_markers = False
                                    markers_withdrawn = True
                                    logger.warning(
                                        "LLM recovery: %s rejected the request (HTTP %d); retrying without cache markers.",
                                        model,
                                        resp.status_code,
                                    )
                                    continue
                                raise llm_call_error(
                                    response=resp, body=err_text, url=route.url, model=model, api_key=self.api_key
                                )
                            if markers_withdrawn:
                                endpoint_profiles.note_cache_markers_refused(self.base_url, model)
                            payloads = self._iter_sse_payloads(resp, include_done=route.protocol != "anthropic")
                            forced = forced_name is not None
                            if route.protocol == "anthropic":
                                async for event in anthropic.consume_stream(
                                    payloads,
                                    acc,
                                    forced=forced,
                                    url=route.url,
                                    model=model,
                                    api_key=self.api_key,
                                    is_aborted=lambda: self.is_cut,
                                ):
                                    yield event
                            else:
                                async for event in consume_openai(
                                    payloads,
                                    acc,
                                    reader=providers.resolve(route.url).delta_reader(),
                                    forced=forced,
                                    url=route.url,
                                    model=model,
                                    api_key=self.api_key,
                                    is_aborted=lambda: self.is_cut,
                                    max_tokens=outbound.get("max_tokens"),
                                ):
                                    yield event
                    endpoint_profiles.note_successful_route(self.base_url, model, route)
                    return

        body, forced_name, structured = _plan()
        async for _ev in _issue(body, forced_name):
            yield _ev

        # Demote a structured-output endpoint that violates its schema and retry once while content is still buffered.
        # Schema-free prefixes cannot change shape, so tools_in_prompt=False keeps the degraded reply. Usage tracks only the
        # surviving attempt and undercounts the discarded call.
        if forced_name is not None and structured and tools_in_prompt and not acc.tool_calls:
            if self._audit_structured_reply(model, "".join(acc.content_parts), acc.finish_reason):
                body, forced_name, structured = _plan()
                async for _ev in _issue(body, forced_name):
                    yield _ev

        # Assemble the final message dict (mirrors the non-streaming message format)
        if forced_name is not None and not acc.tool_calls:
            # Structured forced call: the constrained content IS the arguments JSON; re-synthesize the tool-call shape the
            # pipeline expects. A provider that answered with real tool_calls anyway wins below.
            message = text_completion.forced_tool_message(forced_name, "".join(acc.content_parts))
            message.update(_text_message([], acc.reasoning_parts, acc.reasoning_key))
        else:
            message = _text_message(acc.content_parts, acc.reasoning_parts, acc.reasoning_key)
        if acc.reasoning_details:
            message["reasoning_details"] = list(acc.reasoning_details)
        if acc.tool_calls:
            message["tool_calls"] = [
                {
                    "id": v["id"],
                    "type": "function",
                    "function": {"name": v["function"]["name"], "arguments": v["function"]["arguments"]},
                }
                for v in (acc.tool_calls[k] for k in sorted(acc.tool_calls))
            ]
        if acc.finish_reason:
            message["finish_reason"] = acc.finish_reason

        switches = params.get("chat_template_kwargs")
        turned_off = isinstance(switches, Mapping) and switches.get("enable_thinking") is False
        if turned_off and "".join(acc.reasoning_parts).strip():
            if endpoint_profiles.note_reasoning_off_ignored(self.base_url, model):
                logger.warning(
                    "%s reasoned although reasoning is off for this call, which makes it slower. The model may have no off "
                    "switch in Chat Completions; on llama.cpp, Text Completion mode can turn it off.",
                    model,
                )

        yield _done("", message, acc.usage)

    async def _iter_sse_payloads(self, resp: httpx.Response, *, include_done: bool = False) -> AsyncIterator[str]:
        """Yield SSE data payloads, racing reads against abort.

        Exit the HTTP context normally to close the connection. Stop at [DONE],
        optionally yielding it so chat parsing can distinguish completion from EOF.
        """
        async with contextlib.aclosing(until_aborted(resp.aiter_lines(), self.abort_token)) as lines:
            async for line in lines:
                if not line.startswith("data: "):
                    continue
                payload = line[6:].strip()
                if payload == "[DONE]":
                    if include_done:
                        yield payload
                    return
                yield payload

    async def _apply_template(
        self,
        server_root: str,
        messages: Sequence[Mapping[str, Any]],
        chat_template_kwargs: Mapping[str, Any] | None = None,
        *,
        model: str,
    ) -> str:
        """Render *messages* to a prompt string via llama.cpp ``POST /apply-template``.

        *chat_template_kwargs* (e.g. ``{"enable_thinking": False}``) is forwarded so
        the template renders its own reasoning on/off bytes -- see ``_complete_text``. *model* routes the call on a llama-server
        router, which rejects a body without it; a single-model server ignores it.
        """
        body: dict[str, Any] = {"messages": list(messages)}
        if model:
            body["model"] = model
        if chat_template_kwargs is not None:
            body["chat_template_kwargs"] = dict(chat_template_kwargs)
        async with httpx.AsyncClient(timeout=self.timeout, proxy=self.proxy) as client:
            resp = await client.post(f"{server_root}/apply-template", json=body, headers=self.request_headers())
            resp.raise_for_status()
            return resp.json()["prompt"]

    def _template_effort(self) -> str:
        """The reasoning-effort level to render into a text-mode prompt.

        ``custom`` names a provider-specific *request body* field (see :func:`_apply_reasoning_effort`), which a chat template
        cannot read, so only a standard level rides the render.
        """
        return "" if self.reasoning_effort == "custom" else self.reasoning_effort

    async def _render_with_effort_fallback(
        self, server_root: str, render_msgs: Sequence[Mapping[str, Any]], ctk: dict[str, Any] | None, *, model: str
    ) -> str:
        """``/apply-template``, retried once without ``reasoning_effort`` if refused.

        Templates validate the level and raise on anything outside their own vocabulary: Qwen3.8 accepts only low/medium/xhigh,
        so three of the six levels Orb's own picker offers render as HTTP 500. Dropping just the effort keeps the call in the
        text transport; without this the caller's blanket ``HTTPError`` fallback would drop the whole turn to the chat
        transport, losing the byte control this transport exists for.
        """
        try:
            return await self._apply_template(server_root, render_msgs, ctk, model=model)
        except httpx.HTTPError as e:
            if not (ctk and "reasoning_effort" in ctk):
                raise
            logger.warning(
                "text mode: /apply-template refused reasoning_effort=%r (%r); rendering without it", ctk["reasoning_effort"], e
            )
            return await self._apply_template(
                server_root, render_msgs, {k: v for k, v in ctk.items() if k != "reasoning_effort"}, model=model
            )

    async def _fetch_props(self, server_root: str, *, model: str) -> Any:
        """The server's ``/props`` JSON, or ``None`` when the body is not JSON.

        A router's own ``/props`` describes no model, so *model* names the one to read (and loads it, as the call is about to).
        """
        async with httpx.AsyncClient(timeout=self.timeout, proxy=self.proxy) as client:
            resp = await client.get(
                f"{server_root}/props", params={"model": model} if model else None, headers=self.request_headers()
            )
            resp.raise_for_status()
            try:
                return resp.json()
            except ValueError:
                return None

    async def slot_count(self, model: str) -> int | None:
        """How many requests the server runs at once, or ``None`` where it does not say in time. Waiting for the GPU is not timed:
        the call this is asked for waits for it too.

        Read from llama.cpp's ``/props`` every time, as a restart may change it; an endpoint that answers without it is not asked
        again.
        """
        facts = LEDGER.facts(self.base_url, "")
        if facts.slots_unknown or not self.base_url.lower().startswith(("http://", "https://")):
            return None

        async def read() -> Any:
            async with gpu_swap.llm_lease(self.server_root(), model, stop=self.abort_token.wait_cut) as admitted:
                if not admitted:
                    return {"total_slots": None}
                async with asyncio.timeout(_SLOTS_TIMEOUT):
                    return await self._fetch_props(self.server_root(), model=model)

        reading, cut = asyncio.ensure_future(read()), asyncio.ensure_future(self.abort_token.wait_cut())
        try:
            await asyncio.wait({reading, cut}, return_when=asyncio.FIRST_COMPLETED)
        finally:
            reading.cancel()
            cut.cancel()
            [data, _] = await asyncio.gather(reading, cut, return_exceptions=True)
        if isinstance(data, httpx.HTTPStatusError):
            facts.slots_unknown = data.response.status_code in _NO_PROPS
        if isinstance(data, BaseException):
            logger.info("Slot count of %s not read: %r", self.base_url, data)
            return None
        slots = data.get("total_slots") if isinstance(data, dict) else None
        if type(slots) is int and slots > 0:
            return slots
        facts.slots_unknown = not isinstance(data, dict) or "total_slots" not in data
        return None

    async def _fetch_chat_template(self, server_root: str, *, model: str) -> str:
        """Fetch validated metadata; a failed lookup never means non-thinking."""
        data = await self._fetch_props(server_root, model=model)
        if data is None:
            raise rf.ReasoningFormatError("Cannot read the server's /props reasoning metadata: invalid JSON.")
        template = data.get("chat_template") if isinstance(data, dict) else None
        if not isinstance(template, str) or not template.strip():
            raise rf.ReasoningFormatError("Cannot read the server's /props reasoning metadata: missing chat_template.")
        return template

    async def _media_marker(self, server_root: str, *, model: str) -> str | None:
        """The marker ``/completion`` splits a multimodal prompt on, or ``None`` from a build that predates multimodal text prompts.

        Read on every image call: unless ``LLAMA_MEDIA_MARKER`` pins it, each llama-server process draws its own, so a restart
        or a router's model swap changes it.
        """
        data = await self._fetch_props(server_root, model=model)
        if not isinstance(data, dict):
            return None
        marker = data.get("media_marker")
        return marker if isinstance(marker, str) and marker else None

    async def _reasoning_format(self, server_root: str, *, model: str) -> rf.ReasoningFormat:
        """Learn from synthetic renders once per client/template, with no inference.

        Fetch the template every call to notice model swaps. Do not reuse a
        cached result when metadata is unavailable, or cache failed discovery.
        """
        template = await self._fetch_chat_template(server_root, model=model)
        cached = self._reasoning_profile
        if cached and cached[0] == template:
            return cached[1]
        renders: dict[str, str] = {}
        for name, history, empty, thinking in (
            ("on", False, False, True),
            ("off", False, False, False),
            ("history", True, False, True),
            ("empty_history", True, True, True),
        ):
            renders[name] = await self._apply_template(
                server_root,
                rf.probe_messages(history=history, empty=empty),
                {"enable_thinking": thinking, "thinking": thinking},
                model=model,
            )
        fmt = rf.format_from_probes(**renders)
        fmt.require_supported()
        if await self._fetch_chat_template(server_root, model=model) != template:
            raise rf.ReasoningFormatError("The loaded template changed during reasoning discovery; retry the call.")
        self._reasoning_profile = (template, fmt)
        return fmt

    async def _stream_completion(self, url: str, body: dict) -> AsyncIterator[dict]:
        """Stream parsed llama.cpp /completion SSE chunks with abortable reads.

        Keep the (url, body) seam for tests. Rejections have no model attribution: a
        single-model server ignores the body ``model`` a router routes by.
        """
        # read=None for the same reason as the chat transport: llama.cpp is silent for the whole prefill, which legitimately
        # exceeds any flat read timeout on long contexts.
        async with httpx.AsyncClient(timeout=httpx.Timeout(self.timeout, read=None), proxy=self.proxy) as client:
            async with client.stream("POST", url, json=body, headers=self.request_headers()) as resp:
                if resp.status_code >= 400:
                    err_text = await _read_error_body(resp, url)
                    raise llm_call_error(response=resp, body=err_text, url=url, model="", api_key=self.api_key)
                async for payload in self._iter_sse_payloads(resp):
                    try:
                        yield json.loads(payload)
                    except json.JSONDecodeError:
                        continue

    async def render_prompt(
        self,
        messages: Sequence[Mapping[str, Any]],
        *,
        model: str,
        prefill: str | None = None,
        reasoning: bool = False,
        fmt: rf.ReasoningFormat | None = None,
        template_thinking: bool = False,
    ) -> str:
        """Reproduce the unconstrained text transport prompt byte-for-byte.

        Match prefill, thinking kwargs and routed-channel headers so audit callers
        can extend it via complete_raw. Grammar-forced tails are not reproduced.
        *template_thinking* renders a reasoning-off call with thinking on and closes the thought at the tail, keeping the
        lane's prefix (see :func:`lane_template_thinking`).
        """
        async with gpu_swap.llm_lease(self.server_root(), model, stop=self.abort_token.wait_cut) as admitted:
            if not admitted:
                raise gpu_swap.GpuSwapError("Stopped while waiting for ComfyUI to free the GPU.")
            return await self._render_prompt(
                messages, model=model, prefill=prefill, reasoning=reasoning, fmt=fmt, template_thinking=template_thinking
            )

    async def _render_prompt(
        self,
        messages: Sequence[Mapping[str, Any]],
        *,
        model: str,
        prefill: str | None,
        reasoning: bool,
        fmt: rf.ReasoningFormat | None,
        template_thinking: bool,
        history: Mapping[str, Any] = MappingProxyType({}),
        prefill_thinking: bool | None = None,
    ) -> str:
        """:meth:`render_prompt` without the GPU lease, for the text transport's own call inside its lease.

        *history* holds the call's template switches for the thoughts of earlier replies.

        *prefill_thinking* renders a prefilled call with that thinking flag, so it keeps the lane's first bytes; None leaves the
        template's default.
        """
        close_thought = template_thinking and not reasoning and not prefill
        reasoning = reasoning or close_thought
        server_root = self.server_root()
        render_msgs: list[Mapping[str, Any]] = list(messages)
        if prefill:
            render_msgs = [*render_msgs, {"role": "assistant", "content": prefill}]
        ctk: dict[str, Any] | None = None
        thinking = prefill_thinking if prefill else reasoning
        if thinking is not None:
            ctk = {"enable_thinking": thinking, "thinking": thinking, **history}
            # Text mode's only seam for the per-model effort level: the chat transport's _apply_reasoning_effort writes a request
            # body this transport never sends. Reasoning-off calls are skipped for the same reason _apply_reasoning_effort skips
            # them; a prefilled call rendering thinking on carries it, so it keeps the lane's first bytes. Read off self rather
            # than taken as an argument so the doc-mode auditor's re-render (which reuses this client) cannot drift from the
            # transport by a byte.
            effort = self._template_effort() if thinking else ""
            if effort:
                ctk["reasoning_effort"] = effort
        try:
            prompt = await self._render_with_effort_fallback(server_root, render_msgs, ctk, model=model)
        except httpx.HTTPStatusError as e:
            if not prefill or reasoning or e.response.status_code == httpx.codes.NOT_FOUND:
                raise
            logger.info("text mode: /apply-template refused an open reply (%s); cutting it from a finished turn", e)
            # Qwen refuses a chat with no user message (a greeting), and llama.cpp two assistant turns at the end. As history
            # both render, with the bytes the next turn sends, so the reply is cut from there. The user turn never leaves here.
            closed = [*messages, {"role": "assistant", "content": prefill + _REPLY_END}, {"role": "user", "content": "."}]
            rendered = await self._render_with_effort_fallback(server_root, closed, ctk, model=model)
            prompt, cut, _ = rendered.rpartition(_REPLY_END)
            if not cut:
                raise
        if close_thought:
            return rf.select_reply(prompt, fmt or await self._reasoning_format(server_root, model=model))
        if not reasoning and not prefill:
            fmt = fmt or await self._reasoning_format(server_root, model=model)
            fmt.require_supported()
            if fmt.channel:
                prompt = rf.select_reply(prompt, fmt)
        return prompt

    async def _complete_text(
        self,
        messages: Sequence[Mapping[str, Any]],
        model: str,
        tools: list[dict] | None = None,
        tool_choice: dict | str | None = None,
        **params: Any,
    ) -> AsyncIterator[CompletionEvent]:
        """llama.cpp native text-completion transport (``/apply-template`` + ``/completion``).

        Preserves the ``complete()`` event contract. Falls back to the chat transport on any ``/apply-template`` HTTP error (odd
        templates/shapes), and for images on a build that cannot take them in a text prompt; a raw prefill, which chat would
        drop and answer afresh, raises instead. See text_completion.py for the pure helpers.
        """
        prefill = params.pop("prefill", None)
        grammar = params.pop("grammar", None)
        # Popped before the /apply-template try below so the chat fallback never leaks it into an OpenAI-compat body either.
        rprefill = params.pop("reasoning_prefill", "") or ""
        schema_override = params.pop("json_schema", None)
        # No-op here: tools are never rendered into a text-mode prompt. If
        # /apply-template fails, the chat fallback below explicitly preserves
        # that invariant by withholding them there too.
        params.pop("tools_in_prompt", None)
        # Chat-only, and not worth forwarding: the chat fallback below reaches the
        # same llama.cpp server, which reuses its slot prefix without markers.
        params.pop("cache_prefix_len", None)
        params.pop("cache_short_prefix", None)
        params.pop("cache_replay_len", None)
        template_thinking = bool(params.pop("template_thinking", False))
        prefill_thinking = params.pop("prefill_thinking", None)
        record: text_completion.TextCallRecord | None = params.pop("text_record", None)
        server_root = self.server_root()
        reasoning_on = text_completion.reasoning_enabled(params)
        sent_kwargs = params.get("chat_template_kwargs")
        history = {
            key: sent_kwargs[key]
            for key in ("preserve_thinking", "clear_thinking")
            if isinstance(sent_kwargs, Mapping) and key in sent_kwargs
        }
        fmt = await self._reasoning_format(server_root, model=model)
        render_msgs: Sequence[Mapping[str, Any]] = messages
        # A caller's prefill is raw prose (Continue, Document mode); a request's own trailing assistant text may open a thought.
        raw_prefill = bool(prefill)
        # Images ride /completion's multimodal prompt, filling the markers /apply-template renders in their place.
        images = text_completion.image_payloads(messages)
        media_marker = await self._media_marker(server_root, model=model) if images else ""
        if media_marker is None:
            # Chat cannot continue raw prose, so a prefilled continuation stops rather than becoming a fresh reply.
            if raw_prefill:
                raise PromptShapeError(
                    "This llama.cpp build cannot send images in Text Completion mode; update it to continue."
                )
            logger.info("text mode: this llama.cpp build takes no images in a text prompt; using the chat transport")
            params.pop("n_probs", None)
            async for event in self._complete_chat(messages, model, tools, tool_choice, tools_in_prompt=False, **params):
                yield event
            return
        last = messages[-1] if messages else {}
        if not prefill and last.get("role") == "assistant" and not last.get("tool_calls"):
            opening = last.get("content")
            if isinstance(opening, str) and opening:
                # A request ending on assistant text is the reply's opening: it renders as a prefill does, with the lane's
                # thinking flag so the prompt keeps the lane's first bytes.
                render_msgs, prefill = messages[:-1], opening
                prefill_thinking = template_thinking or reasoning_on
        # Let the chat template control tag-pair reasoning; prefills own their trailing assistant turn.
        try:
            prompt = await self._render_prompt(
                render_msgs,
                model=model,
                prefill=prefill,
                reasoning=reasoning_on,
                fmt=fmt,
                template_thinking=template_thinking,
                history=history,
                prefill_thinking=prefill_thinking,
            )
        except httpx.HTTPError as e:
            if raw_prefill:
                if isinstance(e, httpx.HTTPStatusError):
                    url = f"{server_root}/apply-template"
                    raise llm_call_error(
                        response=e.response, body=e.response.text, url=url, model=model, api_key=self.api_key
                    ) from e
                raise
            logger.warning("text mode: /apply-template failed (%r); falling back to chat transport", e)
            async for event in self._complete_chat(messages, model, tools, tool_choice, tools_in_prompt=False, **params):
                yield event
            return

        # Forced tool_choice -> grammar-constrain the whole output to the tool's JSON schema. tools is otherwise unused in text
        # mode (never rendered). A caller-supplied json_schema narrows the forced grammar per call (e.g. one direct_scene field
        # per step) -- decoding-only, so the prompt bytes and KV cache are untouched.
        schema = text_completion.forced_schema(tools, tool_choice)
        if schema is not None and schema_override is not None:
            schema = schema_override
        forced_name: str | None = None
        if schema is not None and isinstance(tool_choice, dict):
            forced_name = (tool_choice.get("function") or {}).get("name")

        prepared = rf.prepare_prompt(
            prompt,
            fmt,
            reasoning=reasoning_on,
            prefill=prefill or "",
            raw_prefill=raw_prefill,
            reasoning_prefill=rprefill,
            constrained=grammar is not None or schema is not None,
        )
        prompt, rprefill = prepared.text, prepared.reasoning_prefill

        if record is not None:
            record.reset("" if images else prompt)
        body = text_completion.build_completion_params(params)
        body["prompt"] = text_completion.multimodal_prompt(prompt, media_marker, images) if images else prompt
        body["stream"] = True
        if model:
            body["model"] = model
        if delimiters := text_completion.preserved_tokens(fmt):
            body["preserved_tokens"] = delimiters
        if grammar is not None:
            # Caller-supplied raw GBNF wins over the schema-derived grammar: a prefilled call continues mid-JSON, where
            # json_schema (which constrains a fresh, complete object) would reject the remainder.
            body["grammar"] = grammar
        elif schema is not None:
            body["json_schema"] = schema

        logger.info(
            "LLM complete (text): model=%s, forced=%s, reasoning=%s, prefill=%s, grammar=%s, images=%d",
            model,
            forced_name,
            reasoning_on,
            bool(prefill),
            bool(grammar),
            len(images),
        )

        # trim_lead off on a call prefilled with reply text: the stream continues it, so a leading space is the word
        # separator, not template padding. A prefill that leaves a thought open still starts its reply after the close tag.
        trim_lead = not prefill or prepared.start == "reasoning"
        splitter = text_completion.make_splitter(fmt, start=prepared.start, trim_lead=trim_lead)
        content_parts: list[str] = []
        reasoning_parts: list[str] = []
        forced_buf: list[str] = []
        usage: dict | None = None
        finish_reason: str | None = None
        async for data in self._stream_completion(f"{server_root}/completion", body):
            if rprefill:
                # First chunk only: the POST is known good here, so _with_retry's
                # clean-retry window (no event yielded yet) is preserved.
                reasoning_parts.append(rprefill)
                yield {"type": "reasoning", "delta": rprefill}
                rprefill = ""
            stop = bool(data.get("stop"))
            if stop:
                usage, finish_reason = text_completion.terminal_state(data)
            delta = data.get("content") or ""
            if delta:
                if record is not None:
                    record.raw.append(delta)
                if forced_name is not None:
                    # Forced call: buffer as arguments, emit no content deltas (mirrors chat mode, where args stream as
                    # tool_calls deltas the pipeline doesn't surface).
                    forced_buf.append(delta)
                else:
                    for kind, text in splitter.feed(delta):
                        (reasoning_parts if kind == "reasoning" else content_parts).append(text)
                        if kind == "reasoning":
                            yield {"type": "reasoning", "delta": text}
                        else:
                            if record is not None:
                                record.content.append(text)
                            yield {"type": "content", "delta": text}
            # Per-token alternatives ride a separate channel (Document mode's token-swap steering); never for a forced tool
            # call, whose output is buffered as arguments rather than surfaced as content.
            if forced_name is None:
                for rec in text_completion.parse_token_probs(data):
                    yield {"type": "token_probs", **rec}
            if stop:
                break

        if forced_name is not None:
            # The arguments are the whole assistant turn: the prompt-side prefill bytes plus the generated continuation.
            message = text_completion.forced_tool_message(forced_name, (prefill or "") + "".join(forced_buf))
        else:
            for kind, text in splitter.flush():
                (reasoning_parts if kind == "reasoning" else content_parts).append(text)
                if kind == "reasoning":
                    yield {"type": "reasoning", "delta": text}
                else:
                    if record is not None:
                        record.content.append(text)
                    yield {"type": "content", "delta": text}
            message = _text_message(content_parts, reasoning_parts)
        if finish_reason:
            message["finish_reason"] = finish_reason

        yield _done(" (text)", message, usage)

    async def complete_raw(self, prompt: str, model: str, **params: Any) -> AsyncIterator[CompletionEvent]:
        """Stream a raw completion for prompt."""
        async with gpu_swap.llm_lease(self.server_root(), model, stop=self.abort_token.wait_cut) as admitted:
            if not admitted:
                return
            async for event in self._with_retry(lambda: self._complete_raw(prompt, model, **params)):
                yield event

    async def _complete_raw(self, prompt: str, model: str, **params: Any) -> AsyncIterator[CompletionEvent]:
        """Raw ``/completion`` stream backing :meth:`complete_raw` (one attempt)."""
        grammar = params.pop("grammar", None)
        schema = params.pop("json_schema", None)
        body = text_completion.build_completion_params(params)
        body["prompt"] = prompt
        body["stream"] = True
        if model:
            body["model"] = model
        if grammar is not None:
            body["grammar"] = grammar
        elif schema is not None:
            body["json_schema"] = schema

        logger.info(
            "LLM complete_raw (text): prompt_len=%d, n_predict=%s, constrained=%s",
            len(prompt),
            body.get("n_predict"),
            bool(grammar or schema),
        )

        content_parts: list[str] = []
        usage: dict | None = None
        finish_reason: str | None = None
        async for data in self._stream_completion(f"{self.server_root()}/completion", body):
            stop = bool(data.get("stop"))
            if stop:
                usage, finish_reason = text_completion.terminal_state(data)
            delta = data.get("content") or ""
            if delta:
                content_parts.append(delta)
                yield {"type": "content", "delta": delta}
            # Per-token alternatives on a separate channel (Document mode). Absent
            # unless the caller passed n_probs, so this is a no-op by default.
            for rec in text_completion.parse_token_probs(data):
                yield {"type": "token_probs", **rec}
            if stop:
                break

        message: CompletionMessage = {"content": "".join(content_parts)}
        if finish_reason:
            message["finish_reason"] = finish_reason
        yield {"type": "done", "message": message, "usage": usage}


def client_from_settings(settings: Settings, *, abort_token: AbortToken | None = None) -> LLMClient:
    """Build the writer :class:`LLMClient` from a settings row.

    The single construction seam for writer clients: ``LLMClient`` is resolved from this module's globals at call time, so tests
    substitute the client everywhere by patching ``backend.inference.client.LLMClient`` alone.
    """
    if not settings.get("endpoint_url"):
        raise EndpointConfigError("No Writer endpoint is selected. Pick an endpoint and its model in the model settings.")
    if settings["endpoint_url"] == "claude-code://local":
        from .claude_code import ClaudeCodeClient  # noqa: PLC0415 -- claude_code imports this module

        return ClaudeCodeClient(abort_token=abort_token)
    if str(settings["endpoint_url"]).lower().startswith("claude-code:"):
        raise ValueError("Unsupported Claude Code endpoint; use claude-code://local.")
    return LLMClient(
        settings["endpoint_url"],
        api_key=settings.get("api_key", ""),
        abort_token=abort_token,
        completion_mode=settings.get("completion_mode", "chat"),
        proxy=settings.get("proxy"),
        reasoning_effort=settings.get("reasoning_effort", ""),
        reasoning_effort_param=settings.get("reasoning_effort_param", ""),
        reasoning_effort_value=settings.get("reasoning_effort_value", ""),
        extra_headers=settings.get("extra_headers", ""),
        extra_body=settings.get("extra_body", ""),
    )


def agent_client_from_settings(settings: Settings, *, abort_token: AbortToken | None = None) -> LLMClient:
    """Build the dual-model agent :class:`LLMClient` from a settings row.

    Agent endpoint/key fall back to the writer's when the agent columns are
    unset. Same patch seam as :func:`client_from_settings`.
    """
    agent_url = settings.get("agent_endpoint_url", settings["endpoint_url"])
    if agent_url == "claude-code://local":
        from .claude_code import ClaudeCodeClient  # noqa: PLC0415 -- claude_code imports this module

        return ClaudeCodeClient(abort_token=abort_token)
    if str(agent_url).lower().startswith("claude-code:"):
        raise ValueError("Unsupported Claude Code endpoint; use claude-code://local.")
    return LLMClient(
        agent_url,
        api_key=settings.get("agent_api_key", settings.get("api_key", "")),
        abort_token=abort_token,
        completion_mode=settings.get("agent_completion_mode", "chat"),
        proxy=settings.get("agent_proxy", settings.get("proxy")),
        reasoning_effort=settings.get("agent_reasoning_effort", settings.get("reasoning_effort", "")),
        reasoning_effort_param=settings.get("agent_reasoning_effort_param", settings.get("reasoning_effort_param", "")),
        reasoning_effort_value=settings.get("agent_reasoning_effort_value", settings.get("reasoning_effort_value", "")),
        extra_headers=settings.get("agent_extra_headers", settings.get("extra_headers", "")),
        extra_body=settings.get("agent_extra_body", settings.get("extra_body", "")),
    )


def separate_agent_lane_configured(settings: Settings) -> bool:
    """Whether the Agent runs on a lane of its own rather than the Writer's.

    Turning "Same as Writer" off chooses a separate lane, so one missing its endpoint or model raises
    :class:`EndpointConfigError` naming what to pick -- it never quietly runs the Agent on the Writer.
    """
    if bool(settings.get("agent_same_as_writer", True)):
        return False
    if not settings.get("agent_endpoint_id"):
        raise EndpointConfigError(
            "Agent “Same as Writer” is off, but no Agent endpoint is selected. Pick one, or turn Same as Writer back on."
        )
    if not settings.get("agent_endpoint_url") or not settings.get("agent_model_name"):
        raise EndpointConfigError(
            "Agent “Same as Writer” is off, but the Agent endpoint has no model selected. Pick one, or turn Same as Writer back on."
        )
    return True


def agent_lane_from_settings(
    settings: Settings, *, writer_client: LLMClient, abort_token: AbortToken | None = None
) -> tuple[LLMClient, str]:
    """Resolve the client/model pair used by agentic off-turn work.

    The pipeline represents single-model mode by reusing the writer lane and dual-model mode by constructing a separate agent
    lane. Workflow HTTP routes need the same resolution without importing ``pipeline`` upward into ``api``: reuse the
    already-built ``writer_client`` unless a concrete separate agent endpoint is selected, otherwise construct the configured
    agent client. ``separate_agent_lane_configured`` already guarantees ``agent_model_name``.
    """
    if separate_agent_lane_configured(settings):
        return (agent_client_from_settings(settings, abort_token=abort_token), settings.get("agent_model_name", ""))
    return writer_client, settings["model_name"]


def _preview(text: str, limit: int = 200) -> str:
    """A single-line, length-capped excerpt of *text* for a log line."""
    flat = " ".join(text.split())
    return flat if len(flat) <= limit else flat[:limit] + "…"


def _balanced_span(text: str, open_ch: str, close_ch: str) -> str | None:
    """Return the first brace-balanced ``open_ch``...``close_ch`` slice of *text*.

    String-aware: braces inside a JSON string literal (and escaped quotes inside one) do not move the depth counter, so a
    payload whose values are prose full of punctuation still closes at the right place. Returns ``None`` when *text* has no
    opener or never returns to depth zero.
    """
    start = text.find(open_ch)
    if start == -1:
        return None
    depth = 0
    in_str = False
    escaped = False
    for i in range(start, len(text)):
        ch = text[i]
        if in_str:
            if escaped:
                escaped = False
            elif ch == "\\":
                escaped = True
            elif ch == '"':
                in_str = False
            continue
        if ch == '"':
            in_str = True
        elif ch == open_ch:
            depth += 1
        elif ch == close_ch:
            depth -= 1
            if depth == 0:
                return text[start : i + 1]
    return None


def _first_json(text: str, open_ch: str, close_ch: str) -> Any | None:
    """Decode the first balanced ``open_ch``...``close_ch`` value in *text*, or ``None``."""
    span = _balanced_span(text, open_ch, close_ch)
    if span is None:
        return None
    try:
        return json.loads(span)
    except json.JSONDecodeError:
        return None


def _sanitize_args(obj: Any) -> Any:
    """Recursively strip tokenizer-artifact quote tokens (``<|"|>``) from string values."""
    if isinstance(obj, str):
        return obj.replace('<|"|>', "")
    if isinstance(obj, list):
        return [_sanitize_args(v) for v in obj]
    if isinstance(obj, dict):
        return {k: _sanitize_args(v) for k, v in obj.items()}
    return obj


def _make_tool_call(name: str, arguments: Any) -> ParsedToolCall:
    """Build a normalized tool-call dictionary."""
    raw = arguments if isinstance(arguments, str) else None
    if raw is not None:
        try:
            arguments = json.loads(raw)
        except json.JSONDecodeError:
            arguments = _first_json(raw, "{", "}")
            if isinstance(arguments, dict):
                logger.warning("Tool %s: arguments salvaged from a non-JSON wrapper: %s", name, _preview(raw))
    if not isinstance(arguments, dict):
        logger.warning(
            "Tool %s: arguments are not a JSON object; the call degrades to no arguments: %s",
            name,
            _preview(raw if raw is not None else repr(arguments)),
        )
        arguments = {}
    return {"name": name, "arguments": _sanitize_args(arguments)}


class _DuplicateKey(ValueError):
    """A JSON object named one key twice, so which value was meant is unknown."""


def _unique_pairs(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    out: dict[str, Any] = {}
    for key, value in pairs:
        if key in out:
            raise _DuplicateKey(key)
        out[key] = value
    return out


def _strict_object(value: Any, *, unwrap: bool = False) -> dict[str, Any] | None:
    """*value* as a JSON object only when it is one already or a string that decodes, whole, to one with no repeated key.

    *unwrap* also takes one as a list's only item: some servers wrap a single forced call in one.
    """
    if isinstance(value, str):
        try:
            value = json.loads(value, object_pairs_hook=_unique_pairs)
        except (json.JSONDecodeError, _DuplicateKey):
            return None
    if unwrap and isinstance(value, list) and len(value) == 1:
        value = value[0]
    return _sanitize_args(value) if isinstance(value, dict) else None


_JSON_FENCE = re.compile(r"```(?:json)?[ \t]*\n(.*?)\n?[ \t]*```", re.DOTALL | re.IGNORECASE)
_HERMES_BLOCK = re.compile(r"<tool_call>(.*?)</tool_call>", re.DOTALL)


def strict_tool_arguments(message: Mapping[str, Any], name: str) -> dict[str, Any] | None:
    """The arguments of the one call to *name*, or ``None`` unless they arrived as one complete JSON object.

    :func:`parse_tool_calls` reads best-effort: it salvages an object from a wrapper and degrades arguments it cannot read to
    ``{}``, which a caller filling optional defaults would then run as a different call. A caller that acts on the arguments
    uses this instead. A ``tool_calls`` array must hold exactly that one call: a reply with several asked for more than the
    forced call, and taking one of them would silently drop the rest. Content without a ``tool_calls`` array counts only as
    one whole call: JSON bare, in Hermes tags or in a code fence, alone or as a list's only item, or one complete Gemma
    native call.
    """
    tool_calls = message.get("tool_calls")
    if tool_calls:
        function = (tool_calls[0].get("function") or {}) if len(tool_calls) == 1 else {}
        return _strict_object(function.get("arguments")) if function.get("name") == name else None
    content = (message.get("content") or "").strip()
    # A complete call in another wrapper: one Gemma native call, one Hermes block, or one whole object in a code fence, with
    # nothing else around it. None is salvage: a cut-off or partial call, a second call, or prose beside one is refused.
    native = gemma_call_json(content)
    if native is not None:
        return _strict_object(native[1]) if native[0] == name else None
    tagged = _HERMES_BLOCK.fullmatch(content)
    if tagged is not None and "<tool_call>" in tagged.group(1):
        return None
    wrapped = _JSON_FENCE.fullmatch(content) or tagged
    call = _strict_object(wrapped.group(1).strip() if wrapped else content, unwrap=True)
    if call is not None and call.get("name") == name and "arguments" in call:
        return _strict_object(call["arguments"])
    return None


def parse_tool_calls(message: Mapping[str, Any]) -> list[ParsedToolCall]:
    """Extract tool calls from a completion message.

    Tries, in order: the standard ``tool_calls`` array, Hermes-style ``<tool_call>...</tool_call>`` tags, Gemma 4 native
    ``<|tool_call>call:NAME{...}<tool_call|>`` tokens, then JSON embedded in the content body (common with some local servers).
    """
    tool_calls: list[ParsedToolCall] = []

    # Standard OpenAI tool_calls format
    if "tool_calls" in message and message["tool_calls"]:
        for tc in message["tool_calls"]:
            fn = tc.get("function", {})
            tool_calls.append(_make_tool_call(fn.get("name", ""), fn.get("arguments", "{}")))
        return tool_calls

    # Fallback: try to parse JSON from content
    content = message.get("content", "")
    if not content:
        return []

    # Hermes-style <tool_call>...</tool_call> tags
    for match in re.finditer(r"<tool_call>(.*?)</tool_call>", content, re.DOTALL):
        try:
            parsed = json.loads(match.group(1).strip())
            if isinstance(parsed, dict) and "name" in parsed:
                tool_calls.append(_make_tool_call(parsed["name"], parsed.get("arguments", {})))
        except json.JSONDecodeError:
            pass
    if tool_calls:
        return tool_calls

    # Gemma 4 native <|tool_call>call:NAME{...}<tool_call|> tokens
    gemma_calls = parse_gemma_tool_calls(content)
    if gemma_calls:
        return [_make_tool_call(c["name"], c["arguments"]) for c in gemma_calls]

    # Try to find JSON objects or arrays in the content
    for start_char, end_char in [("{", "}"), ("[", "]")]:
        parsed = _first_json(content, start_char, end_char)
        if isinstance(parsed, dict) and "name" in parsed:
            tool_calls.append(_make_tool_call(parsed["name"], parsed.get("arguments", {})))
        elif isinstance(parsed, list):
            for item in parsed:
                if isinstance(item, dict) and "name" in item:
                    tool_calls.append(_make_tool_call(item["name"], item.get("arguments", {})))
        if tool_calls:
            return tool_calls

    return tool_calls
