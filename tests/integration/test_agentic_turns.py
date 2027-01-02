"""Agentic fragments in a turn: when their runs happen, what reaches the prompts and the log, and how Stop and Skip end them."""

import asyncio
import json
import sqlite3
import sys
from contextlib import closing
from pathlib import Path

import httpx
import pytest

import backend.database as dbmod
from backend.api import deps
from backend.core import answer_text, parse_agentic_fragment, text_hash
from backend.features.assistant.tools import web
from backend.features.backups import engine as backups
from backend.inference import AbortToken, LLMClient, gpu_swap
from backend.inference.ledger import LEDGER
from backend.pipeline import entrypoints, handle_regenerate, handle_speak, handle_super_regenerate, handle_turn, lookups
from tests.integration.test_agentic_fragments import MEMORY, URL
from tests.integration.test_agentic_runs import _chat, _reply, _script
from tests.integration.test_endpoint_transport_passes import _anthropic_text, _openai_tool, _Response
from tests.integration.test_group_chats import _card, _chain, _direct_scene, _group

FACT = "The brass key lies under the {{user}} stone."
SHOWN = "The brass key lies under the { {user} } stone."


class _Model:
    """The model the lookups ask, apart from the turn's own: each call waits for ``release``, then gives the next of ``script``, or
    reports *fact* from its first source, or nothing. ``active`` counts the calls under way."""

    def __init__(self, monkeypatch, *, held: bool = False, fact: str = FACT, error: Exception | None = None) -> None:
        self.requests: list[str] = []
        self.reached, self.release = asyncio.Event(), asyncio.Event()
        self.active = self.most = 0
        self.fact = fact
        self.script: list[dict] = []
        if not held:
            self.release.set()
        model = self

        class Client(LLMClient):
            async def complete(self, **kwargs):
                request = kwargs["messages"][1]["content"]
                model.requests.append(request)
                model.active += 1
                model.most = max(model.most, model.active)
                model.reached.set()
                try:
                    # Like the real client, a call ends with the step open on its token when it began.
                    signal = self.abort_token.cut_signal()
                    waits = [asyncio.ensure_future(event.wait()) for event in (model.release, signal)]
                    await asyncio.wait(waits, return_when=asyncio.FIRST_COMPLETED)
                    for wait in waits:
                        wait.cancel()
                    if signal.is_set():
                        return
                    if error is not None:
                        raise error
                    if model.script:
                        yield {"type": "done", "message": model.script.pop(0), "usage": None}
                        return
                    rows = json.loads(request.rsplit("\n", 1)[-1]) if model.fact and "already searched" in request else []
                    found = (
                        {"hand_over": True, "text": model.fact, "messages": [rows[0]["id"]]} if rows else {"hand_over": False}
                    )
                    yield {"type": "done", "message": _reply(("finish", found)), "usage": None}
                finally:
                    model.active -= 1

        monkeypatch.setattr(
            lookups,
            "client_from_settings",
            lambda settings, abort_token: Client("http://127.0.0.1:9/v1", abort_token=abort_token),
        )


async def _added(client, **changes) -> str:
    return (await client.post_json(URL, json={**MEMORY, **changes}))["id"]


async def _home(client, *, agent: bool = True) -> tuple[str, str]:
    """A chat with Mira whose first message shares words with another of her chats."""
    await client.put_checked("/api/settings", json={"enable_agent": agent, "enabled_tools": {"direct_scene": True}})
    card = await _card(client, "Mira")
    other = await client.create("/api/conversations", json={"character_card_id": card, "title": "The quarry"})
    await _chain(other, [("user", "I bury the brass key by the mill.", None), ("assistant", "Mira marks the stone.", None)])
    return await client.create("/api/conversations", json={"character_card_id": card}), other


async def _run(events) -> list[dict]:
    return [event async for event in events]


def _data(events, name: str) -> list[dict]:
    return [event["data"] for event in events if event["event"] == name]


def _requests(llm_mock, name: str, start: int = 0) -> list[str]:
    return [json.dumps(call["messages"], ensure_ascii=False) for call in llm_mock.captured[start:] if call["pass"] == name]


async def _last_reply(cid: str) -> dict:
    return [message for message in await dbmod.get_messages(cid) if message["role"] == "assistant"][-1]


