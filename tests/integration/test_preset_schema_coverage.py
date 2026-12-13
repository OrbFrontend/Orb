"""Drift backstop + end-to-end exercise for the schema-driven preset engine.

The merge engine derives its mechanics from the live schema, so adding a table or an FK column needs no edit in ``presets.py``.
The price of that is a loud check that nothing new escapes the *policy* declared in ``preset_schema.py``: every table must
belong to a domain (or be excluded), every FK must resolve, and no secret-looking column may be unaccounted for. These tests are
that check, plus a full round-trip that drives the generic engine across every domain at once.
"""

import base64
import importlib
import json
import sqlite3
import sys
from contextlib import closing
from pathlib import Path

import pytest

from backend.database import schema
from backend.database.schema import CREATE_TABLES_SQL
from backend.features.backups import engine as presets

_mig_0027 = importlib.import_module("backend.database.migrations.0027_rebuild_persona_lock_fks")


def _fresh_schema_db(tmp_path, extra_sql: str = "") -> sqlite3.Connection:
    """An in-memory-equivalent DB with the current fresh-install schema (+extras)."""
    conn = sqlite3.connect(str(tmp_path / "schema.db"))
    conn.executescript(CREATE_TABLES_SQL)
    if extra_sql:
        conn.executescript(extra_sql)
    return conn


# -- drift check --------------------------------------------------------------


def test_live_schema_is_fully_covered(tmp_path):
    """Every current table maps to a domain, every FK resolves, every secret column
    is declared. This is the test that fails the day someone adds a table or a
    sensitive column without updating preset_schema.py."""
    with closing(_fresh_schema_db(tmp_path)) as conn:
        assert presets.schema_coverage_problems(conn) == []


def test_every_nonexcluded_table_resolves_to_one_domain(tmp_path):
    with closing(_fresh_schema_db(tmp_path)) as conn:
        schema = presets._build_schema_model(conn)
        for name in schema.tables:
            assert schema.domain_of(name) is not None or schema.part_of(name) is not None, name
        # The excluded set is exactly machinery -- never something with a domain.
        for excluded in presets.ps.EXCLUDED_TABLES:
            assert excluded not in schema.tables


@pytest.mark.parametrize(
    "extra_sql,policy,expected",
    [
        # A new top-level table with no DOMAIN_ROOT entry, or an undeclared secret column, is reported by name.
        ("CREATE TABLE widgets (id TEXT PRIMARY KEY, label TEXT NOT NULL);", {}, ["widgets"]),
        ("ALTER TABLE settings ADD COLUMN refresh_token TEXT NOT NULL DEFAULT '';", {}, ["refresh_token"]),
        # A deferred FK edge (a self ref here) is inserted NULL during the merge, so a NOT NULL one would fail every import.
        (
            "CREATE TABLE tree_nodes ("
            "  id INTEGER PRIMARY KEY AUTOINCREMENT,"
            "  conversation_id TEXT NOT NULL REFERENCES conversations(id) ON DELETE CASCADE,"
            "  parent_id INTEGER NOT NULL REFERENCES tree_nodes(id) ON DELETE CASCADE"
            ");",
            {},
            ["tree_nodes.parent_id", "NOT NULL"],
        ),
        # A DOMAIN_ROOTS key that is an owned child (messages cascades from conversations) cannot declare a domain.
        ("", {"DOMAIN_ROOTS": {"messages": "chats"}}, ["messages", "not a true root"]),
        # A stale SECRET_COLUMNS entry is reported, not surfaced later as an OperationalError mid-export.
        ("", {"SECRET_COLUMNS": {("settings", "ghost_token"): ""}}, ["ghost_token"]),
    ],
)
def test_coverage_flags_policy_drift(tmp_path, monkeypatch, extra_sql, policy, expected):
    for name, extra in policy.items():
        monkeypatch.setattr(presets.ps, name, {**getattr(presets.ps, name), **extra})
    with closing(_fresh_schema_db(tmp_path, extra_sql)) as conn:
        if "tree_nodes" in extra_sql:
            assert ("tree_nodes", "parent_id") in presets._build_schema_model(conn).deferred
        problems = presets.schema_coverage_problems(conn)
    assert any(all(part in p for part in expected) for p in problems), problems


def test_new_cascade_child_is_handled_with_zero_edits(tmp_path):
    """The whole point of the refactor: a brand-new child table hung off an existing
    entity via ON DELETE CASCADE is classified, domained, ordered and covered purely
    from the schema -- no edit to presets.py or preset_schema.py."""
    conn = _fresh_schema_db(
        tmp_path,
        "CREATE TABLE message_notes ("
        "  id INTEGER PRIMARY KEY AUTOINCREMENT,"
        "  message_id INTEGER NOT NULL REFERENCES messages(id) ON DELETE CASCADE,"
        "  note TEXT NOT NULL"
        ");",
    )
    try:
        schema = presets._build_schema_model(conn)
        assert schema.tables["message_notes"].kind == "surrogate"  # autoincrement id -> reinsert with remap
        assert schema.domain_of("message_notes") == "chats"  # joins messages -> conversations
        assert schema.root_of("message_notes").name == "conversations"
        # ordered after its owner, and fully covered.
        assert schema.order.index("message_notes") > schema.order.index("messages")
        assert presets.schema_coverage_problems(conn) == []
    finally:
        conn.close()


def test_domain_list_is_frozen():
    """Domains are baked into every exported file's meta, so renaming one silently
    breaks import for every preset already out there. This frozen literal turns a
    rename into a CI failure; *adding* a domain is a deliberate one-line edit here
    (append only). The domains fragments and phrase_bank became profile parts; old files still read through
    LEGACY_DOMAIN_PARTS."""
    assert presets.ALL_DOMAINS == ["characters", "chats", "configs", "documents", "lorebooks"]
    assert presets.PROFILE_PARTS == ("setup", "fragments", "phrase_bank", "global_lorebooks")
    assert set(presets.ps.LEGACY_DOMAIN_PARTS) == {"configs", "fragments", "phrase_bank", "lorebooks"}


