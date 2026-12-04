"""Decision fragments end to end: authoring API, turn placement, persistence.

The gateway is stubbed at the transport boundary so these tests exercise the real pipeline wiring -- stage placement, the
Director's tail, the Writer's Scene Guidance, atomic persistence, group scope, replay, and branch copies -- without a network
call.
"""

import json

import httpx
import pytest

import backend.database as dbmod
from backend.inference import (
    RAW_ANSWER_CACHE,
    DecisionCancelled,
    DecisionClient,
    DecisionQuestion,
    DecisionResponse,
    decisions_url,
)
from backend.inference.errors import llm_call_error
from backend.pipeline import handle_magic_rewrite, handle_regenerate, handle_speak, handle_turn
from backend.pipeline.passes.director.prompts import DIRECTOR_PREAMBLE
from backend.pipeline.passes.judge import judge as judge_module

DEFINITION = {
    "id": "outcome",
    "label": "Outcome",
    "description": "Whether Alric prevails.",
    "field_type": "decision",
    "injection_label": "Doorway",
    "decision_type": "noul",
    "decision_state_template": "Previous reply:\n{{last_assistant_message}}\n\nCurrent request:\n{{last_message}}",
    "decision_instructions": "Does Alric prevail in this exchange?",
    "decision_criteria": {"true": "Alric ends in control.", "false": "Alric is driven back."},
    "decision_outputs": {"true": "Alric holds the doorway.", "false": "Alric is forced back a step."},
    "decision_resolution": "threshold",
    "decision_threshold": 0.5,
}


@pytest.fixture(autouse=True)
def _clean_cache():
    RAW_ANSWER_CACHE.clear()
    yield
    RAW_ANSWER_CACHE.clear()


class Gateway:
    """A stubbed decisions gateway that records what it was asked."""

    def __init__(self, monkeypatch, answers: dict[str, float] | None = None, error: Exception | None = None):
        self.answers = {"outcome": 0.9} if answers is None else answers
        self.error = error
        self.batches: list[list[str]] = []
        self.states: list[str] = []
        gateway = self

        async def _decide(self, state, questions, *, timeout=None, abort=None):  # noqa: ANN001
            gateway.batches.append([question.key for question in questions])
            gateway.states.append(state)
            if gateway.error is not None:
                raise gateway.error
            return DecisionResponse(
                answers={q.key: gateway.answers[q.key] for q in questions if q.key in gateway.answers},
                returned_model="typesafe/jev-1.13.2",
                elapsed_ms=4,
            )

        monkeypatch.setattr(judge_module.DecisionClient, "decide", _decide)


async def _configure(client, *, agent: bool = True, url: str = "https://openrouter.ai/api/v1") -> None:
    """Point decisions at a judge endpoint of their own and set the Agent lane."""
    endpoint = await client.post_json("/api/endpoints", json={"url": url, "api_key": "k", "kind": "judge"})
    response = await client.put_json(
        "/api/decisions/config", json={"decision_endpoint_id": endpoint["id"], "decision_model": "typesafe/jev-1.13"}
    )
    assert response["configured"] is True
    await client.put("/api/settings", json={"enable_agent": agent, "enabled_tools": {"direct_scene": agent}})


async def _add_decision(client, **overrides) -> dict:
    existing = {row["id"] for row in await client.get_json("/api/interactive-fragments")}
    path = "/api/interactive-fragments/outcome" if "outcome" in existing else "/api/interactive-fragments"
    response = (
        await client.put(path, json={**DEFINITION, "enabled": True, **overrides})
        if "outcome" in existing
        else await client.post(path, json={**DEFINITION, **overrides})
    )
    assert response.status_code == 200, response.text
    return response.json()


async def _drain(agen) -> list[dict]:
    return [event async for event in agen]


def _direct_scene(**arguments) -> list[dict]:
    return [{"type": "function", "function": {"name": "direct_scene", "arguments": arguments}}]


async def _turn(llm_mock, cid: str, message: str, *, director: dict | None = None, reply: str = "ok") -> list[dict]:
    if director is not None:
        llm_mock.enqueue_director(_direct_scene(**director))
    llm_mock.enqueue_writer(reply)
    return await _drain(handle_turn(cid, message))


async def _replies(cid: str) -> list[dict]:
    return [message for message in await dbmod.get_messages(cid) if message["role"] == "assistant"]


async def _last_assistant(cid: str) -> dict:
    return (await _replies(cid))[-1]


def _record(message: dict) -> dict:
    return message["decision_evaluations"]["evaluations"][0]


async def _regenerate(llm_mock, cid: str, message_id: int, *plan: str, reply: str = "again", steer: str = "") -> list[dict]:
    llm_mock.enqueue_director(_direct_scene(moods=[], **({"speaking_plan": list(plan)} if plan else {})))
    llm_mock.enqueue_writer(reply)
    if steer:
        return await _drain(handle_magic_rewrite(cid, message_id, steer))
    return await _drain(handle_regenerate(cid, message_id))


def _event(events: list[dict], name: str) -> dict:
    return next(event["data"] for event in events if event.get("event") == name)


def _events(events: list[dict], name: str) -> list[dict]:
    return [event["data"] for event in events if event.get("event") == name]


def _captured(llm_mock, pass_name: str) -> list[dict]:
    return [call for call in llm_mock.captured if call["pass"] == pass_name]


def _tail_text(call: dict) -> str:
    content = call["messages"][-1]["content"]
    if isinstance(content, str):
        return content
    return "\n".join(part.get("text", "") for part in content)


async def _solo_scene(client, cid: str = "conv-decision", agent: bool = True) -> str:
    await dbmod.create_conversation(cid, "scene", "Maren", "a doorway")
    await _configure(client, agent=agent)
    await _add_decision(client)
    return cid


# -- authoring API ------------------------------------------------------------


async def test_a_valid_decision_round_trips_through_the_api(client, db):
    created = await _add_decision(client)
    assert created["field_type"] == "decision"
    # Omitted, Inject is stored as its default.
    assert created["decision_inject"] == "both"
    assert created["decision_criteria"] == DEFINITION["decision_criteria"]
    assert created["decision_threshold"] == 0.5

    listed = next(f for f in await client.get_json("/api/interactive-fragments") if f["id"] == "outcome")
    assert listed["decision_outputs"]["true"] == "Alric holds the doorway."

    # The columns hold JSON text; the read boundary decodes them.
    row = await (await db.execute("SELECT decision_criteria FROM interactive_fragments WHERE id = 'outcome'")).fetchone()
    assert json.loads(row["decision_criteria"]) == DEFINITION["decision_criteria"]


@pytest.mark.parametrize(
    "broken",
    [
        {"decision_criteria": {"true": "only"}},
        {"decision_instructions": ""},
        {"decision_threshold": 2.0},
        {"decision_resolution": "roll"},  # a threshold left behind in roll mode
        {"decision_instructions": "Does {{last_message}} succeed?"},
        # The draft does not exist yet at any place among the Director fragments.
        {"decision_state_template": "Judge {{draft}}"},
    ],
)
async def test_an_invalid_decision_is_rejected_with_a_reason(client, db, broken):
    response = await client.put_json("/api/interactive-fragments/outcome", json={**DEFINITION, **broken}, expected_status=422)
    assert response["detail"]


async def test_an_unknown_decision_variant_is_rejected_by_the_schema(client, db):
    await client.put_checked(
        "/api/interactive-fragments/outcome", json={**DEFINITION, "decision_type": "score"}, expected_status=422
    )


async def test_a_partial_update_is_validated_against_the_merged_row(client, db):
    await _add_decision(client)
    assert (await client.put("/api/interactive-fragments/outcome", json={"decision_threshold": 0.8})).status_code == 200
    # Switching to roll mode without clearing the threshold is refused.
    assert (await client.put("/api/interactive-fragments/outcome", json={"decision_resolution": "roll"})).status_code == 422
    ok = await client.put_json(
        "/api/interactive-fragments/outcome", json={"decision_resolution": "roll", "decision_threshold": None}
    )
    assert ok["decision_threshold"] is None


async def test_switching_a_decision_to_another_type_clears_its_decision_columns(client, db):
    await _add_decision(client)
    updated = await client.put_json("/api/interactive-fragments/outcome", json={"field_type": "string"})
    assert updated["field_type"] == "string"
    assert updated["decision_instructions"] is None
    assert updated["decision_criteria"] is None


async def test_a_new_decision_starts_ahead_of_the_director_fragments(client, db):
    created = await client.post_json(
        "/api/interactive-fragments", json={**DEFINITION, "id": "strike", "decision_state_template": "{{scene_guidance}}"}
    )
    assert created["decision_inject"] == "both"
    stage = [row for row in await client.get_json("/api/interactive-fragments") if row["field_type"] in ("string", "decision")]
    assert stage.index(next(row for row in stage if row["id"] == "strike")) < next(
        index for index, row in enumerate(stage) if row["field_type"] == "string"
    )


# -- configuration, preview, and the connection test --------------------------