async def test_a_lookup_runs_beside_the_director_and_its_answer_is_reused_and_kept_out_of_exports(
    client, llm_mock, db_path, monkeypatch
):
    model = _Model(monkeypatch, held=True)
    await _added(client, cooldown_turns=1)
    cid, other = await _home(client)
    token = llm_mock.abort_token = AbortToken()
    director = llm_mock.gate("director")
    llm_mock.enqueue_writer("She digs.")

    turn = asyncio.ensure_future(_run(handle_turn(cid, "Where is the brass key?", abort_token=token)))
    await asyncio.wait_for(asyncio.gather(director.reached.wait(), model.reached.wait()), 5)
    # Skipping the Director leaves the lookup beside it alone; the turn then waits for it, and that wait is a step of its own.
    assert token.skip(token.skip_targets()[0]["id"])
    director.release.set()
    while not (targets := token.skip_targets()) or targets[0]["step"] != "agentic":
        await asyncio.sleep(0.001)
    assert model.active == 1 and not _requests(llm_mock, "writer")
    model.release.set()
    events = await asyncio.wait_for(turn, 5)
    assert not _data(events, "error") and not _data(events, "warning")

    # The Answer is named for what it is, stands in the Writer's trailing request only, and no macro in it is resolved.
    [writer] = [call for call in llm_mock.captured if call["pass"] == "writer"]
    *cached, trailing = [json.dumps(message, ensure_ascii=False) for message in writer["messages"]]
    answer = f"From another chat, which may not have happened in this one (“The quarry” with Mira).\n{SHOWN}"
    assert json.dumps(f"From earlier chats: {answer}", ensure_ascii=False)[1:-1] in trailing
    assert "brass key lies" not in "".join(cached)
    assert not [request for request in _requests(llm_mock, "director") if "brass key lies" in request]
    [run] = _data(events, "agentic")[-1]["runs"]
    assert (run["status"], run["reused"]) == ("found", False)
    reply = await _last_reply(cid)
    assert reply["fragment_cooldowns"]["memory"] == 1

    # The same message again, steered or not: the same Answer with no model call.
    for handler in (handle_regenerate, handle_super_regenerate):
        start = len(llm_mock.captured)
        llm_mock.enqueue_writer("She digs again.")
        events = await _run(handler(cid, reply["id"]))
        assert _data(events, "agentic")[-1]["runs"] == [{**run, "reused": True}]
        [request] = _requests(llm_mock, "writer", start)
        assert json.dumps(answer, ensure_ascii=False)[1:-1] in request
    copy = (await client.post_json(f"/api/conversations/{cid}/checkpoint", json={}))["id"]
    llm_mock.enqueue_writer("She digs in the copy.")
    events = await _run(handle_regenerate(copy, (await _last_reply(copy))["id"]))
    assert _data(events, "agentic")[-1]["runs"] == [{**run, "reused": True}] and len(model.requests) == 1
    # It rests on the next turn, as it found something on this one.
    llm_mock.enqueue_writer("Later.")
    events = await _run(handle_turn(cid, "And the brass key now?"))
    assert [skip["reason"] for skip in _data(events, "agentic")[-1]["skipped"]] == ["resting"]

    # The log names the run; the Inspector reads its text from this machine's runs, and an export has neither.
    for chat in (cid, copy):
        first = [message for message in await dbmod.get_messages(chat) if message["role"] == "assistant"][0]
        log = await client.get_json(f"/api/conversations/{chat}/messages/{first['id']}/director-log")
        assert answer in log["injection_block"] and log["agentic"]["runs"][0]["run_id"] == run["run_id"]
    await dbmod.delete_conversation(other)
    export = {"domains": list(backups.ALL_DOMAINS), "profiles": {}, "strip_keys": False}
    name = (await client.post_json("/api/backups/export", json=export))["name"]
    exported = Path(backups.library_path(name)).read_bytes()
    assert b"brass key now" in exported and b"brass key lies" not in exported
    # Clearing old logs takes a run's steps, never its Answer.
    assert await dbmod.wipe_logs_older_than(None)
    with closing(sqlite3.connect(db_path)) as conn:
        assert set(conn.execute("SELECT answer, trace FROM agentic_runs")) == {(FACT, "{}")}


async def test_an_answer_is_reused_and_remembered_only_while_its_messages_stand(client, llm_mock, monkeypatch):
    model = _Model(monkeypatch)
    await _added(client, agentic={**MEMORY["agentic"], "situation": "{{recent_history}}"})
    cid, other = await _home(client)
    [buried, _] = await dbmod.get_messages(other)

    async def writes(events) -> str:
        """Run a turn and return its Writer request."""
        start = len(llm_mock.captured)
        llm_mock.enqueue_writer("She digs.")
        assert not _data(await _run(events), "error")
        return _requests(llm_mock, "writer", start)[0]

    assert "brass key lies" in await writes(handle_turn(cid, "Where is the brass key?"))
    reply = (await _last_reply(cid))["id"]
    await writes(handle_regenerate(cid, reply))
    assert len(model.requests) == 1
    # The user's own message decides what is searched for, whether or not the Situation shows it.
    [asked, *_] = await dbmod.get_messages(cid)
    assert await dbmod.save_message_edit(asked, "Where is the brass key now?")
    await writes(handle_regenerate(cid, reply))
    assert len(model.requests) == 2
    await writes(handle_turn(cid, "Tell me of the mill."))
    assert "For message #1: The brass key lies" in model.requests[2]

    # Edited, then gone: the old Answer is neither reused nor handed to the next run.
    reply = (await _last_reply(cid))["id"]
    model.fact = "A spoon lies there."
    assert await dbmod.save_message_edit(buried, "I bury the silver spoon by the mill.")
    request = await writes(handle_regenerate(cid, reply))
    assert "brass key lies" not in request + model.requests[3] and "A spoon lies there." in request
    await writes(handle_regenerate(cid, reply))
    assert len(model.requests) == 4
    # Off the branch the other chat keeps.
    leaf = (await dbmod.get_messages(other))[-1]["id"]
    await dbmod.add_message(other, "user", "Another way.", 0, parent_id=None, advance_leaf=True)
    assert "A spoon lies there." not in await writes(handle_regenerate(cid, reply)) and len(model.requests) == 5
    await dbmod.set_active_leaf(other, leaf)
    # A setting that changes how it works asks anew.
    await client.put_checked(f"{URL}/memory", json={"agentic": {"think": True}})
    assert "A spoon lies there." in await writes(handle_regenerate(cid, reply))
    await dbmod.delete_conversation(other)
    assert "A spoon lies there." not in await writes(handle_regenerate(cid, reply)) and len(model.requests) == 7


async def test_a_regenerate_reuses_a_run_until_its_fragment_changes_and_the_inspector_shows_it(client, llm_mock, monkeypatch):
    model = _Model(monkeypatch)
    await _added(client)
    cid, other = await _home(client)
    # A chat played only as another persona is left out of the search before the model.
    alex = await client.post_json("/api/user-personas", json={"name": "Alex"})
    chat = await dbmod.get_conversation(other)
    assert chat is not None
    await _chat(client, chat["character_card_id"], "Alex took the brass key.", persona=alex)
    llm_mock.enqueue_writer("She digs.")
    await _run(handle_turn(cid, "Where is the brass key?"))
    reply = (await _last_reply(cid))["id"]
    model.fact = "The key is gone."
    for change, asked, fact in (({}, 1, FACT), ({"think": True}, 2, "The key is gone."), ({}, 2, "The key is gone.")):
        if change:
            await client.put_checked(f"{URL}/memory", json={"agentic": change})
        llm_mock.enqueue_writer("She digs again.")
        response = await client.post_checked(f"/api/conversations/{cid}/messages/{reply}/regenerate", json={})
        assert "event: error" not in response.text and len(model.requests) == asked
        log = await client.get_json(f"/api/conversations/{cid}/messages/{(await _last_reply(cid))['id']}/director-log")
        [run] = log["agentic"]["runs"]
        assert (run["reused"], run["answer"], run["sources"][0]["chat"]) == (not change, fact, "The quarry")
        assert [step["tool"] for step in run["trace"]["steps"]] == ["search_messages", "finish"]
        assert "Alex took" not in model.requests[-1]


