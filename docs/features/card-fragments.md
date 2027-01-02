# Card-Embedded Fragments

Card-embedded fragments let a character card include its own mood and interactive
fragments. The fragments travel with the card when you export or share it.

They are the same fragments used by [Scene Direction](director.md). Your own
fragments belong to the active [profile](profiles.md); card fragments are specific
to the character.

## Which fragments are used

For a conversation, Orb combines:

1. The active profile's enabled fragments
2. Enabled fragments from the character card

The active profile's fragments take priority when IDs conflict. In a group chat, the first card
in the cast keeps an ID when two cards conflict. Card fragments are scene-wide, so
a mood from one character can affect the next speaker too.

Changing the active profile's fragments affects the next turn. Card fragments
remain in the card and are not copied into any profile.

## Add fragments to a card

1. Open the character editor.
2. Select **Fragments**.
3. Add a mood or interactive fragment, or edit an existing one.
4. Enable or disable fragments as needed.
5. Save the character.

The editor uses the same fields and validation as the profile's fragment editor. An
ID must match `[a-z0-9][a-z0-9_-]{0,63}`. A card cannot use an ID already used by
one of the active profile's fragments.

Both editors accept up to 200 characters in labels and injection labels, 10,000
in descriptions, and 50,000 in each mood prompt field. Recast and rewrite gate
questions accept up to 4,000 characters.

## Import and export

Card fragments are stored in V2 card data under `extensions.orb.fragments`. They
are included when the card is exported as a PNG and loaded again when the card is
imported. The character's owner can edit them; they do not become fragments of
any profile.

## Safety limits

Orb treats card data as untrusted. Invalid fragments are skipped instead of
stopping the import.

| Check | Result |
|---|---|
| More than 50 mood or 50 interactive fragments | Extra fragments are ignored |
| Missing or invalid ID, or empty label | Fragment is dropped |
| `enabled: false` | Fragment is skipped |
| Duplicate IDs in one card | The first fragment is kept |
| Unknown `field_type` | Uses `string` |
| `agentic` | Kept in the card and skipped: Orb does not run an [agentic fragment](agentic-fragments.md) that comes with a character |
| Missing or unknown state setting | Uses the default: `value`, `after_reply`, `both`, no entry limit |

Valid interactive field types are `string`, `array`, `state`, `feedback`,
`recast`, `rewrite`, and `decision`. A `state` fragment takes four more keys, the
[state settings](state-fragments.md#settings):

| Key | Values |
|---|---|
| `state_mode` | `value` or `entries` |
| `state_update` | `after_reply`, `before_writer`, or `manual` |
| `state_inject` | `off`, `director`, `writer`, or `both` |
| `state_max_entries` | The most entries a list keeps, up to `1000`; `0` is no limit |

A `recast` or `rewrite` fragment may take a [gate](recast-fragments.md#gating):
`gate_question`, the Judge's yes/no question, and `gate_replies`, the previous
replies it sees (0 to 10). `gate_script_strict: true` and
`gate_question_strict: true` make its condition or Judge gate
[strict](recast-fragments.md#strict). Older cards' `post_processing` type, with its
`post_processing_gate` and `post_processing_gate_replies` keys, reads as
`recast`.

Orb also reads the `progressive` and `direction_note` types as state
fragments, without rewriting the card:

| Type | Read as |
|---|---|
| `progressive` | `state`, `value`, `before_writer`, `both` |
| `direction_note` with `direction_note_timing: "pre_writer"` | `state`, `entries`, `before_writer`, `both` |
| `direction_note`, any other timing | `state`, `entries`, `after_reply`, `both` |

Exporting a card writes these fragments with the `state` type and explicit
settings.

## Card format

Card creators can add fragments under the card's `data.extensions` object:

```json
{
  "spec": "chara_card_v2",
  "data": {
    "name": "My Character",
    "extensions": {
      "orb": {
        "fragments": {
          "mood": [
            {
              "id": "dread",
              "label": "Dread",
              "description": "Use when the atmosphere turns oppressive or frightening",
              "prompt_text": "Write with creeping dread. Let silences feel heavy. Every detail should feel ominous.",
              "negative_prompt": "Relax the tension. Return to a calm, matter-of-fact tone.",
              "enabled": true
            }
          ],
          "interactive": [
            {
              "id": "suspicion_target",
              "label": "Suspicion Target",
              "description": "Which character or faction the protagonist currently suspects. Pick the most narratively tense option.",
              "field_type": "string",
              "injection_label": "Suspicion",
              "required": false,
              "enabled": true
            },
            {
              "id": "open_promises",
              "label": "Open Promises",
              "description": "Promises the character or the user made and has not kept yet. Retire one once it is kept or broken.",
              "field_type": "state",
              "state_mode": "entries",
              "state_update": "after_reply",
              "state_inject": "both",
              "injection_label": "Open promises",
              "enabled": true
            },
            {
              "id": "tighten_dialogue",
              "label": "Tighten Dialogue",
              "description": "Make spoken dialogue shorter and more natural. Preserve meaning and characterization; do not change narration.",
              "field_type": "recast",
              "injection_label": "Tighten Dialogue",
              "required": false,
              "enabled": true
            }
          ]
        }
      }
    }
  }
}
```

`mood` and `interactive` can be omitted or empty. Card fragments appear after
the active profile's fragments in their respective stage. Writer fragment types become
Director fields and Scene Guidance; feedback, recast and rewrite types remain Editor-only.
