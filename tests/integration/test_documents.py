"""Integration tests for Document mode: CRUD, span roundtrip, 404s, the spans-without-content guard, and the generate proxy in
both transports.

The chat fallback calls ``complete()`` with no tools/tool_choice, which ``_pass_from_tool_choice`` routes to the **writer**
queue -- so chat-mode doc tests use ``enqueue_writer``; only text-mode tests use ``enqueue_raw``.
"""

import json
import re

from backend.features.documents import DOC_CHAT_INSTRUCTION
from backend.features.documents.continuation import build_generation_messages


def _parse_sse(text: str) -> list[dict]:
    """Parse an SSE body into ``[{event, data}]``, decoding text escapes and
    dropping ``: keepalive`` comment frames (mirrors the wire contract)."""
    events = []
    for block in text.strip().split("\n\n"):
        block = block.strip()
        if not block or block.startswith(":"):
            continue
        ev: dict = {}
        for line in block.split("\n"):
            if line.startswith("event: "):
                ev["event"] = line[7:]
            elif line.startswith("data: "):
                data = line[6:]
                ev["data"] = (
                    re.sub(r"\\([\\nr])", lambda m: {"n": "\n", "r": "\r", "\\": "\\"}[m[1]], data)
                    if ev.get("event") == "token"
                    else data
                )
        events.append(ev)
    return events


async def _activate_text_endpoint(client) -> None:
    ep = await client.post_json("/api/endpoints", json={"url": "http://llama.local", "api_key": ""})
    await client.put(f"/api/endpoints/{ep['id']}", json={"completion_mode": "text"})
    await client.put("/api/settings", json={"active_endpoint_id": ep["id"]})


async def test_document_crud_lifecycle(client):
    created = await client.post_json("/api/documents", json={})
    did = created["id"]
    assert created["title"] == "Untitled"

    # list projection carries no content
    listed = await client.get_json("/api/documents")
    assert any(d["id"] == did for d in listed)
    assert "content" not in listed[0]

    # update content + title + spans together
    await client.put_checked(
        "/api/documents/" + did,
        json={
            "expected_revision": 0,
            "title": "My Doc",
            "content": "hello world",
            "generated_spans": [{"start": 6, "end": 11}],
        },
    )

    got = await client.get_json("/api/documents/" + did)
    assert got["title"] == "My Doc"
    assert got["content"] == "hello world"
    assert got["generated_spans"] == [{"start": 6, "end": 11}]

    assert (await client.delete("/api/documents/" + did)).status_code == 200
    assert (await client.get("/api/documents/" + did)).status_code == 404


async def test_span_json_roundtrip_multiple(client):
    did = await client.create("/api/documents", json={"title": "Spans"})
    spans = [{"start": 0, "end": 3}, {"start": 10, "end": 25}]
    await client.put("/api/documents/" + did, json={"expected_revision": 0, "content": "abc...", "generated_spans": spans})
    assert (await client.get_json("/api/documents/" + did))["generated_spans"] == spans


async def test_404s(client):
    assert (await client.get("/api/documents/nope")).status_code == 404
    assert (await client.put("/api/documents/nope", json={"title": "x"})).status_code == 404
    assert (await client.delete("/api/documents/nope")).status_code == 404
    # generate 404s an unknown id before minting any lock/abort entry
    await client.post_checked("/api/documents/nope/generate", json={"prompt": "hi"}, expected_status=404)


async def test_update_spans_without_content_is_422(client):
    did = await client.create("/api/documents", json={})
    await client.put_checked("/api/documents/" + did, json={"generated_spans": [{"start": 0, "end": 1}]}, expected_status=422)
    # title-only is fine
    assert (await client.put("/api/documents/" + did, json={"title": "ok"})).status_code == 200


