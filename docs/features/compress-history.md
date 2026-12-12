# Compress History

## Rolling Compression

Open the conversation menu, choose **Rolling Compression**, turn on **Use in this
conversation**, then **Save**. The chat stays in place. Every message remains
readable and editable, and swiping still works. Turn it off to send the full
history again. Orb keeps the saved recap for later.

Set **Effective context** to the length your model still handles well.
Many models advertise a far larger context than they can use: a model
sold on 1M tokens may lose track of the story at 16,000. The suggested
value is **12,000 estimated tokens**. Orb checks the text of the shared
prompt, recap, recent exchanges and incoming message before generation.
The estimate leaves out tools, images, instructions specific to a pass and
the reply, so the request the model reads can run somewhat larger.

When the threshold is reached, Orb aims to keep about half the remaining
space for recent dialogue. It summarizes earlier exchanges in batches,
keeping group exchanges together. Each batch costs a Writer call. Enabling
it in a long chat can take several calls before the first reply. **Stop**
keeps finished batches. If an update fails, Orb warns you and uses the
last good recap plus the remaining messages.

Reopen **Rolling Compression** to check which messages it covers and correct
the text. New paragraphs normally append to the recap. When it grows to
about a fifth of the available space, the next update condenses it again.
If condensing fails, for example because a thinking model spends its
**Max Tokens** budget before finishing, Orb warns you, adds a paragraph
instead, and tries condensing again at the next update. Recap calls use
the Writer's model, reasoning setting and **Max Tokens**.
A correction to a shared recap also invalidates later recaps derived from
it. Switching branches or editing earlier messages makes Orb look for the
latest recap that still matches.

**Create Checkpoint** copies the setting and the recaps along the copied
path, including your corrections. A conversation started by **Compress
History** keeps the setting. When Rolling Compression is on, Compress
History writes its summary from the recap and recent messages, so a chat
longer than the model's window can still be compressed.

For facts you want to keep in your own words, enable **Notes** in
**Interactive Fragments** and add them in **Inspector → State**.
[State fragments](state-fragments.md) stay separate from the recap.

## Start a new conversation

Compress History summarizes an existing conversation and starts a new
conversation with the summary and the most recent messages. Use it when a chat is
getting too large or when you want a fresh context window.

## Create a compressed conversation

1. Open the conversation menu and select **Compress History**.
2. Choose how many recent messages to keep.
3. Add optional instructions, such as a preferred tense or details to omit.
4. Select **Generate**. **Stop** ends it early and keeps what was written.
5. Edit the summary by hand, or type a change under it and select **Revise**.
   **Regenerate** writes a fresh summary with the current instructions.
6. Select **Create New Conversation**.

Every Generate, Regenerate, or Revise adds a take; page between them with the
arrows above the summary, and hand edits stay on their take. Closing the dialog
keeps the takes until the conversation changes.

A take is written for the number of kept messages it was made with. Changing
**Keep last** afterwards disables **Create New Conversation** until you switch
back or regenerate.

Generate reads the chat the way its turns do, so a backend with a prompt cache
reuses what the chat already processed. Revise rewrites the current take, edits
included, against the same history, so it only processes the new request.

## Titles

The original conversation stays unchanged. The new one takes its title with the
next part number: compressing "Lunch" creates "Lunch · Part 2", and compressing
that creates "Lunch · Part 3". The new conversation keeps the same character and
group cast, when applicable.
