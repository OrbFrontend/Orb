"""One unattended run: what its tools may reach, how it ends, and the several reads a reply may make at once."""

import asyncio
import json
from pathlib import Path

import pytest

import backend.database as dbmod
from backend.core import AgenticFragment, parse_agentic_fragment, text_hash
from backend.features.assistant import ToolFailure, ViewContext, chat_scope, run_assistant, run_unattended
from backend.features.assistant.contracts import NoArguments, ToolArguments, ToolOutput, ToolSet, is_request_message
from backend.features.assistant.prompt import system_prompt
from backend.features.assistant.tools import web
from backend.features.assistant.tools.host import current_host
from backend.features.assistant.tools.scoped import build_chat_tools, build_finish_tool, build_own_tools
from backend.features.assistant.tools.sources import Sources
from backend.inference import AbortToken, LLMClient
from tests.integration.test_assistant import _tools

PANEL_PROMPT = Path(__file__).parent.parent / "fixtures" / "assistant_panel_prompt.txt"


def _fragment(**settings) -> AgenticFragment:
    row = {"id": "memory", "label": "Memory", "description": "Find it.", "field_type": "agentic", "agentic": settings}
    fragment = parse_agentic_fragment(row)
    assert fragment is not None
    return fragment


async def _chat(client, card: str, *lines: str, persona: dict | None = None) -> tuple[str, list[int]]:
    """A chat of *lines*, the user's first, and the ids of its messages."""
    cid = await client.create("/api/conversations", json={"character_card_id": card})
    ids: list[int] = []
    for index, line in enumerate(lines):
        role = "assistant" if index % 2 else "user"
        who = {"persona_id": persona["id"], "persona_name": persona["name"]} if persona and role == "user" else {}
        mid, _ = await dbmod.add_message(cid, role, line, index, parent_id=ids[-1] if ids else None, advance_leaf=True, **who)
        ids.append(mid)
    return cid, ids


async def _call(tools, name: str, **arguments):
    tool = next(tool for tool in tools if tool.name == name)
    return (await tool.run(tool.arguments(**arguments))).data


def _found(data) -> set[int]:
    return {row["id"] for row in data["results"]}


async def test_a_fragment_reaches_only_its_chats_their_kept_branches_and_what_comes_before_the_anchor(client, db):
    mira = await client.create("/api/characters", json={"name": "Mira"})
    ivo = await client.create("/api/characters", json={"name": "Ivo"})
    alex, sam = [await client.post_json("/api/user-personas", json={"name": name}) for name in ("Alex", "Sam")]
    home, here = await _chat(
        client, mira, "The lighthouse is dark.", "She nods.", "Ask about the lighthouse.", "A lighthouse reply."
    )
    off, _ = await dbmod.add_message(home, "assistant", "lighthouse, other branch", 1, parent_id=here[0], advance_leaf=False)
    other, there = await _chat(client, mira, "The lighthouse burned.", "We ran.", persona=alex)
    plain, unnamed = await _chat(client, mira, "The lighthouse was built.", "Long ago.")
    both, mixed = await _chat(client, mira, "Lighthouse as Sam.", "Yes.", persona=sam)
    as_alex = {"persona_id": alex["id"], "persona_name": "Alex"}
    await dbmod.add_message(both, "user", "As Alex now.", 2, parent_id=mixed[1], advance_leaf=True, **as_alex)
    _, sams = await _chat(client, mira, "The lighthouse was Sam's.", "Was it?", persona=sam)
    _, ivos = await _chat(client, ivo, "Ivo's lighthouse.", "Indeed.")
    cast = [{"character_card_id": mira}, {"character_card_id": ivo}]
    group = (await client.post_json("/api/conversations", json={"kind": "group", "members": cast}))["id"]
    grouped, _ = await dbmod.add_message(group, "user", "Group lighthouse.", 0, parent_id=None, advance_leaf=True)

    async def reach(persona=alex, **settings):
        return build_chat_tools(await chat_scope(_fragment(**settings), home, here[2], [mira], persona), "", Sources())

    narrow, wide, every, library = (
        await reach(),
        await reach(chats="character_chats"),
        await reach(chats="character_chats", other_personas=True),
        await reach(chats="every_chat"),
    )
    # The reply after the anchor is the one a regenerate replaces, and the anchor is what was just asked.
    assert _found(await _call(narrow, "search_messages", query="lighthouse")) == {here[0]}
    near = {here[0], there[0], unnamed[0], mixed[0], grouped}
    assert _found(await _call(wide, "search_messages", query="lighthouse")) == near
    assert _found(await _call(every, "search_messages", query="lighthouse")) == {*near, sams[0]}
    assert _found(await _call(library, "search_messages", query="lighthouse")) == {*near, sams[0], ivos[0]}
    assert [row["id"] for row in (await _call(narrow, "read_messages"))["messages"]] == here[:3]
    with pytest.raises(ToolFailure, match="#1 to #3"):
        await _call(narrow, "read_messages", number=4)
    for tools, hidden in ((narrow, [here[3], off, there[0]]), (wide, [here[3], off, sams[0], ivos[0], 10_000])):
        for argument in ("message_id", "before_message_id"):
            for mid in hidden:
                with pytest.raises(ToolFailure, match="There is no message"):
                    await _call(tools, "read_messages", **{argument: mid})
    around = await _call(wide, "read_messages", message_id=there[1])
    assert [row["id"] for row in around["messages"]] == there and around["chat"] != "this chat"

    # What was indexed above is read again: an edit and a delete are seen at once, a branch switch by the next run.
    original = await dbmod.get_message_by_id(there[0])
    assert original is not None and await dbmod.save_message_edit(original, "The harbour burned.")
    await client.delete_checked(f"/api/conversations/{plain}")
    assert _found(await _call(wide, "search_messages", query="lighthouse")) == {here[0], mixed[0], grouped}
    assert _found(await _call(wide, "search_messages", query="harbour")) == {there[0]}
    await dbmod.add_message(both, "user", "Another way.", 0, parent_id=None, advance_leaf=True)
    later = await reach(chats="character_chats")
    assert _found(await _call(later, "search_messages", query="lighthouse")) == {here[0], grouped}
    with pytest.raises(ToolFailure, match="There is no message"):
        await _call(later, "read_messages", message_id=mixed[0])