async def test_generate_chat_mode(client, llm_mock):
    did = await client.create("/api/documents", json={})
    llm_mock.enqueue_writer(" and then the sky opened.")

    r = await client.post_checked("/api/documents/" + did + "/generate", json={"prompt": "Once upon a time"})
    events = _parse_sse(r.text)
    assert events[0] == {"event": "token", "data": " and then the sky opened."}
    assert events[-1]["event"] == "done"

    # chat fallback shape: exactly [system, user=prompt]
    msgs = llm_mock.captured[-1]["messages"]
    assert [m["role"] for m in msgs] == ["system", "user"]
    assert msgs[1]["content"] == "Once upon a time"
    assert not llm_mock.raw_calls


async def test_generate_text_mode(client, llm_mock):
    await _activate_text_endpoint(client)
    did = await client.create("/api/documents", json={})
    llm_mock.enqueue_raw(" a raw continuation")

    r = await client.post_checked("/api/documents/" + did + "/generate", json={"prompt": "verbatim prefix"})
    events = _parse_sse(r.text)
    assert events[0] == {"event": "token", "data": " a raw continuation"}
    assert events[-1]["event"] == "done"

    # complete_raw got the prompt verbatim; no chat fallback fired.
    assert llm_mock.raw_calls[-1]["prompt"] == "verbatim prefix"


async def test_generate_text_mode_assisted_parses_multiturn(client, llm_mock):
    # assisted:true in text mode -> parse_doc_macros -> complete() (writer queue),
    # NOT complete_raw. The mock sees the parsed multi-turn shape + open prefill.
    await _activate_text_endpoint(client)
    did = await client.create("/api/documents", json={})
    llm_mock.enqueue_writer(" a steered continuation")

    prompt = "### USER: be terse\nThe monkey woke. He"
    r = await client.post_checked("/api/documents/" + did + "/generate", json={"prompt": prompt, "assisted": True})
    events = _parse_sse(r.text)
    assert events[0] == {"event": "token", "data": " a steered continuation"}
    assert events[-1]["event"] == "done"

    assert not llm_mock.raw_calls  # assisted never touches the raw path
    cap = llm_mock.captured[-1]
    assert cap["messages"] == [{"role": "user", "content": "be terse"}]
    assert cap["params"]["prefill"] == "The monkey woke. He"
    # Reasoning suppressed on every assisted call.
    assert cap["params"]["chat_template_kwargs"] == {"enable_thinking": False, "thinking": False}


async def test_generate_chat_mode_assisted_sends_prose_as_assistant_turn(client, llm_mock):
    # assisted:true on a chat endpoint -> the trailing prose rides as the last assistant turn, nothing appended.
    did = await client.create("/api/documents", json={})
    llm_mock.enqueue_writer(" continued.")

    prompt = "### USER: keep it dark\nThe hollow"
    await client.post_checked("/api/documents/" + did + "/generate", json={"prompt": prompt, "assisted": True})

    cap = llm_mock.captured[-1]
    assert cap["messages"] == [
        {"role": "user", "content": "keep it dark"},
        {"role": "assistant", "content": "The hollow"},
    ]
    assert "prefill" not in cap["params"]


async def test_generate_assisted_defaults_false_hits_raw(client, llm_mock):
    # Omitting `assisted` keeps the verbatim Raw path (complete_raw), unchanged.
    await _activate_text_endpoint(client)
    did = await client.create("/api/documents", json={})
    llm_mock.enqueue_raw(" raw")
    await client.post("/api/documents/" + did + "/generate", json={"prompt": "### USER: literal now"})
    # No macro interpretation: the whole prompt went verbatim to complete_raw.
    assert llm_mock.raw_calls[-1]["prompt"] == "### USER: literal now"


async def test_generate_preserves_newlines(client, llm_mock):
    did = await client.create("/api/documents", json={})
    llm_mock.enqueue_writer("line one\nline two")
    r = await client.post("/api/documents/" + did + "/generate", json={"prompt": "x"})
    assert _parse_sse(r.text)[0]["data"] == "line one\nline two"