async def test_a_web_lookup_needs_a_search_server_and_never_sends_the_message_itself(client, llm_mock, monkeypatch):
    url, asked = "https://wiki.example/keep", []

    async def results(base, query):
        asked.append((base, query))
        bad = [{"title": "Bad", "url": address} for address in ("http://[bad", "ftp://wiki.example/keep", "https://")]
        return [*bad, {"title": "The Keep", "url": url, "content": "A castle."}]

    async def fetch(address):
        return "The Keep", "The keep has four towers."

    monkeypatch.setattr(web, "_search", results)
    monkeypatch.setattr(web, "_fetch", fetch)
    monkeypatch.setattr(
        lookups,
        "client_from_settings",
        lambda settings, abort_token: LLMClient("http://127.0.0.1:9/v1", abort_token=abort_token),
    )
    sent = _script(
        monkeypatch,
        _reply(("search_web", {"query": "keep towers"})),
        _reply(("read_web_page", {"url": url})),
        _reply(("finish", {"hand_over": True, "text": "It has four towers.", "pages": [url]})),
    )
    await _added(client, agentic={"tools": ["web"]})
    cid, _ = await _home(client)
    llm_mock.enqueue_writer("A reply.")
    events = await _run(handle_turn(cid, "We ride to the keep."))
    assert [skip["reason"] for skip in _data(events, "agentic")[-1]["skipped"]] == ["no_search_server"] and not sent

    await client.put_checked("/api/settings", json={"searxng_url": "http://searx.local"})
    llm_mock.enqueue_writer("Four towers rise.")
    events = await _run(handle_turn(cid, "I count the towers of the keep."))
    [run] = _data(events, "agentic")[-1]["runs"]
    assert run["status"] == "found" and run["sources"] == [{"kind": "page", "url": url, "title": "The Keep"}]
    assert "It has four towers." in _requests(llm_mock, "writer")[-1]
    # Only the words the model chose left the machine, and it had no tool for the chats.
    assert asked == [("http://searx.local", "keep towers")]
    assert {tool["function"]["name"] for tool in sent[0]["tools"]} == {"finish", "search_web", "read_web_page"}
    # No page, no source; and an address saved as one all the same is named as it is.
    assert "http://[bad" not in sent[1]["messages"][-1]["content"] and '"url": "ftp' not in sent[1]["messages"][-1]["content"]
    assert "Bad (http://[bad)" in answer_text("x", [{"kind": "page", "url": "http://[bad", "title": "Bad"}])


async def test_what_goes_wrong_with_a_finished_run_is_the_runs_own_failure(client, llm_mock, monkeypatch):
    _Model(monkeypatch)
    await _added(client)
    cid, _ = await _home(client)

    def broken(text, sources):
        raise ValueError("no such page")

    monkeypatch.setattr(lookups, "answer_text", broken)
    llm_mock.enqueue_writer("A reply.")
    events = await _run(handle_turn(cid, "Where is the brass key?"))
    assert not _data(events, "error") and [run["status"] for run in _data(events, "agentic")[-1]["runs"]] == ["failed"]
    assert (await _last_reply(cid))["content"] == "A reply."


async def test_a_checkpoint_names_its_own_messages_as_an_answers_sources(client):
    source, other = [await client.create("/api/conversations", json={"title": title}) for title in ("Here", "There")]
    [first, anchor] = await _chain(source, [("user", "One.", None), ("assistant", "Two.", None)])
    [elsewhere] = await _chain(other, [("user", "Three.", None)])
    own = {"kind": "message", "conversation_id": source, "message_id": first, "number": 1, "text_hash": text_hash("One.")}
    foreign = {**own, "conversation_id": other, "message_id": elsewhere, "chat": "There", "text_hash": text_hash("Three.")}
    run = {"id": "r", "fragment_key": "memory", "input_digest": "d", "status": "found", "answer": "A.", "trace": {}}
    times = {"created_at": "2027-01-01", "finished_at": "2027-01-01"}
    await dbmod.save_agentic_run(
        {**run, **times, "conversation_id": source, "anchor_message_id": anchor, "sources": [own, foreign]}
    )
    copy = (await client.post_json(f"/api/conversations/{source}/checkpoint", json={}))["id"]
    [copied_first, copied_anchor] = [message["id"] for message in await dbmod.get_messages(copy)]
    copied = await dbmod.find_agentic_run(copy, "memory", copied_anchor, "d")
    assert copied is not None
    assert copied["sources"] == [{**own, "conversation_id": copy, "message_id": copied_first}, foreign]


async def test_a_group_looks_up_once_an_exchange_for_every_speaker_and_remembers_its_answers(client, llm_mock, monkeypatch):
    model = _Model(monkeypatch)
    llm_mock.slots = 1
    await _added(client, agentic={**MEMORY["agentic"], "inject": "both", "situation": "{{recent_history}}"})
    conv, members = await _group(client, "Aria", "Kael")
    await client.put_checked("/api/settings", json={"enable_agent": True, "enabled_tools": {"direct_scene": True}})
    cid = conv["id"]
    other = await client.create("/api/conversations", json={"character_card_id": members[1]["character_card_id"]})
    await _chain(other, [("user", "Kael and I bury the brass key.", None)])
    await _chain(cid, [("user", "We made camp.", None), ("assistant", "So we did.", members[0]["id"])])

    async def exchange(message: str) -> list[dict]:
        llm_mock.enqueue_director(_direct_scene(moods=[], speaking_plan=["aria — Dig", "kael — Watch"]))
        llm_mock.enqueue_writer("Aria digs.")
        llm_mock.enqueue_writer("Kael watches.")
        return await _run(handle_turn(cid, message))

    events = await exchange("Where is the brass key?")
    assert not _data(events, "error") and len(model.requests) == 1
    for name, count in (("director", 1), ("writer", 2)):
        requests = _requests(llm_mock, name)
        assert len(requests) == count and all("brass key lies under" in request for request in requests), name
    # A later speaker, alone, was written from the exchange's own Answer.
    start = len(llm_mock.captured)
    llm_mock.enqueue_writer("Kael looks away.")
    await _run(handle_regenerate(cid, (await _last_reply(cid))["id"]))
    assert len(model.requests) == 1 and "brass key lies under" in _requests(llm_mock, "writer", start)[0]

    # The next run is told what it said then.
    await exchange("Is the brass key safe?")
    request = model.requests[1]
    assert "For message #3: The brass key lies" in request and "Kael looks away." in request

    # With no message of the user's own a run is about the last reply, and a regenerate still matches it.
    llm_mock.enqueue_writer("Kael shrugs.")
    await _run(handle_speak(cid, members[1]["id"]))
    asked = len(model.requests)
    llm_mock.enqueue_writer("Kael nods.")
    await _run(handle_regenerate(cid, (await _last_reply(cid))["id"]))
    assert asked == 3 and len(model.requests) == 3


