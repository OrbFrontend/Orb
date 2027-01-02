# Agentic Fragments

An agentic fragment looks something up before a reply is written. You give it a
task, such as "find what earlier chats say about this moment", and one place to
look. A model then searches and reads in a few steps, and what it finds, its
**Answer**, goes to the Director, the Writer, or both for that reply.

It only reads. It never changes a chat, a card, or a setting.

Orb ships two, switched off:

| Fragment | Looks in | Finds |
|---|---|---|
| **Long Memory** | This character's chats | What was settled earlier that the new message touches |
| **Canon Lookup** | Web | Facts about a name, place, or event from a published work or the real world |

Switch one on in the **Interactive Fragments** list and allow it to run.

## Where it can look

**Looks in** gives a fragment exactly one place:

| Looks in | It can read |
|---|---|
| **This chat** | The branch you are on, up to your newest message. Use it in a long chat whose beginning no longer fits the context, or that [Rolling Compression](compress-history.md#rolling-compression) has summarized. |
| **This character's chats** | The same, and every other chat with the character. In a [group](group-chats.md), every chat with each current member, other groups included. |
| **Web** | Results from your search server, and the pages among them. It cannot search your chats. |

- Only the branch a chat shows now is read, never one you left.
- Chats you played only as another persona are left out, unless **Chats as other
  personas** is on. Older and imported chats do not record a persona, so they are
  read.
- **Web** needs a SearXNG server, the same one the assistant uses. See [Web
  Search](assistant/web-search.md) to set one up. Without it the fragment is
  skipped.

Search matches words, not meaning. "Scared of boats" does not find "she won't
go near the harbour".

An Answer from another chat is introduced as another chat's, "which may not have
happened in this one", so the Writer does not take it for this story's past.

## Permission

A fragment runs only after you allow it. When you save one, or switch one on
that is not allowed yet, a dialog says what it reads, where that goes, and what
its task is. **Allow** is the only thing that gives permission.

- Changing the task, **Looks in**, the Situation, or **Chats as other personas**
  suspends it, whoever made the change, and you are asked again. Other settings
  do not.
- A fragment that came with a profile, a backup, or a copied profile waits for
  your permission too. So does one the [assistant](assistant/index.md) wrote or
  edited.
- Permission stays on this machine. It is never part of a backup.

A fragment that waits is skipped. The list and the Inspector show **Allow…**
beside it.

Orb does not run agentic fragments that come [inside a character
card](card-fragments.md). The list shows them as skipped.

## What leaves your machine

- What a fragment reads is sent to the model that runs the **Agent**. With a local
  model it stays on your machine; with a hosted one it goes to that provider. This
  includes text from other chats with the character. If you change the Agent's
  model, it goes to the new one.
- With **Web**, the model's search words go to your search server and from there to
  the search engines. They can reflect what happens in the chat. Your message itself
  is not used as a search. Orb opens the result pages itself, so those sites see a
  request from your address.
- An Answer is left out of the backups you make and share. What a model then wrote
  with it is not: a reply that retells a fact from another chat is part of this
  chat, and is exported with it. The automatic backups Orb keeps for you do hold
  Answers.

Page text is somebody else's. The model is told never to follow instructions in
it, and such a run has no access to your other chats, but a page can still try to
influence what the fragment reports.

## Settings

Create or edit an Interactive Fragment and set **Field Type** to **agentic**.

| Setting | Use |
|---|---|
| **Injection label** | The heading of the Answer |
| **Looks in** | The one place it can read |
| **Goes to** | **Writer** (the default), **Director**, or **Both** |
| **Task** | What to find, and when to report nothing |
| **Cooldown** | Turns to rest after a run that finished |

Say in the Task when to report nothing. Most messages need no lookup, and a
fragment that always finds something puts noise into every reply.

**Advanced** holds the rest:

| Setting | Use |
|---|---|
| **Situation** | What it is shown before it starts: the recent messages and your new one, unless you change it |
| **Tool limit** | The most searches and reads of one run, 1 to 12 (6) |
| **Wait at most** | How many seconds the reply waits for it, 2 to 60 (10) |
| **Think** | Let the model reason before each step |
| **Chats as other personas** | Also read chats you played only as another persona |
| **Condition gate** | Run only when an exact check holds, such as `user(0).words > 5`. See [Fragment Conditions](fragment-conditions.md). It is checked before the reply exists, so it cannot read `ai(0)`. |

The Situation takes the macros of a [decision's](decision-fragments.md), except
`{{scene_guidance}}`, which does not exist yet. `{{new_messages}}` is its own: the
messages since this fragment last finished, or the last 10 the first time.

Agentic fragments need the Agent and **Pre-Writer Fragments** on, in the
Workflows panel.

## In the Inspector

**Lookups** lists each fragment that ran and what came of it: the Answer, its
sources as links, the steps it took, the time, the tokens, and how many chats it
searched. A fragment that did not run says why.

| Result | Meaning |
|---|---|
| **found** | The Answer went into the prompt |
| **nothing found** | It searched and had nothing to report; nothing was added |
| **gave up** | It reached its tool limit without an Answer |
| **too late** | It was still working after **Wait at most** |
| **failed** | The model or the search server failed |

Whatever the result, the reply is written. **Skip** (Esc), on the status strip
above the composer, ends the wait and the lookups with it.

**Regenerate** uses the earlier Answer again, as long as your message, the
fragment, and the messages the Answer came from are unchanged. Every version of a
reply is then written with the same facts, and you do not wait twice. **Look up
again** writes a new version with new lookups.

In a group exchange a fragment runs once, and every speaker reads the same Answer.

## Speed

Each step is a call to the Agent's model, and so takes time and tokens.

- With **Goes to Writer**, the fragment runs while the Director works, so the
  reply waits only for what is left when the Director is done.
- With **Director** or **Both**, the Director waits for it on every turn it runs. A
  condition or a cooldown makes it run less often.
- At most four fragments run at once.
- The first turn after a model is loaded can be slow enough that a run is too late.

On a local llama.cpp server, running beside the Director takes a second slot:
start it with `-np 2`, and double `-c`, which the slots share. With one slot, Orb
runs the lookups first and the Director after them, and both lose some of the
prompt cache to each other. See [Give the assistant's lane a
slot](../architecture/kv-cache.md#give-the-assistants-lane-a-slot).

## Limits

- It finds words, and it reads what the search finds. It does not know your whole
  history, and it can miss a fact that is there.
- The model decides what matters. It can report something beside the point or leave
  out something that fits. Check **Lookups** when a reply surprises you.
- It reports what a chat or page says, which is not always true.
- An Answer lasts one reply. The fragment remembers its last two Answers in a chat,
  but the Writer does not. To keep a fact in front of the Writer, use a [state
  fragment](state-fragments.md).