async def test_stop_with_and_without_active_token(client):
    did = await client.create("/api/documents", json={})
    # no active generation -> still a clean 200, saying nothing was running
    assert await client.post_json("/api/documents/" + did + "/stop") == {"ok": True, "active": False, "settled": True}


# -- token_probs wire: `event: probs` frames -----------------------------------

# Mock token records live on a separate channel from the text; keep their token strings newline-free so the test-only _parse_sse
# (which unescapes \n on every frame, unlike the real reader) doesn't corrupt the probs JSON.
_PROBS = [{"token": " Paris", "prob": 0.86, "top": [{"t": " Paris", "p": 0.86}, {"t": " Lyon", "p": 0.1}]}]


async def test_generate_text_mode_probs_frames(client, llm_mock):
    await _activate_text_endpoint(client)
    did = await client.create("/api/documents", json={})
    llm_mock.enqueue_raw(" Paris", probs=_PROBS)

    r = await client.post_checked(
        "/api/documents/" + did + "/generate", json={"prompt": "The capital of France is", "token_probs": True}
    )
    events = _parse_sse(r.text)

    # token frame is byte-identical to the no-probs wire.
    assert events[0] == {"event": "token", "data": " Paris"}
    # a probs frame follows, JSON-decoding to the normalized shape.
    assert [json.loads(e["data"]) for e in events if e["event"] == "probs"] == _PROBS
    assert events[-1]["event"] == "done"
    # n_probs threaded into the /completion request.
    assert llm_mock.raw_calls[-1]["params"]["n_probs"] == 10


async def test_generate_chat_mode_probs_frames(client, llm_mock):
    did = await client.create("/api/documents", json={})
    llm_mock.enqueue_writer(" Paris", probs=_PROBS)

    r = await client.post_checked(
        "/api/documents/" + did + "/generate", json={"prompt": "The capital of France is", "token_probs": True}
    )
    events = _parse_sse(r.text)
    assert events[0] == {"event": "token", "data": " Paris"}
    assert [json.loads(e["data"]) for e in events if e["event"] == "probs"] == _PROBS
    # logprobs threaded into the chat request.
    assert llm_mock.captured[-1]["params"]["logprobs"] is True
    assert llm_mock.captured[-1]["params"]["top_logprobs"] == 5


async def test_generate_no_probs_frames_when_flag_unset(client, llm_mock):
    # Probs enqueued, but token_probs omitted -> the continuer sends no n_probs, so
    # the mock (like a real server) returns none; the wire carries only tokens.
    await _activate_text_endpoint(client)
    did = await client.create("/api/documents", json={})
    llm_mock.enqueue_raw(" Paris", probs=_PROBS)

    events = _parse_sse((await client.post_checked("/api/documents/" + did + "/generate", json={"prompt": "x"})).text)
    assert not any(e["event"] == "probs" for e in events)
    assert "n_probs" not in llm_mock.raw_calls[-1]["params"]


async def test_generate_done_event_carries_finish_json(client, llm_mock):
    # The done frame is a JSON dict {"finish": ...} (like the probs channel);
    # the mock's done message carries no finish_reason -> empty string.
    did = await client.create("/api/documents", json={})
    llm_mock.enqueue_writer("some text")
    done = _parse_sse((await client.post("/api/documents/" + did + "/generate", json={"prompt": "x"})).text)[-1]
    assert done["event"] == "done"
    assert json.loads(done["data"]) == {"finish": ""}


# -- Output Auditor: /audit + /patch -------------------------------------------

_BANNED = "shivers down her spine"


async def _seed_phrase(client, phrase: str = _BANNED) -> None:
    await client.post_checked("/api/phrase-bank", json={"variants": [phrase], "kind": "literal"})


async def test_audit_and_patch_404_unknown_document(client):
    body = {"draft": "Some text."}
    assert (await client.post("/api/documents/nope/audit", json=body)).status_code == 404
    assert (await client.post("/api/documents/nope/patch", json=body)).status_code == 404


