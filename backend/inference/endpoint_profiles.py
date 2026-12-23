"""Resolve endpoint routes and recover from the rejections any OpenAI-protocol provider may give.

What a particular provider does differently lives in its dialect (:mod:`.providers`), resolved from the route being called.
What each endpoint and model was seen to accept lives in the :data:`~.ledger.LEDGER`.
"""

from __future__ import annotations

import re
from collections.abc import Mapping
from dataclasses import dataclass
from typing import Any, Literal
from urllib.parse import SplitResult, urlsplit, urlunsplit

from . import providers
from .errors import FIELD_REFUSAL_MARKERS, error_params, says_unsupported
from .ledger import LEDGER
from .providers import Dialect, is_forced_tool_choice

# Assistant-message fields that carry a model's reasoning back to it. The chat transport stores reasoning under the names the
# provider streamed, and a replay echoes them unchanged, because servers disagree about what they read: llama.cpp reads only
# ``reasoning_content``, vLLM only ``reasoning``, and OpenRouter also needs ``reasoning_details`` to keep signed reasoning
# valid.
REASONING_REPLAY_FIELDS: tuple[str, ...] = ("reasoning_content", "reasoning", "reasoning_details")


Protocol = Literal["openai", "anthropic"]
AuthFamily = Literal["bearer", "anthropic"]


@dataclass(frozen=True)
class EndpointRoute:
    """One concrete transport resource resolved from a configured endpoint."""

    protocol: Protocol
    url: str
    models_url: str
    auth_family: AuthFamily
    authoritative: bool = False


def _clean_url(url: str) -> str:
    return url.strip().rstrip("/")


def _parsed_http_url(url: str) -> SplitResult | None:
    parsed = urlsplit(_clean_url(url))
    if parsed.scheme.lower() not in {"http", "https"} or not parsed.netloc:
        return None
    return parsed


def _replace_path(parsed: SplitResult, path: str) -> str:
    return urlunsplit((parsed.scheme, parsed.netloc, path, parsed.query, ""))


def _resource_route(protocol: Protocol, url: str, *, authoritative: bool) -> EndpointRoute:
    parsed = _parsed_http_url(url)
    clean = _clean_url(url)
    path = parsed.path.rstrip("/") if parsed is not None else clean
    resource = "/messages" if protocol == "anthropic" else "/chat/completions"
    models_path = f"{path[: -len(resource)]}/models" if path.endswith(resource) else f"{path}/models"
    models_url = _replace_path(parsed, models_path) if parsed is not None else f"{clean}/models"
    return EndpointRoute(
        protocol=protocol,
        url=clean,
        models_url=models_url,
        auth_family="anthropic" if protocol == "anthropic" else "bearer",
        authoritative=authoritative,
    )


def _base_route(protocol: Protocol, base_url: str, *, authoritative: bool = False) -> EndpointRoute:
    clean = _clean_url(base_url)
    suffix = "/messages" if protocol == "anthropic" else "/chat/completions"
    parsed = _parsed_http_url(clean)
    url = f"{clean}{suffix}" if parsed is None else _replace_path(parsed, f"{parsed.path.rstrip('/')}{suffix}")
    return _resource_route(protocol, url, authoritative=authoritative)


def _deterministic_route(endpoint_url: str) -> EndpointRoute:
    """Resolve explicit resource shapes without provider/model-name guesses."""
    clean = _clean_url(endpoint_url)
    parsed = _parsed_http_url(clean)
    low = clean.lower()
    path = parsed.path.rstrip("/").lower() if parsed is not None else low

    # Full resource URLs are user intent.
    if path.endswith("/chat/completions"):
        return _resource_route("openai", clean, authoritative=True)
    if path.endswith("/messages"):
        return _resource_route("anthropic", clean, authoritative=True)

    # A provider's own OpenAI base path is as explicit as a full resource URL.
    if providers.openai_base_dialect(clean) is not None:
        return _base_route("openai", clean, authoritative=True)

    return _base_route("openai", clean)


def _learned_route(endpoint_url: str, model: str) -> EndpointRoute | None:
    # A successful route is remembered per configured URL and model because client objects are per-turn; a model listing
    # remembers one for the whole endpoint. Stored URLs are never rewritten.
    return LEDGER.peek(endpoint_url, model).route or LEDGER.peek(endpoint_url).route


