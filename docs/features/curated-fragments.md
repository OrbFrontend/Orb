# Curated Fragments

These [interactive fragments](director.md#interactive-fragments) aren't built into
Orb. Download them as one backup file and merge it into your
[profile](profiles.md).

[Download curated-fragments.db](../assets/curated-fragments.db){ .md-button .md-button--primary download="curated-fragments.db" }

| Fragment | Type | What it adds |
|---|---|---|
| [Considerations](#considerations) | Single | Subtle details about the setting and lore that make the scene more faithful. |
| [Fun](#fun) | Single | A small idea that makes the next reply more playful. |
| [Long Memory](#long-memory) | Agentic | Facts from earlier chats that matter to your latest message. |
| [Canon Lookup](#canon-lookup) | Agentic | Facts from the web about a published work, history, or the real world. |

## Add them to Orb

1. Open **Settings → 💾 Backups**, select **Import file**, and choose the
   downloaded file. This adds it to the backup library only.
2. Select **Apply** on the **Curated fragments** entry.
3. In the list under **Fragments**, choose the profile to add them to, then
   select **Apply**.
4. In **Interactive Fragments**, enable the ones you want. They all arrive
   disabled. Delete the rest if you don't need them.

Your other fragments stay as they are. Orb makes an automatic backup first.

!!! warning "Use Apply, not Restore"
    **Restore** makes the profile's fragments match the file, which removes all
    your other mood and interactive fragments.

Applying the file again overwrites these four fragments, including any changes you
made to them, and disables them. To keep your own version of one, give it a
different **ID** first.

All four need **Main Workflows** and **Pre-Writer Fragments** enabled in
**Workflows → Main**.

## Considerations

The Director recalls what it knows about the setting before it plans what happens
next. It works best with a well-known setting and a model that knows it.

- **ID**: `considerations`
- **Injection Label**: Other considerations
- **Required**: on

> Other subtle, tangential details and considerations about the setting and lore
> that will make the next scene more faithful and realistic. Recall from your
> training data rather than the existing context.

## Fun

The Director suggests a playful touch when it sees an opening. The field is
optional, so it can leave it out.

- **ID**: `fun_addition`
- **Injection Label**: To spice things up
- **Required**: off

> A little extra detail to spice things up and make the next reply more fun and
> charming. E.g. "This is an opportunity to sneak cat-related puns into the
> narration"

## Long Memory

An [agentic fragment](agentic-fragments.md) that searches your chats before each
reply. It can read chats other than the current one. See
[What leaves your machine](agentic-fragments.md#what-leaves-your-machine) before
you enable it with a hosted model.

- **ID**: `long_memory`
- **Injection Label**: From earlier chats
- **Inject**: Writer
- **Tools**: Chats and messages

> Find what the user's new message touches that was settled earlier: in other chats
> with {{char}}, or in parts of this chat not shown here. It may name a person,
> place or object that has a history, or start something that an earlier promise,
> secret, fear, injury or habit would change.
>
> Hand over a fact only if {{char}} would react differently to this very message for
> knowing it. Say who, what and where in one or two sentences, with the detail that
> matters now, and name the messages it comes from. Use only what they state: never
> guess, and never fill a gap yourself.
>
> Most messages touch nothing: small talk, a gesture, a joke, arriving, sitting
> down, the weather. Then hand over nothing. Do the same when a fact is merely
> interesting, describes {{char}} in general, or might only matter later, and when
> two searches with different words found nothing that fits.

## Canon Lookup

An [agentic fragment](agentic-fragments.md) that searches the web before each
reply. It needs a search server. See [Web Search](assistant/web-search.md).

- **ID**: `canon_lookup`
- **Injection Label**: Looked up on the web
- **Inject**: Writer
- **Tools**: Web

> Check the facts of a name, place, object or event from a published work, from
> history or from the real world that the user's new message turns on, so that the
> reply gets them right. Search for the name and the work it is from, never for what
> happens in this chat.
>
> Hand over the two or three facts the reply needs, in plain words, and name the
> pages they come from. Use only what the pages state. Where they disagree, say
> which version it is.
>
> Hand over nothing when nothing in the message comes from outside this chat, when
> it is common knowledge, or when the pages do not settle it.