async def test_audit_clean_draft(client):
    did = await client.create("/api/documents", json={})
    body = await client.post_json(f"/api/documents/{did}/audit", json={"draft": "A perfectly ordinary sentence."})
    assert body["report"]["is_clean"] is True
    assert body["report"]["total_issues"] == 0
    assert body["skipped"] is None
    assert body["tail_excluded"] is False


async def test_audit_flags_seeded_phrase(client):
    await _seed_phrase(client)
    did = await client.create("/api/documents", json={})
    r = await client.post(
        f"/api/documents/{did}/audit", json={"draft": f"She felt {_BANNED} again.", "context": "Earlier prose."}
    )
    body = r.json()
    assert body["report"]["total_issues"] >= 1
    hits = body["report"]["sections"]["banned_phrases"]
    assert any(_BANNED in h["phrase"] for h in hits)


async def test_a_phrase_group_instruction_replaces_the_default_rule_for_its_matches(client):
    from backend.analysis.audit import run_audit
    from backend.analysis.targets import build_targets, format_numbered_report
    from backend.database import get_phrase_bank
    from backend.pipeline.passes.editor.prompts import PATCH_CATEGORY_RULES, patch_instructions

    instruction = "Swap it for a plain physical reaction."
    await client.post_checked(
        "/api/phrase-bank", json={"kind": "literal", "variants": [_BANNED], "instruction": f" {instruction} "}
    )
    [row] = [g for g in await client.get_json("/api/phrase-bank") if _BANNED in g["variants"]]
    assert row["instruction"] == instruction

    draft = f"She felt {_BANNED} again."
    targets = build_targets(run_audit(draft, await get_phrase_bank()), draft)
    report = format_numbered_report(targets)
    assert f"edit instruction: {instruction}" in report
    assert "contains banned phrase(s)" not in report
    rules = patch_instructions({c for t in targets for c in t.categories})
    assert PATCH_CATEGORY_RULES["banned_phrase_instruction"] in rules
    assert PATCH_CATEGORY_RULES["banned_phrases"] not in rules

    # Cleared, the group falls back to the default banned-phrase rule.
    await client.put_checked(
        f"/api/phrase-bank/{row['id']}", json={"kind": "literal", "variants": [_BANNED], "instruction": ""}
    )
    targets = build_targets(run_audit(draft, await get_phrase_bank()), draft)
    assert [t.categories for t in targets] == [["banned_phrases"]]


def test_a_phrase_hit_reports_the_drafts_own_whole_words():
    from backend.analysis.detectors.slop_detector import detect_cliches

    def hits(bank, text):
        return [(h.phrase, h.instruction) for fs in detect_cliches(text, bank).flagged_sentences for h in fs.cliches]

    # Whole words only: a short variant never matches inside a longer word.
    assert hits([["he said"]], '"Go," she said quietly.') == []
    assert hits([["the word"]], "She chose the words carefully.") == []
    # The draft's own casing and punctuation, not the bank's variant.
    assert hits([["he said"]], '"Go," He, said quietly.') == [("He, said", "")]
    # A fuzzy hit spans its matching words, not the padded window around them.
    assert hits([["a shiver ran down her spine"]], "Then A Shiver ran down her spine again.") == [
        ("A Shiver ran down her spine", "")
    ]
    # An overlapping hit from a group with its own instruction wins, whatever its score.
    bank = [
        ["a shiver ran down her spine"],
        {"kind": "literal", "variants": ["shiver ran down her back"], "instruction": "Cut it."},
    ]
    assert hits(bank, "A shiver ran down her spine.") == [("shiver ran down her", "Cut it.")]


