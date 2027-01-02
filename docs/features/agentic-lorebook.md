# Agentic Lorebook

An Agentic Lorebook lets the **Director** choose lorebook entries by reading the
scene. It can find relevant lore even when none of the entry's keywords appear.

## How it works

A [World](lorebooks.md) contains lorebook entries. **Constant** entries stay
active on every turn. By default, Orb activates other entries when their
keywords match recent messages.

With **Agentic Lorebook** enabled, the Director selects the entries that fit
the current scene. Keyword activation is disabled. If the Director selects
nothing or the selection fails, only Constant entries stay active.

## What the Director sees

The Director reads the scene and a catalog of non-constant entries. For
each entry, the catalog shows three details.

- The lorebook's name
- The entry's name
- Up to three keywords other than the entry's name

## Enable it

Under **Workflows → Main**, enable **Main Workflows** and **Agentic Lorebook**.
You can use Agentic Lorebook independently of **Pre-Writer Fragments**.

Selection costs one additional model call per turn. Orb skips the call
when there are no entries to choose from.
Turning off **Agentic Lorebook** or **Main Workflows** restores keyword activation.

See [Lorebooks](lorebooks.md) for entry types, triggers, macros, and import rules.