async def test_configuration_derives_the_route(client, db):
    before = await client.get_json("/api/decisions/config")
    assert before["configured"] is False
    assert before["default_state_template"]
    assert "last_message" in before["situation_chips"]

    await _configure(client)
    assert (await client.get_json("/api/decisions/config"))["resolved_url"] == "https://openrouter.ai/api/alpha/decisions"


@pytest.mark.parametrize(
    "url,resolved",
    [
        # The route is derived from the endpoint URL, including custom routes.
        ("https://gw.test/v2/judge/decisions", "https://gw.test/v2/judge/decisions"),
        # The prefix is not doubled when the endpoint already carries it.
        ("https://openrouter.ai/api/alpha", "https://openrouter.ai/api/alpha/decisions"),
        # Google AI Studio's chat URL, bare host, or version root all lead to its own decisions route.
        (
            "https://generativelanguage.googleapis.com/v1beta/openai/",
            "https://generativelanguage.googleapis.com/v1beta/decisions",
        ),
        ("https://generativelanguage.googleapis.com", "https://generativelanguage.googleapis.com/v1beta/decisions"),
    ],
)
async def test_a_judge_endpoint_route_is_derived_from_its_url(client, db, url, resolved):
    await _configure(client, url=url)
    assert (await client.get_json("/api/decisions/config"))["resolved_url"] == resolved


async def test_a_google_judge_gets_googles_request_shape(monkeypatch):
    # Google refuses ``state`` as an unknown parameter and reads a Bearer key as a bad OAuth token.
    sent = {}

    async def _post(self, url, *, content, headers):  # noqa: ANN001
        sent.update(url=url, body=json.loads(content), headers=headers)
        answer = {"type": "choice", "choice": "true", "probabilities": {"true": 0.8, "false": 0.2}, "confidence": 0.8}
        return httpx.Response(200, json={"answers": {"q": answer}}, request=httpx.Request("POST", url))

    monkeypatch.setattr(httpx.AsyncClient, "post", _post)
    url = decisions_url("https://generativelanguage.googleapis.com/v1beta/openai/")
    response = await DecisionClient(url, "gk", "gemini-decision-1", timeout=5).decide(
        "situation", [DecisionQuestion("q", "Is it so?", {"true": "It is.", "false": "It is not."})]
    )

    # Its noul criteria object takes no outcome fields, so a noul with outcome text is asked as a choice between them.
    assert sent["body"]["questions"]["q"]["type"] == "choice"
    assert response.answers == {"q": 0.8}
    assert sent["body"]["input"] == "situation" and "state" not in sent["body"]
    assert sent["headers"]["x-goog-api-key"] == "gk" and "Authorization" not in sent["headers"]


async def test_a_chat_endpoint_cannot_be_selected_as_the_judge(client, db):
    chat = await client.post_json("/api/endpoints", json={"url": "https://openrouter.ai/api/v1"})
    await client.put_checked(
        "/api/decisions/config",
        json={"decision_endpoint_id": chat["id"], "decision_model": "typesafe/jev-1.13"},
        expected_status=422,
    )
    assert (await client.get_json("/api/decisions/config"))["configured"] is False


async def test_the_two_endpoint_pools_are_listed_apart(client, db):
    await _configure(client)
    chat = await client.post_json("/api/endpoints", json={"url": "https://openrouter.ai/api/v1"})

    chat_pool = await client.get_json("/api/endpoints", params={"kind": "chat"})
    judge_pool = await client.get_json("/api/endpoints", params={"kind": "judge"})

    assert [row["id"] for row in chat_pool] == [row["id"] for row in chat_pool if row["kind"] == "chat"]
    assert chat["id"] in [row["id"] for row in chat_pool]
    assert chat["id"] not in [row["id"] for row in judge_pool]
    assert [row["kind"] for row in judge_pool] == ["judge"]
    # A judge row has no model configs: the classifier takes a model name and nothing a model config carries.
    assert await client.get_json(f"/api/endpoints/{judge_pool[0]['id']}/models") == []


async def test_the_removed_preview_route_is_not_available(client):
    await client.post_checked("/api/decisions/preview", json={"fragment": DEFINITION}, expected_status=404)


async def test_the_connection_test_sends_a_synthetic_scene(client, db, monkeypatch):
    await _configure(client)
    gateway = Gateway(monkeypatch, answers={"connection_test": 0.42})
    body = await client.post_json("/api/decisions/test")

    assert body["ok"] is True
    assert body["probability"] == 0.42
    assert body["returned_model"] == "typesafe/jev-1.13.2"
    # Not conversation content: a test must not ship the user's story.
    assert gateway.states == ["Alric attempts to force Maren back from the doorway."]


async def test_the_connection_test_reports_a_failure_as_a_result(client, db, monkeypatch):
    await _configure(client)
    Gateway(monkeypatch, error=RuntimeError("boom"))
    body = await client.post_json("/api/decisions/test")
    assert body["ok"] is False
    assert "boom" in body["error"]


async def test_a_rejected_test_names_the_status_and_what_to_look_at(client, db, monkeypatch):
    # The whole symptom of the doubled route was a bare "Not Found" next to a resolved URL the panel was already showing. The
    # status leads, and a 404 says which field is wrong.
    await _configure(client)
    request = httpx.Request("POST", "https://openrouter.ai/api/alpha/decisions")
    rejection = llm_call_error(
        response=httpx.Response(404, text="Not Found", request=request),
        body="Not Found",
        url="https://openrouter.ai/api/alpha/decisions",
        model="typesafe/jev-1.13",
        api_key="k",
    )
    Gateway(monkeypatch, error=rejection)

    body = await client.post_json("/api/decisions/test")
    assert body["ok"] is False
    assert body["status"] == 404
    assert body["error"].startswith("HTTP 404")
    assert "Judge Endpoint URL" in body["error"]
    assert body["url"] == "https://openrouter.ai/api/alpha/decisions"


async def test_the_connection_test_says_so_when_nothing_is_configured(client, db):
    body = await client.post_json("/api/decisions/test")
    assert body["ok"] is False
    assert "configured" in body["error"]


# -- the solo turn ------------------------------------------------------------


async def test_a_resolved_decision_reaches_the_director_tail_and_the_writer(client, db, llm_mock, monkeypatch):
    cid = await _solo_scene(client)
    gateway = Gateway(monkeypatch, answers={"outcome": 0.9})

    events = await _turn(llm_mock, cid, "I shove the door.", director={"moods": []})

    # The stage announced itself and published its result once.
    assert {"step": "judge"} in _events(events, "step_start")
    published = _event(events, "decisions")
    assert published["evaluations"][0]["outcome"] == "true"
    assert published["evaluations"][0]["probability"] == 0.9

    # The Writer's Scene Guidance carries the authored words, not the dice.
    injection = _event(events, "director_done")["injection_block"]
    assert "**Scene Guidance**\n\nDoorway: Alric holds the doorway." in injection
    assert "0.9" not in injection

    # So does the Director's own trailing request.
    director_tail = _tail_text(_captured(llm_mock, "director")[0])
    assert "- Decision (Doorway): Alric holds the doorway.\n" in director_tail
    assert "0.9" not in director_tail
    assert "___\n\n**Scene Guidance**\n\nDoorway: Alric holds the doorway." in _tail_text(_captured(llm_mock, "writer")[0])

    # The classifier saw the rendered state, and only once.
    assert gateway.batches == [["outcome"]]
    assert "I shove the door." in gateway.states[0]


@pytest.mark.parametrize(("inject", "to_director", "to_writer"), [("director", True, False), ("writer", False, True)])
async def test_inject_routes_the_guidance_to_the_named_pass(client, db, llm_mock, monkeypatch, inject, to_director, to_writer):
    cid = await _solo_scene(client)
    await _add_decision(client, decision_inject=inject)
    Gateway(monkeypatch, answers={"outcome": 0.9})

    events = await _turn(llm_mock, cid, "I shove the door.", director={"moods": []})

    assert _event(events, "decisions")["evaluations"][0]["inject"] == inject
    injection = _event(events, "director_done")["injection_block"]
    assert ("Alric holds the doorway." in _tail_text(_captured(llm_mock, "director")[0])) is to_director
    assert (DEFINITION["decision_instructions"] in _tail_text(_captured(llm_mock, "director")[0])) is (inject == "writer")
    assert ("Doorway: Alric holds the doorway." in injection) is to_writer


async def test_a_director_only_decision_is_not_asked_while_the_director_is_off(client, db, llm_mock, monkeypatch):
    cid = await _solo_scene(client)
    await _add_decision(client, decision_inject="director")
    await client.put("/api/settings", json={"enabled_tools": {"direct_scene": False}})
    gateway = Gateway(monkeypatch, answers={"outcome": 0.9})

    published = _event(await _turn(llm_mock, cid, "I shove the door."), "decisions")
    assert published["evaluations"] == []
    assert published["skipped"] == [
        {"fragment_id": "outcome", "fragment_label": "Outcome", "source": "global", "reason": "director_off"}
    ]
    assert gateway.batches == []
    # Routine, and it starts no cooldown.
    assert "failed" not in published["skipped"][0] and published["cooldowns"] == {}


async def test_inject_rejects_off(client, db):
    await client.post_checked("/api/interactive-fragments", json={**DEFINITION, "decision_inject": "off"}, expected_status=422)