async def test_audit_truncated_excludes_tail(client):
    # The banned phrase lives in the dangling half-sentence of a stopped run --
    # trimmed before scanning, so the report is clean and the tail flagged as excluded.
    await _seed_phrase(client)
    did = await client.create("/api/documents", json={})
    r = await client.post(
        f"/api/documents/{did}/audit", json={"draft": f"A clean opening sentence. She felt {_BANNED}", "truncated": True}
    )
    body = r.json()
    assert body["tail_excluded"] is True
    assert body["report"]["is_clean"] is True


async def test_audit_respects_doc_toggles(client):
    await _seed_phrase(client)
    await client.put("/api/settings", json={"document_audit_toggles": {"banned_phrases": False}})
    did = await client.create("/api/documents", json={})
    r = await client.post(f"/api/documents/{did}/audit", json={"draft": f"She felt {_BANNED} again."})
    assert r.json()["report"]["is_clean"] is True


async def test_audit_settings_roundtrip(client):
    # New doc-owned columns persist and decode; the chat editor's map is untouched.
    before = await client.get_json("/api/settings")
    assert before["document_audit_enabled"] == 1
    assert before["document_audit_autopatch"] == 0
    assert before["document_audit_toggles"]["banned_phrases"] is True

    r = await client.put(
        "/api/settings", json={"document_audit_autopatch": True, "document_audit_toggles": {"banned_phrases": False}}
    )
    after = r.json()
    assert after["document_audit_autopatch"] == 1
    assert after["document_audit_toggles"] == {"banned_phrases": False}
    assert after["editor_audit_toggles"] == before["editor_audit_toggles"]


def _enqueue_patch_call(llm_mock, patches: list[dict]) -> None:
    # The /patch route forces editor_apply_patch, which the mock's tool_choice dispatch routes to the editor queue.
    llm_mock.enqueue_editor(
        {
            "tool_calls": [
                {
                    "id": "1",
                    "type": "function",
                    "function": {"name": "editor_apply_patch", "arguments": json.dumps({"patches": patches})},
                }
            ]
        }
    )


async def test_patch_applies_patches(client, llm_mock):
    await _seed_phrase(client)
    did = await client.create("/api/documents", json={})
    flagged = f"She felt {_BANNED} at once."
    _enqueue_patch_call(llm_mock, [{"id": 1, "replace": "A chill traced her back."}])

    body = await client.post_json(f"/api/documents/{did}/patch", json={"draft": flagged, "context": "Earlier prose."})
    assert body["patched_draft"] == "A chill traced her back."
    assert body["patch_count"] == 1
    assert body["errors"] == []
    assert body["report_after"]["is_clean"] is True

    # The forced call rode the writer client with the draft as the assistant turn.
    cap = llm_mock.captured[-1]
    assert cap["pass"] == "editor"
    assert {"role": "assistant", "content": flagged} in cap["messages"]
    # KV parity: the patch conversation replays the generation shape verbatim (chat fallback framing + full context as the user
    # turn) and keeps the tool schema out of the rendered prompt.
    assert cap["messages"][0] == {"role": "system", "content": DOC_CHAT_INSTRUCTION}
    assert cap["messages"][1] == {"role": "user", "content": "Earlier prose."}
    assert cap["params"]["tools_in_prompt"] is False


async def test_patch_surfaces_apply_errors(client, llm_mock):
    await _seed_phrase(client)
    did = await client.create("/api/documents", json={})
    draft = f"She felt {_BANNED} at once."
    # id 2 does not exist: the single banned sentence is the only finding.
    _enqueue_patch_call(llm_mock, [{"id": 2, "replace": "x"}])

    body = await client.post_json(f"/api/documents/{did}/patch", json={"draft": draft})
    assert body["patched_draft"] == draft
    assert body["patch_count"] == 0
    assert len(body["errors"]) == 1
    assert body["report_after"]["total_issues"] >= 1


async def test_patch_clean_draft_skips_llm(client, llm_mock):
    did = await client.create("/api/documents", json={})
    body = await client.post_json(f"/api/documents/{did}/patch", json={"draft": "Nothing to fix here."})
    assert body["skipped"] == "clean"
    assert body["patched_draft"] == "Nothing to fix here."
    assert llm_mock.calls == [] and llm_mock.raw_calls == []  # no LLM call when clean


