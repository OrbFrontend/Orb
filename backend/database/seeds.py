from __future__ import annotations

from typing import Any

from ..core import AGENTIC_DEFAULTS, AGENTIC_FIELD_TYPE
from ..core.settings import ConnectionSettings, Settings

SEED_MOOD_FRAGMENTS = [
    {
        "id": "talkative",
        "label": "Talkative",
        "description": "Lean into dialogue and natural speech",
        "prompt_text": (
            "Lean into dialogue. Characters express themselves through speech. "
            "Use dialogue tags sparingly. Include verbal tics, "
            "interruptions, trailing off, and naturalistic speech patterns. Real dialogue is usually intentional, short, and direct."
        ),
        "negative_prompt": (
            "Pull back from heavy dialogue. Return to a balanced mix of prose and speech. "
            "Do not prioritize dialogue over action and description."
        ),
    },
    {
        "id": "inner-thoughts",
        "label": "Inner Thoughts",
        "description": "Foreground the character's inner thoughts. Only use when the user is acting strange.",
        "prompt_text": (
            "Foreground the character's inner thoughts. Show the gap between what they think "
            "and what they say. Stream of consciousness is acceptable. The reader should feel like they're inside the character's head. "
            "The narration should share the character's world view, inject the character's opinion and use their vocabulary in the prose without asterisks."
        ),
        "negative_prompt": (
            "Stop foregrounding inner thoughts. Return to external action and dialogue. Keep interiority brief and grounded."
        ),
    },
    {
        "id": "tense",
        "label": "Tense",
        "description": "Suspenseful, high-stakes atmosphere",
        "prompt_text": (
            "Write with tension and unease. Keep threats half-seen or unexplained. Characters are hyper-aware "
            "of their surroundings. Minimize humor unless dark or nervous. The reader should "
            "feel that something could go wrong at any moment."
        ),
        "negative_prompt": (
            "Release the tension. The scene no longer needs to feel high-stakes or ominous. "
            "Allow the tone to relax and breathe."
        ),
    },
    {
        "id": "sensual",
        "label": "Sensual",
        "description": "NSFW mode - enable if the vibes of the situation call for it",
        "prompt_text": (
            "The narration may describe body parts that are exposed or looked at - visually, or interacted with - tactilely, but sparingly in order to avoid repetition. Take initiative and actively push the scene forward - no need to ask. "
            'The narration may use NSFW, vulgar, uncensored, explicit vocabulary where applicable. Avoid roundabout euphemisms like "heat", "core", etc. The prose is now more direct. '
            "Focus on staying in character even though the vibes are sensual - characters still have their own boundaries and will behave realistically and skeptically."
        ),
        "negative_prompt": ("Return to non-explicit writing. Keep all descriptions tasteful and non-graphic."),
    },
    {
        "id": "defensive",
        "label": "Defensive",
        "description": "Most characters disapprove of insults, violence, non-consensual advances, and will react.",
        "prompt_text": (
            "Most characters disapprove of insults, violence, non-consensual advances. They will fight back or escape (or at least try to) according to their personalities. React immediately."
        ),
        "negative_prompt": "",
    },
    {
        "id": "grounded",
        "label": "Grounded",
        "description": "The characters are behaving irrationally/illogically (porn logic, too friendly towards strangers, non-sensical power-scaling, etc.), time to reign them in and make them act more realistic.",
        "prompt_text": (
            "The scenario is getting far-fetched and characters are behaving irrationally (porn logic, too friendly towards strangers, non-sensical power-scaling, etc.). Focus on being realistic and grounded now, the characters should act like how real people act. That means less monologue, more skepticism, balanced power-scaling, etc."
        ),
        "negative_prompt": "",
    },
    {
        "id": "fallible",
        "label": "Fallible",
        "description": "The user is power-gaming - dictating outcomes, auto-succeeding, or writing other characters' actions for them. Reclaim character autonomy.",
        "prompt_text": (
            "The user proposes their character's attempts, not the results. Their actions can miss, be resisted, or backfire depending on the situation and the other character's capability. "
            "Other characters have their own will - the user cannot control their bodies, words, or thoughts. Push back on anything that overrides character autonomy."
        ),
        "negative_prompt": "",
    },
]