async def test_the_after_reply_state_request_carries_no_guidance(client, db, llm_mock, monkeypatch):
    cid = await _solo_scene(client)
    Gateway(monkeypatch)
    await client.post(
        "/api/interactive-fragments",
        json={
            "id": "threads",
            "label": "Threads",
            "description": "Open threads.",
            "field_type": "state",
            "state_mode": "entries",
            "state_update": "after_reply",
            "injection_label": "Threads",
        },
    )
    llm_mock.enqueue_director(_direct_scene(moods=[]))
    llm_mock.enqueue_writer("He braces against the frame.")
    llm_mock.enqueue_state([{"type": "function", "function": {"name": "update_state", "arguments": {}}}])
    await _drain(handle_turn(cid, "I shove the door."))

    # The guidance directed the Writer; the reply is the only record once it exists.
    state_call = _captured(llm_mock, "state")[0]
    assert "Doorway:" not in _tail_text(state_call)
    assert "Doorway: Alric holds the doorway." in json.dumps(state_call["messages"][-3]["content"])


async def test_the_guidance_survives_the_directors_own_output(client, db, llm_mock, monkeypatch):
    cid = await _solo_scene(client)
    Gateway(monkeypatch)
    await client.post(
        "/api/interactive-fragments",
        json={"id": "pacing", "label": "Pacing", "description": "Pace.", "field_type": "string", "injection_label": "Pacing"},
    )

    # The Director fills a field of its own and even tries to answer the decision.
    events = await _turn(llm_mock, cid, "one", director={"moods": [], "pacing": "slow", "outcome": "hijacked"})
    injection = _event(events, "director_done")["injection_block"]

    assert "Pacing: slow" in injection
    assert "Doorway: Alric holds the doorway." in injection
    # A decision is not a Director field, so nothing it returned under that name can reach the prompt.
    assert "hijacked" not in injection


async def test_the_writer_still_receives_guidance_with_the_director_disabled(client, db, llm_mock, monkeypatch):
    cid = await _solo_scene(client, agent=False)
    Gateway(monkeypatch)

    events = await _turn(llm_mock, cid, "I shove the door.")

    assert _captured(llm_mock, "director") == []
    assert "Doorway: Alric holds the doorway." in _event(events, "director_done")["injection_block"]


async def test_the_low_outcome_selects_the_other_authored_guidance(client, db, llm_mock, monkeypatch):
    cid = await _solo_scene(client)
    Gateway(monkeypatch, answers={"outcome": 0.1})
    events = await _turn(llm_mock, cid, "one", director={"moods": []})
    assert "Doorway: Alric is forced back a step." in _event(events, "director_done")["injection_block"]


async def test_no_endpoint_means_a_skip_and_no_request(client, db, llm_mock, monkeypatch):
    cid = "conv-decision-unconfigured"
    await dbmod.create_conversation(cid, "scene", "Maren", "a doorway")
    await client.put("/api/settings", json={"enable_agent": True, "enabled_tools": {"direct_scene": True}})
    await _add_decision(client)
    gateway = Gateway(monkeypatch)

    events = await _turn(llm_mock, cid, "one", director={"moods": []})
    decisions = _event(events, "decisions")

    assert gateway.batches == []
    assert decisions["evaluations"] == []
    assert decisions["skipped"][0]["reason"] == "not_configured"
    assert decisions["skipped"][0]["failed"] == 1
    # Nothing is injected on its behalf: the turn runs as if it were not there.
    assert "Doorway:" not in _event(events, "director_done")["injection_block"]


# -- persistence --------------------------------------------------------------


async def test_records_and_cooldowns_commit_with_the_reply(client, db, llm_mock, monkeypatch):
    cid = await _solo_scene(client)
    await client.put("/api/interactive-fragments/outcome", json={"cooldown_turns": 2})
    Gateway(monkeypatch)

    await _turn(llm_mock, cid, "one", director={"moods": []})
    reply = await _last_assistant(cid)

    assert reply["decision_cooldowns"] == {"outcome": 2}
    stored = reply["decision_evaluations"]
    assert stored["version"] == 2
    assert stored["evaluations"][0]["fragment_id"] == "outcome"
    assert stored["evaluations"][0]["input_branch_anchor"] is not None
    # No credential ever reaches a record.
    assert "api_key" not in json.dumps(stored)


async def test_the_conversation_log_carries_the_replys_evaluations(client, db, llm_mock, monkeypatch):
    cid = await _solo_scene(client)
    Gateway(monkeypatch)
    await _turn(llm_mock, cid, "one", director={"moods": []})
    reply = await _last_assistant(cid)

    log = await client.get_json(f"/api/conversations/{cid}/messages/{reply['id']}/director-log")
    assert log["decision_evaluations"]["evaluations"][0]["outcome"] == "true"

    logs = await client.get_json(f"/api/conversations/{cid}/logs")
    assert any(row["decision_evaluations"] for row in logs)


async def test_a_resting_decision_is_recorded_as_skipped_without_an_outcome(client, db, llm_mock, monkeypatch):
    cid = await _solo_scene(client)
    await client.put("/api/interactive-fragments/outcome", json={"cooldown_turns": 2})
    gateway = Gateway(monkeypatch)

    await _turn(llm_mock, cid, "one", director={"moods": []})
    events = await _turn(llm_mock, cid, "two", director={"moods": []})

    published = _event(events, "decisions")
    assert published["evaluations"] == []
    assert published["skipped"][0]["reason"] == "resting"
    assert "Doorway:" not in _event(events, "director_done")["injection_block"]
    assert len(gateway.batches) == 1
    # The timer still ages while resting.
    assert (await _last_assistant(cid))["decision_cooldowns"] == {"outcome": 1}


async def test_cooldowns_age_even_when_every_decision_is_disabled(client, db, llm_mock, monkeypatch):
    cid = await _solo_scene(client)
    await client.put("/api/interactive-fragments/outcome", json={"cooldown_turns": 3})
    Gateway(monkeypatch)

    await _turn(llm_mock, cid, "one", director={"moods": []})
    assert (await _last_assistant(cid))["decision_cooldowns"] == {"outcome": 3}

    await client.put("/api/interactive-fragments/outcome", json={"enabled": False})
    await _turn(llm_mock, cid, "two", director={"moods": []})
    # Disabling every decision must not freeze the timers of the resting ones.
    assert (await _last_assistant(cid))["decision_cooldowns"] == {"outcome": 2}


# -- replay -------------------------------------------------------------------


async def test_regeneration_replays_the_targets_own_outcome(client, db, llm_mock, monkeypatch):
    cid = await _solo_scene(client)
    gateway = Gateway(monkeypatch, answers={"outcome": 0.5})

    await _turn(llm_mock, cid, "I shove the door.", director={"moods": []})
    target = await _last_assistant(cid)
    original = _record(target)
    RAW_ANSWER_CACHE.clear()  # a cold cache must not change the answer

    await _regenerate(llm_mock, cid, target["id"])
    replayed = _record(await _last_assistant(cid))

    assert len(gateway.batches) == 1  # no second call
    assert replayed["answer_source"] == "replay"
    assert replayed["outcome"] == original["outcome"]
    assert replayed["occurrence_id"] == original["occurrence_id"]


async def test_regeneration_rerolls_a_drawn_outcome_on_the_stored_odds(client, db, llm_mock, monkeypatch):
    cid = await _solo_scene(client)
    await client.put("/api/interactive-fragments/outcome", json={"decision_resolution": "roll", "decision_threshold": None})
    gateway = Gateway(monkeypatch, answers={"outcome": 0.5})
    draws = iter((0.1, 0.9))
    monkeypatch.setattr(judge_module, "draw_uniform", lambda: next(draws))

    await _turn(llm_mock, cid, "I shove the door.", director={"moods": []})
    target = await _last_assistant(cid)
    original = _record(target)
    RAW_ANSWER_CACHE.clear()  # the stored answer, not the cache, is what spares the call

    events = await _regenerate(llm_mock, cid, target["id"])
    rerolled = _record(await _last_assistant(cid))

    assert len(gateway.batches) == 1  # no second call
    assert (original["outcome"], rerolled["outcome"]) == ("true", "false")
    assert rerolled["probability"] == original["probability"]
    assert rerolled["draw"] == 0.9
    assert rerolled["answer_source"] == "replay"
    assert rerolled["replayed_from"] == "live"
    assert rerolled["occurrence_id"] != original["occurrence_id"]
    assert rerolled["guidance"] in _event(events, "director_done")["injection_block"]


async def test_editing_the_guidance_changes_the_prompt_without_a_call_or_a_reroll(client, db, llm_mock, monkeypatch):
    cid = await _solo_scene(client)
    gateway = Gateway(monkeypatch)
    await _turn(llm_mock, cid, "one", director={"moods": []})
    target = await _last_assistant(cid)
    original = _record(target)

    await client.put(
        "/api/interactive-fragments/outcome", json={"decision_outputs": {"true": "He keeps the doorway, barely.", "false": "x"}}
    )
    events = await _regenerate(llm_mock, cid, target["id"])

    assert len(gateway.batches) == 1
    record = _event(events, "decisions")["evaluations"][0]
    assert record["answer_source"] == "replay"
    assert record["guidance"] == "He keeps the doorway, barely."
    assert record["occurrence_id"] == original["occurrence_id"]
    assert "He keeps the doorway, barely." in _event(events, "director_done")["injection_block"]


