# Feedback Fragments

A feedback fragment produces a short out-of-character note for you after the
reply. It does not change the reply or give instructions to the Writer.

Use feedback fragments for suggestions, reminders about open threads, pacing
comments, or other information that would not belong in the scene.

## Set one up

1. Create or edit an [interactive fragment](director.md#interactive-fragments).
2. Set **Field type** to **Feedback**.
3. Set its Description and optional Injection label.
4. Enable the fragment.

Orb runs all enabled feedback fragments once the reply is finished and shown, on
the text after every edit and workflow. The notes appear in the **Inspector**. Each fragment becomes a separate note.

A fragment with a **Cooldown** rests for that many turns after it returned a
note, the same rule as a Director field.

A fragment with a **Condition gate**, such as `ai(0).dialogue.words < 0.15 * ai(0).words`, runs only
when the condition holds on the final reply; see
[Fragment Conditions](fragment-conditions.md). The step is skipped when no
fragment is left. Card JSON stores the condition as `gate_script`. Feedback
fragments have no Judge question.

The global **Agent** toggle and **Post-Writer Fragments** in the Workflows panel
must be on. Feedback uses the existing prompt context
and adds a separate model step.