def route_for(endpoint_url: str, model: str = "") -> EndpointRoute:
    """The route a call to this endpoint and model goes to first: the one that last succeeded, or the deterministic one."""
    return _learned_route(endpoint_url, model) or _deterministic_route(endpoint_url)


def endpoint_candidates(endpoint_url: str, model: str = "") -> list[EndpointRoute]:
    """Return bounded same-host routes in request order.

    Explicit resource URLs win; ambiguous URLs try the configured chat route, Messages sibling and conventional host-root
    routes, then each provider's own OpenAI base at the root. Probe alternatives only for recognized route-mismatch responses.
    """
    primary = route_for(endpoint_url, model)
    if primary.authoritative or _learned_route(endpoint_url, model) is not None:
        return [primary]
    parsed = _parsed_http_url(endpoint_url)
    if parsed is None:
        return [primary]
    root = urlunsplit((parsed.scheme, parsed.netloc, "", "", ""))
    candidates = [
        primary,
        _base_route("anthropic", endpoint_url),
        _base_route("openai", f"{root}/v1"),
        _base_route("anthropic", f"{root}/v1"),
        *(_base_route("openai", f"{root}{dialect.openai_base}") for dialect in providers.DIALECTS if dialect.openai_base),
    ]
    out: list[EndpointRoute] = []
    seen: set[tuple[str, str]] = set()
    for route in candidates:
        key = (route.protocol, route.url)
        if key not in seen:
            seen.add(key)
            out.append(route)
    return out


def note_successful_route(endpoint_url: str, model: str, route: EndpointRoute) -> None:
    """Cache a route after its stream completes successfully, confirming a suspected ``reasoning_effort`` refusal it stepped past."""
    facts = LEDGER.facts(endpoint_url, model)
    facts.route = route
    facts.effort_acquitted = False
    if facts.effort_suspected is not None:
        facts.effort_refused.add(facts.effort_suspected)
        facts.effort_suspected = None


def auth_families(route: EndpointRoute, status: int | None = None, text: str = "") -> tuple[AuthFamily, ...]:
    """Return primary auth and a bounded, evidence-based alternative."""
    primary = route.auth_family
    if status not in {401, 403}:
        return (primary,)
    # A Messages route defines its auth default. Ambiguous routes may need the other family before the server will reveal that
    # the resource is wrong; an explicit OpenAI route only retries when the response names the native API-key header. None of
    # these signals depends on provider or model names.
    if route.protocol != "anthropic" and route.authoritative and "x-api-key" not in text.lower():
        return (primary,)
    other: AuthFamily = "bearer" if primary == "anthropic" else "anthropic"
    return (primary, other)


def note_forced_tool_choice_ignored(endpoint_url: str, model: str) -> None:
    """Record that *model* answered a forced tool_choice with some other tool.

    Either a profile coerced the choice to "auto" or the provider ignored it silently (OpenRouter with a thinking-on model,
    llama.cpp's chat endpoint, ...).
    """
    LEDGER.facts(endpoint_url, model).forced_choice_ignored = True


def note_reasoning_off_ignored(endpoint_url: str, model: str) -> bool:
    """Record that *model* reasoned on a call that turned reasoning off. True the first time, so the caller warns once.

    An endpoint that refused the off switch was already reported by :func:`recover_from_error`.
    """
    facts = LEDGER.facts(endpoint_url, model)
    first = not (facts.reasoning_off_ignored or facts.reasoning_mandatory)
    facts.reasoning_off_ignored = True
    return first


def note_structured_output_ignored(endpoint_url: str, model: str) -> None:
    """Record that *model* ignored a strict ``response_format`` schema.

    A provider that *rejects* the field answers 4xx and is handled by recover_from_error; one that accepts and ignores it can
    only be caught by reading the reply.

    Callers must only report a reply that *proves* the constraint was absent -- a completed, non-empty answer that is not the
    JSON the schema demanded, or one cut off after padding its tail with whitespace, which a model does when the strict
    grammar demands a key it will not write. Any other truncated reply, or an empty one, proves nothing (same standard as
    :func:`note_forced_tool_choice_ignored`), and demoting on one would cost the endpoint its best-caching call shape over a
    flaky turn.
    """
    LEDGER.facts(endpoint_url, model).structured_output_ignored = True