# -- fresh-vs-migrated equivalence (the 0026 class of bug) ------------------------


def _strip_persona_lock_fk(conn: sqlite3.Connection, table: str) -> None:
    """Rebuild *table* with persona_lock_id as a bare INTEGER, mimicking a database
    migrated through 0026 but not yet 0027 (the silent-corruption shape)."""
    block = schema.table_create_sql(table).replace(" REFERENCES user_personas(id) ON DELETE SET NULL", "")
    block = block.replace(f"CREATE TABLE IF NOT EXISTS {table}", f"CREATE TABLE {table}_old", 1)
    conn.execute("PRAGMA foreign_keys=OFF")
    conn.execute(block)
    cols = ",".join(r[1] for r in conn.execute(f"PRAGMA table_info({table}_old)"))
    conn.execute(f"INSERT INTO {table}_old ({cols}) SELECT {cols} FROM {table}")
    conn.execute(f"DROP TABLE {table}")
    conn.execute(f"ALTER TABLE {table}_old RENAME TO {table}")


def test_fresh_vs_migrated_equivalence_and_0027_repair(tmp_path):
    """The runtime gate must flag the pre-0027 persona_lock_id divergence (the exact
    0026 bug: an ALTER-added bare INTEGER where a fresh install has an FK), and
    migration 0027 must repair it so the live schema equals a fresh install again."""
    with closing(_fresh_schema_db(tmp_path)) as conn:
        for table in ("conversations", "character_cards"):
            _strip_persona_lock_fk(conn, table)
        conn.commit()

        # The gate names the divergence before 0027 runs.
        before = presets.schema_equivalence_problems(conn)
        assert any("conversations.persona_lock_id" in p for p in before), before
        assert any("character_cards.persona_lock_id" in p for p in before), before
        with pytest.raises(presets.PresetError):
            presets.assert_schema_safe(conn)

        # 0027 rebuilds both tables; the live schema then matches the canonical one.
        _mig_0027.migrate(conn)
        assert presets.schema_equivalence_problems(conn) == []
        for table in ("conversations", "character_cards"):
            assert _mig_0027._has_persona_lock_fk(conn, table)
        presets.assert_schema_safe(conn)  # no longer raises


def test_schema_safety_problems_is_non_fatal_but_preset_ops_stay_fatal(tmp_path):
    """The startup gate must not brick the app: ``schema_safety_problems`` reports the
    same divergence ``assert_schema_safe`` raises on, but returns it as a list instead
    of throwing -- so a schema quirk warns at boot while every preset op still fails
    hard on the identical problems."""
    with closing(_fresh_schema_db(tmp_path)) as conn:
        _strip_persona_lock_fk(conn, "conversations")
        conn.commit()

        # Non-fatal collector: returns the problems, never raises.
        problems = presets.schema_safety_problems(conn)
        assert any("conversations.persona_lock_id" in p for p in problems), problems

        # The hard gate used by export/apply/snapshot raises on the same list.
        with pytest.raises(presets.PresetError) as exc:
            presets.assert_schema_safe(conn)
        assert "conversations.persona_lock_id" in str(exc.value)

        # A clean schema yields no problems and the gate is silent.
        clean_dir = tmp_path / "clean"
        clean_dir.mkdir()
        clean = _fresh_schema_db(clean_dir)
        try:
            assert presets.schema_safety_problems(clean) == []
            presets.assert_schema_safe(clean)  # must not raise
        finally:
            clean.close()


def test_fully_migrated_install_satisfies_gate(tmp_path):
    """An install upgraded through every migration from a frozen historical schema must satisfy the schema-safety gate. This
    is the integration guard that fails the day a migration leaves the live schema unlike CREATE_TABLES_SQL (a missing FK like
    0026, a stale column like 0008's settings.active_model_config_id) -- a class the equivalence gate exists to stop reaching
    production.
    """
    from backend.database.migrations import run_pending

    db = tmp_path / "upgraded.db"
    conn = sqlite3.connect(str(db))
    conn.executescript((Path(__file__).parent.parent / "fixtures" / "schema_pre_group_chats.sql").read_text())
    conn.commit()
    conn.close()
    run_pending(str(db))

    with closing(sqlite3.connect(str(db))) as conn:
        assert presets.schema_equivalence_problems(conn) == []
        assert presets.schema_coverage_problems(conn) == []
        presets.assert_schema_safe(conn)  # must not raise


# -- merge regressions (PR #90 audit) --------------------------------------------


def _two_fresh_dbs(tmp_path) -> tuple[str, str]:
    paths = str(tmp_path / "main.db"), str(tmp_path / "preset.db")
    for path in paths:
        with closing(sqlite3.connect(path)) as conn:
            conn.executescript(CREATE_TABLES_SQL)
            conn.commit()
    return paths


def _seed(path: str, sql_pairs: list[tuple[str, tuple]]) -> None:
    with closing(sqlite3.connect(path)) as conn:
        conn.execute("PRAGMA foreign_keys=OFF")  # may seed deliberately malformed source rows
        for sql, params in sql_pairs:
            conn.execute(sql, params)
        conn.commit()


def _merge(main_path: str, preset_path: str, included: set, *, replace: bool = False) -> None:
    conn = sqlite3.connect(main_path, isolation_level=None)
    try:
        conn.execute("PRAGMA foreign_keys=OFF")
        conn.execute("ATTACH DATABASE ? AS preset", (preset_path,))
        conn.execute("BEGIN")
        presets._merge(conn, included, replace)
        assert conn.execute("PRAGMA foreign_key_check").fetchall() == []
        conn.execute("COMMIT")
    finally:
        conn.execute("DETACH DATABASE preset")
        conn.close()