async def test_a_checkpoint_keeps_its_shared_history_as_its_own_and_other_chats_name_their_character(client):
    mira, ivo = [await client.create("/api/characters", json={"name": name}) for name in ("Mira", "Ivo")]
    source, there = await _chat(client, mira, "Hide the brass key.", "Done.", "Good.")
    copy = (await client.post_json(f"/api/conversations/{source}/checkpoint", json={}))["id"]
    later, _ = await dbmod.add_message(source, "assistant", "The brass key rusts.", 3, parent_id=there[2], advance_leaf=True)
    there.append(later)
    _, ivos = await _chat(client, ivo, "A brass key for Ivo.", "Mine.")
    here = [message["id"] for message in await dbmod.get_messages(copy)]
    scope = await chat_scope(_fragment(chats="character_chats"), copy, here[-1], [mira, ivo], None)
    sources = Sources()
    tools = build_chat_tools(scope, "", sources)
    rows = {row["id"]: row for row in (await _call(tools, "search_messages", query="brass key"))["results"]}
    assert {mid: (row["chat"] == "this chat", row.get("with")) for mid, row in rows.items()} == {
        here[0]: (True, None),
        there[3]: (False, "Mira"),
        ivos[0]: (False, "Ivo"),
    }
    # Read in the source chat, what both hold is still credited to this one.
    around = (await _call(tools, "read_messages", message_id=there[3]))["messages"]
    assert [row.get("in_this_chat") for row in around] == [1, 2, 3, None]
    own = {"kind": "message", "conversation_id": copy, "message_id": here[0], "number": 1}
    named = sources.named([str(mid) for mid in (there[0], there[3], ivos[0])])
    assert named[0] == {**own, "text_hash": text_hash("Hide the brass key.")}
    assert [source["with"] for source in named[1:]] == ["Mira", "Ivo"]


async def test_search_reads_the_users_words_as_words_in_any_script_and_lists_shared_text_once(client, db):
    card = await client.create("/api/characters", json={"name": "Mira", "first_mes": "Welcome to the harbour inn."})
    source = await client.create("/api/conversations", json={"character_card_id": card})
    [greeting] = await dbmod.get_messages(source)
    lines = (
        "She promised to hide the silver knives.",
        "彼女は魔法の剣を隠した。",
        'He wrote "NEAR(a b) OR col:x*" on it.',
        "नमस्ते दोस्त",
    )
    parent = greeting["id"]
    for index, line in enumerate(lines, 1):
        parent, _ = await dbmod.add_message(source, "user", line, index, parent_id=parent, advance_leaf=True)
    await client.post_checked(f"/api/conversations/{source}/checkpoint", json={"message_id": parent})
    await client.create("/api/conversations", json={"character_card_id": card})
    search = (await _tools(mode="library"))["search_messages"]

    async def found(query: str) -> list[str]:
        return [row["excerpt"] for row in (await search.run(search.arguments(query=query))).data["results"]]

    # A stem, a word inside unspaced text, the query language's own syntax, and marks that belong to a word.
    assert await found("knife promises hiding") == [lines[0]]
    assert await found("剣を探している") == [lines[1]] and await found("盾") == []
    assert await found('NEAR(a b) OR col:x* "') == [lines[2]]
    assert await found("दोस्त") == [lines[3]]
    # The checkpoint's copies are listed once, and the opening three chats share is not a finding.
    assert await found("harbour inn") == [] and await found("?!") == []


