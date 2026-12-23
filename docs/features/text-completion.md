# Text Completion Mode

Text Completion Mode uses llama.cpp's native `/apply-template`, `/completion`,
and `/props` endpoints instead of the OpenAI-compatible chat API. Enable it per
endpoint when the server supports these routes.

## Enable it

In **Settings**, set an endpoint's **API Mode** to:

- **Chat Completions**: the default OpenAI-compatible transport
- **Text Completion (llama.cpp)**: the native llama.cpp transport

Use a llama.cpp server, single-model or router mode, or a compatible
implementation.

## Images

Images go through Text Completion too, so a chat with images keeps the same
prompt bytes and cache as the rest of the conversation. Load the model with its
`--mmproj` projector. `/apply-template` renders each image as a marker it draws
for that request alone; Orb swaps each one for the server's own marker from
`/props` (`media_marker`) and sends the images, in order, as `/completion`'s
`multimodal_data`. The server's marker changes whenever llama-server restarts
or a router swaps models, so Orb reads it on every call that carries images.

An older llama.cpp build that reports no `media_marker` answers these calls
through Chat Completions on the same endpoint, as it did before. Continue and
Document mode continue raw text, which Chat Completions cannot do, so on such a
build they stop with an error instead. A reply written with images keeps no raw prompt, so Continue
rebuilds that reply's prompt rather than replaying it.

## Why use it

- Tool schemas stay out of the prompt, which can reduce prompt size and improve
  cache reuse.
- Grammar-constrained decoding keeps forced JSON tool calls within their schema.
- Prefill lets Orb provide part of a response and generate only the remainder.
- It can turn reasoning off for models whose template has no switch for it. In
  Chat mode, Muse Glimmer still thinks with reasoning off, about 900 tokens per
  Editor call; in Text mode it does not.

The mode applies to Director and Editor calls as well as normal writing. Director
steps constrain each fragment to the field being filled. The Editor's rewrite
patches use the same schema constraints.

## Reasoning formats

Orb learns reasoning boundaries from four small `/apply-template` renders:
thinking on/off, and an assistant message with a synthetic reasoning field that
is either populated or empty. These probes generate no tokens and contain no
conversation data. They support paired reasoning tags (including namespaces),
Gemma's thought channel, and Muse Glimmer's messages addressed to `self`/`user`.
Raw Jinja text is used only to detect template changes, never as evidence for
reasoning markers or prompt-control bytes.

Each client reuses a successfully discovered profile while the server's
`chat_template` stays the same. Metadata is checked on every call and again
after discovery, so a missing `/props` response cannot reuse stale assumptions.
Missing metadata, ambiguous renders, or unsupported reasoning boundaries stop
before generation. Check the server and retry, or select Chat Completions mode.
A template that renders identically with and without reasoning is handled as an
unstructured text template; this describes the template, not the model's latent
ability to reason.

The final prompt carries an explicit continuation state. Assistant prefills are
content; reasoning prefills are reasoning. Grammar-constrained calls select the
reply using the observed template transitions, even if the template ignored a
reasoning-off request. These adjustments touch only the prompt tail, preserving
the common system/history prefix. A reasoning prefill explicitly continues the
thought instead; it cannot be inserted after a prompt already selects a reply.