def honors_forced_tool_choice(endpoint_url: str, model: str = "", params: Mapping[str, Any] | None = None) -> bool:
    """Return whether this endpoint should honor forced tool choice."""
    if LEDGER.peek(endpoint_url, model).forced_choice_ignored:
        return False
    body: dict = {**(dict(params) if params else {}), "tool_choice": {"type": "function", "function": {"name": "_probe"}}}
    prepare_request_body(endpoint_url, model, body, route_for(endpoint_url, model))
    return is_forced_tool_choice(body.get("tool_choice"))


def supports_structured_tool_calls(endpoint_url: str, model: str = "") -> bool:
    """True when the (endpoint, model) profile opts into structured forced calls.

    The profile knob is an *opt-in that evidence can revoke*. A proxy endpoint fronts many upstream engines, so honoring strict
    ``response_format`` is a per-model fact the URL cannot settle; a model that answers a schema-forced call with something the
    schema forbids has proven its route decodes unconstrained, and :func:`note_structured_output_ignored` demotes just that pair
    for the rest of the session.
    """
    if LEDGER.peek(endpoint_url, model).structured_output_ignored:
        return False
    profile = providers.resolve(route_for(endpoint_url, model).url).profile(model)
    return profile is not None and profile.structured_tool_calls


# Request preparation + error recovery (the seam LLMClient calls)
#
# ``prepare_request_body``, ``recover_from_error`` and ``recover_refused_field`` are the request side of the provider surface
# LLMClient depends on; the stream, auth and catalogue sides are the route's dialect hooks. The client stays transport-only: it
# builds the body, sends it, and on a >=400 asks here whether the failure is a recognised quirk worth a retry. Both functions
# take the route being called, so a probed route gets its own dialect, while what they learn is keyed by the configured URL.

# What a pair was seen to refuse is kept in the ledger (see ``PairFacts``): a refused tool_choice value or the whole field, each
# refused ``reasoning_effort`` level, a disabling ``reasoning`` object on an endpoint that always reasons, replayed reasoning
# fields, prompt-cache markers, and top-level body keys. Orb offers a superset of levels and fields and providers validate
# against their own, which move under us, so refusals are learned rather than listed. Learning is per level and per field: a
# refused ``xhigh`` must not cost a reasoning-off call the ``none`` the same model takes. Some providers stream reasoning and then
# reject it on the way back (Groq refuses both ``reasoning_content`` and ``reasoning``); dropping it on every later call keeps the
# rendered prefix the same from call to call. Prompt-cache markers turn a message's string content into a one-part text list,
# which a strict schema can refuse without ever naming ``cache_control`` (DeepSeek documents system and assistant content as
# string-only), so that refusal is recognized by the unmarked retry succeeding, not by the error text.

# Levels from least to most reasoning. A refused level moves to the nearest level the pair has not refused, the cheaper one on a
# tie, and never to ``none``, so an off call stays as near off as the model allows and an on call stays on. Measured on Google's
# surface 2026-11-20: Gemma 4 takes only minimal and high, Gemini 3.5 Flash-Lite refuses none, and no model takes xhigh. A level
# outside this list, or with nowhere left to go, is dropped and the provider default governs.
_EFFORT_LEVELS = ("none", "minimal", "low", "medium", "high", "xhigh")

# A refusal that names nothing (Google's bare "Request contains an invalid argument.") only suspects the level: it is stepped past
# like a refusal but learned only once the stepped call succeeds; the same 400 again means the level was not the cause, and it is
# restored and not suspected again until the pair next succeeds. OpenRouter answers "Reasoning is mandatory for this endpoint and
# cannot be disabled" to a disabling ``reasoning`` object while taking the other dialects' off switches, so a reasoning-off call
# sheds that object and runs, reasoning. A reasoning-on call keeps it, and with it ``reasoning.effort``.

# Orb forwards top-level keys only some servers read -- the min_p/top_k/repetition samplers, every reasoning dialect, the user's
# extra body -- and a server that validates its schema answers 400/422 naming the one it does not take. Learning each refusal
# stands in for a hand-kept list of what every provider accepts.

# Keys a request cannot shed and stay the request it was, so a refusal naming one is the error itself. ``max_tokens`` is the
# visible budget setting: a refusal of it surfaces instead of the call quietly running unbounded. ``tool_choice`` has its own
# recoveries.
_ESSENTIAL_BODY_FIELDS = frozenset({"model", "messages", "stream", "tools", "tool_choice", "max_tokens"})

# How close a key must sit to the refusal wording to be the key it refuses. A schema error that goes on to list every accepted
# field (serde's "unknown field `min_p`, expected one of ...") names several body keys; the refused one is next to the marker.
_REFUSAL_WINDOW = 48