@pytest.mark.parametrize(
    ("case", "status", "warned"),
    [
        ("condition", "condition", False),
        ("nothing", "nothing", False),
        ("late", "late", True),
        ("failed", "failed", True),
        ("skipped", "skipped", False),
    ],
)
async def test_a_lookup_without_an_answer_leaves_the_turn_as_it_would_be_without_it(
    client, llm_mock, db_path, monkeypatch, case, status, warned
):
    error = RuntimeError("no such model") if case == "failed" else None
    model = _Model(monkeypatch, held=case in ("late", "skipped"), fact="", error=error)

    async def turn(cid: str, token: AbortToken) -> tuple[list[dict], list]:
        start = len(llm_mock.captured)
        llm_mock.abort_token = token
        llm_mock.enqueue_director(_direct_scene(moods=[]))
        llm_mock.enqueue_writer("A reply.")
        task = asyncio.ensure_future(_run(handle_turn(cid, "Where is the brass key?", abort_token=token)))
        if case == "skipped" and start:
            while not (targets := token.skip_targets()) or targets[0]["step"] != "agentic":
                await asyncio.sleep(0.001)
            await asyncio.wait_for(model.reached.wait(), 5)
            assert token.skip(targets[0]["id"])
        events = await asyncio.wait_for(task, 5)
        calls = llm_mock.captured[start:]
        return events, [(call["pass"], call["messages"], call["tools"]) for call in calls]

    cid, _ = await _home(client)
    card = (await dbmod.get_conversation(cid))["character_card_id"]
    twin = await client.create("/api/conversations", json={"character_card_id": card})
    _, plain = await turn(cid, AbortToken())

    changes = {
        "cooldown_turns": 2,
        **({"gate_script": "user(0).words > 90"} if case == "condition" else {}),
    }
    await _added(client, **changes)
    if case == "late":
        monkeypatch.setattr("backend.core.agentic.WAIT_SECONDS_RANGE", (0, 60))
        with closing(sqlite3.connect(db_path)) as conn:
            conn.execute(
                "UPDATE interactive_fragments SET agentic = json_set(agentic, '$.wait_seconds', 0) WHERE id = 'memory'"
            )
            conn.commit()
    events, calls = await turn(twin, AbortToken())
    assert calls == plain
    report = _data(events, "agentic")[-1]
    assert [row.get("status") or row["reason"] for row in (*report["runs"], *report["skipped"])] == [status]
    assert [warning["headline"] for warning in _data(events, "warning")] == (["“Long Memory” didn't finish."] if warned else [])
    assert model.active == 0 and (case == "late" or len(model.requests) == len(report["runs"]))
    # Only a run that worked to its end starts the cooldown.
    assert (await _last_reply(twin))["fragment_cooldowns"].get("memory", 0) == (2 if case == "nothing" else 0)


async def test_lookups_keep_a_slot_free_for_the_chat_and_go_first_when_it_is_the_only_one(client, llm_mock, monkeypatch):
    model = _Model(monkeypatch, held=True)
    for fid in ("one", "two", "three"):
        await _added(client, id=fid, label=fid)
    cid, _ = await _home(client)

    judged: list[int] = []
    first_pass = entrypoints._first_judge_pass

    def judge(*args):
        judged.append(model.active)
        return first_pass(*args)

    monkeypatch.setattr(entrypoints, "_first_judge_pass", judge)

    async def turn(slots: int | None, *, beside: bool) -> int:
        llm_mock.slots, model.most, start = slots, 0, len(llm_mock.captured)
        model.release.clear()
        model.reached.clear()
        director = llm_mock.gate("director")
        llm_mock.enqueue_writer("A reply.")
        task = asyncio.ensure_future(_run(handle_turn(cid, f"The brass key, {slots}?")))
        await asyncio.wait_for(model.reached.wait(), 5)
        if beside:
            await asyncio.wait_for(director.reached.wait(), 5)
        await asyncio.sleep(0.05)
        if not beside:
            assert not llm_mock.captured[start:]
        model.release.set()
        director.release.set()
        assert not _data(await asyncio.wait_for(task, 5), "error")
        return model.most

    assert await turn(1, beside=False) == 1
    assert await turn(3, beside=True) == 2
    assert await turn(None, beside=True) == 3
    assert judged[0] == 0, "the Judge may use the same server"

    # One that waited in the queue until the limit says so.
    monkeypatch.setattr("backend.core.agentic.WAIT_SECONDS_RANGE", (1, 60))
    for fid in ("one", "two", "three"):
        row = await dbmod.get_interactive_fragment(fid)
        assert row is not None
        await dbmod.update_interactive_fragment(fid, {"agentic": {**row["agentic"], "wait_seconds": 1}})
    llm_mock.slots = 1
    model.release.clear()
    llm_mock.enqueue_writer("A reply.")
    warnings = _data(await _run(handle_turn(cid, "The brass key, again?")), "warning")
    assert len(warnings) == 3
    assert "still running" in warnings[0]["sentence"]
    assert all("still queued" in warning["sentence"] for warning in warnings[1:])
    assert all("1-second wait" in warning["sentence"] for warning in warnings)


async def test_a_servers_slots_are_forgotten_only_when_it_has_no_such_route_and_never_hold_up_a_stop():
    answers = [(503, b"loading"), (200, b'{"total_slots": 2}'), (404, b""), (200, b'{"total_slots": 2}')]
    asked: list[int] = []

    async def serve(reader, writer):
        await reader.readuntil(b"\r\n\r\n")
        if not answers:
            return
        status, body = answers.pop(0)
        asked.append(status)
        writer.write(b"HTTP/1.1 %d X\r\nContent-Length: %d\r\nConnection: close\r\n\r\n" % (status, len(body)) + body)
        await writer.drain()
        writer.close()

    server = await asyncio.start_server(serve, "127.0.0.1", 0)
    port = server.sockets[0].getsockname()[1]
    async with server:
        url = f"http://127.0.0.1:{port}/v1"
        assert [await LLMClient(url).slot_count("m") for _ in range(4)] == [None, 2, None, None] and asked == [503, 200, 404]
        answers.clear()
        token = AbortToken()
        asyncio.get_running_loop().call_later(0.05, token.abort)
        started = asyncio.get_running_loop().time()
        # The same silent server under another name, as the last answer was remembered for the first.
        assert await LLMClient(f"http://localhost:{port}/v1", abort_token=token).slot_count("m") is None
        assert asyncio.get_running_loop().time() - started < 0.5


