# Agentic Fragments

An agentic fragment does a job before a reply is written. You write its
instructions, pick the tools it may use, and say which chats it may read. A model
then works through the job in a few steps and hands over a short text, its
**Answer**, to the Director, the Writer, or both for that reply. It can also hand
over nothing.

The job is yours to define. Some examples:

- Find what earlier chats say about the people in the new message.
- Check a fact on the web before the Writer gets it wrong.
- Compare the scene with the character card and point out what is out of character.
- Read the lore in effect and name the two entries that matter now.
- Think of three ways the scene could turn, with no tools at all.

It only reads. It never changes a chat, a card, or a setting.

Orb ships two examples, switched off:

| Fragment | Tools | Does |
|---|---|---|
| **Long Memory** | Messages, in this character's chats | Finds what was settled earlier that the new message touches |
| **Canon Lookup** | Web | Checks facts about a name, place, or event from a published work or the real world |

Switch one on in the **Interactive Fragments** list and allow it to run, or open
one to see how it is written.

## Create one

Create an Interactive Fragment and set **Field Type** to **agentic**.

| Setting | Use |
|---|---|
| **Injection label** | The heading of the Answer |
| **Tools** | What it can use; see below |
| **Chats it may read** | **This chat**, **This character's chats**, or **Every chat** |
| **Goes to** | **Writer** (the default), **Director**, or **Both** |
| **Instructions** | What to do before each reply, what to hand over, and when to hand over nothing |
| **Cooldown** | Turns to rest after a run that finished |

Say in the instructions when to hand over nothing. Most messages need no help, and
a fragment that always has something to say puts noise into every reply.