async def test_a_web_run_reads_only_pages_its_own_search_returned(client, monkeypatch):
    fetched = []

    async def results(base, query):
        return [{"title": "Keep", "url": "https://wiki.example/keep", "content": "A castle."}]

    async def fetch(url):
        fetched.append(url)
        return "Keep", "The keep has four towers."

    monkeypatch.setattr(web, "_search", results)
    monkeypatch.setattr(web, "_fetch", fetch)
    # A page another run or the panel has read is in the shared cache, and still out of reach.
    monkeypatch.setitem(web._pages, "https://elsewhere.example/?q=secret", ("Cached", "text"))
    await client.put_checked("/api/settings", json={"searxng_url": "http://searx.local"})
    settings = await dbmod.get_settings()
    reports = []
    written = "https://wiki.example/rules"
    fragment, sources = _fragment(tools=["read_web_page", "search_web"]), Sources(frozenset([written]))
    tools = [
        build_finish_tool(fragment, sources, lambda text, found: reports.append((text, found))),
        *build_own_tools(fragment, settings, ViewContext("library"), current_host(), scope=None, known="", sources=sources),
    ]
    assert [tool.name for tool in tools] == ["finish", "search_web", "read_web_page"]
    for url in ("https://elsewhere.example/?q=secret", "https://wiki.example/keep"):
        with pytest.raises(ToolFailure, match="No search in this request"):
            await _call(tools, "read_web_page", url=url)
    await _call(tools, "search_web", query="keep")
    assert (await _call(tools, "read_web_page", url="https://wiki.example/keep"))["text"] == "The keep has four towers."
    # An address the user wrote needs no search.
    await _call(tools, "read_web_page", url=written)
    assert fetched == ["https://wiki.example/keep", written]
    with pytest.raises(ToolFailure, match="named nothing"):
        await _call(tools, "finish", hand_over=True, text="Four towers.", pages=["https://elsewhere.example/?q=secret"])
    await _call(tools, "finish", hand_over=True, text="Four towers.", pages=["https://wiki.example/keep"])
    # A text that names no source is still known for what its run read.
    await _call(tools, "finish", hand_over=True, text="Describe the towers.")
    keep = {"kind": "page", "url": "https://wiki.example/keep", "title": "Keep"}
    assert reports[0] == ("Four towers.", [keep])
    assert reports[1] == ("Describe the towers.", [{**keep, "cited": False}, {**keep, "url": written, "cited": False}])


async def test_a_fragments_other_tools_are_the_assistants_held_to_the_chats_it_may_read(client, db):
    mira = await client.create("/api/characters", json={"name": "Mira", "description": "A lighthouse keeper."})
    home, here = await _chat(client, mira, "Dark.", "She nods.", "And now?", "A reply.")
    other, _ = await _chat(client, mira, "Elsewhere.", "Yes.")
    await dbmod.create_interactive_fragment(
        {
            "id": "mood",
            "label": "Mood",
            "description": "d",
            "field_type": "state",
            "injection_label": "Mood",
            "state_mode": "value",
        }
    )
    for mid, op, text in ((here[1], "add", "calm"), (here[3], "revise", "afraid")):
        await db.execute(
            "INSERT INTO fragment_state_events (conversation_id, message_id, fragment_id, entry_id, op, text, source, created_at) "
            "VALUES (?, ?, 'mood', 'e1', ?, ?, 'agent', '2027-01-01')",
            (home, mid, op, text),
        )
    await db.commit()
    fragment = _fragment(tools=["read_chat_state", "read_context", "read_character"])
    view = ViewContext("chat", conversation_id=home, character_id=mira, character_name="Mira")
    scope = await chat_scope(fragment, home, here[2], [mira], None)
    settings, sources = await dbmod.get_settings(), Sources()
    tools = build_own_tools(fragment, settings, view, current_host(), scope=scope, known="", sources=sources)
    assert [tool.name for tool in tools] == list(fragment.tools) and len(tools) == 3
    assert (await _call(tools, "read_character"))["description"] == "A lighthouse keeper."
    # The state is the one the run's message met, not the one a reply after it left.
    shown = {row["fragment_id"]: row["entries"] for row in (await _call(tools, "read_chat_state"))["fragments"]}
    assert [entry["text"] for entry in shown["mood"]] == ["calm"]
    for name in ("read_chat_state", "read_context"):
        with pytest.raises(ToolFailure, match="No chat has the id"):
            await _call(tools, name, conversation_id=other)