async def test_patch_text_mode_raw_extends_prompt_with_json_schema(client, llm_mock):
    await _seed_phrase(client)
    await _activate_text_endpoint(client)
    did = await client.create("/api/documents", json={})
    flagged = f"She felt {_BANNED} at once."
    ctx = "Earlier prose precedes the run. "
    llm_mock.enqueue_raw(json.dumps({"patches": [{"id": 1, "replace": "A chill traced her back."}]}))

    body = await client.post_json(f"/api/documents/{did}/patch", json={"draft": flagged, "context": ctx})
    assert body["patched_draft"] == "A chill traced her back."
    assert body["patch_count"] == 1

    # Raw transport: the patch prompt byte-extends document + draft; the
    # forced JSON shape rides json_schema (decoding-only, prompt untouched).
    assert llm_mock.calls == []
    raw = llm_mock.raw_calls[-1]
    assert raw["prompt"].startswith(ctx + flagged)
    assert raw["params"]["json_schema"]["properties"]["patches"]


async def test_patch_text_mode_assisted_rerenders_generation(client, llm_mock):
    await _seed_phrase(client)
    await _activate_text_endpoint(client)
    did = await client.create("/api/documents", json={})
    flagged = f"She felt {_BANNED} at once."
    ctx = "### USER: keep going\nThe last prose line"
    llm_mock.enqueue_raw(json.dumps({"patches": []}))

    body = await client.post_json(f"/api/documents/{did}/patch", json={"draft": flagged, "context": ctx, "assisted": True})
    assert body["skipped"] is None

    # The patch re-runs the EXACT generation render (same parsed messages +
    # open prefill) and byte-extends it with the draft core.
    gen_messages, prefill = build_generation_messages(ctx, assisted=True, completion_mode="text")
    assert llm_mock.render_calls == [{"messages": gen_messages, "prefill": prefill, "reasoning": False}]
    assert llm_mock.raw_calls[-1]["prompt"].startswith(f"<render:{len(gen_messages)}:{prefill}>{flagged}")


async def test_document_revision_conflict_keeps_latest_content(client):
    doc = await client.post_json("/api/documents", json={})
    path = f"/api/documents/{doc['id']}"
    assert (await client.put(path, json={"content": "new", "expected_revision": doc["revision"]})).json()["revision"] == 1
    stale = await client.put_json(path, json={"content": "old", "expected_revision": doc["revision"]}, expected_status=409)
    assert stale["detail"]["document"]["content"] == "new"
    assert (await client.put(path, json={"title": "Renamed"})).json()["content"] == "new"
    assert (await client.get_json(path))["revision"] == 2


def test_a_phrase_group_counts_every_variant_toward_its_occurrence_threshold():
    from backend.analysis.detectors.slop_detector import detect_cliches

    bank = [{"kind": "literal", "variants": ["a beat", "guttural"], "min_occurrences": 3}]

    def flagged(text, **kwargs):
        return [fs.sentence for fs in detect_cliches(text, bank, **kwargs).flagged_sentences]

    assert flagged("A beat passed. Her voice was guttural.") == []
    # The third use across the group's variants is flagged, and every later one; the first two stand.
    text = "A beat passed. Her voice was guttural. Another beat, a beat of silence. Then a beat."
    assert flagged(text) == ["Another beat, a beat of silence.", "Then a beat."]
    # Asked whether the bank covers a phrase at all, the count does not apply.
    assert flagged("A beat passed.", count_occurrences=False) == ["A beat passed."]
    regex = [{"kind": "regex", "pattern": r"\bsmirk(s|ed)?\b", "min_occurrences": 2}]
    assert [fs.sentence for fs in detect_cliches("He smirked. She smirks.", regex).flagged_sentences] == ["She smirks."]