# The one nested key a refusal sheds by itself: shedding all of ``chat_template_kwargs`` would take the thinking switch too.
_PRESERVE_THINKING = "chat_template_kwargs.preserve_thinking"

# Substrings, as in errors.FIELD_REFUSAL_MARKERS: a trailing word boundary would miss ``unsupported_parameter``.
_REFUSAL_RE = re.compile("|".join(re.escape(marker) for marker in FIELD_REFUSAL_MARKERS))


def _is_tool_choice_auto_only(status: int, text: str) -> bool:
    """Return True when the body states that only ``auto`` is accepted."""
    low = text.lower()
    return status in {400, 404} and "tool_choice" in low and "only" in low and "auto" in low and "support" in low


def _is_tool_choice_refused(status: int, text: str) -> bool:
    """Return True when the body refuses the ``tool_choice`` field outright.

    NanoGPT answers "Tencent Hy4 Flash does not support tool_choice." (code ``unsupported_parameter``); OpenRouter answers "No
    endpoints found that support the provided 'tool_choice' value." when no routed provider takes any value. Checked after the
    auto-only rule, so a refusal that offers ``auto`` keeps the field.
    """
    low = text.lower()
    return status in {400, 404, 422} and "tool_choice" in low and (says_unsupported(low) or "no endpoints found" in low)


def _forces_tool(tc: object) -> bool:
    """Whether *tc* forces a tool call, in OpenAI's shape or the Messages translation's (``any``/``tool``)."""
    if isinstance(tc, Mapping):
        return "function" in tc or tc.get("type") in {"any", "tool"}
    return tc == "required"


def _reasoning_on(body: Mapping[str, Any]) -> bool:
    """Whether *body* asks for reasoning, in the canonical body or the Messages translation (``adaptive``)."""
    reasoning = body.get("reasoning")
    thinking = body.get("thinking")
    return (isinstance(reasoning, Mapping) and reasoning.get("enabled") is True) or (
        isinstance(thinking, Mapping) and thinking.get("type") in {"enabled", "adaptive"}
    )


def _is_forced_choice_refused_with_reasoning(body: Mapping[str, Any], status: int, text: str) -> bool:
    """Return True when a reasoning-on request is refused for forcing a tool while thinking.

    DeepSeek and Anthropic's extended thinking take only ``auto``/``none`` while reasoning; the same models take a forced choice
    with it off. A refusal naming both the choice and thinking is learned for reasoning-on calls only, so it does not cost the
    model forced calls everywhere (as the whole-field and auto-only rules would).
    """
    if status not in {400, 422} or not _reasoning_on(body) or not _forces_tool(body.get("tool_choice")):
        return False
    low = text.lower()
    return ("tool_choice" in low or "tool use" in low) and ("thinking" in low or "reasoning" in low)


_THINKING_REFUSAL_RE = re.compile(r"thinking (?:budget|level)\b.*\bnot supported")
# The last alternative is a refusal of the ``none`` level a reasoning-off object maps to upstream. OpenRouter passes Mistral's
# "reasoning_effort none is not supported for this model" through for a body that carries no ``reasoning_effort`` of its own;
# a body that does is handled first by the effort ladder.
_REASONING_MANDATORY_RE = re.compile(
    r"mandatory|reasoning(?: is|_is)?[ _]required|(?:cannot|can ?not|can't|unable to|not support\w*|not allow\w*)\s+(?:be\s+)?disabl"
    r"|reasoning_effort\W+none\W+(?:is\s+)?not\s+supported"
)


def _is_reasoning_effort_rejected(status: int, text: str) -> bool:
    """Return True when a 400 refuses the body's ``reasoning_effort`` level.

    Matches a body naming the field as invalid, and Google's wording for the thinking setting the level maps to ("Thinking budget
    is not supported for this model.", "Thinking level XHIGH is not supported"). A generic 400 (bad model, oversized prompt)
    never costs a reasoning setting the endpoint accepts.
    """
    low = text.lower()
    if status != 400:
        return False
    if "reasoning_effort" in low:
        return says_unsupported(low) or "invalid" in low or "valid values" in low
    return _THINKING_REFUSAL_RE.search(low) is not None