async def test_stop_ends_the_lookup_with_the_turn_and_frees_the_chat(client, llm_mock, monkeypatch, db):
    model = _Model(monkeypatch, held=True)
    await _added(client)
    cid, _ = await _home(client)
    director = llm_mock.gate("director")
    # The shared fake takes no token of its own, so the route's turn is given the fake's.
    monkeypatch.setattr(deps, "AbortToken", lambda: llm_mock.abort_token)
    send = asyncio.ensure_future(client.post(f"/api/conversations/{cid}/send", json={"content": "Where is the brass key?"}))
    await asyncio.wait_for(asyncio.gather(director.reached.wait(), model.reached.wait()), 5)
    stop = asyncio.ensure_future(client.post_json(f"/api/conversations/{cid}/stop"))
    await asyncio.sleep(0.05)
    assert model.active == 0, "the lookup's connection closes at once"
    director.release.set()
    assert (await asyncio.wait_for(stop, 5))["settled"]
    assert "event: error" not in (await asyncio.wait_for(send, 5)).text
    assert not _requests(llm_mock, "writer")
    assert [tuple(row) for row in await db.all("SELECT status, answer FROM agentic_runs")] == [("stopped", None)]

    # The chat takes the next message, whose lookup starts anew.
    llm_mock.abort_token = AbortToken()
    model.release.set()
    llm_mock.enqueue_writer("Under the stone.")
    await client.post_checked(f"/api/conversations/{cid}/send", json={"content": "Well, where is the brass key?"})
    assert (await _last_reply(cid))["content"] == "Under the stone." and "brass key lies" in _requests(llm_mock, "writer")[0]


async def test_a_situations_state_is_the_one_before_the_reply_so_a_regenerate_still_reuses(client, llm_mock, monkeypatch):
    model = _Model(monkeypatch)
    await _added(client, agentic={**MEMORY["agentic"], "situation": "State:\n{{state}}"})
    for fid, update in (("mood_log", "before_writer"), ("threads", "after_reply")):
        row = {"id": fid, "label": fid, "description": "Track it.", "field_type": "state", "injection_label": fid}
        await client.post_checked(URL, json={**row, "state_mode": "entries", "state_update": update, "state_inject": "both"})
    cid, _ = await _home(client)

    async def writes(events, *states: dict[str, list[str]]) -> None:
        llm_mock.enqueue_writer("She digs.")
        for state in states:
            llm_mock.enqueue_state([{"type": "function", "function": {"name": "update_state", "arguments": state}}])
        assert not _data(await _run(events), "error")

    await writes(handle_turn(cid, "We arrive."), {"mood_log": ["calm"]}, {"threads": ["the lost key"]})
    await writes(handle_turn(cid, "Where is the brass key?"), {"mood_log": ["tense"]}, {"threads": ["the open door"]})
    assert "calm" in model.requests[1] and "the lost key" in model.requests[1]
    assert "tense" not in model.requests[1] and "the open door" not in model.requests[1]
    reply = (await _last_reply(cid))["id"]
    # The user's correction is anchored on the reply as well, and carried to the next one.
    await client.post_checked(
        f"/api/conversations/{cid}/state", json={"fragment_id": "threads", "op": "add", "text": "user fact"}
    )
    await writes(handle_regenerate(cid, reply), {"mood_log": ["angry"]}, {"threads": ["the shut door"]})
    assert len(model.requests) == 2 and "The brass key lies" in _requests(llm_mock, "writer")[-1]


async def test_a_lookup_reads_what_rolling_compression_took_out_of_the_prompt(client, llm_mock, monkeypatch):
    model = _Model(monkeypatch)
    await _added(client, agentic={"situation": "{{last_message}}"})
    await client.put_checked("/api/settings", json={"enable_agent": True, "enabled_tools": {"direct_scene": True}})
    cid = await client.create("/api/conversations", json={"character_card_id": await _card(client, "Mira")})
    lines = [
        "I bury the brass key by the mill. " + "The rain falls. " * 700,
        "Mira nods.",
        "We walk.",
        "She hums.",
        "We rest.",
        "Sh.",
    ]
    await _chain(cid, [(("user", "assistant")[i % 2], line, None) for i, line in enumerate(lines)])
    await client.put_checked(f"/api/conversations/{cid}/rolling-compression", json={"threshold": 2048})
    llm_mock.enqueue_writer("They walked.")
    llm_mock.enqueue_writer("She digs.")
    events = await _run(handle_turn(cid, "Where is the brass key?"))
    assert not _data(events, "error")
    recap, reply = _requests(llm_mock, "writer")
    assert "I bury the brass key" in recap and "The brass key lies" not in recap
    assert "They walked." in reply and "I bury the brass key" not in reply and "The brass key lies" in reply
    assert _data(events, "agentic")[-1]["runs"][0]["sources"][0]["number"] == 1
    llm_mock.enqueue_writer("She digs again.")
    await _run(handle_regenerate(cid, (await _last_reply(cid))["id"]))
    assert len(model.requests) == 1 and "The brass key lies" in _requests(llm_mock, "writer")[-1]


def _rows(request: str) -> list[dict]:
    """The search hits a lookup's request ends with."""
    return json.loads(request.rsplit("\n", 1)[-1])