def test_persona_lock_survives_gapped_persona_ids(tmp_path):
    """Regression: a character locked to a file persona whose ids have gaps used to
    be double-remapped (phase C resolves it, phase E remapped it again through the
    same map), silently re-pointing it at the wrong persona. The lock must survive."""
    main, preset = _two_fresh_dbs(tmp_path)
    ts = "2024-01-01"
    # File personas have a gap: ids {2, 5} reinsert as {1, 2}, so new id 2 collides
    # with file old id 2 -- the trigger for the double remap.
    _seed(
        preset,
        [
            ("INSERT INTO user_personas (id, name, created_at, updated_at) VALUES (2, 'Alice', ?, ?)", (ts, ts)),
            ("INSERT INTO user_personas (id, name, created_at, updated_at) VALUES (5, 'Bob', ?, ?)", (ts, ts)),
            (
                "INSERT INTO character_cards (id, name, created_at, updated_at, persona_lock_id) "
                "VALUES ('char-1', 'Locked', ?, ?, 5)",
                (ts, ts),
            ),
        ],
    )
    _merge(main, preset, {"characters", "configs"})
    with closing(sqlite3.connect(main)) as conn:
        locked = conn.execute(
            "SELECT cc.name, up.name FROM character_cards cc LEFT JOIN user_personas up ON cc.persona_lock_id = up.id"
        ).fetchall()
    assert locked == [("Locked", "Bob")], locked


def test_orphan_surrogate_row_is_dropped_not_crashed(tmp_path):
    """Regression: a surrogate row dropped during insert (an external preset whose
    workflow_attachment points at an absent message) used to raise KeyError in the
    deferred fixup and abort the whole apply. It must be skipped instead."""
    main, preset = _two_fresh_dbs(tmp_path)
    ts = "2024-01-01"
    _seed(
        preset,
        [
            ("INSERT INTO conversations (id, title, created_at) VALUES ('c1', 't', ?)", (ts,)),
            (
                "INSERT INTO messages (id, conversation_id, role, content, turn_index, created_at) "
                "VALUES (10, 'c1', 'user', 'hi', 0, ?)",
                (ts,),
            ),
            (
                "INSERT INTO workflow_attachments (id, message_id, mime_type, data_b64, created_at, workflow_id) "
                "VALUES (7, 999, 'image/png', 'AAA', ?, 'wf')",
                (ts,),
            ),
        ],
    )
    _merge(main, preset, {"chats", "characters"})  # must not raise
    with closing(sqlite3.connect(main)) as conn:
        assert conn.execute("SELECT COUNT(*) FROM workflow_attachments").fetchone()[0] == 0
        assert conn.execute("SELECT COUNT(*) FROM messages").fetchone()[0] == 1


def test_self_parented_message_is_healed_to_root(tmp_path):
    """Regression: a self-parented (or cyclic) message in the source used to import
    as a faithful loop the app's tree-walk can spin on. The fixup must null the
    closing edge so the chain reaches root."""
    main, preset = _two_fresh_dbs(tmp_path)
    ts = "2024-01-01"
    _seed(
        preset,
        [
            ("INSERT INTO conversations (id, title, created_at) VALUES ('c1', 't', ?)", (ts,)),
            (
                "INSERT INTO messages (id, conversation_id, role, content, turn_index, parent_id, created_at) "
                "VALUES (10, 'c1', 'user', 'self', 0, 10, ?)",
                (ts,),
            ),
        ],
    )
    _merge(main, preset, {"chats", "characters"})
    with closing(sqlite3.connect(main)) as conn:
        parents = conn.execute("SELECT parent_id FROM messages").fetchall()
    assert parents == [(None,)], parents


# -- full round-trip across every domain ----------------------------------------


def _insert_conv_tree(path: str, cid: str, persona_id: int | None) -> None:
    with closing(sqlite3.connect(path)) as conn:
        ts = "2024-01-01T00:00:00"
        conn.execute(
            "INSERT INTO conversations (id, title, created_at, persona_lock_id) VALUES (?, ?, ?, ?)",
            (cid, f"Chat {cid}", ts, persona_id),
        )
        m1 = conn.execute(
            "INSERT INTO messages (conversation_id, role, content, turn_index, parent_id, created_at) "
            "VALUES (?, 'user', 'hello', 0, NULL, ?)",
            (cid, ts),
        ).lastrowid
        m2 = conn.execute(
            "INSERT INTO messages (conversation_id, role, content, turn_index, parent_id, created_at) "
            "VALUES (?, 'assistant', 'world', 1, ?, ?)",
            (cid, m1, ts),
        ).lastrowid
        conn.execute("UPDATE conversations SET active_leaf_id = ? WHERE id = ?", (m2, cid))
        conn.execute("INSERT INTO director_state (conversation_id, active_moods) VALUES (?, '[]')", (cid,))
        conn.commit()


# The tables the round-trip's _signature() actually reads (declared explicitly so a new table can't silently drop out of
# round-trip coverage -- see test_signature_covers_every_domain_table).
SIGNATURE_TABLES = frozenset(
    {
        "character_cards",
        "character_expressions",
        "character_avatar_focus",
        "library_tags",
        "user_personas",
        "conversations",
        "conversation_worlds",
        "group_members",
        "messages",
        "rolling_compressions",
        "workflow_attachment_access",
        "director_state",
        "fragment_state_events",
        "worlds",
        "lorebook_entries",
        "world_changesets",
        "member_sheet_proposals",
        "phrase_bank",
        "slop_dismissals",
        "mood_fragments",
        "interactive_fragments",
        "documents",
        "profiles",
        "prompt_blocks",
        "profile_worlds",
    }
)

# Tables the round-trip deliberately does NOT signature-compare. Documented so the
# self-coverage test forces a conscious choice for every new table.
SIGNATURE_ALLOWLIST = frozenset(
    {
        # configs domain: round-trip asserts its presence via the summary, not content.
        "settings",
        "endpoints",
        "model_configs",
        # pure log / attachment tables: not part of any domain's user-facing identity.
        "conversation_logs",
        "user_attachments",
        "workflow_attachments",
        # Local review state for the duplicate finder: "I looked at this exact pair of cards and chose to keep both". Every row
        # names two card ids and stamps their body hashes, so it is meaningful only against this install's library -- a preset
        # applied elsewhere would carry dismissals for pairs that do not exist there.
        "duplicate_dismissals",
    }
)