async def test_a_changed_question_asks_again_on_regeneration(client, db, llm_mock, monkeypatch):
    cid = await _solo_scene(client)
    gateway = Gateway(monkeypatch)
    await _turn(llm_mock, cid, "one", director={"moods": []})
    target = await _last_assistant(cid)

    await client.put("/api/interactive-fragments/outcome", json={"decision_instructions": "Does Maren hold the door?"})
    events = await _regenerate(llm_mock, cid, target["id"])

    assert len(gateway.batches) == 2
    assert _event(events, "decisions")["evaluations"][0]["answer_source"] == "live"


async def test_a_fresh_send_of_identical_text_creates_a_new_occurrence(client, db, llm_mock, monkeypatch):
    cid = await _solo_scene(client)
    Gateway(monkeypatch)
    await _turn(llm_mock, cid, "same words", director={"moods": []})
    first = _record(await _last_assistant(cid))
    await _turn(llm_mock, cid, "same words", director={"moods": []})
    assert _record(await _last_assistant(cid))["occurrence_id"] != first["occurrence_id"]


async def test_a_checkpoint_copies_records_and_remaps_their_anchors(client, db, llm_mock, monkeypatch):
    cid = await _solo_scene(client)
    Gateway(monkeypatch)
    await _turn(llm_mock, cid, "one", director={"moods": []})
    source = await _last_assistant(cid)
    source_anchor = _record(source)["input_branch_anchor"]

    copied_id = await client.create(f"/api/conversations/{cid}/checkpoint", json={"title": "copy"})
    copied = await _last_assistant(copied_id)
    record = _record(copied)

    assert copied["decision_cooldowns"] == source["decision_cooldowns"]
    assert record["input_branch_anchor"] is not None
    assert record["input_branch_anchor"] != source_anchor
    assert record.get("anchor_invalidated") is None
    # The remapped anchor names a row in the copy, not in the original.
    copied_ids = {message["id"] for message in await dbmod.get_messages(copied_id)}
    assert record["input_branch_anchor"] in copied_ids


# -- card decisions -----------------------------------------------------------


async def _card_with_decision(client, **overrides) -> str:
    entry = {key: value for key, value in DEFINITION.items() if key not in ("injection_label", "description")}
    entry.update({"id": "card_outcome", "label": "Card outcome", "description": "Card-authored.", **overrides})
    return await client.create(
        "/api/characters", json={"name": "Alric", "extensions": {"orb": {"fragments": {"interactive": [entry]}}}}
    )


async def test_a_card_decision_runs_like_any_other_card_fragment(client, db, llm_mock, monkeypatch):
    card_id = await _card_with_decision(client)
    cid = "conv-decision-card"
    await dbmod.create_conversation(cid, "scene", "Alric", "a doorway", character_card_id=card_id)
    await _configure(client)
    gateway = Gateway(monkeypatch, answers={"card_outcome": 0.9})

    events = await _turn(llm_mock, cid, "one", director={"moods": []})

    evaluation = _event(events, "decisions")["evaluations"][0]
    assert evaluation["source"] == f"card:{card_id}"
    assert gateway.batches == [["card_outcome"]]
    # A card written before Inject existed omits it and reaches both passes.
    assert "decision_inject" not in DEFINITION and evaluation["inject"] == "both"
    assert "Alric holds the doorway." in _event(events, "director_done")["injection_block"]
    assert "Alric holds the doorway." in _tail_text(_captured(llm_mock, "director")[0])


async def test_a_malformed_card_decision_is_reported_and_asks_nothing(client, db, llm_mock, monkeypatch):
    card_id = await _card_with_decision(client, decision_criteria={"true": "only"})
    cid = "conv-decision-card-broken"
    await dbmod.create_conversation(cid, "scene", "Alric", "a doorway", character_card_id=card_id)
    await _configure(client)
    gateway = Gateway(monkeypatch)

    events = await _turn(llm_mock, cid, "one", director={"moods": []})

    # Reported, not dropped: a card is saved past the fragment routes' validation,
    # so the skip is how its author learns the decision never ran. Nothing is asked.
    (skip,) = _event(events, "decisions")["skipped"]
    assert skip["reason"] == "invalid_definition" and skip["failed"] == 1
    assert skip["source"] == f"card:{card_id}"
    assert _event(events, "decisions")["evaluations"] == []
    assert gateway.batches == []


async def test_validate_route_reports_a_card_decisions_problems(client):
    entry = {key: value for key, value in DEFINITION.items() if key != "description"}
    assert await client.post_json("/api/decisions/validate", json=entry) == {"ok": True}

    response = await client.post_json(
        "/api/decisions/validate", json={**entry, "decision_instructions": ""}, expected_status=422
    )
    assert "decision_instructions must not be empty" in response["detail"]


# -- group scope --------------------------------------------------------------


async def _group(client, cards=None, speakers: int = 2) -> dict:
    cards = cards or [await client.create("/api/characters", json={"name": name}) for name in ("Aria", "Kael")]
    members = [{"character_card_id": card} for card in cards]
    return await client.post_json(
        "/api/conversations",
        json={
            "kind": "group",
            "title": "Doorway",
            "group_turn_mode": "director",
            "group_max_speakers": speakers,
            "members": members,
        },
    )


async def _group_scene(client, monkeypatch, **decision) -> tuple[dict, Gateway]:
    conv = await _group(client)
    await _configure(client)
    await _add_decision(client, **decision)
    return conv, Gateway(monkeypatch)


async def _exchange(llm_mock, conv: dict, *, plan=("aria — go", "kael — then you"), replies=("aria speaks", "kael speaks")):
    llm_mock.enqueue_director(_direct_scene(moods=[], speaking_plan=list(plan)))
    for reply in replies:
        llm_mock.enqueue_writer(reply)
    return await _drain(handle_turn(conv["id"], "I shove the door."))


async def test_a_group_exchange_evaluates_once_and_copies_onto_every_reply(client, db, llm_mock, monkeypatch):
    conv, gateway = await _group_scene(client, monkeypatch, cooldown_turns=2)
    events = await _exchange(llm_mock, conv)

    # One evaluation for the whole exchange.
    assert gateway.batches == [["outcome"]]
    assert len(_events(events, "decisions")) == 1

    replies = await _replies(conv["id"])
    assert len(replies) == 2
    occurrences = {_record(reply)["occurrence_id"] for reply in replies}
    draws = {_record(reply)["outcome"] for reply in replies}
    # The same occurrence on both, so each reply stays independently inspectable without the exchange having been judged twice.
    assert len(occurrences) == 1
    assert len(draws) == 1
    # And the cooldown advanced once for the exchange, not once per speaker.
    assert [reply["decision_cooldowns"] for reply in replies] == [{"outcome": 2}, {"outcome": 2}]


async def test_a_group_decision_reaches_every_speakers_writer(client, db, llm_mock, monkeypatch):
    conv, _ = await _group_scene(client, monkeypatch)
    await _exchange(llm_mock, conv)

    writer_tails = [_tail_text(call) for call in _captured(llm_mock, "writer")]
    assert len(writer_tails) == 2
    assert all("Doorway: Alric holds the doorway." in tail for tail in writer_tails)


async def test_a_group_template_needing_the_description_is_skipped(client, db, llm_mock, monkeypatch):
    conv, gateway = await _group_scene(client, monkeypatch, decision_state_template="About {{description}}: {{last_message}}")
    decisions = _event(await _exchange(llm_mock, conv, plan=["aria — go"], replies=["aria speaks"]), "decisions")
    assert gateway.batches == []
    assert decisions["evaluations"] == []
    assert decisions["skipped"][0]["reason"] == "unavailable_context"


async def test_a_later_speaker_regeneration_reuses_the_exchange_input(client, db, llm_mock, monkeypatch):
    conv, gateway = await _group_scene(client, monkeypatch, cooldown_turns=2)
    await _exchange(llm_mock, conv)
    later = await _last_assistant(conv["id"])
    original = _record(later)
    RAW_ANSWER_CACHE.clear()

    await _regenerate(llm_mock, conv["id"], later["id"], "kael — again", reply="kael again")
    regenerated = await _last_assistant(conv["id"])
    record = _record(regenerated)

    # The exchange's committed record, taken as is: no second call, no reroll,
    # and the cooldown is not charged to the exchange twice.
    assert len(gateway.batches) == 1
    assert record == original
    assert regenerated["decision_cooldowns"] == {"outcome": 2}


async def test_a_preset_round_trips_a_decision_like_any_other_fragment(client, db):
    await _add_decision(client, enabled=True)
    name = (await client.post_json("/api/backups/export", json={"domains": ["fragments"], "label": "shared"}))["name"]
    await client.delete("/api/interactive-fragments/outcome")

    assert (await client.post(f"/api/backups/{name}/apply")).status_code == 200

    imported = next(f for f in await client.get_json("/api/interactive-fragments") if f["id"] == "outcome")
    assert imported["decision_instructions"] == DEFINITION["decision_instructions"]
    assert imported["enabled"] == 1


