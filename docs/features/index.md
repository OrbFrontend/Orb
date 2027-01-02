# Features

Orb's optional features fall into four areas. The **Writer** creates a reply;
the **Director** can prepare scene direction before it; the **Editor** can check
and revise it afterward. The **Assistant** works outside the reply: it carries
out requests across the whole app.

## Assistant

| Feature | Description |
|---|---|
| [Assistant Chat](assistant/index.md) | An agent that reads and changes your characters, chats, lore, fragments, documents, and settings on request. |
| [Reviewing Changes](assistant/reviewing-changes.md) | Apply, edit, skip, or undo the edits and deletes it proposes. |
| [Images and Speech](assistant/images-and-speech.md) | Have it make images, illustrate replies, and read replies aloud. |
| [Assistant Options](assistant/options.md) | Think, tool groups, and the system prompt. |
| [Web Search](assistant/web-search.md) | Let it search the web through SearXNG. |

## Scenes

| Feature | Description |
|---|---|
| [Group Chats](group-chats.md) | Put several characters in one scene and choose who replies. |

## Direction

| Feature | Description |
|---|---|
| [Scene Direction](director.md) | Have the Director choose mood, pacing, and other scene details. |
| [Lorebooks](lorebooks.md) | Add World entries to the prompt when they are relevant. |
| [Agentic Lorebook](agentic-lorebook.md) | Let the Director choose relevant lorebook entries. |
| [Dynamic Worlds](dynamic-worlds.md) | Review lore entries proposed from what happens in a conversation. |
| [Feedback Fragments](feedback-fragments.md) | Receive out-of-character notes after a reply. |
| [State Fragments](state-fragments.md) | Keep a value or a list of story facts up to date on the active conversation branch. |
| [Decision Fragments](decision-fragments.md) | Have a classifier settle a story question before the Director plans, rule on its plan midway, or judge the plan it made. |
| [Agentic Fragments](agentic-fragments.md) | Let the Agent prepare context for the Director or Writer, or propose changes to cards and lore. |
| [Curated Fragments](curated-fragments.md) | Download ready-made fragments and merge them into your profile. |

## Editing and quality

| Feature | Description |
|---|---|
| [Anti-slop](anti-slop.md) | Rewrite phrases and patterns you do not want in replies. |
| [Anti-repetition](anti-repetition.md) | Detect repeated structures, openers, and phrases. |
| [Length Guard](length-guard.md) | Rewrite replies that run over a word limit. |
| [Recast Fragments](recast-fragments.md) | Apply ordered, exact Editor changes to replies. |
| [Rewrite Fragments](rewrite-fragments.md) | Have the Editor rewrite each whole reply. |
| [Fragment Conditions](fragment-conditions.md) | Run an Editor or agentic fragment only when the chat meets a condition. |
| [Prose Rewriter](prose-rewriter.md) | Use a local model to revise the texture of each paragraph. |

## Writing tools

| Feature | Description |
|---|---|
| [Macros](macros.md) | Insert names, dice rolls, random choices, dates, and times. |
| [Profiles](profiles.md) | Switch between named setups, each with its own switches, models, prompt layout, fragments, phrase bank, and global Worlds. |
| [Super-regenerate](super-regenerate.md) | Ask for a substantially different version of a reply. |
| [Magic Rewrite](magic-rewrite.md) | Rewrite a message using your instructions. |
| [Rolling Compression](compress-history.md#rolling-compression) | Keep recent exchanges in full and summarize older ones automatically in the same chat. |
| [Compress History](compress-history.md) | Summarize a conversation and continue in a new one. |
| [Document Mode](document-mode.md) | Write and continue freeform text outside a character chat. |

## App and data

| Feature | Description |
|---|---|
| [Card-Embedded Fragments](card-fragments.md) | Include scene-direction fragments in a character card. |
| [Fetch Cards from Internet](fetch-cards.md) | Browse supported card repositories and import cards. |
| [Library Auto-tagging](library-auto-tagging.md) | Have the Judge or Agent tag every character from a vocabulary you write. |
| [Backups](backups.md) | Back up, share, merge, and restore Orb data. |
| [Persona Pinning](persona-pinning.md) | Keep a persona attached to a conversation or character. |
| [Character Expressions](character-expressions.md) | Change a character avatar based on the reply's emotion. |
| [Homepage Stats](homepage-stats.md) | View writing and usage totals on the home screen. |
| [Prometheus Metrics](metrics.md) | Expose aggregate generation counts, durations, and token usage for monitoring. |
| [Mobile Compatibility](mobile.md) | Use Orb on a mobile-sized screen. |
| [Text Completion Mode](text-completion.md) | Use llama.cpp's native completion API for supported endpoints. |

## Multimedia

| Feature | Description |
|---|---|
| [Image Generation](../multimedia/image-generation.md) | Generate a scene image with ComfyUI or a cloud provider. |
| [Text-to-Speech](../multimedia/tts.md) | Read character dialogue aloud. |
| [Speech-to-Text](../multimedia/stt.md) | Dictate messages with a local speech recognizer. |