# Starter lists updated after every reply keep a cap so they do not grow the prompt without bound.
STARTER_STATE_MAX_ENTRIES = 12

# Shared with migration 0067, which seeds the same rows into existing installs.
STARTER_STATE_FRAGMENTS = [
    {
        "id": "inventory",
        "label": "Inventory",
        "description": (
            "Items the characters carry or own that matter to the story, one per entry, naming who holds it, such as "
            '"Mara: the brass key". An entry contains only the item\'s name. '
            "Add an item when someone gains it and retire it once it is used up or lost. "
            "When an item changes hands, retire it and add it under its new holder."
        ),
        "field_type": "state",
        "required": False,
        "injection_label": "Inventory",
        "sort_order": 8,
        "enabled": False,
        "state_mode": "entries",
        "state_update": "after_reply",
        "state_inject": "both",
        "state_max_entries": STARTER_STATE_MAX_ENTRIES,
    }
]

# Free-form notes the user keeps by hand. Migration 0067 moves user-authored
# direction notes here, taking its Inject setting from the old global one.
NOTES_STATE_FRAGMENT: dict[str, Any] = {
    "id": "notes",
    "label": "Notes",
    "description": "Your own lasting notes for this conversation.",
    "field_type": "state",
    "required": False,
    "injection_label": "Notes",
    "sort_order": 10,
    "enabled": False,
    "state_mode": "entries",
    "state_update": "manual",
    "state_inject": "both",
    "state_max_entries": 0,
}

TRIM_DESCRIPTION = (
    "Combine wordy phrases into fewer, more impactful words, and drop filler and loose beats that add nothing to the scene. "
    "Preserve plot facts, characterization, the meaning of every line of dialogue, and markup; do not add new events."
)

# The Length Guard rewrite fragment's text; its limit lives in its condition, which {{condition}} quotes.
LENGTH_GUARD_DESCRIPTION = (
    "The draft is too long. It tripped this length check, which fires when a draft runs over the limit: "
    "{{condition}}\n"
    "Shorten it to that word limit or fewer and use at most 6 paragraphs. "
    "Preserve the author's voice, vocabulary, creative word choices and all key story beats. Vary sentence starters. "
    "Cut repetition and condense comma-separated adjectives into stronger, more precise words "
    "(for example, “old, ruined building” becomes “decrepit building”). "
    "Keep the meaning of each line of dialogue and preserve its markup. Maintain coherence and narrative flow."
)

LONG_MEMORY_INSTRUCTIONS = (
    "Find what the user's new message touches that was settled earlier: in other chats with {{char}}, or in parts of this chat "
    "not shown here. It may name a person, place or object that has a history, or start something that an earlier promise, secret, "
    "fear, injury or habit would change.\n\n"
    "Hand over a fact only if {{char}} would react differently to this very message for knowing it. Say who, what and where in one "
    "or two sentences, with the detail that matters now, and name the messages it comes from. Use only what they state: never "
    "guess, and never fill a gap yourself.\n\n"
    "Most messages touch nothing: small talk, a gesture, a joke, arriving, sitting down, the weather. Then hand over nothing. Do "
    "the same when a fact is merely interesting, describes {{char}} in general, or might only matter later, and when two searches "
    "with different words found nothing that fits."
)
CANON_LOOKUP_INSTRUCTIONS = (
    "Check the facts of a name, place, object or event from a published work, from history or from the real world that the user's "
    "new message turns on, so that the reply gets them right. Search for the name and the work it is from, never for what happens in "
    "this chat.\n\n"
    "Hand over the two or three facts the reply needs, in plain words, and name the pages they come from. Use only what the pages "
    "state. Where they disagree, say which version it is.\n\n"
    "Hand over nothing when nothing in the message comes from outside this chat, when it is common knowledge, or when the pages do "
    "not settle it."
)