# -- payload shape ------------------------------------------------------------


async def test_the_message_listing_does_not_carry_evaluation_records(client, db, llm_mock, monkeypatch):
    """A rendered state is up to 16 KiB and the Inspector fetches it separately.

    Shipping every record on every conversation open would put the whole diagnostic envelope -- rendered state, criteria and
    both authored outputs, per decision, per message -- on the wire for a panel most opens never open.
    """
    cid = await _solo_scene(client)
    Gateway(monkeypatch)
    await _turn(llm_mock, cid, "I shove the door.", director={"moods": []})

    listed = await client.get_json(f"/api/conversations/{cid}/messages")
    reply = next(message for message in reversed(listed) if message["role"] == "assistant")
    assert "decision_evaluations" not in reply

    # The Inspector's own route still carries them in full.
    log = await client.get_json(f"/api/conversations/{cid}/messages/{reply['id']}/director-log")
    assert log["decision_evaluations"]["evaluations"][0]["rendered_state"]


async def test_the_live_event_summarises_rather_than_streaming_every_record(client, db, llm_mock, monkeypatch):
    cid = await _solo_scene(client)
    Gateway(monkeypatch)
    published = _event(await _turn(llm_mock, cid, "I shove the door.", director={"moods": []}), "decisions")["evaluations"][0]
    assert published["outcome"] == "true"
    assert published["fragment_id"] == "outcome"
    # The progress indicator needs the outcome, not the classifier input.
    assert "rendered_state" not in published
    assert "outputs" not in published


# -- diagnostics for definitions that cannot run ------------------------------


async def test_an_unparseable_global_decision_is_recorded_as_skipped(client, db, llm_mock, monkeypatch):
    """A row that cannot be parsed is reported, not silently dropped.

    The authoring API rejects these on write, so the rows that reach here arrived another way -- a preset import, or a
    definition a later schema invalidated. Those are exactly the cases where an author needs to be told.
    """
    cid = await _solo_scene(client)
    await db.execute("UPDATE interactive_fragments SET decision_criteria = '{\"true\": \"only\"}' WHERE id = 'outcome'")
    await db.commit()
    gateway = Gateway(monkeypatch)

    published = _event(await _turn(llm_mock, cid, "one", director={"moods": []}), "decisions")
    assert gateway.batches == []
    assert published["evaluations"] == []
    assert published["skipped"][0] == {
        "fragment_id": "outcome",
        "fragment_label": "Outcome",
        "source": "global",
        "reason": "invalid_definition",
        "failed": 1,
    }


# -- cancellation -------------------------------------------------------------


@pytest.mark.parametrize("group", [False, True])
async def test_a_stop_during_the_decision_stage_ends_the_turn(client, db, llm_mock, monkeypatch, group):
    """Cancellation stops the turn (solo or group exchange); it is not a provider failure.

    `director_pass` already refuses to call once the token is set, so nothing was ever billed. A cancelled turn must not announce
    a directing phase (or, in a group, a speaking plan) it is not going to run.
    """
    cid = (await _group_scene(client, monkeypatch))[0]["id"] if group else await _solo_scene(client)
    gateway = Gateway(monkeypatch)
    token = llm_mock.abort_token

    async def _decide(self, state, questions, *, timeout=None, abort=None):  # noqa: ANN001
        gateway.batches.append([question.key for question in questions])
        token.abort()
        raise DecisionCancelled("stopped")

    monkeypatch.setattr(judge_module.DecisionClient, "decide", _decide)
    events = await _drain(handle_turn(cid, "I shove the door.", abort_token=token))

    assert gateway.batches == [["outcome"]]
    assert _captured(llm_mock, "director") == []
    assert _captured(llm_mock, "writer") == []
    assert [event["event"] for event in events if event["event"] != "user_message_created"] == ["step_start", "done"]
    assert _events(events, "step_start") == [{"step": "judge"}]
    # No reply was retained, so no decision cooldown was committed either.
    assert await _replies(cid) == []


# -- steered regeneration -----------------------------------------------------


async def test_a_steered_group_regeneration_reuses_the_exchange_input(client, db, llm_mock, monkeypatch):
    """Magic rewrite of an exchange's first speaker rewinds to the exchange's own input.

    Without the rewind the decision reads the replaced reply as ``{{last_assistant_message}}`` -- substituting the reply for the
    original exchange input. (A later speaker never asks at all; see the inheritance tests.)
    """
    conv, gateway = await _group_scene(client, monkeypatch)
    await _exchange(llm_mock, conv)
    first = (await _replies(conv["id"]))[0]
    RAW_ANSWER_CACHE.clear()

    await _regenerate(llm_mock, conv["id"], first["id"], "aria — again", reply="aria again", steer="slower, more reluctant")
    record = _record(await _last_assistant(conv["id"]))

    # The steering is part of the current request, so this is a new occurrence and a second call -- but it is asked about the
    # exchange's own input, with neither speaker's reply standing in for it.
    assert len(gateway.batches) == 2
    assert "aria speaks" not in gateway.states[-1]
    assert "kael speaks" not in gateway.states[-1]
    assert "I shove the door." in gateway.states[-1]
    assert "slower, more reluctant" in gateway.states[-1]
    assert record["answer_source"] == "live"


async def test_a_steered_solo_regeneration_reuses_the_turns_input(client, db, llm_mock, monkeypatch):
    """The solo form of the rewind: the replaced reply is not the previous reply,
    and the original request is not dropped in favour of the steering alone."""
    cid = await _solo_scene(client)
    gateway = Gateway(monkeypatch)

    await _turn(llm_mock, cid, "I shove the door.", director={"moods": []}, reply="the reply being replaced")
    target = await _last_assistant(cid)
    RAW_ANSWER_CACHE.clear()

    await _regenerate(llm_mock, cid, target["id"], reply="rewritten", steer="slower, more reluctant")
    record = _record(await _last_assistant(cid))

    assert len(gateway.batches) == 2
    assert "the reply being replaced" not in gateway.states[-1]
    assert "I shove the door." in gateway.states[-1]
    assert "slower, more reluctant" in gateway.states[-1]
    assert record["answer_source"] == "live"


async def _two_speaker_roll_exchange(client, llm_mock, monkeypatch, draws) -> tuple[dict, dict, dict, Gateway]:
    conv, gateway = await _group_scene(
        client, monkeypatch, decision_resolution="roll", decision_threshold=None, cooldown_turns=2
    )
    gateway.answers = {"outcome": 0.5}
    rolls = iter(draws)
    monkeypatch.setattr(judge_module, "draw_uniform", lambda: next(rolls))
    await _exchange(llm_mock, conv, replies=["aria: you get through", "kael speaks"])
    first, later = await _replies(conv["id"])
    RAW_ANSWER_CACHE.clear()
    return conv, first, later, gateway


async def test_a_later_speaker_regeneration_keeps_the_rolled_outcome_its_parent_wrote(client, db, llm_mock, monkeypatch):
    """Rerolling would put the other side of the odds under a reply already
    written to this one, on the same branch. The draw after 0.1 would flip it."""
    conv, first, later, gateway = await _two_speaker_roll_exchange(client, llm_mock, monkeypatch, (0.1, 0.9))

    events = await _regenerate(llm_mock, conv["id"], later["id"], "kael — again", reply="kael again")
    regenerated = (await dbmod.get_messages(conv["id"]))[-1]

    expected = _record(first)
    assert regenerated["parent_id"] == first["id"]
    assert _record(regenerated) == expected
    assert regenerated["decision_cooldowns"] == first["decision_cooldowns"]
    assert len(gateway.batches) == 1
    assert _event(events, "decisions")["inherited"] == 1
    assert expected["guidance"] in _tail_text(_captured(llm_mock, "writer")[-1])


async def test_a_later_speaker_regeneration_drops_a_decision_disabled_since(client, db, llm_mock, monkeypatch):
    conv, first, later, gateway = await _two_speaker_roll_exchange(client, llm_mock, monkeypatch, (0.1, 0.9))
    await client.put_checked("/api/interactive-fragments/outcome", json={"enabled": False})

    events = await _regenerate(llm_mock, conv["id"], later["id"], "kael — again", reply="kael again")
    regenerated = (await dbmod.get_messages(conv["id"]))[-1]

    assert _events(events, "decisions") == []
    assert regenerated["decision_evaluations"] == {}
    assert _record(first)["guidance"] not in _tail_text(_captured(llm_mock, "writer")[-1])


async def test_a_steered_later_speaker_keeps_its_exchanges_outcome(client, db, llm_mock, monkeypatch):
    conv, first, later, gateway = await _two_speaker_roll_exchange(client, llm_mock, monkeypatch, (0.1, 0.9))

    await _regenerate(llm_mock, conv["id"], later["id"], "kael — again", reply="kael again", steer="slower, more reluctant")
    regenerated = (await dbmod.get_messages(conv["id"]))[-1]

    assert len(gateway.batches) == 1
    assert regenerated["decision_evaluations"] == first["decision_evaluations"]


