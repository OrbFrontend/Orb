import backend.database as dbmod


async def test_create_conversation_persists_to_db(client, db):
    cid = await client.create("/api/conversations", json={"title": "My Chat"})
    assert cid

    row = await db.one("SELECT title FROM conversations WHERE id = ?", (cid,))
    assert row is not None
    assert row["title"] == "My Chat"


async def test_create_conversation_also_seeds_director_state(client, db):
    cid = await client.create("/api/conversations", json={})

    row = await db.one("SELECT active_moods FROM director_state WHERE conversation_id = ?", (cid,))
    assert row is not None
    assert row["active_moods"] == "[]"


async def test_list_conversations_includes_created(client, db):
    await client.post("/api/conversations", json={"title": "Listed"})
    resp = await client.get_json("/api/conversations")
    assert "Listed" in [c["title"] for c in resp]


async def test_list_conversations_message_count_excludes_swiped_branches(client, db):
    # message_count reflects only the active branch the user can swipe through,
    # not off-path siblings left behind by regenerating/swiping.
    cid = "conv-swipe-count"
    await dbmod.create_conversation(cid, "Swipe", "Nova", "")
    u1, _ = await dbmod.add_message(cid, "user", "hi", 0, parent_id=None)
    a_active, _ = await dbmod.add_message(cid, "assistant", "active", 1, parent_id=u1)
    await dbmod.add_message(cid, "assistant", "swipe", 1, parent_id=u1)  # off-path sibling
    await dbmod.set_active_leaf(cid, a_active)

    assert next(c for c in (await client.get("/api/conversations")).json() if c["id"] == cid)["message_count"] == 2


async def test_list_conversations_previews_the_latest_message(client, db):
    # A preview, not the message: the list carried every chat's whole last reply, when the sidebar shows a line of it.
    cid = "conv-preview"
    await dbmod.create_conversation(cid, "Preview", "Nova", "")
    u1, _ = await dbmod.add_message(cid, "user", "first", 0, parent_id=None)
    await dbmod.add_message(cid, "assistant", "é" + "x" * 999, 1, parent_id=u1)

    resp = await client.get("/api/conversations")
    assert next(c for c in resp.json() if c["id"] == cid)["last_message_preview"] == "é" + "x" * 79


async def test_delete_conversation_removes_from_db(client, db):
    cid = await client.create("/api/conversations", json={"title": "ToDelete"})

    await client.delete_checked(f"/api/conversations/{cid}")

    assert (await db.one("SELECT id FROM conversations WHERE id = ?", (cid,))) is None


async def test_delete_nonexistent_conversation_returns_404(client, db):
    await client.delete_checked("/api/conversations/no-such-conv", expected_status=404)


async def test_get_messages_on_new_conversation_returns_empty(client, db):
    cid = await client.create("/api/conversations", json={})

    assert (await client.get_json(f"/api/conversations/{cid}/messages")) == []


async def test_conversation_with_first_mes_creates_assistant_message(client, db):
    cid = await client.create("/api/conversations", json={"title": "Greeted", "first_mes": "Hello, traveller."})

    messages = await client.get_json(f"/api/conversations/{cid}/messages")
    assert len(messages) == 1
    assert messages[0]["role"] == "assistant"
    assert messages[0]["content"] == "Hello, traveller."

    # Verify message is in DB
    row = await db.one("SELECT role, content FROM messages WHERE conversation_id = ?", (cid,))
    assert row["role"] == "assistant"
    assert row["content"] == "Hello, traveller."


async def test_touch_conversation_bumps_access_not_update(client, db):
    cid = await client.create("/api/conversations", json={})

    async with db.execute("SELECT updated_at, last_accessed_at FROM conversations WHERE id = ?", (cid,)) as cur:
        row = await cur.fetchone()
        updated_before, accessed_before = row["updated_at"], row["last_accessed_at"]

    import asyncio

    await asyncio.sleep(0.01)  # ensure clock advances

    await client.post_checked(f"/api/conversations/{cid}/touch")

    async with db.execute("SELECT updated_at, last_accessed_at FROM conversations WHERE id = ?", (cid,)) as cur:
        row = await cur.fetchone()
        updated_after, accessed_after = row["updated_at"], row["last_accessed_at"]

    # Opening a conversation is an access, not an edit: touch moves last_accessed_at forward (strict >, microsecond ISO strings
    # + the 0.01s sleep) while leaving updated_at -- the "content changed" timestamp -- alone.
    assert accessed_after > (accessed_before or "")
    assert updated_after == updated_before