def _signature(path: str) -> dict:
    """Canonical, surrogate-id-independent content of every data domain.

    Surrogate ids (messages, personas, ...) are never compared directly; references to them are resolved to the parent's portable
    identity (a persona's name, a leaf message's content) so two databases that differ only by autoincrement renumbering produce
    the same signature. The tables read here are pinned by ``SIGNATURE_TABLES`` and checked against the live schema below.
    """
    conn = sqlite3.connect(path)
    conn.row_factory = sqlite3.Row

    def q(sql):
        return sorted(tuple(r) for r in conn.execute(sql).fetchall())

    try:
        return {
            "characters": q(
                "SELECT cc.name, cc.world_id, up.name FROM character_cards cc "
                "LEFT JOIN user_personas up ON cc.persona_lock_id = up.id"
            ),
            "character_expressions": q(
                "SELECT cc.name, ce.label, ce.mime FROM character_expressions ce "
                "JOIN character_cards cc ON ce.character_card_id = cc.id"
            ),
            "character_avatar_focus": q(
                "SELECT cc.name, f.focus, f.stamp FROM character_avatar_focus f "
                "JOIN character_cards cc ON f.character_card_id = cc.id"
            ),
            "conversations": q("SELECT id, title, compression_threshold FROM conversations"),
            "conversation_worlds": q("SELECT conversation_id, world_id, enabled FROM conversation_worlds"),
            "conv_persona": q(
                "SELECT c.id, up.name FROM conversations c LEFT JOIN user_personas up ON c.persona_lock_id = up.id"
            ),
            "group_members": q(
                "SELECT conversation_id, speaker_key, character_card_id, display_name, public_profile_override, "
                "card_sheet_override, member_kind, sort_order, muted, active FROM group_members"
            ),
            # A pending sheet update is user-facing work in progress, not a log: its whole point is that someone still has to
            # decide it. Compared through the member's portable identity, since group_members.id is re-minted on the way in.
            "member_sheet_proposals": q(
                "SELECT gm.speaker_key, p.base_sheet, p.proposed_sheet, p.summary, p.status "
                "FROM member_sheet_proposals p JOIN group_members gm ON p.member_id = gm.id"
            ),
            "messages": q("SELECT conversation_id, turn_index, role, content FROM messages"),
            "workflow_attachment_access": q(
                "SELECT m.conversation_id, m.content, w.filename, a.recent_accesses FROM workflow_attachment_access a "
                "JOIN workflow_attachments w ON w.id = a.attachment_id JOIN messages m ON m.id = w.message_id"
            ),
            "rolling_compressions": q(
                "SELECT s.conversation_id, m.content, s.covered, s.source_hash, s.summary "
                "FROM rolling_compressions s JOIN messages m ON s.message_id = m.id"
            ),
            "active_leaf": q("SELECT c.id, m.content FROM conversations c LEFT JOIN messages m ON c.active_leaf_id = m.id"),
            "director_state": q("SELECT conversation_id FROM director_state"),
            # A branch's saved state is user-facing chat content. Its anchor is a surrogate id, so it is compared through the
            # anchor's content; entry ids are portable text and must survive, or a later event would name an entry that no
            # longer exists.
            "fragment_state_events": q(
                "SELECT e.conversation_id, m.content, e.fragment_id, e.entry_id, e.op, e.text, e.source "
                "FROM fragment_state_events e JOIN messages m ON e.message_id = m.id"
            ),
            "worlds": q("SELECT id, name, dynamic_enabled, content_revision FROM worlds"),
            "profile_worlds": q("SELECT profile_id, world_id FROM profile_worlds"),
            # Overlay metadata is part of a lorebook's identity: a preset that restored the rows but flattened their layer would
            # silently turn Agent-managed state into authored lore.
            "lorebook_entries": q(
                "SELECT world_id, name, content, entry_layer, overlay_action, archived FROM lorebook_entries"
            ),
            # A replacement's target is a surrogate id, so it is compared through
            # the target's portable identity (its name) rather than the raw id.
            "lorebook_overlay_targets": q(
                "SELECT le.name, target.name FROM lorebook_entries le "
                "LEFT JOIN lorebook_entries target ON le.supersedes_entry_id = target.id "
                "WHERE le.entry_layer = 'dynamic'"
            ),
            "world_changesets": q("SELECT world_id, status, origin, summary, operations FROM world_changesets"),
            # The source pointers are nullable cross-domain references; compare them through the message they name, so a
            # changeset that came back attached to the wrong message (or detached) is caught.
            "changeset_sources": q(
                "SELECT wc.summary, m.content, wc.source_conversation_id, wc.source_character_label "
                "FROM world_changesets wc LEFT JOIN messages m ON wc.source_assistant_message_id = m.id"
            ),
            # The library's curated vocabulary, plus the tags and tagger stamps that live on the cards themselves. Compared
            # through the card's name, like expressions above, because the round-trip is free to renumber ids.
            "library_tags": q("SELECT name, position FROM library_tags"),
            "auto_tags": q("SELECT name, tags, auto_tag_vocab_hash, auto_tag_card_updated_at FROM character_cards"),
            "personas": q("SELECT name, description FROM user_personas"),
            "phrase_bank": q("SELECT profile_id, variants, kind, pattern FROM phrase_bank"),
            "slop_dismissals": q("SELECT profile_id, key, pattern, dismissed_at FROM slop_dismissals"),
            "fragments": q("SELECT profile_id, id, label, enabled FROM mood_fragments"),
            "interactive_fragments": q("SELECT profile_id, id, label, enabled FROM interactive_fragments"),
            "documents": q("SELECT title, content, generated_spans, revision FROM documents"),
            "profiles": q("SELECT id, name, config FROM profiles"),
            "prompt_blocks": q(
                "SELECT profile_id, id, kind, label, content, role, region, sort_order, enabled FROM prompt_blocks"
            ),
        }
    finally:
        conn.close()