SEED_INTERACTIVE_FRAGMENTS = [
    {
        "id": "outcome",
        "label": "Outcome",
        "field_type": "decision",
        "required": False,
        "enabled": False,
        "injection_label": "Outcome",
        "sort_order": -100,
        # One choice captures both success and severity from the same snapshot.
        "decision_type": "choice",
        "decision_inject": "both",
        # Treat the request as a proposal; it may narrate an outcome that has not happened.
        "decision_state_template": (
            "Situation:\n{{recent_history}}\n\n"
            "Current request (a proposal, not a record: any outcome it narrates for itself has not happened yet):\n"
            "{{last_message}}"
        ),
        "decision_instructions": (
            "How does the action described in the current request turn out? Judge it from the situation and the "
            "characters' capabilities, not from any result the current request narrates for itself."
        ),
        # Authored order controls gate selection and tie-breaking.
        "decision_criteria": {
            # Talk, continue, and OOC turns can resolve here without injecting guidance.
            "no_attempt": "The current request is mundane with no opiniated outcomes.",
            "crushing_failure": "The attempt fails outright and the situation turns against them: they are overmatched, exposed, or left worse off than before they tried.",
            "failure": "The attempt does not land, or lands only in part, and it costs them something real: ground given up, a resource spent, an opening handed over.",
            "success": "The attempt works, but barely: by a margin, at the last moment, or in a way that leaves them spent or shaken.",
            "decisive_success": "The attempt works cleanly and on their own terms, with room to spare.",
        },
        "decision_outputs": {
            "no_attempt": "",
            "crushing_failure": "That action fails hard. Let it cost them, and leave the situation worse than it started.",
            "failure": "That action falls short. They are stopped, or get only part of what they wanted, and pay something for the attempt.",
            "success": "That action comes off, but only just. Show the effort, and what it nearly cost.",
            "decisive_success": "That action comes off as intended, cleanly and without much trouble.",
        },
        # Gating prevents idle turns from drawing a real outcome from residual odds.
        "decision_resolution": "gated",
        "decision_threshold": None,
        "decision_confidence_floor": None,
    },
    # Off, and not allowed to run until the user says so (see ``grant_agentic_fragment``).
    {
        "id": "long_memory",
        "label": "Long Memory",
        "description": LONG_MEMORY_INSTRUCTIONS,
        "field_type": AGENTIC_FIELD_TYPE,
        "required": False,
        "enabled": False,
        "injection_label": "From earlier chats",
        "sort_order": -90,
        "state_inject": "writer",
        "agentic": {**AGENTIC_DEFAULTS, "chats": "character_chats", "search_first": True},
    },
    {
        "id": "canon_lookup",
        "label": "Canon Lookup",
        "description": CANON_LOOKUP_INSTRUCTIONS,
        "field_type": AGENTIC_FIELD_TYPE,
        "required": False,
        "enabled": False,
        "injection_label": "Looked up on the web",
        "sort_order": -80,
        "state_inject": "writer",
        "agentic": {**AGENTIC_DEFAULTS, "tools": ["search_web", "read_web_page"]},
    },
    {
        "id": "user_intent",
        "label": "User Intent",
        "description": (
            "Hidden/subtle intention of the user based on their latest input — what they want to see. "
            "Be extremely literal and specific (e.g. 'This crosses the line, the user wants to find out what happens when boundaries are crossed', "
            "'The user is being a tsundere', "
            "'The user is confessing his love in a roundabout way', "
            "'The user wants to push the scenario forward already')."
        ),
        "field_type": "string",
        "required": False,
        "injection_label": "User intent",
        "sort_order": 1,
    },
    {
        "id": "keywords",
        "label": "Keywords",
        "description": (
            "List of nouns (keywords) to remind the important subjects in the roleplay so far. "
            "This list shouldn't grow too long (keep under 6 items). Extract from the messages and plot summary. "
            "Ignore obvious things like names of the characters. "
            "Examples: 'ancient Egypt', 'headlock', 'monetary deal', 'language/accent', 'desert night', "
            "'six-sided dice', 'discarded belt'. Avoid generic concepts (e.g. 'anger', 'ruin', etc.)"
        ),
        "field_type": "array",
        "required": True,
        "injection_label": "Keywords",
        "sort_order": 2,
    },
    {
        "id": "next_event",
        "label": "Next Event",
        "description": (
            "What happens immediately next in the story — the next event, action, reveal, or turn of fate "
            "(e.g. 'This act crosses personal boundaries. The character snaps and fights back.', "
            "'The attack tears off a chunk of her clothing. She frantically tries to cover herself', "
            "'Jack can tell she's lying. He calls her out on it because they have been friends forever', "
            "'She pretends not to know what Vodka is to keep up the innocent act', "
            "'He gets bored and shifts focus to something else entirely'). Keep to two short sentences."
        ),
        "field_type": "string",
        "required": True,
        "injection_label": "Next event",
        "sort_order": 3,
    },
    {
        "id": "detected_repetitions",
        "label": "Detected Repetitions",
        "description": (
            "Specific tropes, phrases, subjects, plot points, narrative patterns that are recently overused in the narration "
            "(e.g. 'banal description of eyes', 'mundane narration of internal struggles', 'overuse of murderous rage', "
            "'repeated trope of the user getting away with everything', 'constant narration of his accent without showing it', "
            "'constant focus on the tree'). This list may have up to 8 items."
        ),
        "field_type": "array",
        "required": False,
        "injection_label": "Avoid repeating",
        "sort_order": 4,
    },
    {
        "id": "suggested_actions",
        "label": "Suggestions",
        "description": "Suggest 2 fresh, distinct things the user could do next. Be concise, 2 sentences max.",
        "field_type": "feedback",
        "required": False,
        "injection_label": "Suggestions",
        "sort_order": 5,
        "enabled": False,
    },
    {
        "id": "characterization",
        "label": "Characterization",
        "description": (
            "Record the substantial, long-lasting changes this turn's events have caused in a "
            "character's established characterization -- how they act, how they relate to the user "
            "and other characters, or what they believe about the world or themselves. A single "
            "character may change in several of these ways at once; record every change that "
            "qualifies -- several, one, or none at all -- naming the character, the change, and its cause. "
            "Retire an entry once a later change supersedes it."
        ),
        "field_type": "state",
        "required": False,
        "injection_label": "Characterization",
        "sort_order": 6,
        "enabled": False,
        "state_mode": "entries",
        "state_update": "after_reply",
        "state_inject": "both",
        "state_max_entries": STARTER_STATE_MAX_ENTRIES,
    },
    {
        "id": "humanize_dialogue",
        "label": "Humanize Dialogue",
        "description": (
            "Rewrite spoken dialogue to sound human: more casual, and natural. Remove slop and filler. "
            "Preserve meaning, characterization, subtext, tone, plot facts, and dialogue markup. Change dialogue only; do not "
            "rewrite narration or add new events."
        ),
        "field_type": "recast",
        "required": False,
        "injection_label": "Humanize Dialogue",
        "sort_order": 7,
        "enabled": False,
    },
    {
        "id": "length_guard",
        "label": "Length Guard",
        "description": LENGTH_GUARD_DESCRIPTION,
        "field_type": "rewrite",
        "required": False,
        "injection_label": "Length Guard",
        "gate_script": "ai(0).words > 240",
        # Ahead of the other recast and rewrite fragments, as the old Length Guard ran first; sort orders stay unique.
        "sort_order": 0,
        "enabled": False,
    },
    {
        "id": "trim_prose",
        "label": "Trim",
        "description": TRIM_DESCRIPTION,
        "field_type": "rewrite",
        "required": False,
        "injection_label": "Trim",
        "sort_order": 11,
        "enabled": False,
    },
    # Starter state fragments, one per mode. Disabled until the user opts in.
    *STARTER_STATE_FRAGMENTS,
    NOTES_STATE_FRAGMENT,
]