def _settle_effort(body: dict, refused: set[str]) -> str | None:
    """Move the body's ``reasoning_effort`` past every level in *refused*; return a log line when it changed."""
    original = body.get("reasoning_effort")
    if not isinstance(original, str) or original not in refused:
        return None
    effort: str | None = None
    if original in _EFFORT_LEVELS:
        rank = _EFFORT_LEVELS.index(original)
        # Nearest first, the cheaper level on a tie; ``none`` (index 0) is never a step.
        steps = sorted(range(1, len(_EFFORT_LEVELS)), key=lambda index: (abs(index - rank), index))
        effort = next((_EFFORT_LEVELS[index] for index in steps if _EFFORT_LEVELS[index] not in refused), None)
    # A configured effort also rides in ``reasoning.effort`` (see the client's ``_apply_reasoning_effort``), and a provider that
    # reads that copy would refuse the same level again -- with the top-level value, now a level it never refused, taken for
    # the culprit. The copy follows the top-level value. Replaced, not mutated: the outbound body shares it with the canonical one.
    reasoning = body.get("reasoning")
    if isinstance(reasoning, Mapping) and reasoning.get("enabled") is True and reasoning.get("effort") == original:
        nested = {key: value for key, value in reasoning.items() if key != "effort"}
        body["reasoning"] = nested if effort is None else {**nested, "effort": effort}
    if effort is None:
        body.pop("reasoning_effort")
        return f"reasoning_effort {original!r} dropped"
    body["reasoning_effort"] = effort
    return f"reasoning_effort {original!r} -> {effort!r}"


def _reasoning_off_switches(body: Mapping[str, Any]) -> list[str]:
    """Return the body's top-level objects that turn reasoning off."""
    switches: list[str] = []
    reasoning = body.get("reasoning")
    if isinstance(reasoning, Mapping) and (reasoning.get("enabled") is False or reasoning.get("effort") == "none"):
        switches.append("reasoning")
    thinking = body.get("thinking")
    if isinstance(thinking, Mapping) and thinking.get("type") == "disabled":
        switches.append("thinking")
    return switches


def _is_reasoning_mandatory(status: int, text: str) -> bool:
    """Return True when the body says reasoning cannot be turned off here."""
    low = text.lower()
    return status == 400 and "reasoning" in low and _REASONING_MANDATORY_RE.search(low) is not None


def _drop_replay_fields(body: dict, fields: set[str]) -> list[str]:
    """Remove *fields* from the body's messages and return the ones that were present.

    Changed messages are copied, because the outbound body shares its message dicts with the caller's transcript.
    """
    messages = body.get("messages")
    if not isinstance(messages, list):
        return []
    removed: set[str] = set()
    kept: list[Any] = []
    for message in messages:
        present = fields.intersection(message) if isinstance(message, Mapping) else set()
        if present:
            removed |= present
            message = {key: value for key, value in message.items() if key not in present}
        kept.append(message)
    if removed:
        body["messages"] = kept
    return sorted(removed)


def _refused_replay_fields(body: dict, status: int, text: str) -> set[str]:
    """Return the replayed reasoning fields that a rejection names.

    Only fields the body actually carries can match, and the body must point at ``messages``. That way a refused top-level
    ``reasoning`` param, or a generic 400, never costs a replay the endpoint accepts.
    """
    low = text.lower()
    if status not in {400, 422} or "messages" not in low:
        return set()
    if not any(marker in low for marker in FIELD_REFUSAL_MARKERS):
        return set()
    messages = body.get("messages")
    carried = {
        field
        for message in (messages if isinstance(messages, list) else ())
        if isinstance(message, Mapping)
        for field in REASONING_REPLAY_FIELDS
        if field in message
    }
    return {field for field in carried if re.search(rf"(?<!\w){field}(?!\w)", low)}


def _asks_to_preserve_thinking(body: Mapping[str, Any]) -> bool:
    kwargs = body.get("chat_template_kwargs")
    return isinstance(kwargs, Mapping) and "preserve_thinking" in kwargs


def _refusable_keys(body: Mapping[str, Any]) -> dict[str, str]:
    """Every key of *body* a refusal may name, with the pattern that finds it in the error text."""
    keys = {key: rf"(?<![\w.]){re.escape(key.lower())}(?!\w)" for key in body if key not in _ESSENTIAL_BODY_FIELDS}
    if not _asks_to_preserve_thinking(body):
        return keys
    # First, so an error that spells the whole path is not read as refusing the parent.
    return {_PRESERVE_THINKING: r"(?<!\w)(?:chat_template_kwargs\W{1,6})?preserve_thinking(?!\w)", **keys}