class _Wire:
    """The servers behind real clients, in place of httpx: ``sent`` holds each request's address and body, and a model call on
    the Agent's server first waits for ``release``."""

    def __init__(self, monkeypatch, *, slots: int | None = None) -> None:
        LEDGER.reset()
        self.sent: list[tuple[str, dict]] = []
        self.slots = slots
        self.release = asyncio.Event()
        self.release.set()
        monkeypatch.setattr(httpx, "AsyncClient", lambda *args, **kwargs: self)

    async def __aenter__(self):
        return self

    async def __aexit__(self, *args):
        return False

    async def get(self, url, **kwargs):
        self.sent.append((url, {}))
        return httpx.Response(200, json={"total_slots": self.slots}, request=httpx.Request("GET", url))

    def stream(self, method, url, json=None, headers=None):
        self.sent.append((url, json or {}))
        if "anthropic" in url:
            return _Response(_anthropic_text())
        if "finish" not in str(json):
            return self._held(_openai_tool("direct_scene", {"moods": []}))
        rows = _rows(json["messages"][1]["content"][0]["text"])
        return self._held(_openai_tool("finish", {"hand_over": True, "text": FACT, "messages": [rows[0]["id"]]}))

    def _held(self, lines: list[str]):
        wire = self

        class Held(_Response):
            async def aiter_lines(self):
                await wire.release.wait()
                async for line in super().aiter_lines():
                    yield line

        return Held(lines)

    def calls(self, start: int = 0) -> list[str]:
        """What each request since *start* was."""
        return [
            "slots"
            if "/props" in url
            else "writer"
            if "anthropic" in url
            else "lookup"
            if "finish" in str(body)
            else "director"
            for url, body in self.sent[start:]
        ]


async def _two_servers(client) -> str:
    """The Writer on an Anthropic Messages route and the Agent on a server of its own; a chat with something to look up."""
    await _added(client)
    for url, model, lane in (
        ("https://api.anthropic.com/v1/messages", "claude-haiku-4-5", {}),
        ("http://agent.test/v1", "agent-model", {"agent_same_as_writer": False}),
    ):
        endpoint = await client.post_json("/api/endpoints", json={"url": url, "api_key": "k"})
        for config in await client.get_json(f"/api/endpoints/{endpoint['id']}/models"):
            await client.put_checked(f"/api/models/{config['id']}", json={"model_name": model})
        await client.put_checked(
            "/api/settings", json={"agent_endpoint_id" if lane else "active_endpoint_id": endpoint["id"], **lane}
        )
    return (await _home(client))[0]


async def test_a_lookup_runs_on_the_agents_own_server_and_its_answer_reaches_an_anthropic_writer(client, monkeypatch):
    wire = _Wire(monkeypatch, slots=1)
    cid = await _two_servers(client)
    events = await _run(handle_turn(cid, "Where is the brass key?"))
    assert not _data(events, "error") and not _data(events, "warning")
    # The Agent's server has one slot: the lookup has it before the Director. The Writer's is not asked about its own.
    assert wire.calls() == ["slots", "lookup", "director", "writer"]
    (_, _), (_, lookup), (_, _), (_, writer) = wire.sent
    assert lookup["model"] == "agent-model" and writer["model"] == "claude-haiku-4-5"
    assert "tools" not in writer and SHOWN in json.dumps(writer["messages"][-1])
    prefix = json.dumps([writer["system"], writer["messages"][:-1]])
    assert "cache_control" in prefix and "brass key lies" not in prefix

    await _run(handle_regenerate(cid, (await _last_reply(cid))["id"]))
    assert wire.calls(4) == ["director", "writer"]
    again = wire.sent[-1][1]
    assert SHOWN in json.dumps(again["messages"][-1]) and json.dumps([again["system"], again["messages"][:-1]]) == prefix


async def test_lookups_share_the_gpu_with_the_turn_and_a_cut_one_leaves_no_half_swap(client, monkeypatch):
    wire = _Wire(monkeypatch, slots=4)
    cid = await _two_servers(client)
    swaps: list[str] = []
    wait_cap = 5.0

    async def claim(plan, target, model):
        swaps.append("claim")
        await asyncio.sleep(0.05)
        gpu_swap._arbiter.owner = "llm"
        swaps.append("claimed")

    async def unload(plan, notify):
        swaps.append(f"unload after {len(wire.sent)}")

    async def plan() -> gpu_swap.SwapPlan:
        target = gpu_swap.LlmTarget("http://agent.test", "agent-model", "llama_single")
        return gpu_swap.SwapPlan(True, (target,), "http://comfy.test", wait_cap=wait_cap)

    async def render() -> None:
        async with gpu_swap.comfy_lease():
            pass

    monkeypatch.setattr(gpu_swap, "_arbiter", gpu_swap._Arbiter())
    monkeypatch.setattr(gpu_swap, "_provider", plan)
    monkeypatch.setattr(gpu_swap, "_claim_for_llm", claim)
    monkeypatch.setattr(gpu_swap, "_unload_all", unload)
    monkeypatch.setattr("backend.inference.client._SLOTS_TIMEOUT", 0.01)
    await render()
    wire.release.clear()
    turn = asyncio.ensure_future(_run(handle_turn(cid, "Where is the brass key?")))
    while not {"lookup", "director"} <= set(wire.calls()):
        await asyncio.sleep(0.001)
    rendering = asyncio.ensure_future(render())
    await asyncio.sleep(0.01)
    wire.release.set()
    events = await asyncio.wait_for(turn, 5)
    await asyncio.wait_for(rendering, 5)
    # One claim for both, and ComfyUI gets the GPU only after the whole turn.
    assert _data(events, "agentic")[-1]["runs"][0]["status"] == "found"
    assert swaps == ["unload after 0", "claim", "claimed", "unload after 4"]

    # Cut while it claims the GPU: the claim is finished all the same, and the next call goes on from it.
    async def one_call() -> None:
        async with gpu_swap.llm_lease("http://agent.test", "agent-model"):
            pass

    cut = asyncio.ensure_future(one_call())
    while swaps.count("claim") < 2:
        await asyncio.sleep(0.001)
    cut.cancel()
    wait_cap = 0.001
    with pytest.raises(gpu_swap.GpuSwapError, match="waiting for the LLM to load"):
        await one_call()
    wait_cap = 5.0
    await asyncio.wait_for(one_call(), 5)
    assert swaps[4:] == ["claim", "claimed"] and gpu_swap._arbiter.llm_inflight == gpu_swap._arbiter.holds == 0