async def test_conversation_with_character_card(client, db):
    card_id = await client.create(
        "/api/characters",
        json={
            "name": "Aria",
            "description": "An elf ranger.",
            "first_mes": "Greetings from the forest.",
            "scenario": "Deep woods",
        },
    )

    conv = await client.post_json("/api/conversations", json={"character_card_id": card_id})
    cid = conv["id"]
    assert conv["title"] == "Chat I"
    assert conv["character_name"] == "Aria"

    # first_mes should be auto-added as the first assistant message
    assert (await client.get(f"/api/conversations/{cid}/messages")).json()[0]["content"] == "Greetings from the forest."

    # Verify link in DB
    assert (await db.one("SELECT character_card_id FROM conversations WHERE id = ?", (cid,)))["character_card_id"] == card_id


async def test_checkpoint_duplicates_active_path(client, db):
    cid = "conv-checkpoint-src"
    await dbmod.create_conversation(cid, "My Story", "Bot", "a scenario")
    u1, _ = await dbmod.add_message(
        cid,
        "user",
        "hello",
        0,
        parent_id=None,
        attachments=[{"mime_type": "image/png", "data_b64": "QUJD", "filename": "a.png", "size": 3}],
    )
    a1, _ = await dbmod.add_message(cid, "assistant", "hi there", 1, parent_id=u1)
    await dbmod.set_active_leaf(cid, a1)
    await dbmod.update_director_state(cid, ["tense"], keywords=["k"])
    timings = [
        {"phase": "director", "label": "Pacing", "fragment_id": "pace", "elapsed_ms": 7, "status": "completed"},
        {"phase": "writer", "label": "Writer", "elapsed_ms": 5, "status": "completed"},
    ]
    await dbmod.add_conversation_log(
        cid, 0, [], ["tense"], "inj block", 12, message_id=a1, feedback={}, latency_breakdown=timings
    )
    # State history on the path: an agent value on the reply, then a user revision.
    await dbmod.add_state_events(
        cid,
        a1,
        [{"fragment_id": "hp", "entry_id": "e-hp", "op": "add", "text": "5", "fragment_label": "HP", "source": "agent"}],
    )
    await dbmod.add_state_events(
        cid,
        a1,
        [{"fragment_id": "hp", "entry_id": "e-hp", "op": "revise", "text": "6", "fragment_label": "HP", "source": "user"}],
    )

    new = await client.post_json(f"/api/conversations/{cid}/checkpoint", json={})
    new_cid = new["id"]
    assert new_cid != cid
    assert new["title"] == "My Story (checkpoint)"

    msgs = await client.get_json(f"/api/conversations/{new_cid}/messages")
    assert [(m["role"], m["content"], m["turn_index"]) for m in msgs] == [("user", "hello", 0), ("assistant", "hi there", 1)]
    # Fresh row ids -- the copy is a distinct message tree, not a shared reference.
    assert msgs[1]["id"] != a1
    # User upload carried onto the copy.
    upload = msgs[0]["user_attachments"][0]
    assert (await client.get(f"/api/user-attachments/{upload['id']}/content")).content == b"ABC"

    # Director state carried verbatim so continuation behaves identically.
    assert (await dbmod.get_director_state(new_cid))["active_moods"] == ["tense"]

    # The path's state history is copied and re-anchored, keeping entry ids and
    # sources, so the checkpoint starts from the source's state and history.
    copied = await dbmod.get_state_events_for_message(msgs[1]["id"])
    assert [(e["op"], e["entry_id"], e["text"], e["source"]) for e in copied] == [
        ("add", "e-hp", "5", "agent"),
        ("revise", "e-hp", "6", "user"),
    ]
    view = await dbmod.fold_path_state(new_cid, [m["id"] for m in msgs])
    assert [e.text for e in view.active("hp")] == ["6"]

    # Inspector log carried and re-pointed onto the copied assistant message.
    log = await dbmod.get_director_log_for_message(msgs[1]["id"])
    assert log is not None
    assert log["injection_block"] == "inj block"
    assert log["latency_breakdown"] == timings
    assert log["agent_latency_ms"] == 12
    copied_inspection = await client.get_json(f"/api/conversations/{new_cid}/messages/{msgs[1]['id']}/director-log")
    assert copied_inspection["latency_breakdown"] == timings
    assert copied_inspection["agent_latency_ms"] == 12

    # Source conversation is untouched.
    assert len(await client.get_json(f"/api/conversations/{cid}/messages")) == 2