def _refused_body_field(body: Mapping[str, Any], status: int, text: str) -> str | None:
    """Return the one body key a rejection refuses, or ``None``: a top-level key, or :data:`_PRESERVE_THINKING`.

    Only a 400/422 with refusal wording counts, and only a key the body carries and can shed. A key the error's ``param`` names
    wins; otherwise the key named nearest that wording, within :data:`_REFUSAL_WINDOW` characters. A key spelled as a path
    segment (``messages.1.reasoning``) belongs to a message, not the body.
    """
    if status not in {400, 422}:
        return None
    low = text.lower()
    markers = [match.span() for match in _REFUSAL_RE.finditer(low)]
    if not markers:
        return None
    params = error_params(text)
    keys = _refusable_keys(body)
    named = next((key for key in keys if key.lower() in params), None)
    if named is not None:
        return named
    best: tuple[int, str] | None = None
    for key, pattern in keys.items():
        for found in re.finditer(pattern, low):
            gap = min(max(0, start - found.end(), found.start() - end) for start, end in markers)
            if gap <= _REFUSAL_WINDOW and (best is None or gap < best[0]):
                best = (gap, key)
    return best[1] if best else None


def recover_refused_field(endpoint_url: str, model: str, body: Mapping[str, Any], status: int, text: str) -> str | None:
    """Learn a top-level body key the endpoint refused, so this and every later request omits it.

    Returns a log line (triggering a retry) or ``None``. Each recovery sheds a key the body still carried, so a run of them ends
    once the body holds only keys the endpoint takes.
    """
    key = _refused_body_field(body, status, text)
    if key is None:
        return None
    LEDGER.facts(endpoint_url, model).body_fields_refused.add(key)
    return f"Model {model} refused the {key!r} request field; retrying without it."


def sends_cache_markers(endpoint_url: str, model: str) -> bool:
    """Whether requests to this pair still carry prompt-cache breakpoints."""
    return not LEDGER.peek(endpoint_url, model).cache_markers_refused


def note_cache_markers_refused(endpoint_url: str, model: str) -> None:
    """Record that an unmarked retry succeeded where the marked request failed."""
    LEDGER.facts(endpoint_url, model).cache_markers_refused = True


def prepare_request_body(endpoint_url: str, model: str, body: dict, route: EndpointRoute) -> list[str]:
    """Apply the route's dialect and every session-learned workaround to *body* in place.

    Returns log lines for each mutation (empty list if the body is unchanged).
    """
    dialect = providers.resolve(route.url)
    facts = LEDGER.peek(endpoint_url, model)
    actions: list[str] = []

    profile = dialect.profile(model)
    if profile is not None:
        actions.extend(profile.apply(body))
    actions.extend(dialect.prepare(body))

    refused_fields = sorted(key for key in facts.body_fields_refused if key in body)
    for key in refused_fields:
        body.pop(key)
    if _PRESERVE_THINKING in facts.body_fields_refused and _asks_to_preserve_thinking(body):
        # A copy: the caller's body keeps the nested object.
        body["chat_template_kwargs"] = {k: v for k, v in body["chat_template_kwargs"].items() if k != "preserve_thinking"}
        refused_fields.append(_PRESERVE_THINKING)
    if refused_fields:
        actions.append(f"{refused_fields} dropped (session-learned unsupported)")

    refused_efforts = facts.effort_refused
    if facts.effort_suspected is not None:
        refused_efforts = refused_efforts | {facts.effort_suspected}
    settled = _settle_effort(body, refused_efforts)
    if settled:
        actions.append(f"{settled} (session-learned unsupported)")

    switches = _reasoning_off_switches(body) if facts.reasoning_mandatory else []
    for key in switches:
        body.pop(key)
    if switches:
        actions.append(f"reasoning-off {switches} dropped (session-learned: this endpoint always reasons)")

    if facts.replay_refused:
        dropped = _drop_replay_fields(body, facts.replay_refused)
        if dropped:
            actions.append(f"replayed reasoning {dropped} dropped (session-learned unsupported)")

    if facts.forced_choice_refused_with_reasoning and _reasoning_on(body) and _forces_tool(body.get("tool_choice")):
        tc = body["tool_choice"]
        body["tool_choice"] = "auto"
        actions.append(f"tool_choice {tc!r} -> 'auto' (session-learned: refused while reasoning)")

    # A model we already learned rejects tool_choice this session: drop it up front so we skip the failing round-trip entirely.
    if "tool_choice" in body and facts.tool_choice_unsupported:
        tc = body.pop("tool_choice")
        actions.append(f"tool_choice {tc!r} dropped (session-learned unsupported)")

    if "tool_choice" in body and facts.tool_choice_auto_only:
        tc = body["tool_choice"]
        if tc != "auto" and tc != {"type": "auto"}:
            body["tool_choice"] = "auto"
            actions.append(f"tool_choice {tc!r} -> 'auto' (session-learned auto-only)")

    return actions