async def test_the_first_speaker_still_rerolls_on_regeneration(client, db, llm_mock, monkeypatch):
    """Nothing on the new branch was written to the old draw, so the dice roll again."""
    conv, first, _later, gateway = await _two_speaker_roll_exchange(client, llm_mock, monkeypatch, (0.1, 0.9))

    await _regenerate(llm_mock, conv["id"], first["id"], "aria — again", reply="aria again")
    record = _record((await dbmod.get_messages(conv["id"]))[-1])

    assert len(gateway.batches) == 1
    assert (record["answer_source"], record["draw"], record["outcome"]) == ("replay", 0.9, "false")


async def test_giving_the_floor_after_a_rest_judges_the_unanswered_message(client, db, llm_mock, monkeypatch):
    """Manual mode with nobody picked rests; the chip click that follows is a
    ``/speak`` with no message of its own, answering the one that rested."""
    conv, gateway = await _group_scene(client, monkeypatch)
    await client.put(f"/api/conversations/{conv['id']}", json={"group_turn_mode": "manual"})

    await _drain(handle_turn(conv["id"], "I shove the door."))
    assert gateway.batches == []  # the rest runs nothing

    member = (await dbmod.get_group_members(conv["id"]))[0]
    llm_mock.enqueue_director(_direct_scene(moods=[]))
    llm_mock.enqueue_writer("aria speaks")
    assert _event((await _drain(handle_speak(conv["id"], member["id"]))), "decisions")["evaluations"][0]["outcome"] == "true"
    assert gateway.states == ["Previous reply:\n\n\nCurrent request:\nI shove the door."]

    reply = await _last_assistant(conv["id"])
    RAW_ANSWER_CACHE.clear()
    await _regenerate(llm_mock, conv["id"], reply["id"], reply="aria again")
    record = _record((await dbmod.get_messages(conv["id"]))[-1])

    # The regeneration's parent is that message, so it reads the same input and replays.
    assert len(gateway.batches) == 1
    assert record["answer_source"] == "replay"


async def test_giving_the_floor_with_nothing_to_judge_is_a_routine_skip(client, db, llm_mock, monkeypatch):
    conv, gateway = await _group_scene(client, monkeypatch, decision_state_template="Current request:\n{{last_message}}")
    await _exchange(llm_mock, conv, plan=["aria — go"], replies=["aria speaks"])

    member = (await dbmod.get_group_members(conv["id"]))[1]
    llm_mock.enqueue_director(_direct_scene(moods=[]))
    llm_mock.enqueue_writer("kael speaks")
    skipped = _event(await _drain(handle_speak(conv["id"], member["id"])), "decisions")["skipped"][0]
    assert len(gateway.batches) == 1
    assert skipped["reason"] == "empty_input"
    assert "failed" not in skipped


async def test_a_card_decision_in_a_group_reads_its_own_character(client, db, llm_mock, monkeypatch):
    card_id = await _card_with_decision(
        client,
        decision_state_template="{{char}}: {{description}}\n\n{{last_message}}",
        decision_instructions="Does {{char}} hold the doorway?",
    )
    conv = await _group(client, [await client.create("/api/characters", json={"name": "Kael"}), card_id], speakers=1)
    await _configure(client)
    gateway = Gateway(monkeypatch, answers={"card_outcome": 0.9})
    assert _event((await _exchange(llm_mock, conv, plan=["kael — go"], replies=["kael speaks"])), "decisions")["skipped"] == []
    assert gateway.states[0].startswith("Alric: ")
    assert _record((await dbmod.get_messages(conv["id"]))[-1])["rendered_instructions"] == "Does Alric hold the doorway?"


# -- after the Director -------------------------------------------------------

# Last in the list, so it judges the whole plan.
_LAST = 1000

STRIKE = {
    **DEFINITION,
    "id": "strike",
    "label": "Strike",
    "description": "Whether the planned attack lands.",
    "injection_label": "Strike",
    "sort_order": _LAST,
    "decision_state_template": "Plan:\n{{scene_guidance}}",
    "decision_instructions": "Does the planned attack land?",
    "decision_criteria": {"true": "It lands.", "false": "It misses."},
    "decision_outputs": {"true": "The lunge lands.", "false": "Whatever the plan says, the lunge misses."},
}


async def _plan_scene(client, cid: str = "conv-plan", *, agent: bool = True) -> str:
    """A solo scene with the stock decision ahead of the Director, a field the Director plans in, and a decision after it."""
    cid = await _solo_scene(client, cid, agent=agent)
    await client.put("/api/interactive-fragments/outcome", json={"cooldown_turns": 2})
    await client.post_checked(
        "/api/interactive-fragments",
        json={"id": "plan", "label": "Plan", "description": "The move.", "field_type": "string", "injection_label": "Plan"},
    )
    await client.post_checked("/api/interactive-fragments", json={**STRIKE, "cooldown_turns": 3})
    return cid


async def test_an_after_director_decision_judges_the_plan_for_the_writer_only(client, db, llm_mock, monkeypatch):
    cid = await _plan_scene(client)
    gateway = Gateway(monkeypatch, answers={"outcome": 0.9, "strike": 0.1})

    events = await _turn(llm_mock, cid, "I shove the door.", director={"moods": [], "plan": "Kael lunges at Vira."})

    # Two passes: the request before the Director, then the Director's plan.
    assert gateway.batches == [["outcome"], ["strike"]]
    assert "Plan: Kael lunges at Vira." in gateway.states[1]
    assert STRIKE["decision_instructions"] in _tail_text(_captured(llm_mock, "director")[0])
    # The Director planned without the later outcome; the Writer gets both.
    assert "lunge misses" not in _tail_text(_captured(llm_mock, "director")[0])
    # The Writer reads each ruling at its place in the list: the opening one, the plan, then the closing one.
    assert (
        "**Scene Guidance**\n\nDoorway: Alric holds the doorway.\n\nPlan: Kael lunges at Vira.\n\n"
        "Strike: Whatever the plan says, the lunge misses."
    ) in _tail_text(_captured(llm_mock, "writer")[0])
    assert "Strike: Whatever the plan says" in _event(events, "director_done")["injection_block"]
    # The last announcement carries the whole turn.
    assert [row["fragment_id"] for row in _events(events, "decisions")[-1]["evaluations"]] == ["outcome", "strike"]

    reply = await _last_assistant(cid)
    assert [(row["fragment_id"], row["point"]) for row in reply["decision_evaluations"]["evaluations"]] == [
        ("outcome", "opening"),
        ("strike", "closing"),
    ]
    # Both passes advanced the same starting cooldowns.
    assert reply["decision_cooldowns"] == {"outcome": 2, "strike": 3}


async def test_an_after_director_decision_rests_and_skips_like_any_other(client, db, llm_mock, monkeypatch):
    cid = await _plan_scene(client)
    gateway = Gateway(monkeypatch, answers={"outcome": 0.9, "strike": 0.9})
    await _turn(llm_mock, cid, "one", director={"moods": [], "plan": "Kael lunges."})

    events = await _turn(llm_mock, cid, "two", director={"moods": [], "plan": "Kael lunges again."})

    # Both rest this turn, and their cooldowns age once, not once per pass.
    assert gateway.batches == [["outcome"], ["strike"]]
    assert {row["fragment_id"]: row["reason"] for row in _events(events, "decisions")[-1]["skipped"]} == {
        "outcome": "resting",
        "strike": "resting",
    }
    assert (await _last_assistant(cid))["decision_cooldowns"] == {"outcome": 1, "strike": 2}


async def test_an_after_director_decision_is_not_asked_while_the_director_is_off(client, db, llm_mock, monkeypatch):
    cid = await _plan_scene(client)
    await client.put("/api/settings", json={"enabled_tools": {"direct_scene": False}})
    gateway = Gateway(monkeypatch, answers={"outcome": 0.9, "strike": 0.9})

    events = await _turn(llm_mock, cid, "I shove the door.")

    assert gateway.batches == [["outcome"]]
    published = _events(events, "decisions")
    assert len(published) == 1
    assert published[0]["skipped"] == [
        {"fragment_id": "strike", "fragment_label": "Strike", "source": "global", "reason": "director_off"}
    ]


async def test_a_group_exchange_judges_the_shared_plan_once_for_every_speaker(client, db, llm_mock, monkeypatch):
    conv, gateway = await _group_scene(
        client,
        monkeypatch,
        sort_order=_LAST,
        decision_inject="writer",
        decision_state_template="Plan:\n{{scene_guidance}}\n\nRequest:\n{{last_message}}",
    )
    events = await _exchange(llm_mock, conv)

    assert gateway.batches == [["outcome"]]
    assert len(_events(events, "decisions")) == 1
    writer_tails = [_tail_text(call) for call in _captured(llm_mock, "writer")]
    assert len(writer_tails) == 2
    assert all("Doorway: Alric holds the doorway." in tail for tail in writer_tails)
    assert len({_record(reply)["occurrence_id"] for reply in await _replies(conv["id"])}) == 1


