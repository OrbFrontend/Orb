Macros in a decision fragment's fields: situation values such as {{last_message}} and {{state}}, and when random values change
before writing a decision fragment's situation, or a macro beyond {{char}} and {{user}} in its other fields

Name macros are {{user}}, {{char}} and {{cast}}. Inline macros are {{roll::NdM}}, {{random::a::b}}, {{pick::a::b}}, {{time}}, {{date}}, {{// note}} and {{trim}}; the macros skill explains them.

Decision fragment fields:
- situation, what the Judge reads, takes the name macros, {{description}} and {{personality}} (solo chats only), and these values: {{last_message}} the user's message this turn; {{last_assistant_message}} the previous reply; {{recent_history}} the last six messages, or {{recent_history::N}} the last N, 1 to 50; {{state}} every state fragment that holds something; {{scene_guidance}} the Director's plan at the decision fragment's position. A value that does not exist yet ({{scene_guidance}} ahead of the Director, a card field in a group chat) skips the decision, and so does a situation made only of these values when all of them are empty.
- question, outcome meanings and outcome guidance take only {{user}}, {{char}} and {{cast}}.
Every decision fragment field takes the inline macros; any other macro is refused. Situation values, {{description}} and {{personality}} must stay outside random and pick options. random and roll in a situation change with each new exchange, but not on a regenerate, the same for every decision fragment; pick stays for the chat.

Examples (\n is a line break):
- Decision fragment situation: {{recent_history::4}}\n\nState: {{state}}\n\n{{user}} now: {{last_message}}
- Decision fragment question: Does {{user}}'s attempt succeed? The dice show {{roll::1d20}}.