async def test_checkpoint_copies_only_active_branch(client, db):
    cid = "conv-checkpoint-branch"
    await dbmod.create_conversation(cid, "Branched", "Bot", "scenario")
    u1, _ = await dbmod.add_message(cid, "user", "prompt", 0, parent_id=None)
    a_active, _ = await dbmod.add_message(cid, "assistant", "active reply", 1, parent_id=u1)
    await dbmod.add_message(cid, "assistant", "swipe reply", 1, parent_id=u1)  # alternate branch
    await dbmod.set_active_leaf(cid, a_active)

    new_cid = await client.create(f"/api/conversations/{cid}/checkpoint", json={})

    msgs = await client.get_json(f"/api/conversations/{new_cid}/messages")
    assert [m["content"] for m in msgs] == ["prompt", "active reply"]
    # Only the active path is copied -- the alternate swipe is not carried.
    async with db.execute("SELECT COUNT(*) AS n FROM messages WHERE conversation_id = ?", (new_cid,)) as cur:
        assert (await cur.fetchone())["n"] == 2


async def test_a_cards_chats_number_on_without_reusing_a_deleted_number(client):
    card_id = await client.create("/api/characters", json={"name": "Aria"})
    first, second = [await client.create("/api/conversations", json={"character_card_id": card_id}) for _ in range(2)]
    await client.put(f"/api/conversations/{second}", json={"title": "Chat IX · Part 2"})
    await client.delete_checked(f"/api/conversations/{first}")
    third = await client.post_json("/api/conversations", json={"character_card_id": card_id})
    assert third["title"] == "Chat X"


async def test_an_ai_title_extends_the_next_turns_prefix_and_skips_a_sibling_title(client, llm_mock):
    card_id = await client.create("/api/characters", json={"name": "Aria", "first_mes": "The woods are restless."})
    other = await client.create("/api/conversations", json={"character_card_id": card_id})
    await client.put(f"/api/conversations/{other}", json={"title": "Lost in the Woods · Part 2"})
    cid = await client.create("/api/conversations", json={"character_card_id": card_id})
    llm_mock.enqueue_writer("I follow you in.")
    _ = (await client.post_checked(f"/api/conversations/{cid}/send", json={"content": "Lead on.", "attachments": []})).text

    start = len(llm_mock.captured)
    llm_mock.enqueue_writer('"Lost in the Woods"')
    llm_mock.enqueue_writer("The Restless Woods")
    assert await client.post_json(f"/api/conversations/{cid}/title", json={}) == {"title": "The Restless Woods"}
    first, retry = (call["messages"] for call in llm_mock.captured[start:])
    assert retry[: len(first)] == first and retry[len(first)]["content"] == '"Lost in the Woods"'

    calls = len(llm_mock.captured)
    llm_mock.enqueue_writer("We walk on.")
    _ = (await client.post_checked(f"/api/conversations/{cid}/send", json={"content": "Onward.", "attachments": []})).text
    prefix = first[:-1]
    assert [m["role"] for m in prefix[-3:]] == ["assistant", "user", "assistant"], "the prefix holds the whole history"
    assert llm_mock.captured[calls]["messages"][: len(prefix)] == prefix


async def test_checkpoint_accepts_custom_title(client, db):
    cid = "conv-checkpoint-title"
    await dbmod.create_conversation(cid, "Orig", "Bot", "scenario")
    m, _ = await dbmod.add_message(cid, "assistant", "hi", 0, parent_id=None)
    await dbmod.set_active_leaf(cid, m)

    resp = await client.post_json(f"/api/conversations/{cid}/checkpoint", json={"title": "  Saved Point  "})
    assert resp["title"] == "Saved Point"


async def test_checkpoint_missing_conversation_returns_404(client, db):
    await client.post_checked("/api/conversations/no-such-conv/checkpoint", json={}, expected_status=404)


async def _story(cid: str, title: str, turns: int = 6) -> None:
    await dbmod.create_conversation(cid, title, "Bot", "scenario")
    parent = None
    for index in range(turns):
        parent, _ = await dbmod.add_message(cid, ("user", "assistant")[index % 2], f"line {index}", index, parent_id=parent)
    await dbmod.set_active_leaf(cid, parent)