def test_signature_covers_every_domain_table(tmp_path):
    """Self-coverage: the tables _signature() reads, plus a documented allowlist of
    tables it deliberately skips, must partition the whole schema. Adding a table
    then fails this until the developer either extends _signature or consciously
    allowlists it -- a new table can never silently drop out of round-trip coverage."""
    with closing(_fresh_schema_db(tmp_path)) as conn:
        all_tables = set(presets._build_schema_model(conn).tables)
    assert SIGNATURE_TABLES & SIGNATURE_ALLOWLIST == set(), "a table is both signatured and allowlisted"
    assert SIGNATURE_TABLES | SIGNATURE_ALLOWLIST == all_tables, {
        "unaccounted (extend _signature or allowlist)": all_tables - SIGNATURE_TABLES - SIGNATURE_ALLOWLIST,
        "stale (not in schema)": (SIGNATURE_TABLES | SIGNATURE_ALLOWLIST) - all_tables,
    }


async def test_full_round_trip_is_identity_modulo_surrogate_ids(client, db_path):
    """Seed every domain, export a full preset, scramble the live DB, then apply the
    file with replace=True: the database must come back row-for-row identical
    (ignoring autoincrement renumbering). One assertion exercises the entire generic
    engine -- topo order, surrogate remap, FK rewrite, self/cycle fixup, child-replace
    and cross-domain reconcile -- across all domains together."""
    path = str(db_path)

    # personas, worlds + entries, characters (one world-linked, one persona-locked).
    p1 = await client.create("/api/user-personas", json={"name": "Ada"})
    w1 = await client.create("/api/worlds", json={"name": "Mythos"})
    await client.post(f"/api/worlds/{w1}/entries", json={"name": "Lore A", "content": "alpha"})
    await client.post(f"/api/worlds/{w1}/entries", json={"name": "Lore B", "content": "beta"})
    linked = await client.create("/api/characters", json={"name": "Linked"})
    await client.put(f"/api/characters/{linked}", json={"world_id": w1})
    locked = await client.create("/api/characters", json={"name": "Locked", "avatar_b64": "eA==", "avatar_mime": "image/png"})
    await client.put(f"/api/characters/{locked}/avatar/focus", json={"focus": [0.1, 0.0, 0.6, 0.5]})
    await client.put(f"/api/characters/{locked}", json={"persona_lock_id": p1})
    from backend.database import set_workflow_character_state
    from backend.workflows.tts.synth import WORKFLOW_ID, normalize_profile

    await set_workflow_character_state(
        locked, WORKFLOW_ID, normalize_profile({"backend": "spark", "voice_id": "cloned", "speaker_tokens": list(range(32))})
    )

    # a chat tree, persona-locked, with an active leaf to remap.
    _insert_conv_tree(path, "conv-keep", p1)
    await client.put(f"/api/conversations/conv-keep/worlds/{w1}", json={"enabled": True})

    # Dynamic Worlds: an overlay row replacing an authored entry, plus one applied changeset (source pointers into the chat
    # above -- a nullable cross-domain reference) and one pending proposal. Together these cover the overlay metadata, the
    # self-FK on supersedes_entry_id, and the world_changesets -> messages/conversations pointers.
    await client.put(f"/api/worlds/{w1}/dynamic", json={"enabled": True})
    with closing(sqlite3.connect(path)) as dyn:
        ts = "2026-01-01T00:00:00"
        target = dyn.execute("SELECT id FROM lorebook_entries WHERE name = 'Lore A'").fetchone()[0]
        asst = dyn.execute("SELECT id FROM messages WHERE conversation_id = 'conv-keep' AND role = 'assistant'").fetchone()[0]
        user = dyn.execute("SELECT id FROM messages WHERE conversation_id = 'conv-keep' AND role = 'user'").fetchone()[0]
        clip = dyn.execute(
            "INSERT INTO workflow_attachments (message_id, workflow_id, filename, mime_type, data_b64, created_at) "
            "VALUES (?, 'tts', 'clip.wav', 'audio/wav', 'QUJD', ?)",
            (asst, ts),
        ).lastrowid
        dyn.execute("INSERT INTO workflow_attachment_access (attachment_id, recent_accesses) VALUES (?, '[3,2,1]')", (clip,))
        dyn.execute(
            "INSERT INTO rolling_compressions (conversation_id, message_id, covered, source_hash, summary) "
            "VALUES ('conv-keep', ?, 2, 'digest', 'The story so far.')",
            (asst,),
        )
        dyn.execute(
            "INSERT INTO lorebook_entries (world_id, name, content, entry_layer, overlay_action, supersedes_entry_id,"
            " created_at, updated_at) VALUES (?, 'Lore A (revised)', 'alpha prime', 'dynamic', 'replace', ?, ?, ?)",
            (w1, target, ts, ts),
        )
        dyn.execute(
            "INSERT INTO world_changesets (world_id, status, base_revision, applied_revision,"
            " source_user_message_id, source_assistant_message_id, source_conversation_id,"
            " source_character_label, source_conversation_label, origin, summary, operations, created_at, applied_at)"
            " VALUES (?, 'applied', 2, 3, ?, ?, 'conv-keep', 'Linked', 'Chat conv-keep', 'agent',"
            ' \'Lore A revised\', \'[{"op": "replace", "target_entry_id": 1}]\', ?, ?)',
            (w1, user, asst, ts, ts),
        )
        dyn.execute(
            "INSERT INTO world_changesets (world_id, status, base_revision, source_conversation_id,"
            " source_character_label, origin, summary, operations, created_at)"
            " VALUES (?, 'pending', 3, 'conv-keep', 'Linked', 'agent', 'Awaiting review', '[]', ?)",
            (w1, ts),
        )
        dyn.commit()

    # configs touch, plus a phrase-bank row (surrogate full-replace path), a mood fragment (stable upsert) and a global
    # mark, and a second profile whose copies differ, so the profile parts carry real data round-trip.
    await client.put("/api/settings", json={"user_name": "Ada", "user_description": "keep me"})
    await client.put(f"/api/worlds/{w1}", json={"is_global": True})
    second = (await client.post_json("/api/profiles", json={"name": "Second", "copy_from": "default"}))["id"]
    with closing(sqlite3.connect(path)) as seed:
        seed.execute(
            "INSERT INTO phrase_bank (profile_id, variants, kind, pattern) VALUES ('default', '[\"hi\"]', 'literal', NULL)"
        )
        # A dismissed suggestion is a phrase-bank decision and must come back; a
        # stored suggestion is derived, quotes chat text, and must not ship.
        seed.execute(
            "INSERT INTO slop_dismissals (profile_id, key, pattern, dismissed_at) "
            "VALUES ('default', 'n:= a beat', 'a beat', '2026-01-01')"
        )
        seed.execute(
            "INSERT INTO slop_suggestions (profile_id, key, lane, label, pattern, examples, mined_at) "
            "VALUES ('default', 'n:= a pause', 'new', 'A pause.', 'a pause', '[\"*A pause.*\"]', '2026-01-01')"
        )
        seed.execute(
            "INSERT INTO mood_fragments (profile_id, id, label, description, prompt_text) "
            "VALUES ('default', 'frag-1', 'Calm', 'desc', 'be calm')"
        )
        seed.execute("UPDATE mood_fragments SET enabled = 1 - enabled WHERE profile_id = ?", (second,))
        seed.execute("DELETE FROM profile_worlds WHERE profile_id = ?", (second,))
        seed.execute(
            "INSERT INTO documents (id, title, content, generated_spans, created_at, updated_at) "
            "VALUES ('doc-1', 'Draft', 'once upon a time', '[[10,16]]', '2026-01-01', '2026-01-01')"
        )
        # The library's tag vocabulary plus one card carrying a tagger answer: a root in the characters domain whose names the
        # cards' own tags column references, so the round-trip has to carry both halves.
        seed.execute("INSERT INTO library_tags (name, position) VALUES ('Fantasy', 0), ('Romance', 1)")
        seed.execute(
            "UPDATE character_cards SET tags = '[\"Fantasy\"]', "
            "auto_tag_vocab_hash = 'hash-1', auto_tag_card_updated_at = '2026-01-01' WHERE id = ?",
            (locked,),
        )
        seed.commit()

    before = _signature(path)

    every_part = {pid: list(presets.PROFILE_PARTS) for pid in ("default", second)}
    name = (
        await client.post_json(
            "/api/backups/export",
            json={"domains": list(presets.ALL_DOMAINS), "profiles": every_part, "strip_keys": False, "label": "roundtrip"},
        )
    )["name"]
    preset_path = presets.library_path(name)
    with closing(sqlite3.connect(preset_path)) as exported:
        assert exported.execute("SELECT COUNT(*) FROM slop_suggestions").fetchone()[0] == 0

    # Scramble the live DB across domains: delete, edit, and add rows everywhere.
    with closing(sqlite3.connect(path)) as scramble:
        scramble.execute("DELETE FROM slop_dismissals")
        scramble.execute("DELETE FROM mood_fragments WHERE profile_id = ?", (second,))
        scramble.execute("INSERT INTO profile_worlds (profile_id, world_id) VALUES (?, ?)", (second, w1))
        scramble.commit()
    await client.delete(f"/api/characters/{linked}")
    await client.put(f"/api/characters/{locked}", json={"name": "Renamed"})
    await client.post("/api/characters", json={"name": "Intruder"})
    _insert_conv_tree(path, "conv-extra", None)
    w2 = await client.create("/api/worlds", json={"name": "Junk"})
    await client.post(f"/api/worlds/{w2}/entries", json={"name": "noise", "content": "x"})
    await client.put("/api/settings", json={"user_name": "Eve"})

    # Drive the generic engine on a full-coverage file (replace = restore semantics).
    import asyncio

    summary = await asyncio.to_thread(presets.apply_preset, preset_path, replace=True)

    after = _signature(path)
    assert after == before, {k: (before[k], after[k]) for k in before if before[k] != after[k]}
    # "characters" sums the row counts of every root in the domain: two cards plus the two curated vocabulary tags
    # (character_expressions rides along as a cascade child and is not counted).
    assert summary["chats"] == 1 and summary["characters"] == 4 and summary["configs"] == 1 and summary["profiles"] == 2

    # And the committed state has no dangling foreign keys.
    with closing(sqlite3.connect(path)) as conn:
        assert conn.execute("PRAGMA foreign_key_check").fetchall() == []