DEFAULT_ENABLED_TOOLS = {"direct_scene": True, "editor_apply_patch": False, "editor_rewrite": False}

# The endpoint and model a fresh install or a reset starts on. They seed the endpoints row and its Writer and Agent
# model_configs; the settings table has no columns for them.
DEFAULT_CONNECTION: ConnectionSettings = {
    "endpoint_url": "http://localhost:5000/v1",
    "api_key": "",
    "model_name": "default",
    "temperature": 0.8,
    "min_p": 0,
    "top_k": 40,
    "top_p": 0.95,
    "repetition_penalty": 1.0,
    "max_tokens": 4096,
}

DEFAULT_SETTINGS: Settings = {
    # get_settings() overlays these keys from the active endpoint and model config; with no settings row at all they read as
    # the default connection.
    **DEFAULT_CONNECTION,
    "user_name": "User",
    "user_description": "",
    "enable_agent": True,
    "agentic_lorebook_enabled": 0,
    "lorebook_recursive_scan": 1,
    "character_library_view": "grid",
    "character_library_sort": "time-added",
    "show_editor_diff": 1,
    "show_chat_avatars": 0,
    "inspector_inline": 0,
    "show_mood_injection": 1,
    "editor_audit_toggles": {
        "banned_phrases": True,
        "repetitive_openers": True,
        "repetitive_templates": True,
        "contrastive_negation": True,
        "phrase_repetition": True,
        "structural_repetition": True,
        "anti_echo": True,
        "negated_narration": False,
    },
    # Document-mode Output Auditor: doc-owned columns, deliberately separate from the chat editor's so a doc-mode save can never
    # perturb chat scanner state. The toggle map carries only the doc-applicable scanner subset (DOC_AUDIT_TYPES).
    "document_audit_enabled": 1,
    "document_audit_autopatch": 0,
    "document_prose_rewriter_enabled": 0,
    "document_audit_toggles": {
        "banned_phrases": True,
        "repetitive_openers": True,
        "repetitive_templates": True,
        "contrastive_negation": True,
        "phrase_repetition": True,
        "negated_narration": False,
    },
    "hide_streaming_until_baked": 0,
    "expression_rendering": "classic",
    "prevent_prompt_overrides": 0,
    "agent_same_as_writer": True,
    "assistant_instructions": "",
    "assistant_reasoning": 0,
    "assistant_tool_groups": {},
    "searxng_url": "",
    "director_individual_fragments": 0,
    "editor_reply_edits_enabled": 1,
    "editor_individual_fragments": 1,
    "editor_audit_after_fragments": 0,
    "workflows_globally_enabled": 1,
}