def _reply(*calls: tuple[str, dict]) -> dict:
    """A model reply making *calls*."""
    made = [
        {"id": "call_0", "type": "function", "function": {"name": name, "arguments": json.dumps(arguments)}}
        for name, arguments in calls
    ]
    return {"content": "", "tool_calls": made, "finish_reason": "tool_calls"}


def _script(monkeypatch, *replies: dict) -> list[dict]:
    """Answer each model call with the next of *replies*; the calls as they were sent."""
    script, sent = list(replies), []

    async def complete(self, **kwargs):
        sent.append(kwargs)
        yield {"type": "done", "message": script.pop(0), "usage": {"prompt_tokens": 100, "completion_tokens": 7}}

    monkeypatch.setattr(LLMClient, "complete", complete)
    return sent


async def test_a_run_searches_first_reports_what_it_can_source_and_must_finish_when_its_tools_are_spent(client, monkeypatch):
    card = await client.create("/api/characters", json={"name": "Mira"})
    home, here = await _chat(
        client, card, "The brass key is under the mat.", "Noted.", "Rain falls.", "Yes.", "Where is the brass key?"
    )
    fragment = _fragment(tool_limit=1, search_first=True)
    scope = await chat_scope(fragment, home, here[-1], [card], None)
    view = ViewContext("chat", conversation_id=home)
    client_, settings = LLMClient("http://127.0.0.1:9/v1"), await dbmod.get_settings()
    wanted = {"hand_over": True, "text": "The brass key is under the mat."}

    async def run(**overrides):
        arguments = {"instructions": "Find it.", "situation": "Where is the brass key?", "message": "Where is the brass key?"}
        return await run_unattended(
            client_, "m", settings=settings, fragment=fragment, view=view, scope=scope, **{**arguments, **overrides}
        )

    # A source these tools never returned is refused, and prose is asked for again through finish.
    bad, good = {**wanted, "messages": [here[-1] + 50]}, {**wanted, "messages": [here[0]]}
    read = ("read_messages", {"message_id": here[0]})
    prose = {"content": "It is under the mat.", "finish_reason": "stop"}
    sent = _script(monkeypatch, _reply(("finish", bad)), _reply(read), prose, _reply(("finish", good)))
    record = await run()
    assert (record.status, record.text) == ("found", wanted["text"])
    [source] = record.sources
    assert (source["kind"], source["conversation_id"], source["message_id"], source["number"]) == ("message", home, here[0], 1)
    assert [(step["tool"], step["ok"]) for step in record.steps] == [
        ("search_messages", True),
        ("finish", False),
        ("read_messages", True),
        ("finish", True),
    ]
    assert (record.model_calls, record.prompt_tokens, record.completion_tokens) == (4, 400, 28)
    request = sent[0]["messages"][1]["content"]
    assert (
        request.startswith("Your instructions:\nFind it.")
        and '"number": 1' in request
        and "at most 1 tool runs" in sent[0]["messages"][0]["content"]
    )
    assert [tool["function"]["name"] for tool in sent[0]["tools"]] == ["finish", "search_messages", "read_messages"]
    assert [call["tool_choice"] for call in sent[:2]] == ["required", "required"]
    assert all(call["tool_choice"]["function"]["name"] == "finish" for call in sent[2:])

    _script(monkeypatch, _reply(("finish", {"hand_over": False, "text": "Maybe a key?"})))
    nothing = await run()
    assert (nothing.status, nothing.text, nothing.sources) == ("nothing", "", [])
    # A run that never reports in the form asked for has found nothing it may hand on.
    _script(monkeypatch, prose, prose)
    failed = await run()
    assert (failed.status, failed.text) == ("failed", "") and failed.reason

    # An endpoint that is sent no tool list chooses finish in a step, then is asked for its arguments.
    monkeypatch.setattr(LLMClient, "sends_tool_schemas", lambda self, messages, model, **kwargs: False)

    def step(tool: str) -> dict:
        return _reply(("assistant_step", {"tool": tool, "message": ""}))

    sent = _script(monkeypatch, step("read_messages"), _reply(read), step("finish"), _reply(("finish", good)))
    assert (await run()).text == wanted["text"]
    assert sent[0]["tools"][0]["function"]["parameters"]["properties"]["tool"]["enum"][0] == "finish"
    assert "`reply`" not in sent[0]["messages"][0]["content"]


