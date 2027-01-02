# Agentic Fragments

An agentic fragment gives the **Agent** a task before the **Writer** drafts a reply.
You write the instructions, choose which tools the Agent can use, and decide whether
to inject the answer into the Director's prompt, the Writer's Scene Guidance, or
both. The fragment can return nothing when it has nothing useful to add.

For example, a fragment can check a scene against a character card, look up a fact
on the web, or find related details in earlier chats. All tools are read-only.
For a task that needs no tools, such as suggesting three ways the scene could unfold,
use a **single** or **list** [interactive fragment](director.md#interactive-fragments).

Orb includes two examples, both disabled by default. Open them in **Interactive
Fragments** to review their instructions or enable them.

| Fragment | Tools | Task |
|---|---|---|
| **Long Memory** | Chats and messages | Find details from earlier chats that matter to your latest message. |
| **Canon Lookup** | Web | Check facts about a person, place, or event in a published work or the real world. |

## Create one

1. In **Workflows → Main**, enable **Main Workflows** and **Pre-Writer Fragments**.
2. Click **Add Interactive Fragment** and set **Field Type** to **agentic**.
3. Enter an **ID** and **Label**, then configure the fragment.

| Setting | Purpose |
|---|---|
| **Injection Label** | The heading above the answer in the prompt. |
| **Inject** | Choose **Writer** (default), **Director**, or **Both**. The Director plans the reply and the Writer drafts it. |
| **Tools** | The [tool groups](#tools) the Agent can use. Select at least one. |
| **Instructions** | Describe the task, what to return, and when to return nothing. |
| **Cooldown** | The number of turns to skip after a completed run, even if it returned nothing. |

For example, try these instructions with **Chats and messages** enabled.

> Search earlier chats for people or places mentioned in the latest message.
> Summarize relevant facts in up to two sentences. Return nothing if you find no matches.

Check the [Inspector](#in-the-inspector) to see what the fragment did. Adjust the
instructions if the answer includes irrelevant details or misses something important.
You can also ask the [assistant](assistant/index.md) to edit the instructions.

Expand **Advanced** to change how the fragment runs.

| Setting | Purpose |
|---|---|
| **Situation** | The context sent to the Agent. By default, this includes recent chat history and your latest message. |
| **Max wait (s)** | How long Orb waits once it needs the answer. Choose 2 to 60 seconds. The default is 10. |
| **Think** | Let the model reason before each step. This can take longer. |
| **Condition gate** | Run only when an expression such as `user(0).words > 5` is true. The reply doesn't exist yet, so `ai(0)` is unavailable. See [Fragment Conditions](fragment-conditions.md). |

**Situation** supports the same [macros as a decision fragment](decision-fragments.md#situation-and-macros)
except `{{scene_guidance}}`. The Director hasn't prepared a plan yet.

## Tools

Agentic fragments use read-only tools from the [assistant](assistant/index.md).

| Tool group | What the Agent can do |
|---|---|
| Chats and messages | Search and read messages, and read [state fragments](state-fragments.md). |
| Characters and personas | Read character cards and personas. |
| Worlds and lore | Read active lorebook entries or all entries in a world. |
| Web | Search the web and read web pages. |
| Library | Run read-only queries across your library, including chats, and read saved documents. |

Select only the tools the task needs. Fewer tools can improve speed and reliability,
especially with smaller models. The Agent can make up to six tool calls per run.

With **Chats and messages** enabled, Orb first searches chats with the current cast
for words from your latest message. The Agent sees those results on its first call.
Further searches can cover any of these scopes.

- **This chat** includes messages up to your latest message, even those that no
  longer fit in context or that [Rolling Compression](compress-history.md#rolling-compression)
  has summarized.
- **Chats with the current cast** also includes other chats with the character.
  In a [group chat](group-chats.md), this includes chats with any current member.
  Orb excludes chats where you used only other personas. Older and imported chats
  without a recorded persona are included.
- **Every chat** includes chats with all characters and personas in your library.

You can specify a scope in **Instructions**, such as “Search only this chat.”
This guides the Agent but doesn't restrict access. Searches exclude inactive
branches and match words literally. A search for “scared of boats” may miss
“She won't go near the harbour.”

Orb labels answers that draw on other chats so the Director and Writer can
distinguish those events from the current story.

For web search, set **SearXNG URL** under **Assistant → Options**.
See [Web Search](assistant/web-search.md) for setup instructions. Without a
search server, Orb skips fragments that have only **Web** enabled. Fragments
with other tools can still run.

## When it may run

An enabled fragment runs before each reply unless a cooldown or condition gate
prevents it. In a group exchange, the fragment runs once and all speakers share
the same answer.

When you [apply a backup](backups.md#apply-or-restore), Orb disables its agentic
fragments. Review their tools and instructions before enabling them. **Restore**
preserves the settings in the backup.

Orb skips agentic fragments from [character cards](card-fragments.md). The
fragment list marks them as skipped.

## What leaves your machine

- Orb sends the fragment's instructions, context, and tool results to your
  **Agent endpoint**. This can include messages from other chats. A local model
  processes this data on your machine. If you use a hosted model, its provider
  receives the data.
- **Web** sends the Agent's search queries through SearXNG to search engines.
  The Agent can include details from your chat in a query. Orb doesn't
  automatically use your message as a web search. When Orb opens a page, the
  site sees a request from your address.
- Backups you export omit fragment answers because they may quote other chats.
  Replies that include those details are still exported. Automatic backups
  retain the answers.

!!! warning "Combining Web with other tools"
    A web page could trick the model into including private information in a search
    query. Orb instructs the model to ignore instructions on web pages and limits
    which pages it can open to search results and URLs in your message or the
    fragment's instructions. These safeguards can't prevent every disclosure.
    To limit the risk, use a separate fragment for web searches.

## In the Inspector

Open **Agentic fragments** in the Inspector to see each answer, its sources,
the steps the Agent took, elapsed time, and token counts. If the Agent didn't
cite any sources, the Inspector lists the messages and pages it consulted
separately. Skipped fragments include a reason.

| Status | Meaning |
|---|---|
| **injected** | Orb added the answer to the Director's prompt, the Writer's Scene Guidance, or both. |
| **nothing to add** | The fragment finished without returning an answer. |
| **limit reached** | The fragment reached a limit, such as the six tool calls allowed per run. Expand the run for details. |
| **timed out** | The fragment was still running or queued when **Max wait** expired. |
| **failed** | An error prevented the fragment from finishing. |
| **skipped by you** | You selected **Skip** or pressed Esc while Orb was waiting. |
| **stopped** | Generation stopped before the fragment finished. |

If you disable **Scene guidance** in [Prompt Layout](prompt-layout.md), the
Inspector still shows the answer, but it won't reach the Writer.

If a fragment fails or times out, Orb continues without its answer. **Skip**
(Esc) on the status strip above the composer ends the wait and cancels the
pending runs.

**Regenerate** reuses a completed run when the input and source messages are
unchanged. The Inspector marks it as **reused** and shows the original time and
token counts. Changing the instructions, tools, or **Think** triggers a new run.
Orb also retries runs that failed, timed out, or reached a limit.

## Speed

Each model call takes time and uses tokens. Up to four fragments can run at once.

- With **Inject** set to **Writer**, the fragment can run alongside the Director
  if the Agent endpoint has a free slot. Only the time Orb spends waiting counts
  toward **Max wait**.
- With **Director** or **Both**, the Director waits for the fragment to finish.
  Use a cooldown or condition gate to run the fragment less often.
- The first request after loading a model can take longer and may time out.

On a local llama.cpp server, use `-np 2` to allow two slots and double `-c`
to keep the same context size per slot. With one slot, Orb runs the fragments
before the Director, and the two can evict each other's prompt cache.
See [Give the assistant's lane a slot](../architecture/kv-cache.md#give-the-assistants-lane-a-slot).

## Limits

The Agent sees the supplied context and tool results. It can miss relevant
details or repeat inaccurate information from a chat or web page. Check the
sources in the Inspector when an answer surprises you.

An answer applies to one reply. The fragment can see up to two of its previous
answers in the chat. To keep a fact available to the Writer across turns, use
a [state fragment](state-fragments.md).
