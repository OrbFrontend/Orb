# Curated Fragments

Download four optional [interactive fragments](director.md#interactive-fragments)
as a single Orb backup. You can add them to any [profile](profiles.md).
All four start **disabled**.

[Download curated-fragments.db](../assets/curated-fragments.db){ .md-button .md-button--primary download="curated-fragments.db" }

Suppose you write, *I show Mara two tickets for the Orient Express.* Here's how
each fragment could guide the next reply.

| Fragment | Type | What it could add |
|---|---|---|
| [Considerations](#considerations) | Single | The Director suggests a detail for the sleeping car, like a porter turning down the beds. |
| [Fun](#fun) | Single | The Director suggests having Mara ask, “Is the second ticket for me or the cat?” |
| [Long Memory](#long-memory) | Agentic | The Agent finds an earlier message where Mara promised never to board another train. |
| [Canon Lookup](#canon-lookup) | Agentic | The Agent checks the web for the train's route in the year of your story. |

## Add them to Orb

!!! warning "Choose Apply to keep your other fragments"
    **Restore** replaces all mood and interactive fragments in the selected
    profile with just these four. **Apply** keeps your other fragments.

    **Apply** overwrites and disables any interactive fragment with a matching
    **ID**. To keep an edited version, give it a new ID before applying the file
    again. Changing the **Label** alone won't save your edits.

1. Open **Settings → 💾 Backups**, select **Import file**, and choose
   `curated-fragments.db`. Importing adds the file to the backup library
   without changing any profiles.
2. Select **Apply** next to **Curated fragments**.
3. Leave **Fragments** checked, choose the destination profile, and select
   **Apply**. Orb makes an [automatic backup](backups.md#import-and-safety-backups)
   first.

## Enable the fragments you want

**Long Memory** and **Canon Lookup** use the Agent before each reply.
If you use a hosted Agent, its provider can receive messages from other chats
through Long Memory. Canon Lookup can send details from your chat to search
engines. Review
[what leaves your machine](agentic-fragments.md#what-leaves-your-machine).

1. After Orb reloads, switch to the profile you chose if it isn't already active.
2. In **Workflows → Main**, enable **Main Workflows** and **Pre-Writer Fragments**.
3. Open **Interactive Fragments** in the chat sidebar. Select a fragment's name
   to review its settings, then use its switch to enable it.

## Considerations

The Director draws on the model's knowledge of the setting and its lore.
With **Required** on, the Director supplies a detail each turn. For a fact you
want to verify, try [Canon Lookup](#canon-lookup).

??? note "Considerations settings and description"
    - **ID** `considerations`
    - **Field Type** Single
    - **Injection Label** Other considerations
    - **Required** On

    > Other subtle, tangential details and considerations about the setting and lore
    > that will make the next scene more faithful and realistic. Recall from your
    > training data rather than the existing context.

## Fun

The Director looks for a chance to add a joke or a playful detail. **Required**
is off, so it can leave the field empty when the tone of the scene calls for it.

??? note "Fun settings and description"
    - **ID** `fun_addition`
    - **Field Type** Single
    - **Injection Label** To spice things up
    - **Required** Off

    > A little extra detail to spice things up and make the next reply more fun and
    > charming. E.g. "This is an opportunity to sneak cat-related puns into the
    > narration"

## Long Memory

The [Agent](agentic-fragments.md) can search other chats and parts of this chat
that no longer fit in context. The instructions ask it to pass a fact to the
Writer only if it would change how the character reacts to your latest message.

??? note "Long Memory settings and instructions"
    - **ID** `long_memory`
    - **Field Type** Agentic
    - **Injection Label** From earlier chats
    - **Inject** Writer
    - **Tools** Chats and messages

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

The Agent checks facts about a published work, a historical event, or the real
world. It gives the Writer the relevant details and names the pages they came
from. If the sources don't settle the question, it can return nothing.

Set **SearXNG URL** under **Assistant → Options**. Orb skips Canon Lookup until
you configure a search server. See [Web Search](assistant/web-search.md) for
setup instructions.

??? note "Canon Lookup settings and instructions"
    - **ID** `canon_lookup`
    - **Field Type** Agentic
    - **Injection Label** Looked up on the web
    - **Inject** Writer
    - **Tools** Web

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

## Check a reply

Open the reply's **Inspector → Injection Block** to see the guidance for the
Writer. Keep **Scene guidance** enabled in [Prompt Layout](prompt-layout.md)
so the Writer receives it.

For Long Memory and Canon Lookup, open
[**Agentic fragments**](agentic-fragments.md#in-the-inspector) in the Inspector
to see the sources or why Orb skipped a fragment. The status **nothing to add**
means the Agent finished and found nothing worth passing on.