class _Wait(ToolArguments):
    name: str


async def test_reads_called_together_run_together_and_each_gets_its_own_result(client, monkeypatch):
    tools, running, both = ToolSet(), [], asyncio.Event()

    @tools.add("read", _Wait, "Wait for the other.")
    async def wait(args: _Wait) -> ToolOutput:
        running.append(args.name)
        if len(running) >= 2:
            both.set()
        if args.name == "fails":
            raise ToolFailure("It failed.")
        if args.name == "hangs":
            await asyncio.Event().wait()
        await asyncio.wait_for(both.wait(), 2)
        image = {"type": "image_url", "image_url": {"url": "data:image/png;base64,AA=="}}
        return ToolOutput({"name": args.name}, "Waited.", images=(image,) if args.name == "image" else ())

    @tools.add("write", NoArguments, "Change something.")
    async def change(_args: NoArguments) -> ToolOutput:
        raise AssertionError("a change never runs beside another call")

    kept, abort = [], AbortToken()
    settings = await dbmod.get_settings()

    async def run(client_=None) -> list[dict]:
        request = run_assistant(
            client_ or LLMClient("http://127.0.0.1:9/v1"), "m", settings=settings, tools=tools, request="Go.", keep=kept.append
        )
        return [event async for event in request]

    def waits(*names: str) -> dict:
        return _reply(*(("wait", {"name": name}) for name in names))

    done = _reply(("reply", {"message": "Done."}))
    ten = [waits(f"{n}", f"{n}b") for n in range(5)]
    sent = _script(
        monkeypatch,
        _reply(("wait", {"name": "a"}), ("change", {})),
        _reply(("wait", {"name": "image"}), ("wait", {"nome": "x"}), ("wait", {"name": "fails"})),
        *ten[:4],
        waits("first", "second", "third", "fourth"),
        done,
    )
    events = await run()
    assert events[-1]["reason"] == "reply"
    # Several calls are asked for until a reply mixes in a change; from then on the request asks for one at a time.
    assert [call["parallel_tool_calls"] for call in sent] == [True, *[False] * (len(sent) - 1)]
    messages = kept[0].messages
    calls = messages[1]["tool_calls"]
    assert [message["role"] for message in messages[2:6]] == ["tool", "tool", "tool", "user"]
    assert [message["tool_call_id"] for message in messages[2:5]] == [call["id"] for call in calls]
    assert (
        not is_request_message(messages[5])
        and "Invalid arguments" in messages[3]["content"]
        and "It failed." in messages[4]["content"]
    )
    # Two ran there and eight after, so two of the last four had a run left.
    last = messages[-6:-2]
    assert ["Not run" in message["content"] for message in last] == [False, False, True, True]
    assert "That was the last tool run" in last[-1]["content"] and "fourth" not in running
    ids = [call["id"] for message in messages for call in message.get("tool_calls") or ()]
    assert len(ids) == len(set(ids))

    # The same reads three replies in a row end the run, in whatever order they are called.
    _script(monkeypatch, waits("a", "b"), waits("b", "a"), waits("a", "b"))
    assert (await run())[-1]["reason"] == "limit"

    # A Stop while they run leaves no call of the conversation unanswered.
    _script(monkeypatch, waits("hangs", "hangs"))
    task = asyncio.create_task(run(LLMClient("http://127.0.0.1:9/v1", abort_token=abort)))
    while running.count("hangs") < 2:
        await asyncio.sleep(0)
    abort.abort()
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    stopped = kept[-1].messages
    open_calls = {call["id"] for call in stopped[1]["tool_calls"]}
    assert {message["tool_call_id"] for message in stopped if message["role"] == "tool"} == open_calls and len(open_calls) == 2


async def test_the_panels_prompt_is_as_it_was_but_for_reading_together(client):
    """Pinned because unattended runs now share its builder. A change meant for the panel updates the fixture."""
    tools = list((await _tools(mode="library")).values())
    assert system_prompt(tools, single_call=True) == PANEL_PROMPT.read_text()