# -- excluded-table tripwires (data must never hide in EXCLUDED_TABLES) ------------


def test_excluded_data_tables_are_empty_in_fresh_schema(tmp_path):
    """Every excluded table other than the meta/migration bookkeeping must be empty
    on a fresh install -- excluded tables are invisible to export and merge, so any
    rows they carry would silently never be backed up."""
    with closing(_fresh_schema_db(tmp_path)) as conn:
        for tbl in presets.ps.EXCLUDED_TABLES:
            if tbl in presets._EXCLUDED_MAY_HAVE_ROWS:
                continue
            if not conn.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name=?", (tbl,)).fetchone():
                continue
            assert conn.execute(f"SELECT COUNT(*) FROM {tbl}").fetchone()[0] == 0, tbl


async def test_build_preset_rejects_rows_in_excluded_table(client, db_path):
    """Runtime tripwire: parking real data in an excluded table must fail the export
    loudly rather than ship a backup that silently omits it."""
    import asyncio

    path = str(db_path)
    await client.post("/api/characters", json={"name": "Keep"})
    with closing(sqlite3.connect(path)) as seed:
        seed.execute("PRAGMA foreign_keys=OFF")  # message_attachments.message_id NOT NULL; we only need a row to exist
        # Fresh installs no longer carry this legacy table (schema.py dropped it when first-boot migration stamping landed);
        # recreate it as an upgraded pre-0020 DB would still have it.
        seed.execute(
            "CREATE TABLE IF NOT EXISTS message_attachments ("
            " id INTEGER PRIMARY KEY AUTOINCREMENT, message_id INTEGER NOT NULL,"
            " mime_type TEXT NOT NULL, data_b64 TEXT NOT NULL, filename TEXT, size INTEGER,"
            " created_at TEXT NOT NULL)"
        )
        seed.execute(
            "INSERT INTO message_attachments (message_id, mime_type, data_b64, created_at) "
            "VALUES (1, 'image/png', 'AAA', '2024-01-01')"
        )
        seed.commit()

    with pytest.raises(presets.PresetError) as exc:
        await asyncio.to_thread(presets.build_preset, ["characters"], False)
    assert "message_attachments" in str(exc.value)