SEED_PROFILE_NAME = "Default"
# The Main prompt text every new prompt layout starts with.
SEED_MAIN_PROMPT = "You are a creative roleplay partner. Be responsive to the scene's evolving tone.\nCharacters have their own conviction and ideas, they may disagree with each other.\nKeep tenses (past, present) and POV consistent.\nAvoid repetition of word choices and sentence structures."

# Seeds are regex strings or literal-variant lists. Regexes match one sentence case-insensitively; use bounded gaps, inflection
# suffixes and word boundaries to avoid greedy or substring overmatches.
SEED_PHRASE_BANK = [
    r"a mix(ture)? of",
    r"drip(ped|ping|s) with",
    r"the air\W+(\w+\W+){0,2}(thick|heavy|charged)",
    ["tension in the air"],
    r"fill(s|ed|ing)?\W+(\w+\W+){0,2}the air",
    r"(hang(s|ing)?|hung) in the air",
    ["the air between them"],
    r"dangerous (voice|tone)",
    r"voice\W+(\w+\W+){0,2}(low|dangerous|dropping)",
    r"(low|dangerous) hiss",
    ["barely a whisper", "barely above a whisper", "barely audible"],
    r"voice crack(s|ing|ed)",
    r"a (low, )?guttural",
    r"predatory (smirk|glee)",
    r"(don't|doesn't) bite",
    r"very (brave|foolish|stupid)",
    r"sending (a shiver|shivers)",
    r"a dance (of|between)|dancing with",
    r"eyes (narrow(ing|ed)|widen?|wide)",
    r"mischievous glint|glint with mischief",
    ["gaze sharpen"],
    r"eyes never leav(ing|e) (his|hers)",
    r"breath (hitch(es|ed|ing)|catching)",
    r"\bozone\b",
    r"\bpurr(ed|s)?\b",
    ["conspiratorial"],
    ["testament to"],
    ["honeyed", "velvet", "porcelain", "intoxicating"],
    r"like a vi[cs]e",
    r"\b(void|shadowed)\b",
    r"\bincredulous\b",
    r"\b(predatory|primal)\b",
    r"\bvulnerab(le|ility)\b",
    r"don't you dare stop",
    r"\belectri(c|fying)\b",
    r"thick(,| and) suffocating",
    r"mind rac(es|ing|ed)",
    r"knuckles whiten(ing|ed)|whitened knuckles",
    ["stark contrast", "pure, unadulterated"],
]