async def test_summary_revision_extends_the_summary_prompt(client, db, llm_mock):
    """A revision is the summary request plus the draft and the change, so a prompt cache only processes the new tail."""
    cid = "conv-summary-revision"
    await _story(cid, "Story")
    body = {"keep_count": 2, "custom_instructions": "Past tense."}
    llm_mock.enqueue_writer("First take.")
    await client.post_checked(f"/api/conversations/{cid}/summarize", json=body)
    llm_mock.enqueue_writer("Second take.")
    await client.post_checked(
        f"/api/conversations/{cid}/summarize", json={**body, "draft": "First take, edited.", "revision": "Shorter."}
    )

    summary, revision = (call["messages"] for call in llm_mock.captured[-2:])
    assert revision[: len(summary)] == summary
    assert revision[len(summary)] == {"role": "assistant", "content": "First take, edited."}
    assert revision[-1]["role"] == "user" and "Shorter." in revision[-1]["content"]
    assert len(revision) == len(summary) + 2

    await client.post_checked(
        f"/api/conversations/{cid}/summarize", json={"keep_count": 2, "draft": "Only a draft."}, expected_status=400
    )


async def test_compression_numbers_the_continuation(client, db):
    titles = []
    for index, title in enumerate(["Lunch", "Lunch · Part 4", "Lunch (continued) (continued)"]):
        cid = f"conv-continuation-{index}"
        await _story(cid, title)
        response = await client.post_json(f"/api/conversations/{cid}/compress", json={"summary": "So far.", "keep_count": 2})
        titles.append((await dbmod.get_conversation(response["new_conversation_id"]))["title"])
        assert (await dbmod.get_conversation(cid))["title"] == title, "the source keeps its title"

    assert titles == ["Lunch · Part 2", "Lunch · Part 5", "Lunch · Part 4"]


async def test_rolling_compression_only_replaces_the_prompt_and_tracks_the_branch(client, db, llm_mock):
    cid = "rolling"
    await _story(cid, "Same chat")
    root = f"/api/conversations/{cid}"
    url = f"{root}/rolling-compression"
    path = await dbmod.get_active_path(cid)
    await dbmod.update_message_content(path[0]["id"], "Old secret. " * 900)
    await client.put_checked(url, json={"threshold": 2048})
    llm_mock.enqueue_writer("Mira lost the key.")
    llm_mock.enqueue_writer("A quiet reply.")
    stream = await client.post_checked(f"{root}/send", json={"content": "Go on."})
    assert "rolling_compression" in stream.text and "event: error" not in stream.text
    calls = [str(c["messages"]) for c in llm_mock.captured if c["pass"] == "writer"]
    assert "Old secret." in calls[0] and "line 5" not in calls[0]
    assert "Mira lost the key." in calls[1] and "line 5" in calls[1] and "Old secret." not in calls[1]
    full = await dbmod.get_active_path(cid)
    assert len(full) == 8 and full[0]["content"].startswith("Old secret.")
    saved = await client.get_json(url)
    assert saved["covered"] == 2 and saved["summary"] == "Mira lost the key."
    size = await client.get_json(f"{root}/context-size")
    assert size["summarized_count"] == 2 and size["total_tokens_est"] < 2048
    edit = {
        "threshold": 2048,
        "summary": "Mira hid the key.",
        "expected_summary": saved["summary"],
        "message_id": saved["message_id"],
    }
    await client.put_checked(url, json=edit)
    await client.put_checked(url, json=edit, expected_status=409)
    copy = await client.post_json(f"{root}/checkpoint", json={})
    copied = await client.get_json(f"/api/conversations/{copy['id']}/rolling-compression")
    assert copied["threshold"] == 2048 and copied["covered"] == 2 and copied["summary"] == "Mira hid the key."
    llm_mock.enqueue_writer("Another reply.")
    await client.post_checked(f"{root}/send", json={"content": "Where?"})
    assert "Mira hid the key." in str([c for c in llm_mock.captured if c["pass"] == "writer"][-1]["messages"])
    await client.put_checked(url, json={"threshold": None})
    assert (await client.get_json(f"{root}/context-size"))["total_tokens_est"] > 2048
    await dbmod.set_active_leaf(cid, path[0]["id"])
    assert (await client.get_json(url))["covered"] == 0
    await dbmod.set_active_leaf(cid, full[-1]["id"])
    assert (await client.get_json(url))["covered"] == 2
    await dbmod.update_message_content(path[0]["id"], "New secret. " * 900)
    assert (await client.get_json(url))["covered"] == 0


