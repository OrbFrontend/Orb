Macros in cards, greetings, personas, lore entries, fragments, prompt blocks and messages: names, dice, random and pick, notes, and prompt block sections
before writing a macro other than {{char}} and {{user}} (a prompt block section included), or explaining when a random value rolls again

A macro is a {{name}} that Orb fills in before text reaches the model, in card fields (not creator_notes, which never reaches a chat), greetings, personas, lore entries, fragments, prompt blocks and messages. Names ignore case: {{Char}} works. A macro Orb does not know, or cannot fill, is sent as written.

Name macros:
- {{user}}: the user's active persona, or their name.
- {{char}}: the character. In a group chat it is the group's title, except inside a member's own card fields, the Group cast block and writer-region prompt blocks, where it is that member or the speaker.
- {{cast}}: a group chat's cast names, as "Mara, Ivo"; group chats only.
- {{description}}, {{personality}}: the card's description or personality field, whole; an empty field gives nothing. In a group chat they are a member's own inside that member's card fields and the Group cast block, and empty elsewhere. The prompt already includes both fields, so inserting one elsewhere sends it twice; use them only where a whole field is wanted, such as a decision fragment's situation.
A message keeps {{user}} and {{char}} as written and fills them each time it is read, so renaming a persona renames it in old messages too.

Prompt block sections. In a prompt block, {{description}}, {{personality}}, {{scenario}}, {{examples}} (example dialogue), {{instructions}} (the chat's instructions) and {{persona}} stand for those parts of the card and chat. An empty one drops with the blank line beside it, and a custom block whose sections are all empty is left out whole, whatever else it says. In a group chat {{description}}, {{personality}} and {{examples}} are empty in every block but Group cast, so a block naming only them vanishes there; for the speaker's card use the Group speaker block's {{card}}. A built-in block's placeholder, such as {{scene_guidance}} or {{user_message}}, works only in that block's own text; elsewhere it is sent as written.

Inline macros, filled with a value each time they are chosen:
- {{roll::NdM}}: N dice of M sides, summed: {{roll::2d6}}. At most 1000 dice.
- {{random::a::b::c}} and {{pick::a::b::c}}: one option. Options are split on :: and may hold spaces and line breaks, but never :: or }}. Name macros may sit inside an option, except in a message or greeting; keep every other macro outside. random and pick differ only in when the choice is made.
- {{time}} (14:30) and {{date}} (2026-10-03): the local clock.
- {{// note}}: a note for whoever reads the text; the model never sees it. On a line of its own it removes the line. Macros inside it are not filled.
- {{trim}}: removes the line breaks on both sides of it, joining the lines.
- Single backticks keep a macro literal: `{{roll::1d20}}` is sent as written, backticks included.

When values are chosen. Each place (a card field, a lore entry, a prompt block, a message) chooses on its own, even for two copies of one macro. pick is chosen once per chat for its place, except in a message or greeting, where it acts as random. random and roll:
- a message: when it is written or sent, then fixed
- a greeting: when the chat opens, then fixed at the user's first message
- card fields, personas, mood fragment prompts, lore entries, prompt blocks in the prefix region (above Chat history): once per chat
- prompt blocks in the writer region (below Chat history), and a constant lore entry set to a depth inside the chat: every turn (these tools do not show an entry's depth; ask the user)
{{time}} and {{date}} freeze in a message but update each turn elsewhere. Reroll Macros, in the chat's menu, lets the user choose every once-per-chat value again; a checkpoint_chat copy keeps its source's values. So a random in a lore entry or card field is chosen once and stays for the whole chat; for a fresh value each turn, use a prompt block in the writer region or a decision fragment.

An interactive fragment's description and a gate_question are instructions to the passes: write name macros there, not inline ones. {{original}} works only in a card's prompt overrides, which these tools cannot reach; elsewhere it is sent as written. A decision fragment's fields are in the decisions skill, and {{condition}} in the conditions skill.

Examples (\n is a line break):
- Greeting: {{// The twist stays hidden. }}\n{{char}} looks up as {{user}} comes in, {{random::soaked from the rain::late again::grinning}}.
- Lore entry, one tide per chat: The harbour is at {{pick::high::low}} tide.
- Prompt block in the writer region, new each turn: Weather now: {{random::rain::fog::clear}}.
- A message explaining a macro: Type `{{roll::1d20}}` to roll.