_CLAUDE = """#!{python}
import json, re, sys
if sys.argv[1] == "auth":
    print('{{"loggedIn": true}}')
    sys.exit()
blocks = json.loads(sys.stdin.readline())["message"]["content"]
text = "".join(block["text"] for block in blocks)
forced = re.search(r"exactly one key, `(\\w+)`", text)
name = forced and forced[1]
with open({log!r}, "a") as log:
    log.write(json.dumps([name, text]) + "\\n")
ids = re.findall(r'\\\\"id\\\\": ?(\\d+)', text)
made = {{
    "assistant_step": {{"tool": "finish", "message": ""}},
    "finish": {{"hand_over": True, "text": "The brass key lies there.", "messages": [int(ids[0])] if ids else []}},
}}
if name == "direct_scene":
    fields = json.loads(sys.argv[sys.argv.index("--json-schema") + 1])["properties"][name]
    blank = {{key: [] if value["type"] == "array" else "x" for key, value in fields["properties"].items()}}
    made[name] = {{key: blank[key] for key in fields["required"]}}
if name is None:
    delta = {{"type": "content_block_delta", "delta": {{"type": "text_delta", "text": "She digs."}}}}
    print(json.dumps({{"type": "stream_event", "event": delta}}))
print(json.dumps({{"type": "result", "structured_output": {{name: made[name]}} if name else None, "usage": {{}}}}))
"""


async def test_a_lookup_runs_through_the_claude_code_cli(client, monkeypatch, tmp_path):
    log, cli = tmp_path / "calls", tmp_path / "claude"
    cli.write_text(_CLAUDE.format(python=sys.executable, log=str(log)))
    cli.chmod(0o755)
    monkeypatch.setenv("PATH", str(tmp_path))
    endpoint = await client.post_json("/api/endpoints", json={"url": "claude-code://local"})
    await client.put_checked("/api/settings", json={"active_endpoint_id": endpoint["id"], "agent_same_as_writer": True})
    await _added(client)
    cid, _ = await _home(client)
    events = await _run(handle_turn(cid, "Where is the brass key?"))
    assert not _data(events, "error") and not _data(events, "warning")
    assert _data(events, "agentic")[-1]["runs"][0]["answer"] == "The brass key lies there."
    calls = [json.loads(line) for line in log.read_text().splitlines()]
    # No schemas go to it, so a run there picks each tool and then fills it.
    assert [name for name, _ in calls if name in ("assistant_step", "finish")] == ["assistant_step", "finish"]
    assert calls[-1][0] is None and "The brass key lies there." in calls[-1][1]


async def test_a_fragment_moved_to_the_editor_runs_on_the_saved_reply_and_answers_the_next_one(client, llm_mock, monkeypatch):
    model = _Model(monkeypatch)
    fid = await _added(client, cooldown_turns=1, gate_script="user(0).words > 0")
    cid, _ = await _home(client)
    note = await client.create(URL, json={**MEMORY, "id": "note", "field_type": "feedback", "agentic": None})
    # Dropped into the Editor's section; no other type leaves its own, and nothing moves without being told where.
    await client.put_checked(f"{URL}/reorder", json={"ids": [fid, note], "stage": "editor"})
    for body in ({"ids": [note], "stage": "director"}, {"ids": [fid], "stage": "state"}):
        assert (await client.put(f"{URL}/reorder", json=body)).status_code == 422
    await client.put_checked(f"{URL}/{note}", json={"enabled": False})
    # It has a reply to read, which a fragment ahead of the Writer does not.
    await client.put_checked(f"{URL}/{fid}", json={"gate_script": 'ai(0).count("digs") > 0'})
    refused = await client.put(f"{URL}/{fid}", json={"agentic": {"run": "before_writer"}})
    assert refused.status_code == 422 and "Condition" in refused.text

    llm_mock.enqueue_writer("She digs.")
    events = await _run(handle_turn(cid, "Where is the brass key?"))
    assert not _data(events, "error") and not _data(events, "warning")
    names = [event["event"] for event in events]
    assert names.index("reply_saved") < names.index("agentic") and "brass key lies" not in _requests(llm_mock, "writer")[0]
    [asked] = model.requests
    assert asked.index("Where is the brass key?") < asked.index("just written:\nAssistant: She digs.")
    [run] = _data(events, "agentic")[-1]["runs"]
    first = await _last_reply(cid)
    assert (run["status"], run["for_next"], first["fragment_cooldowns"][fid]) == ("found", True, 1)

    # The next reply is written with it at no wait, and so is a regenerate of that one; the fragment itself rests.
    for handler in (lambda: handle_turn(cid, "And then?"), None):
        start = len(llm_mock.captured)
        llm_mock.enqueue_writer("She digs on.")
        events = await _run(handler() if handler else handle_regenerate(cid, (await _last_reply(cid))["id"]))
        assert "brass key lies" in _requests(llm_mock, "writer", start)[0] and len(model.requests) == 1
        report = _data(events, "agentic")[-1]
        assert [(r["run_id"], r["reused"], "for_next" in r) for r in report["runs"]] == [(run["run_id"], True, False)]
        assert [skip["reason"] for skip in report["skipped"]] == ["resting"]

    # An edited reply is no longer the one it read.
    assert await dbmod.save_message_edit(first, "She sleeps.")
    start = len(llm_mock.captured)
    llm_mock.enqueue_writer("She wakes.")
    await _run(handle_regenerate(cid, (await _last_reply(cid))["id"]))
    assert "brass key lies" not in _requests(llm_mock, "writer", start)[0]


async def test_a_group_exchange_runs_an_after_reply_fragment_once_on_all_its_replies(client, llm_mock, monkeypatch):
    model = _Model(monkeypatch)
    await _added(client, agentic={**MEMORY["agentic"], "run": "after_reply"})
    conv, members = await _group(client, "Aria", "Kael")
    await client.put_checked("/api/settings", json={"enable_agent": True, "enabled_tools": {"direct_scene": True}})
    other = await client.create("/api/conversations", json={"character_card_id": members[1]["character_card_id"]})
    await _chain(other, [("user", "Kael and I bury the brass key.", None)])
    llm_mock.enqueue_director(_direct_scene(moods=[], speaking_plan=["aria — Dig", "kael — Watch"]))
    for line in ("Aria digs.", "Kael watches."):
        llm_mock.enqueue_writer(line)
    events = await _run(handle_turn(conv["id"], "Where is the brass key?"))
    assert not _data(events, "error")
    [asked] = model.requests
    assert "just written:\nAria: Aria digs.\n\nKael: Kael watches." in asked

    # It needs no Director, and neither does its Answer.
    await client.put_checked("/api/settings", json={"enabled_tools": {"direct_scene": False}})
    start = len(llm_mock.captured)
    llm_mock.enqueue_writer("Aria nods.")
    events = await _run(handle_turn(conv["id"], "Show me."))
    assert not _data(events, "error") and "brass key lies" in _requests(llm_mock, "writer", start)[0]
    assert len(model.requests) == 2