**Save & work on it** saves the fragment and opens it for a conversation. See [Work
on it](#work-on-it).

**Advanced** holds the rest:

| Setting | Use |
|---|---|
| **Situation** | What it is shown before it starts: the recent messages and your new one, unless you change it |
| **Search for the new message's words first** | Search the chats it may read for your message's words before the model starts. Good for a fragment that looks for earlier facts. |
| **Tool limit** | The most tool uses in one run, 1 to 12 (6) |
| **Wait at most** | How many seconds the reply waits for it, 2 to 60 (10) |
| **Think** | Let the model reason before each step |
| **Chats as other personas** | With **This character's chats**: also read chats you played only as another persona |
| **Condition gate** | Run only when an exact check holds, such as `user(0).words > 5`. See [Fragment Conditions](fragment-conditions.md). It is checked before the reply exists, so it cannot read `ai(0)`. |

The Situation takes the macros of a [decision's](decision-fragments.md), except
`{{scene_guidance}}`, which does not exist yet. `{{new_messages}}` is its own: the
messages since this fragment last finished, or the last 10 the first time.

Agentic fragments need the Agent and **Pre-Writer Fragments** on, in the
Workflows panel.

## Tools

These are the [assistant's](assistant/index.md) own tools for reading.

| Group | It can |
|---|---|
| Chats | Search messages, read messages, read what the [state fragments](state-fragments.md) hold, and see the cast and worlds of a chat |
| Characters | Read character cards and your personas |
| Lore | Read the lore in effect in the chat, or all entries of a world |
| Documents | Read a saved document |
| Fragments | Read your fragments |
| Prompt layout | Read the prompt blocks |
| Settings | Read the pipeline switches and samplers |
| Web | Search the web and read pages |
| Library | Find anything in the library with a query. It reads every chat, so it needs **Every chat**. |

Tick only what the job needs. Fewer tools make a run faster and steadier, above
all with a small model. With none ticked, it works from what it is shown.

**Chats it may read** holds for every tool that reads a chat:

- **This chat** is the branch you are on, up to your newest message. That includes
  what no longer fits the context or what [Rolling
  Compression](compress-history.md#rolling-compression) has summarized.
- **This character's chats** adds every other chat with the character. In a
  [group](group-chats.md), every chat with each current member, other groups
  included. Chats you played only as another persona are left out, unless **Chats as
  other personas** is on. Older and imported chats do not record a persona, so they
  are read.
- **Every chat** is your whole library, whoever a chat is with.

Only the branch a chat shows now is searched, never one you left. Search matches
words, not meaning: "scared of boats" does not find "she won't go near the
harbour".

An Answer that draws on another chat is introduced as another chat's, "which may
not have happened in this one", so the Writer does not take it for this story's
past.

Searching the web needs a SearXNG server, the same one the assistant uses. See [Web
Search](assistant/web-search.md) to set one up. Without it, a fragment that has only
web tools is skipped.

## Work on it

The quickest way to a good fragment is to talk to it. Click **Save & work on it** in
its form, or **Work on it** beside a run in the Inspector. The assistant panel then
becomes that fragment: it has the fragment's instructions and tools, on the chat in
view.

Try:

- "Do your job for my last message and show me what you would hand over."
- "You hand over too much. Only tell me what would change the next reply."
- "What in your instructions is unclear?"
- "You also need to read the lore. Set yourself up for that."

It can propose changes to its instructions and its condition, which you
[review](assistant/reviewing-changes.md) as you do the assistant's, and it can change
its own tools and settings. It cannot give itself permission: after such a change it
waits for **Allow…** again.

Nothing said there reaches a reply. Each fragment keeps a conversation of its own.
**Done** returns to the assistant.

## Permission

A fragment runs only after you allow it. When you save one, or switch one on
that is not allowed yet, a dialog says what it reads, where that goes, and what
its instructions are. **Allow** is the only thing that gives permission.

- Changing the instructions, the tools, the chats it may read, the Situation,
  searching first, or **Chats as other personas** suspends it, whoever made the
  change, and you are asked again. Other settings do not.
- A fragment that came with a profile, a backup, or a copied profile waits for
  your permission too. So does one the assistant edited.
- Permission stays on this machine. It is never part of a backup.

A fragment that waits is skipped. The list and the Inspector show **Allow…**
beside it.

Orb does not run agentic fragments that come [inside a character
card](card-fragments.md). The list shows them as skipped.

## What leaves your machine

- What a fragment reads is sent to the model that runs the **Agent**. With a local
  model it stays on your machine; with a hosted one it goes to that provider. This
  includes text from other chats, if it may read them. If you change the Agent's
  model, it goes to the new one.
- With web search, the model's search words go to your search server and from there
  to the search engines. They can reflect what happens in the chat. Orb never sends
  your message as a search by itself. Orb opens the pages itself, so those sites see
  a request from your address.
- An Answer is left out of the backups you make and share. What a model then wrote
  with it is not: a reply that retells a fact from another chat is part of this
  chat, and is exported with it. The automatic backups Orb keeps for you do hold
  Answers.

**Web tools together with your chats carry a risk.** Page text is somebody else's,
and a page can contain text written to trick a model, for example into putting private
text from your chats into its next search. The model is told never to follow
instructions in a page, and it can open only pages its own search returned and
addresses you wrote, but neither is a guarantee. The permission dialog warns you when a
fragment has both. Use two fragments when you can.

## In the Inspector

**Agentic fragments** lists each one that ran and what came of it: the Answer, the
messages and pages behind it as links, the steps it took, the time, the tokens, and
how many chats it could read. A fragment that did not run says why.

| Result | Meaning |
|---|---|
| **handed over** | The Answer went into the prompt |
| **nothing to add** | It finished with nothing to hand over; nothing was added |
| **gave up** | It reached its tool limit without an Answer |
| **too late** | It was still working after **Wait at most** |
| **failed** | The model or a server failed |

Whatever the result, the reply is written. **Skip** (Esc), on the status strip
above the composer, ends the wait and the runs with it.

**Regenerate** uses the earlier Answer again, as long as your message, the
fragment, and the messages behind the Answer are unchanged. Every version of a
reply is then written with the same Answer, and you do not wait twice. **Run
again** writes a new version with new runs.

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
runs the fragments first and the Director after them, and both lose some of the
prompt cache to each other. See [Give the assistant's lane a
slot](../architecture/kv-cache.md#give-the-assistants-lane-a-slot).

## Limits

- The model decides what matters. It can hand over something beside the point or
  leave out something that fits. Check the Inspector when a reply surprises you, and
  work on the fragment.
- It sees what its tools return. It does not know your whole history.
- It repeats what a chat or page says, which is not always true.
- An Answer lasts one reply. The fragment remembers its last two Answers in a chat,
  but the Writer does not. To keep a fact in front of the Writer, use a [state
  fragment](state-fragments.md).
