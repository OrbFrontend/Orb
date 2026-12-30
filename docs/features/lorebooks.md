# Lorebooks

A lorebook is a collection of setting notes. In Orb, entries belong to a **World**.
Each entry has text, an enabled state, and optional trigger keywords.

## Worlds and entries

A World can be global: it is on in every chat that makes no choice of its own.
Which Worlds are global belongs to the active [profile](profiles.md); the Worlds
and their entries are shared by every profile. Every enabled entry in an enabled
World is available to chats. You can link a World to a character; opening that
character's chat enables the linked World and disables the previous character's
linked World. Entries and Worlds must both be enabled.

## Where Orb inserts an entry

Choose the placement with **Constant** and **@ Depth**:

| Entry type | Prompt location | Good for |
|---|---|---|
| Keyword-activated | Near the end of the prompt, before your latest message | Facts that matter when a topic appears |
| **Constant** | In the system prompt under the character description | Facts that should always be available |
| **Constant + @ Depth** | After your latest message | Instructions that should be close to the next reply |

`@ Depth` is available after **Constant** is enabled.

## Keyword triggers

Orb scans the latest six messages for keywords when Agentic Lorebook is off or
the global Agent is off.

- Matching is case-insensitive by default and uses substring matching.
- **Case sensitive** changes the case behavior.
- **Regex** treats each keyword as a regular expression. An invalid expression
  falls back to substring matching.
- **Selective** also requires a match from the secondary-keyword list.

## Recursion

With **Settings → Recursive lorebook scan** on (the default), active entries can
trigger other entries. Orb scans the text of every active entry, including
Constant ones, for other entries' keywords, and repeats until no new entry
matches. Each entry can change this with the options below its keywords:

| Option | Effect |
|---|---|
| **Non-recursable** | Only your messages can trigger this entry, not other entries' text |
| **Prevent further recursion** | This entry's text does not trigger other entries |
| **Delay until recursion** | Only other entries' text can trigger this entry. A **Level** of 2 or more waits until lower levels stop triggering entries |

Recursion is part of keyword triggers, so it does not run while Agentic Lorebook
picks entries. With recursion off, delayed entries never activate.

## Trigger %

**Trigger %** beside Priority is the chance an entry is inserted when it
activates. 100 (the default) always inserts it; 0 never does.

- Keyword-activated and **Constant + @ Depth** entries roll on every reply.
- A **Constant** entry in the system prompt rolls once per chat, so the cached
  prompt stays the same from reply to reply.
- An entry that misses its roll is out for that reply: recursion cannot bring it
  back, and its text does not trigger other entries.
- Entries the Director picks in Agentic Lorebook do not roll.

Orb does not implement token budgets, sticky or cooldown rules, inclusion
groups, roles, per-entry scan depth, a recursion step limit, or character
filters.

Active entries use a stable order: priority, insertion order, then age. This keeps
prompt content predictable across turns.

## Macros

[Macros](macros.md) work in entry names and text. Random macros in constant and
keyword-activated entries roll once per conversation, each entry on its own. A
constant entry with `@ Depth` rolls on every turn; a `pick` in it stays fixed.

## Agentic and dynamic Worlds

[Agentic Lorebook](agentic-lorebook.md) lets the Director choose entries by reading
the scene. It replaces keyword activation; Constant entries stay active.
[Dynamic Worlds](dynamic-worlds.md) lets
the Agent propose new, revised, or retracted entries for your review.

## Import and export

Use **Worlds → Import / Export** for V2 `character_book` JSON. An embedded
character-card lorebook imports into a new World.

| File field | Orb field |
|---|---|
| `keys` or `key` | Trigger keywords |
| `secondary_keys` or `keysecondary` | Secondary keywords |
| `name` or `comment` | Entry name |
| `disable` or `enabled` | Enabled state |
| `insertion_order` | Insertion order and, when needed, priority |
| `case_sensitive` or `extensions.case_sensitive` | Case sensitivity |
| `position: 4` or `extensions.position: 4` | `@ Depth` |
| `excludeRecursion`, `preventRecursion`, `delayUntilRecursion` (or their `extensions` snake_case keys) | Recursion options |
| `probability` and `useProbability` (or under `extensions`) | Trigger % |

Orb reads these fields from both top-level and embedded SillyTavern formats. It
removes V3 decorators and does not preserve SillyTavern options that Orb cannot
use. Export preserves the common fields: keywords, secondary keywords, content,
name, enabled state, constant placement, insertion order, case sensitivity,
`@ Depth`, recursion options, and Trigger %.

## Updating a character from PNG or JSON

Open the character editor and choose **Update**. Select a
character-card PNG or JSON file, confirm the replacement, review the loaded
fields, and click **Save**. The character keeps its ID and chat history; its card
fields are replaced by the uploaded card. PNG uploads also replace the avatar;
JSON uploads keep the existing avatar.

If the uploaded card contains a lorebook whose name exactly matches the character's linked
World (including case and whitespace), Save replaces that World's entries and
Dynamic World setting in place. The confirmation and editor show its name, the
number of existing dynamic entries that will be removed (including archived
entries), and the number of other linked characters affected. Counts are shown
only when greater than zero. Every chat using that World also uses the updated
contents.

If the uploaded card has no lorebook, the names differ, or no World is linked, Orb preserves
the current link and leaves all Worlds unchanged. It does not create or link a
World during this update. Canceling before Save leaves the stored character and
World unchanged.

The upload captures the linked World and, for a replacement, its content revision,
name, and Dynamic World setting. If the link or replacement World changes before
Save, Orb rejects the entire update and keeps the draft open. Choose **Update**
again to review the current state before saving. An update previewed without a
lorebook replacement never starts replacing one merely because its name changes.

The API uses `POST /api/characters/import` to parse a new import and
`POST /api/characters/{card_id}/import` to parse a replacement with its linked
World snapshot. Both accept a file and write nothing. Save sends the reviewed
replacement and snapshot to `PUT /api/characters/{card_id}/import`.