async def _state_value(client, cid: str, fid: str, heading: str, value: str, *, update: str, inject: str) -> None:
    await client.post_checked(
        "/api/interactive-fragments",
        json={
            "id": fid,
            "label": heading,
            "description": f"Track {heading}.",
            "field_type": "state",
            "state_mode": "value",
            "state_update": update,
            "state_inject": inject,
            "injection_label": heading,
        },
    )
    await client.post_checked(f"/api/conversations/{cid}/state", json={"fragment_id": fid, "op": "set", "text": value})


async def test_the_situations_state_is_the_turns_start_before_and_its_changes_after_the_director(
    client, db, llm_mock, monkeypatch
):
    cid = await _plan_scene(client)
    await dbmod.add_message(cid, "assistant", "Greeting.", 0, advance_leaf=True)
    # A tracker no pass is shown still reaches a Situation that asks for the state.
    await _state_value(client, cid, "kael_hp", "Kael HP", "3 of 10", update="manual", inject="off")
    await _state_value(client, cid, "vira_hp", "Vira HP", "10", update="before_writer", inject="writer")
    state_template = "State:\n{{state}}\n\nPlan:\n{{scene_guidance}}"
    await client.put_checked("/api/interactive-fragments/outcome", json={"decision_state_template": "State:\n{{state}}"})
    await client.put_checked("/api/interactive-fragments/strike", json={"decision_state_template": state_template})
    gateway = Gateway(monkeypatch, answers={"outcome": 0.9, "strike": 0.9})

    await _turn(llm_mock, cid, "I swing.", director={"moods": [], "plan": "Kael lunges.", "vira_hp": "7"})

    before, after = gateway.states
    assert "Kael HP: 3 of 10" in before and "Vira HP: 10" in before
    assert "Current State" not in before
    # After the Director, this turn's change shows as old -> new.
    assert "Kael HP: 3 of 10" in after and "Vira HP: 10 -> 7" in after


# -- between Director fragments -----------------------------------------------

LANDS = {
    **DEFINITION,
    "id": "lands",
    "label": "Lands",
    "injection_label": "Lunge lands?",
    "decision_inject": "director",
    "decision_state_template": "Request:\n{{last_message}}\n\nPlan:\n{{scene_guidance}}",
    "decision_instructions": "Does the planned attack land?",
    "decision_criteria": {"true": "It lands.", "false": "It misses."},
    "decision_outputs": {"true": "The lunge lands.", "false": "The lunge misses."},
}


def _field(fid: str, label: str, order: int, **extra) -> dict:
    return {"id": fid, "label": label, "description": f"The {fid}.", "field_type": "string", "injection_label": label,
            "sort_order": order, **extra}  # fmt: skip


async def _between_scene(client, *, per_fragment: bool, required: bool = False) -> str:
    """The stock decision ahead of the Director, then Attack, a decision ruling on it, then Consequence."""
    cid = await _solo_scene(client)
    for row in await client.get_json("/api/interactive-fragments"):
        if row["field_type"] in ("string", "array"):
            await client.put_checked(f"/api/interactive-fragments/{row['id']}", json={"enabled": False})
    await client.post_checked("/api/interactive-fragments", json=_field("attack", "Attack", 100))
    await client.post_checked("/api/interactive-fragments", json={**LANDS, "sort_order": 101})
    await client.post_checked("/api/interactive-fragments", json=_field("consequence", "Consequence", 102, required=required))
    await client.put("/api/settings", json={"director_individual_fragments": per_fragment})
    return cid


def _fenced(call: dict) -> str:
    """The ``___`` sections ahead of a Director step's instruction."""
    return _tail_text(call).split(DIRECTOR_PREAMBLE)[0]


async def test_a_decision_between_director_fragments_rules_on_the_plan_so_far(client, db, llm_mock, monkeypatch):
    cid = await _between_scene(client, per_fragment=True)
    gateway = Gateway(monkeypatch, answers={"outcome": 0.9, "lands": 0.1})
    llm_mock.enqueue_director(_direct_scene(attack="a lunge for the throat"))
    llm_mock.enqueue_director(_direct_scene(consequence="Vira staggers back"))
    llm_mock.enqueue_director(_direct_scene(moods=[]))
    llm_mock.enqueue_writer("ok")

    events = await _drain(handle_turn(cid, "I lunge."))

    # The opening point, then the one after Attack, which reads only what was decided above it.
    assert gateway.batches == [["outcome"], ["lands"]]
    # The status returns to the Director once the point between its steps is done.
    assert [step["step"] for step in _events(events, "step_start")][:3] == ["judge", "judge", "director"]
    assert "Attack: a lunge for the throat" in gateway.states[1]
    assert "Vira staggers" not in gateway.states[1]
    attack, consequence, moods = _captured(llm_mock, "director")
    # The step ahead of the point knows what the Judge asks next; the later ones get its answer instead.
    assert (
        "Fill the requested fields without answering or assuming answers to these questions:\n"
        f"- {LANDS['decision_instructions']}\n"
    ) in _tail_text(attack)
    assert LANDS["decision_instructions"] not in _tail_text(consequence) + _tail_text(moods)
    # The ruling reaches the steps after it, never the one it judged.
    assert "The lunge misses." not in _tail_text(attack)
    assert "The lunge misses." in _tail_text(consequence) and "The lunge misses." in _tail_text(moods)
    # The opening outcome heads every step's decided list, ahead of the plan below it.
    assert all("Alric holds the doorway." not in _fenced(step) for step in (attack, consequence, moods))
    assert "- Decision (Doorway): Alric holds the doorway.\n- Attack: a lunge" in _tail_text(consequence)
    # A Director-only ruling does not reach the Writer.
    assert "The lunge misses." not in _tail_text(_captured(llm_mock, "writer")[0])
    assert "Consequence: Vira staggers back" in _event(events, "director_done")["injection_block"]

    records = (await _last_assistant(cid))["decision_evaluations"]["evaluations"]
    assert [(row["fragment_id"], row["point"], row.get("point_label")) for row in records] == [
        ("outcome", "opening", None),
        ("lands", "attack", "Attack"),
    ]


def _direct_scene_blob(call: dict) -> str:
    return json.dumps(next(tool for tool in call["tools"] if tool["function"]["name"] == "direct_scene"), sort_keys=True)


async def test_a_combined_director_splits_around_a_decision_and_keeps_its_blob(client, db, llm_mock, monkeypatch):
    cid = await _between_scene(client, per_fragment=False, required=True)
    await client.put_checked("/api/interactive-fragments/lands", json={"cooldown_turns": 1})
    Gateway(monkeypatch, answers={"outcome": 0.9, "lands": 0.1})
    llm_mock.enqueue_director(_direct_scene(attack="a lunge"))
    llm_mock.enqueue_director(_direct_scene(moods=[], consequence="Vira staggers"))
    llm_mock.enqueue_writer("ok")
    await _drain(handle_turn(cid, "I lunge."))

    first, second = _captured(llm_mock, "director")
    assert LANDS["decision_instructions"] in _tail_text(first)
    assert LANDS["decision_instructions"] not in _tail_text(second)
    # Each segment's schema holds only its own fields, with their requiredness; the blob requires nothing.
    assert set(first["params"]["json_schema"]["properties"]) == {"attack"}
    assert set(second["params"]["json_schema"]["properties"]) == {"consequence", "moods"}
    assert second["params"]["json_schema"]["required"] == ["consequence"]
    assert json.loads(_direct_scene_blob(first))["function"]["parameters"]["required"] == []
    assert "The lunge misses." in _tail_text(second)

    # A resting decision neither splits the call nor advertises a Question.
    await _turn(llm_mock, cid, "I pause.", director={"moods": [], "attack": "wait", "consequence": "none"})
    (resting,) = _captured(llm_mock, "director")[2:]
    assert LANDS["decision_instructions"] not in _tail_text(resting)
    assert _direct_scene_blob(resting) == _direct_scene_blob(first)

    # Switching the decision off rejoins the call, and leaves the shared blob alone.
    await client.put_checked("/api/interactive-fragments/lands", json={"enabled": False})
    llm_mock.enqueue_director(_direct_scene(moods=[], attack="a feint", consequence="none"))
    llm_mock.enqueue_writer("ok")
    start = len(_captured(llm_mock, "director"))
    await _drain(handle_turn(cid, "Again."))

    (joined,) = _captured(llm_mock, "director")[start:]
    assert set(joined["params"]["json_schema"]["properties"]) == {"attack", "consequence", "moods"}
    assert _direct_scene_blob(joined) == _direct_scene_blob(first)