async def test_rolling_compression_catchup_appends_cacheable_paragraphs_and_preserves_progress(client, db, llm_mock):
    from backend.inference.prompt_cache import mark_cache_breakpoints

    cid = "rolling-catchup"
    await _story(cid, "The key", turns=8)
    root = f"/api/conversations/{cid}"
    url = f"{root}/rolling-compression"
    path = await dbmod.get_active_path(cid)
    for n in (0, 2, 4):
        await dbmod.update_message_content(path[n]["id"], f"scene-{n} " * 1050)
    await client.put_checked(url, json={"threshold": 2048})
    llm_mock.enqueue_writer("The key was stolen.")
    llm_mock.enqueue_writer("Mira found a clue.")
    llm_mock.enqueue_writer("An interrupted recap")
    llm_mock.fail("writer", TimeoutError("stream broke"), after=2, mid_stream=True)
    llm_mock.enqueue_writer("The story continues.")
    stream = await client.post_checked(f"{root}/send", json={"content": "Continue."})
    assert "event: warning" in stream.text and "event: error" not in stream.text
    saved = await client.get_json(url)
    assert saved["covered"] == 4 and saved["summary"] == "The key was stolen.\n\nMira found a clue."
    first, second, third, reply = [c for c in llm_mock.captured if c["pass"] == "writer"]
    assert "scene-0" in str(first["messages"]) and "scene-0" not in str(second["messages"])
    assert "scene-2" in str(second["messages"]) and "scene-2" not in str(third["messages"])
    assert "scene-4" in str(reply["messages"]) and "interrupted" not in str(reply["messages"])
    assert first["tools"] == second["tools"] == third["tools"] == reply["tools"]
    anchor = next(i for i, m in enumerate(second["messages"]) if "key was stolen" in m["content"])
    assert second["messages"][: anchor + 1] == third["messages"][: anchor + 1]
    for call, index in ((second, anchor), (third, anchor + 1), (reply, anchor + 1)):
        marked = mark_cache_breakpoints(call["messages"], call["params"]["cache_prefix_len"])
        assert marked[index]["content"][0]["cache_control"]["ttl"] == "1h"

    # The next attempt compresses just the missed batch. Subsequent short turns extend that unchanged base.
    llm_mock.enqueue_writer("She found the thief.")
    llm_mock.enqueue_writer("A reply.")
    await client.post_checked(f"{root}/send", json={"content": "And?"})
    llm_mock.enqueue_writer("She nodded.")
    await client.post_checked(f"{root}/send", json={"content": "Really?"})
    calls = [c["messages"] for c in llm_mock.captured if c["pass"] == "writer"]
    assert len(calls) == 7
    assert "scene-4" in str(calls[4]) and "scene-4" not in str(calls[5])
    assert calls[5][:-1] == calls[6][: len(calls[5]) - 1]


async def test_rolling_compression_falls_back_to_a_paragraph_when_condensing_fails(client, db, llm_mock):
    cid = "rolling-fallback"
    await _story(cid, "The key")
    root = f"/api/conversations/{cid}"
    url = f"{root}/rolling-compression"
    path = await dbmod.get_active_path(cid)
    await dbmod.update_message_content(path[0]["id"], "Old secret. " * 900)
    await client.put_checked(url, json={"threshold": 2048})
    long_recap = ("Mira lost the key. " * 110).strip()
    llm_mock.enqueue_writer(long_recap)
    llm_mock.enqueue_writer("A reply.")
    await client.post_checked(f"{root}/send", json={"content": "Go on."})
    await dbmod.update_message_content(path[2]["id"], "scene " * 1000)

    # A consolidation that cannot fit, as with reasoning on a tight budget, must not stop the history from shrinking.
    llm_mock.fail("writer", ValueError("The summary was cut off at the Max Tokens limit."))
    llm_mock.enqueue_writer("Mira found a clue.")
    llm_mock.enqueue_writer("Another reply.")
    n = len(llm_mock.captured)
    stream = await client.post_checked(f"{root}/send", json={"content": "And?"})
    requests = [str(c["messages"][-1]) for c in llm_mock.captured[n:] if c["pass"] == "writer"]
    assert "Condense the previous recap" in requests[0] and "next paragraph" in requests[1]
    assert "couldn't be condensed" in stream.text and "event: error" not in stream.text
    saved = await client.get_json(url)
    assert saved["covered"] == 4 and saved["summary"] == f"{long_recap}\n\nMira found a clue."