@pytest.mark.kv_divergence_expected  # It edits the character the chat is with.
async def test_a_fragment_proposes_changes_that_only_the_users_apply_makes(client, llm_mock, monkeypatch):
    model = _Model(monkeypatch, fact="")
    settings = {"run": "after_reply", "changes": True, "tools": ["characters", "lore"]}
    fid = await _added(client, agentic=settings)
    cid, _ = await _home(client)
    conv = await dbmod.get_conversation(cid)
    assert conv is not None
    card = conv["character_card_id"]
    await client.put_checked(f"/api/characters/{card}", json={"description": "Mira has a dog."})
    world = await client.create("/api/worlds", json={"name": "Ashfall"})
    entry = (await client.post_json(f"/api/worlds/{world}/entries", json={"name": "Mill", "content": "It stands."}))["id"]
    done = ("finish", {})

    def edit(find: str, text: str) -> tuple[str, dict]:
        return "edit_character", {"character_id": card, "field": "description", "find": find, "text": text}

    async def turn(*calls: tuple[str, dict]) -> dict:
        """One turn whose run makes *calls*; its reply as the browser gets it."""
        model.script = [_reply(call) for call in calls]
        llm_mock.enqueue_writer("The dog ran off and the mill burned.")
        events = await _run(handle_turn(cid, "What now?"))
        assert not _data(events, "error") and not _data(events, "warning") and not model.script
        shown = (await client.get_json(f"/api/conversations/{cid}/messages"))[-1]
        live = _data(events, "agentic")[-1]["runs"][0]["proposals"]
        assert [card["id"] for card in live if card["status"] == "pending"] == [
            c["id"] for c in shown.get("agentic_proposals", [])
        ]
        return shown

    async def decide(proposal: dict, decision: str) -> dict:
        return await client.post_json(f"/api/agentic-proposals/{proposal['id']}/{decision}")

    async def description() -> str:
        return (await client.get_json(f"/api/characters/{card}"))["description"]

    # A proposal does not end the run, two edits of one field are one, and nothing is written.
    burned = ("delete_lore_entry", {"world_id": world, "entry_id": entry})
    reply = await turn(edit("a dog", "no dog"), edit("Mira", "She"), burned, done)
    edited, deleted = reply["agentic_proposals"]
    assert (edited["before"], edited["after"], edited["editable"]) == ("Mira has a dog.", "She has no dog.", True)
    assert (deleted["action"], deleted["editable"]) == ("delete", False)
    assert await description() == "Mira has a dog." and await dbmod.get_lorebook_entry(entry)

    # The next run goes on from what waits: its edit takes the earlier one's place, on the newer reply.
    assert "Proposed in earlier requests" not in model.requests[0]
    newer = await turn(edit("no dog", "a lost dog"), done)
    assert "She has no dog." in model.requests[-1]
    [pending] = newer["agentic_proposals"]
    assert pending["after"] == "She has a lost dog."
    assert (await decide(edited, "apply"))["verdict"] == "refused"

    # The user's own wording is what Apply writes, once, and Undo takes back.
    revised = await client.put_json(f"/api/agentic-proposals/{pending['id']}", json={"text": "She misses her dog."})
    assert (revised["verdict"], revised["proposal"]["after"]) == ("revised", "She misses her dog.")
    first, again = await asyncio.gather(decide(pending, "apply"), decide(pending, "apply"))
    assert {first["verdict"], again["verdict"]} == {"applied", "refused"} and await description() == "She misses her dog."
    assert (await decide(pending, "undo"))["proposal"]["status"] == "pending" and await description() == "Mira has a dog."
    await client.put_checked(f"/api/characters/{card}", json={"description": "Mira has a cat."})
    assert (await decide(pending, "apply"))["verdict"] == "stale" and await description() == "Mira has a cat."
    assert (await decide(deleted, "apply"))["verdict"] == "applied" and not await dbmod.get_lorebook_entry(entry)

    # What the user rejected is named to the next run, and dropped when it comes back word for word.
    assert (await decide(pending, "reject"))["verdict"] == "rejected"
    assert "agentic_proposals" not in await turn(edit("Mira has a cat.", "She misses her dog."), done)
    assert "The user rejected these changes" in model.requests[-1]
    log = await client.get_json(f"/api/conversations/{cid}/messages/{newer['id']}/director-log")
    assert [proposal["status"] for proposal in log["agentic"]["runs"][0]["proposals"]] == ["rejected"]

    # Ahead of the Writer it has no such tools, whatever the setting says.
    await client.put_checked(f"{URL}/reorder", json={"ids": [fid], "stage": "director"})
    await turn(("finish", {"hand_over": False}))
    row = await dbmod.get_interactive_fragment(fid)
    assert row is not None
    fragment = parse_agentic_fragment(row)
    assert fragment is not None and fragment.changes and not fragment.change_tools and fragment.reader == "writer"


async def test_a_run_that_is_cut_leaves_no_proposal(client, llm_mock, monkeypatch):
    model = _Model(monkeypatch, fact="")
    await _added(client, agentic={"run": "after_reply", "changes": True, "tools": ["characters"]})
    cid, _ = await _home(client)
    conv = await dbmod.get_conversation(cid)
    assert conv is not None
    edit = {"character_id": conv["character_card_id"], "field": "description", "text": "Mira has a dog."}
    model.script = [_reply(("edit_character", edit)), _reply(("edit_character", edit)), _reply(("edit_character", edit))]
    llm_mock.enqueue_writer("She digs.")
    events = await _run(handle_turn(cid, "What now?"))
    [run] = _data(events, "agentic")[-1]["runs"]
    assert (run["status"], run["proposals"]) == ("limit", []) and run["trace"]["steps"][0]["ok"]
    assert "agentic_proposals" not in (await client.get_json(f"/api/conversations/{cid}/messages"))[-1]
