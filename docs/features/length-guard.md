# Length Guard

The Length Guard is a [rewrite fragment](rewrite-fragments.md) that Orb ships
disabled. Its [Condition](fragment-conditions.md) is `ai(0).words > 240`, so the
Editor rewrites a reply only when it runs over 240 words. The rewrite keeps the
reply's story beats, dialogue, voice and markup, and does not cut it off.

## Configure it

Open the Interactive Fragments list and enable **Length Guard**. To change the
limit, edit its Condition, such as `ai(0).words > 300`. Its Description says how many
paragraphs the rewrite may use; `{{condition}}` in it tells the Editor the
limit and the reply's count.

Words are counted as the Compress History preview counts them: whitespace-separated
runs, where each Han or kana character counts as one and any remaining letters
or digits in the run count as one more. `猫です。` counts as three and
`Hello 猫！` as two.

The fragment runs with the other recast and rewrite fragments, in their order,
after the Output Auditor and the subject fixation edit (before them with the
auditor's **Run after Fragments** on). It has a Cooldown, a
Judge question and an Inspector record like any other rewrite fragment. Orb does
not count the rewritten reply again.

## Enforce

To ask the Writer to stay within the limits before the Editor runs, add a
custom user block just above **User message** in the [Prompt Layout](prompt-layout.md):

```text
**Keep your response under 240 words and 4 paragraphs.**
```

## Upgrading

The Length Guard used to be a switch in the Tools panel with Max words,
Max paragraphs and Enforce. The upgrade gives every profile the fragment with
its old limit, enabled where the switch was on, and turns Enforce into the
layout block above.
