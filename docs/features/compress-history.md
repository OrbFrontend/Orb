# Compress History

Long chats outgrow what a model handles well. **Story So Far** in the
conversation menu offers two ways to deal with that:

- **Rolling Compression** summarizes older messages automatically, in the same chat.
- **Compress History** summarizes once and continues in a new conversation.

## Rolling Compression

On the **Rolling Compression** tab, turn on **Use in this conversation** and
**Save**. Your messages stay readable, editable and swipeable; only what the
model reads gets shorter. Turn it off to send the full history again.

Set **Effective context** to the length your model still handles well, often
far below what it advertises. 20,000 estimated tokens is a good start. Once the
prompt reaches it, the Writer summarizes older exchanges in batches and keeps
about half the space for recent messages. Each batch is a Writer call, so
enabling it in a long chat can take a few calls before the first reply.

The recap shows up in the same tab. Edit it at any time; later recaps build on
your corrections. Checkpoints and conversations started by Compress History
keep the setting.

For facts you want kept in your own words, enable **Notes** in **Interactive
Fragments** and add them in **Inspector → State**. [State
fragments](state-fragments.md) stay separate from the recap.

## Compress History

1. On the **Compress History** tab, choose how many recent messages to keep and
   add optional instructions, such as a preferred tense or details to omit.
2. Select **Generate**. Edit the summary by hand, or type a change under it and
   select **Revise**.
3. Select **Create New Conversation**.

The original conversation stays unchanged. The new one takes its title with the
next part number, such as "Lunch · Part 2", and keeps the same character or
group cast. With Rolling Compression on, the summary is written from the recap,
so even a chat longer than the model's window can be compressed.