def recover_from_error(endpoint_url: str, model: str, body: dict, status: int, text: str, route: EndpointRoute) -> str | None:
    """Handle a >=400 response. If a known quirk explains it, mutate *body* in place, record the quirk for the session, and
    return a log line (triggering one retry). Returns ``None`` to propagate the error.

    The shared recoveries run first; the route's dialect then handles what only its provider answers. Model catalog ids are
    deliberately never recorded here; learned capability facts expire with the backend process.
    """
    dialect: Dialect = providers.resolve(route.url)
    facts = LEDGER.facts(endpoint_url, model)
    tc = body.get("tool_choice")
    low = text.lower()
    if _is_forced_choice_refused_with_reasoning(body, status, text):
        facts.forced_choice_refused_with_reasoning = True
        body["tool_choice"] = {"type": "auto"} if isinstance(tc, Mapping) and "function" not in tc else "auto"
        return f"Model {model} refused tool_choice={tc!r} while reasoning; retrying reasoning-on calls with auto."
    native_forced_rejected = (
        status == 400
        and isinstance(tc, Mapping)
        and tc.get("type") in {"any", "tool"}
        and "tool_choice" in low
        and says_unsupported(low)
    )
    if native_forced_rejected:
        facts.tool_choice_auto_only = True
        facts.forced_choice_ignored = True
        body["tool_choice"] = {"type": "auto"}
        return f"Model {model} rejected forced Anthropic tool choice; retrying with auto."
    if "tool_choice" in body and _is_tool_choice_auto_only(status, text):
        facts.tool_choice_auto_only = True
        tc = body["tool_choice"]
        body["tool_choice"] = {"type": "auto"} if isinstance(tc, dict) and "function" not in tc else "auto"
        return f"Model {model} accepts only tool_choice='auto'; retrying with auto."
    # The field is refused in any form. Dropping it leaves the tools offered under the provider's default (auto), and later
    # calls drop it up front, so honors_forced_tool_choice reports False for the pair.
    if "tool_choice" in body and _is_tool_choice_refused(status, text):
        facts.tool_choice_unsupported = True
        tc = body.pop("tool_choice")
        return f"Model {model} rejected tool_choice={tc!r}; retrying without it."
    if "reasoning_effort" in body and _is_reasoning_effort_rejected(status, text):
        effort = body["reasoning_effort"]
        if not isinstance(effort, str):
            body.pop("reasoning_effort")
            return f"Model {model} rejected reasoning_effort={effort!r}; retrying without it."
        facts.effort_refused.add(effort)
        return f"Model {model} rejected reasoning_effort={effort!r}; {_settle_effort(body, facts.effort_refused)}, retrying."
    if dialect.suspects_effort(status, text):
        if facts.effort_suspected is not None:
            # The stepped call failed the same way, so the level was not the cause; later attempts send it again.
            facts.effort_suspected = None
            facts.effort_acquitted = True
        elif body.get("reasoning_effort") == "none" and not facts.effort_acquitted:
            facts.effort_suspected = "none"
            settled = _settle_effort(body, facts.effort_refused | {"none"})
            return f"Model {model} answered reasoning_effort='none' with a bare 400; {settled}, retrying."
    switches = _reasoning_off_switches(body)
    if switches and _is_reasoning_mandatory(status, text):
        facts.reasoning_mandatory = True
        for key in switches:
            body.pop(key)
        return f"Model {model} always reasons and refused a reasoning-off request; retrying without {switches}."
    refused = _refused_replay_fields(body, status, text)
    if refused:
        facts.replay_refused.update(refused)
        _drop_replay_fields(body, refused)
        return f"Model {model} rejected replayed reasoning {sorted(refused)}; retrying without it."
    return dialect.recover(facts, body, status, text, model)
