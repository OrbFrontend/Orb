"""Recursive keyword activation follows SillyTavern's rules, and the recursion flags survive a World Info import."""

from backend.core import Macros
from backend.features.lorebook import lorebook_to_book, normalise_lorebook_entry
from backend.prompting.lorebook import compute_constant_lorebook_block, resolve_depth_entries, select_active_entries


def _entry(entry_id: int, name: str, keywords: list[str], content: str, **flags) -> dict:
    return {"id": entry_id, "name": name, "keywords": keywords, "content": content, **flags}


def _names(entries, messages, *, recursive=True) -> list[str]:
    return [e["name"] for e in select_active_entries(entries, messages, recursive=recursive)]


def test_recursion_chains_through_entry_text_and_honours_the_flags():
    chat = [{"role": "user", "content": "A dragon circles overhead."}]
    dragon = _entry(1, "Dragon", ["dragon"], "The dragon guards the tower.")
    tower = _entry(2, "Tower", ["tower"], "The tower hides the orb.")
    orb = _entry(3, "Orb", ["orb"], "The orb hums.")
    excluded = _entry(4, "Excluded", ["tower"], "Never by recursion.", exclude_recursion=1)
    delayed = _entry(5, "Delayed", ["dragon"], "Only once recursion runs.", delay_until_recursion=1)
    entries = [dragon, tower, orb, excluded, delayed]

    assert _names(entries, chat) == ["Dragon", "Tower", "Orb", "Delayed"]
    assert _names(entries, chat, recursive=False) == ["Dragon"]

    silent = [{**dragon, "prevent_recursion": 1}, tower, orb, delayed]
    assert _names(silent, chat) == ["Dragon"]

    # A constant entry's text seeds the recursion even when the chat triggers nothing.
    canon = _entry(6, "Canon", [], "Everyone fears the tower.", constant=1)
    quiet = [{"role": "user", "content": "Hello."}]
    assert _names([canon, tower, orb], quiet) == ["Tower", "Orb"]
    assert _names([{**canon, "prevent_recursion": 1}, tower, orb], quiet) == []

    # Keyword phrases do not span two texts.
    edge = _entry(6, "Canon", [], "Everyone fears the tower", constant=1)
    vault = _entry(2, "Tower", ["tower"], "Orb lies beneath.")
    split = _entry(7, "Split", ["tower orb"], "x")
    assert _names([edge, vault, split], quiet) == ["Tower"]


def test_delay_levels_open_in_order_once_recursion_runs_dry():
    chat = [{"role": "user", "content": "A dragon circles overhead."}]
    dragon = _entry(1, "Dragon", ["dragon"], "The dragon roars.", prevent_recursion=1)
    first = _entry(2, "First", ["dragon"], "Level one.", delay_until_recursion=1)
    second = _entry(3, "Second", ["dragon"], "Level two.", delay_until_recursion=2)
    # Nothing recurses from Dragon, so level 1 never opens alone; a level 2 entry opens one more step for both.
    assert _names([dragon, first], chat) == ["Dragon"]
    assert _names([dragon, first, second], chat) == ["Dragon", "First", "Second"]
    assert _names([dragon, first, second], chat, recursive=False) == ["Dragon"]


def test_world_info_recursion_flags_import():
    flags = ("exclude_recursion", "prevent_recursion", "delay_until_recursion")
    world_info = normalise_lorebook_entry(
        {"key": ["a"], "content": "x", "excludeRecursion": True, "preventRecursion": True, "delayUntilRecursion": 2}
    )
    card_book = normalise_lorebook_entry(
        {"keys": ["a"], "content": "x", "extensions": {"prevent_recursion": True, "delay_until_recursion": True}}
    )
    assert [world_info[f] for f in flags] == [True, True, 2]
    assert [card_book[f] for f in flags] == [False, True, 1]


def test_failed_trigger_roll_drops_the_entry_and_its_recursion():
    chat = [{"role": "user", "content": "A dragon circles overhead."}]
    dragon = _entry(1, "Dragon", ["dragon"], "The dragon guards the tower.")
    tower = _entry(2, "Tower", ["tower"], "The tower hides the orb.")
    orb = _entry(3, "Orb", ["orb"], "The orb hums.")
    assert _names([{**dragon, "probability": 0}, tower, orb], chat) == []
    assert _names([dragon, {**tower, "probability": 0}, orb], chat) == ["Dragon"]

    depth = _entry(4, "Depth", [], "x", constant=1, at_depth=1, probability=0)
    assert resolve_depth_entries([depth, {**depth, "id": 5, "probability": 100}])[0].entry["id"] == 5

    # A prefix constant rolls once per conversation, so every builder of the cached prefix renders the same bytes.
    macros = Macros(user="U", char="C", seed="chat-1")
    canon = [_entry(i, f"Canon {i}", [], f"Fact {i}.", constant=1, probability=50) for i in range(40)]
    block = compute_constant_lorebook_block(canon, macros)
    assert block == compute_constant_lorebook_block(canon, macros)
    assert 0 < block.count("Fact") < 40


def test_trigger_percent_round_trips_world_info_and_card_books():
    assert normalise_lorebook_entry({"key": ["a"], "probability": 35, "useProbability": True})["probability"] == 35
    assert normalise_lorebook_entry({"key": ["a"], "probability": 35, "useProbability": False})["probability"] == 100
    card = normalise_lorebook_entry({"keys": ["a"], "extensions": {"probability": 0, "useProbability": True}})
    assert card["probability"] == 0
    stored = {"id": 1, "name": "A", "keywords": ["a"], "content": "x", "enabled": 1, "sort_order": 0, "priority": 100}
    exported = lorebook_to_book("W", [{**stored, "case_insensitive": 1, "probability": 35}])["entries"][0]
    assert normalise_lorebook_entry(exported)["probability"] == 35