# -- secrets hiding inside free-form JSON columns ---------------------------------


def _sensitive_leaves(node, prefix: tuple[str, ...] = ()) -> list[tuple[str, ...]]:
    """Every path under `node` whose leaf key reads as a credential.

    ``is_sensitive_column``'s own rule, run one level down: these columns hold JSON, so the name check that guards a real column
    has to be applied to the keys inside it. A list level contributes ``"*"``, the same wildcard a map keyed by provider id
    does.
    """
    found: list[tuple[str, ...]] = []
    if isinstance(node, dict):
        for key, value in node.items():
            if isinstance(value, (dict, list)):
                found.extend(_sensitive_leaves(value, (*prefix, str(key))))
            elif presets.ps.is_sensitive_column(str(key)):
                found.append((*prefix, str(key)))
    elif isinstance(node, list):
        for item in node:
            found.extend(_sensitive_leaves(item, (*prefix, "*")))
    return found


def _path_is_declared(declared: tuple[tuple[str, ...], ...], found: tuple[str, ...]) -> bool:
    return any(
        len(path) == len(found) and all(a == "*" or a == b for a, b in zip(path, found, strict=True)) for path in declared
    )


def _profile_surfaces(workflow_id: str) -> list[dict]:
    """``normalize_profile({})`` for every module of a workflow that defines one.

    Found by scanning modules already imported rather than by walking the package: registering the workflows imports every
    ``hooks`` module, which is what pulls both of today's normalizers in, while a tree walk would import optional adapter
    dependencies that need not be installed.
    """
    prefix = f"backend.workflows.{workflow_id}."
    seen: set[int] = set()
    out: list[dict] = []
    for name, module in list(sys.modules.items()):
        if not name.startswith(prefix):
            continue
        fn = getattr(module, "normalize_profile", None)
        if callable(fn) and id(fn) not in seen:
            seen.add(id(fn))
            out.append(fn({}))
    return out


def test_secret_json_paths_declare_every_workflow_credential():
    """Walk what the workflows actually *normalize to* -- not ``CONFIG_DEFAULTS``.

    A ``CONFIG_DEFAULTS`` walk would pass while the leak it exists to guard sat undefended: the TTS key is not config at all, it
    is a per-character profile field, and TTS's ``CONFIG_DEFAULTS`` carries no ``api_key``. ``Workflow`` exposes no
    profile-defaults field for a walker to find either, so the normalized surfaces are the only honest thing to walk.

    The test may import both the registry and ``preset_schema``; ``preset_schema`` must not import the registry (layering), so
    the table stays hand-maintained and this asserts it matches.
    """
    from backend.workflows import list_workflows

    undeclared: list[tuple[str, str, tuple[str, ...]]] = []
    for workflow in list_workflows():
        normalizer = workflow.config_normalizer
        surfaces = [("settings", "workflow_config", normalizer({}) if normalizer else dict(workflow.config_defaults))]
        surfaces += [("character_cards", "workflow_state", profile) for profile in _profile_surfaces(workflow.id)]
        for table, column, payload in surfaces:
            declared = presets.ps.SECRET_JSON_PATHS[(table, column)]
            for leaf in _sensitive_leaves(payload):
                path = (workflow.id, *leaf)
                if not _path_is_declared(declared, path):
                    undeclared.append((table, column, path))
    assert undeclared == [], f"declare these in preset_schema.SECRET_JSON_PATHS: {undeclared}"


_WORKFLOW_JSON_COLUMNS = ("workflow_config", "workflow_state")


def test_every_free_form_workflow_json_column_is_declared(tmp_path):
    """An absent key and an empty tuple say different things.

    The three ``workflow_state`` columns are the same free-form per-workflow slot, written through the same toolkit helpers;
    only one holds a credential today. All of them must therefore be a deliberate declaration rather than an oversight.
    """
    with closing(_fresh_schema_db(tmp_path)) as conn:
        columns = set()
        for (table,) in conn.execute("SELECT name FROM sqlite_master WHERE type='table'").fetchall():
            if table in presets.ps.EXCLUDED_TABLES:
                continue
            for row in conn.execute(f"PRAGMA table_info({table})").fetchall():
                if row[1] in _WORKFLOW_JSON_COLUMNS:
                    columns.add((table, row[1]))
    assert columns == {key for key in presets.ps.SECRET_JSON_PATHS if key[1] in _WORKFLOW_JSON_COLUMNS}