async def test_one_value_state_rides_the_last_director_step(client, db, llm_mock, monkeypatch):
    cid = await _between_scene(client, per_fragment=True)
    await dbmod.add_message(cid, "assistant", "Greeting.", 0, advance_leaf=True)
    await _state_value(client, cid, "vira_hp", "Vira HP", "10", update="before_writer", inject="writer")
    await client.post_checked("/api/interactive-fragments", json={**STRIKE, "decision_instructions": "Is the battle over?"})
    Gateway(monkeypatch, answers={"outcome": 0.9, "lands": 0.1, "strike": 0.9})
    llm_mock.enqueue_director(_direct_scene(attack="a lunge"))
    llm_mock.enqueue_director(_direct_scene(consequence="Vira staggers"))
    llm_mock.enqueue_director(_direct_scene(moods=[], vira_hp="7"))
    llm_mock.enqueue_writer("ok")

    events = await _drain(handle_turn(cid, "I lunge."))

    # No step of its own: the moods step fills it, with the ruling in view.
    steps = _captured(llm_mock, "director")
    assert len(steps) == 3
    assert all("- Is the battle over?\n" in _tail_text(step) for step in steps)
    assert set(steps[-1]["params"]["json_schema"]["properties"]) == {"moods", "vira_hp"}
    assert "The lunge misses." in _tail_text(steps[-1])
    changes = _events(events, "state")[-1]["changes"]
    assert [(change["fragment_id"], change["text"]) for change in changes] == [("vira_hp", "7")]


async def test_a_middle_ruling_settled_at_opening_only_reaches_the_next_segment(client, db, llm_mock, monkeypatch):
    cid = await _between_scene(client, per_fragment=False, required=True)
    # Both questions share one Judge request, but only one ruling sits above Attack.
    await client.put_checked(
        "/api/interactive-fragments/lands",
        json={
            "decision_state_template": DEFINITION["decision_state_template"],
            "decision_inject": "both",
            "decision_outputs": {"true": "", "false": "The lunge misses."},
        },
    )
    gateway = Gateway(monkeypatch, answers={"outcome": 0.9, "lands": 0.1})
    llm_mock.enqueue_director(_direct_scene(attack="a lunge"))
    await _turn(llm_mock, cid, "I lunge.", director={"moods": [], "consequence": "Vira staggers"})

    assert gateway.batches == [["outcome", "lands"]]
    attack, consequence = _captured(llm_mock, "director")
    assert LANDS["decision_instructions"] in _tail_text(attack)
    assert "The lunge misses." not in _tail_text(attack)
    assert "The lunge misses." in _tail_text(consequence)
    assert json.loads(_direct_scene_blob(attack))["function"]["parameters"]["required"] == []
    assert "Attack: a lunge\n\nLunge lands?: The lunge misses.\n\nConsequence: Vira staggers" in _tail_text(
        _captured(llm_mock, "writer")[0]
    )

    # An empty ruling at the same place buys no extra Director call.
    gateway.answers["lands"] = 0.9
    await _turn(llm_mock, cid, "I pause.", director={"attack": "wait", "consequence": "silence"})
    (joined,) = _captured(llm_mock, "director")[2:]
    assert LANDS["decision_instructions"] in _tail_text(joined)
    assert _direct_scene_blob(joined) == _direct_scene_blob(attack)


async def test_a_writer_only_wait_reads_its_slice_of_a_combined_call(client, db, llm_mock, monkeypatch):
    cid = await _between_scene(client, per_fragment=False)
    await client.put_checked("/api/interactive-fragments/lands", json={"decision_inject": "writer"})
    gateway = Gateway(monkeypatch, answers={"outcome": 0.9, "lands": 0.1})
    events = await _turn(
        llm_mock, cid, "I lunge.", director={"attack": "{{random::thrust::feint}}", "consequence": "Vira staggers"}
    )

    (call,) = _captured(llm_mock, "director")
    assert f"- {LANDS['decision_instructions']}\n" in _tail_text(call)
    assert "The lunge misses." not in _tail_text(call)
    assert gateway.batches == [["outcome"], ["lands"]]
    attack = _event(events, "director_done")["extra_fields"]["attack"]
    assert attack in ("thrust", "feint")
    assert gateway.states[-1].endswith(f"Doorway: Alric holds the doorway.\n\nAttack: {attack}")
    assert f"Attack: {attack}\n\nLunge lands?: The lunge misses.\n\nConsequence: Vira staggers" in _tail_text(
        _captured(llm_mock, "writer")[0]
    )


async def test_the_director_below_a_writer_only_decision_keeps_its_question_not_its_answer(client, db, llm_mock, monkeypatch):
    cid = await _between_scene(client, per_fragment=True)
    await client.put_checked("/api/interactive-fragments/lands", json={"decision_inject": "writer"})
    Gateway(monkeypatch, answers={"outcome": 0.9, "lands": 0.1})
    llm_mock.enqueue_director(_direct_scene(attack="a lunge"))
    llm_mock.enqueue_director(_direct_scene(consequence="Vira staggers"))
    llm_mock.enqueue_director(_direct_scene(moods=[]))
    llm_mock.enqueue_writer("ok")

    await _drain(handle_turn(cid, "I lunge."))

    question = f"- {LANDS['decision_instructions']}\n"
    for step in _captured(llm_mock, "director"):
        assert question in _tail_text(step)
        assert "The lunge misses." not in _tail_text(step)
    assert "The lunge misses." in _tail_text(_captured(llm_mock, "writer")[0])


async def test_a_decision_reading_an_empty_plan_is_skipped_without_asking(client, db, llm_mock, monkeypatch):
    cid = await _between_scene(client, per_fragment=True)
    gateway = Gateway(monkeypatch, answers={"outcome": 0.9, "lands": 0.1})
    llm_mock.enqueue_director(_direct_scene())
    llm_mock.enqueue_director(_direct_scene(consequence="Vira staggers"))
    llm_mock.enqueue_director(_direct_scene(moods=[]))
    llm_mock.enqueue_writer("ok")

    events = await _drain(handle_turn(cid, "I lunge."))

    assert gateway.batches == [["outcome"]]
    assert {row["fragment_id"]: row["reason"] for row in _events(events, "decisions")[-1]["skipped"]} == {"lands": "no_plan"}


async def test_card_and_global_rulings_keep_run_order_on_a_group_turn_and_its_replay(client, db, llm_mock, monkeypatch):
    card_rows = [{**DEFINITION, "id": "card_open"}, _field("card_field", "Card field", 1)]
    aria = await client.create(
        "/api/characters", json={"name": "Aria", "extensions": {"orb": {"fragments": {"interactive": card_rows}}}}
    )
    kael = await client.create("/api/characters", json={"name": "Kael"})
    conv = await _group(client, cards=[aria, kael])
    await _configure(client)
    for row in (
        _field("attack", "Attack", 100),
        {**LANDS, "decision_inject": "both", "sort_order": 101},
        {
            **DEFINITION,
            "id": "retreat",
            "sort_order": 102,
            "decision_instructions": "Does {{char}} retreat?",
            "decision_outputs": {"true": "Stand back.", "false": ""},
        },
        _field("consequence", "Consequence", 103),
        {**STRIKE, "decision_instructions": "Is the battle over?"},
        {**_field("threads", "Threads", 1001), "field_type": "state", "state_mode": "entries", "state_update": "before_writer"},
    ):
        await client.post_checked("/api/interactive-fragments", json=row)
    gateway = Gateway(monkeypatch, answers={"card_open": 0.9, "lands": 0.1, "retreat": 0.9, "strike": 0.9})

    def queue_plan():
        llm_mock.enqueue_director(_direct_scene(attack="a lunge"))
        llm_mock.enqueue_director(
            _direct_scene(consequence="Vira ducks", card_field="shield raised", speaking_plan=["aria — go", "kael — go"])
        )
        llm_mock.enqueue_state([])

    queue_plan()
    llm_mock.enqueue_writer("first")
    llm_mock.enqueue_writer("second")
    await _drain(handle_turn(conv["id"], "I swing."))
    later = await _last_assistant(conv["id"])
    records = {row["fragment_id"]: row for row in later["decision_evaluations"]["evaluations"]}
    question = records["retreat"]["rendered_instructions"]
    requests = list(gateway.batches)

    # Change the source Question so the replay can only pass by reading the committed one.
    await client.put_checked("/api/interactive-fragments/retreat", json={"decision_instructions": "A different question?"})
    RAW_ANSWER_CACHE.clear()
    queue_plan()
    llm_mock.enqueue_writer("again")
    await _drain(handle_regenerate(conv["id"], later["id"]))

    assert gateway.batches == requests
    first, second, replay_first, replay_second = map(_tail_text, _captured(llm_mock, "director"))
    for above, below in ((first, second), (replay_first, replay_second)):
        assert question in above and LANDS["decision_instructions"] in above
        assert "Is the battle over?" in above and "Is the battle over?" in below
        assert "Stand back." not in above and "The lunge misses." not in above
        assert below.index("The lunge misses.") < below.index("Stand back.")
    parts = [
        "Alric holds the doorway.",
        "Attack: a lunge",
        "The lunge misses.",
        "Stand back.",
        "Consequence: Vira ducks",
        "shield raised",
    ]
    for tail in [
        gateway.states[-1],
        *map(_tail_text, _captured(llm_mock, "state")),
        *map(_tail_text, _captured(llm_mock, "writer")),
    ]:
        positions = [tail.index(part) for part in parts]
        assert positions == sorted(positions)
    for state in _captured(llm_mock, "state"):
        assert "Is the battle over?" in _tail_text(state) and "The lunge lands." not in _tail_text(state)
    for writer in _captured(llm_mock, "writer"):
        assert _tail_text(writer).index("shield raised") < _tail_text(writer).index("The lunge lands.")