async def test_workflow_config_scrub_blanks_only_the_declared_key(client, db_path):
    """The reason the column is declared by *path* and not by name.

    Declaring ``settings.workflow_config`` secret would blank the whole slot and destroy every style, imported graph and TTS
    setting; a blind recursive blank-by-key-name would mangle an imported ComfyUI graph's node inputs. So this asserts both
    halves: the key goes, everything beside it survives byte-for-byte.
    """
    blob = {
        "image_gen": {
            "source": "cloud",
            "external_comfy": {
                "api_key": "comfy-key-must-not-ship",
                "api_url": "http://127.0.0.1:8188",
                # A node input literally named api_key inside a user-imported graph:
                # not Orb's credential, and a by-name blank would destroy it.
                "user_graphs": [{"id": "user_a", "graph": {"7": {"inputs": {"api_key": "graph-node-value"}}}}],
            },
            # The model rides the style, not the connection -- a connection is an
            # address and a credential, so `api_key` is the only leaf here to blank.
            "styles": [{"id": "realistic", "prompt": "RAW photo", "model": "grok-imagine-image"}],
            "cloud": {"providers": {"xai": {"api_key": "xai-key-must-not-ship", "base_url": ""}}},
        },
        "tts": {"auto_play": True},
    }
    with closing(sqlite3.connect(str(db_path))) as seed:
        seed.execute("UPDATE settings SET workflow_config = ?", (json.dumps(blob),))
        seed.commit()

    name = (await client.post_json("/api/backups/export", json={"domains": ["characters"], "strip_keys": False}))["name"]
    with closing(sqlite3.connect(presets.library_path(name))) as exported:
        stored = json.loads(exported.execute("SELECT workflow_config FROM settings WHERE id = 1").fetchone()[0])

    assert stored["image_gen"]["external_comfy"]["api_key"] == ""
    assert stored["image_gen"]["cloud"]["providers"]["xai"]["api_key"] == ""
    # Everything the user would lose if this were a column-level blank.
    assert stored["image_gen"]["styles"] == blob["image_gen"]["styles"]
    assert stored["image_gen"]["styles"][0]["model"] == "grok-imagine-image"
    assert stored["image_gen"]["external_comfy"]["user_graphs"] == blob["image_gen"]["external_comfy"]["user_graphs"]
    assert stored["image_gen"]["cloud"]["providers"]["xai"]["base_url"] == ""
    assert stored["tts"] == {"auto_play": True}


# -- secret-canary leak sentinel --------------------------------------------------


def _nest(path: tuple[str, ...], value: str) -> dict:
    node: object = value
    for key in reversed(path):
        node = {("representative" if key == "*" else key): node}
    assert isinstance(node, dict)
    return node


def _deep_merge(dst: dict, src: dict) -> dict:
    for key, value in src.items():
        if isinstance(value, dict) and isinstance(dst.get(key), dict):
            _deep_merge(dst[key], value)
        else:
            dst[key] = value
    return dst


async def test_no_secret_canary_leaks_in_exports(client, db_path):
    """Seed a unique sentinel into every declared secret -- column *and* JSON path -- then prove no leak path ships it: (a) any
    single domain exported without ``configs`` must contain no sentinel at all; (b) a full export with ``strip_keys`` must
    contain no *api_key* sentinel. A future leak fails this generically, not just for the declared columns' happy path.

    Deriving the JSON canaries from ``SECRET_JSON_PATHS`` proves more than a table-shape assertion can: it proves
    ``_blank_json_paths`` actually *walks* each declared path. Seeding ``character_cards.workflow_state`` is also the failing-
    then-passing proof of the live TTS leak -- before this landed, the ``characters`` domain exported with that key intact.
    """
    path = str(db_path)

    def canary(table: str, col: str) -> bytes:
        return f"LEAK-CANARY-{table}-{col}".encode()

    def json_canary(table: str, col: str, leaf: tuple[str, ...]) -> bytes:
        return "LEAK-CANARY-{}-{}-{}".format(table, col, ".".join(leaf)).encode()

    # The JSON canaries need rows to live on: character_cards is where the TTS key sits, and it is empty on a fresh DB.
    await client.post("/api/characters", json={"name": "Canary"})

    json_canaries: list[bytes] = []
    with closing(sqlite3.connect(path)) as seed:
        for table, col in presets.ps.SECRET_COLUMNS:
            seed.execute(f"UPDATE {table} SET {col} = ?", (canary(table, col).decode(),))
        for (table, col), paths in presets.ps.SECRET_JSON_PATHS.items():
            if not paths:
                continue
            payload: dict = {}
            for leaf in paths:
                value = json_canary(table, col, leaf)
                json_canaries.append(value)
                _deep_merge(payload, _nest(leaf, value.decode()))
            seed.execute(f"UPDATE {table} SET {col} = ?", (json.dumps(payload),))
        seed.commit()
    assert json_canaries, "SECRET_JSON_PATHS declares no path; this test would prove nothing"

    all_canaries = [canary(t, c) for (t, c) in presets.ps.SECRET_COLUMNS] + json_canaries
    api_key_canaries = [canary(t, c) for (t, c) in presets.ps.SECRET_COLUMNS if c in presets.ps.CREDENTIAL_LEAVES] + [
        json_canary(t, c, leaf)
        for (t, c), paths in presets.ps.SECRET_JSON_PATHS.items()
        for leaf in paths
        if leaf[-1] in presets.ps.CREDENTIAL_LEAVES
    ]

    # (a) every single domain that does NOT pull in configs, and each profile part but the setup -> nothing personal ships.
    for domain in [d for d in presets.ALL_DOMAINS if d != "configs"] + ["fragments", "phrase_bank"]:
        name = (await client.post_json("/api/backups/export", json={"domains": [domain], "strip_keys": False}))["name"]
        blob = Path(presets.library_path(name)).read_bytes()
        leaked = [c.decode() for c in all_canaries if c in blob]
        assert leaked == [], (domain, leaked)

    # (b) full export with strip_keys -> only the credential sentinels must be gone.
    name = (await client.post_json("/api/backups/export", json={"domains": list(presets.ALL_DOMAINS), "strip_keys": True}))[
        "name"
    ]
    blob = Path(presets.library_path(name)).read_bytes()
    leaked_keys = [c.decode() for c in api_key_canaries if c in blob]
    assert leaked_keys == [], leaked_keys


async def test_persona_avatar_never_ships_without_the_configs_domain(client, db_path):
    canary = base64.b64encode(b"LEAK-CANARY-user_personas-avatar_b64").decode().encode()
    await client.post_checked(
        "/api/user-personas", json={"name": "Pictured", "avatar_b64": canary.decode(), "avatar_mime": "image/png"}
    )

    for domain in [d for d in presets.ALL_DOMAINS if d != "configs"]:
        name = (await client.post_json("/api/backups/export", json={"domains": [domain], "strip_keys": False}))["name"]
        assert canary not in Path(presets.library_path(name)).read_bytes(), domain
