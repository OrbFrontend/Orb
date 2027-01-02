// An agentic fragment's part of the fragment form, and the dialog that lets one run.
import { api } from "./api.js";
import { CHEVRON_RIGHT_ICON } from "./icons.js";
import { closeModal, showModal } from "./modal.js";
import { S } from "./state.js";
import { esc, escAttr, toast } from "./utils.js";

// Mirrors the backend's AGENTIC_DEFAULTS.
const DEFAULT_SITUATION =
  "Recent messages:\n{{recent_history}}\n\nThe user's new message, not answered yet:\n{{last_message}}";
const DEFAULTS = {
  tools: ["search_messages", "read_messages"],
  chats: "this_chat",
  search_first: false,
  situation: DEFAULT_SITUATION,
  tool_limit: 6,
  wait_seconds: 10,
  think: false,
  other_personas: false,
};
const DEFAULT_INJECT = "writer";

// Mirrors the backend's AGENTIC_TOOLS: each group's name, then its tools as [name, label, what it does].
const TOOL_GROUPS = [
  [
    "Chats",
    [
      ["search_messages", "Search messages", "Finds messages by the words in them"],
      ["read_messages", "Read messages", "Reads messages in order, or one of them whole"],
      ["read_chat_state", "Chat state", "Reads what the state fragments hold"],
      ["read_context", "Cast, worlds and size", "Reads who is in a chat, which worlds it uses and how long it is"],
    ],
  ],
  [
    "Characters",
    [
      ["read_character", "Character cards", "Reads a character's card"],
      ["list_personas", "Personas", "Lists your personas and reads their descriptions"],
    ],
  ],
  [
    "Lore",
    [
      ["list_active_lore_entries", "Lore in effect", "Lists the lore entries in effect in a chat"],
      ["list_lore_entries", "Entries of a world", "Lists every entry of one world, in effect or not"],
    ],
  ],
  ["Documents", [["read_document", "Read documents", "Reads a saved document"]]],
  [
    "Fragments",
    [
      ["list_fragments", "List fragments", "Lists your mood and interactive fragments"],
      ["read_fragment", "Read a fragment", "Reads one fragment whole"],
    ],
  ],
  [
    "Layout",
    [
      ["list_prompt_blocks", "List blocks", "Lists the blocks of the prompt layout"],
      ["read_prompt_block", "Read a block", "Reads one block of the prompt layout whole"],
    ],
  ],
  ["Settings", [["read_settings", "Switches and samplers", "Reads the pipeline switches and sampler values"]]],
  [
    "Web",
    [
      ["search_web", "Search the web", "Searches through your search server"],
      ["read_web_page", "Read web pages", "Opens a page and reads its text"],
    ],
  ],
  [
    "Library",
    [
      [
        "query_library",
        "Query the library",
        "Finds anything in the library with a read-only query; it reads every chat",
      ],
    ],
  ],
];
const TOOL_LABELS = new Map(TOOL_GROUPS.flatMap(([, tools]) => tools.map(([name, label]) => [name, label])));
const MESSAGE_TOOLS = ["search_messages", "read_messages", "query_library"];
const CHAT_TOOLS = [...MESSAGE_TOOLS, "read_chat_state", "read_context"];
const WEB_TOOLS = ["search_web", "read_web_page"];

const CHATS = [
  ["this_chat", "This chat"],
  ["character_chats", "This character's chats"],
  ["every_chat", "Every chat"],
];
const INJECTS = [
  ["director", "Director"],
  ["writer", "Writer"],
  ["both", "Both"],
];
const CHATS_HINTS = {
  this_chat: "Of your chats, it reads only the one it runs in, including what no longer fits the context.",
  character_chats: "It reads every chat with this character; in a group, with every current member.",
  every_chat: "It reads every chat in your library, whoever it is with.",
};
const SITUATION_MACROS = [
  "recent_history",
  "recent_history::10",
  "new_messages",
  "last_message",
  "description",
  "state",
];

// A value from a newer version stays listed, so opening and saving the form cannot replace it.
function _options(choices, value) {
  const known = choices.some(([key]) => key === value);
  return [...choices, ...(known ? [] : [[value, `${value} (not in this version)`]])]
    .map(([key, text]) => `<option value="${escAttr(key)}" ${key === value ? "selected" : ""}>${esc(text)}</option>`)
    .join("");
}

const _settings = (d) => ({ ...DEFAULTS, ...(d.agentic || {}) });
const _el = (id) => document.getElementById(`agentic-${id}`);
const _any = (tools, names) => names.some((name) => tools.includes(name));

// -- The form --

const GRANT_NOTES = {
  none: "You have not allowed this fragment to run yet, so it is skipped. Saving asks for your permission.",
  changed: "This fragment has changed since you allowed it, so it is skipped. Saving asks for your permission again.",
};

// The checklist of tools. One from a newer version stays listed and checked, so saving the form cannot drop it unseen.
function _toolsHtml(chosen) {
  const unknown = chosen.filter((name) => !TOOL_LABELS.has(name));
  const groups = [...TOOL_GROUPS];
  if (unknown.length) groups.push(["Other", unknown.map((name) => [name, `${name} (not in this version)`, ""])]);
  const box = ([name, label, about]) =>
    `<label class="modal-checkbox-label" title="${escAttr(about ? `${name}: ${about}` : name)}"><input type="checkbox" value="${escAttr(name)}" ${chosen.includes(name) ? "checked" : ""}> ${esc(label)}</label>`;
  return groups
    .map(
      ([group, tools]) =>
        `<div class="agentic-tool-group" role="group" aria-label="${escAttr(group)}"><span class="agentic-tool-group-name">${esc(group)}</span><div class="agentic-checks">${tools.map(box).join("")}</div></div>`,
    )
    .join("");
}

/** A fragment's tools, the chats they may read and who reads what it hands over: the part above its instructions. */
export function agenticSettingsHtml(d) {
  const s = _settings(d);
  const grant = d.field_type === "agentic" ? d.agentic_grant : null;
  const note = grant?.state === "invalid" ? `This version cannot run it: ${grant.problem}` : GRANT_NOTES[grant?.state];
  return `<div id="agentic-settings" style="${d.field_type === "agentic" ? "" : "display:none"}">
    ${note ? `<div class="field-warning agentic-note">${esc(note)}</div>` : ""}
    <div class="field">
      <label>Tools <span class="ifrag-label-hint">(what it may use; with none, it only thinks)</span></label>
      <div class="agentic-tools" id="agentic-tools" data-agentic>${_toolsHtml(s.tools)}</div>
    </div>
    <div class="field-row">
      <div class="field" id="agentic-chats-row"><label for="agentic-chats">Chats it may read</label>
        <select id="agentic-chats" data-agentic>${_options(CHATS, s.chats)}</select></div>
      <div class="field"><label for="agentic-inject">Goes to</label>
        <select id="agentic-inject" data-agentic>${_options(INJECTS, (d.field_type === "agentic" && d.state_inject) || DEFAULT_INJECT)}</select></div>
    </div>
    <div class="field-hint" id="agentic-hint"></div>
    <div class="field-warning agentic-note" id="agentic-no-server" style="display:none"></div>
  </div>`;
}

/** The settings most fragments keep, folded. The condition of the form moves in here while the type is agentic. */
export function agenticAdvancedHtml(d) {
  const s = _settings(d);
  const chips = SITUATION_MACROS.map(
    (macro) =>
      `<button type="button" class="decision-macro" data-wf-action="decisions:insertMacro" data-macro="{{${macro}}}" title="Insert at the cursor">{{${macro}}}</button>`,
  ).join("");
  const check = (id, on, label, title) =>
    `<label class="modal-checkbox-label" id="agentic-${id}-row" title="${escAttr(title)}"><input type="checkbox" id="agentic-${id}" ${on ? "checked" : ""}> ${label}</label>`;
  return `<details class="agentic-advanced" id="agentic-advanced" style="${d.field_type === "agentic" ? "" : "display:none"}">
    <summary><span class="reasoning-summary-arrow">${CHEVRON_RIGHT_ICON}</span>Advanced</summary>
    <div class="field">
      <label for="agentic-situation">Situation <span class="ifrag-label-hint">(what it is shown before it starts)</span></label>
      <textarea id="agentic-situation" class="autosize" style="--rows:5" placeholder="${escAttr(DEFAULT_SITUATION)}">${esc(s.situation)}</textarea>
      <div class="decision-macros">${chips}</div>
    </div>
    <div class="field-row agentic-limits">
      <div class="field field-narrow"><label for="agentic-tool-limit">Tool limit</label>
        <input id="agentic-tool-limit" type="number" min="1" max="12" step="1" value="${escAttr(s.tool_limit)}" title="The most tool calls of one run"></div>
      <div class="field field-narrow"><label for="agentic-wait">Wait at most (s)</label>
        <input id="agentic-wait" type="number" min="2" max="60" step="1" value="${escAttr(s.wait_seconds)}" title="How long the turn waits for it once it has nothing else to do. After that the reply goes on without it."></div>
      <div class="field agentic-checks">
        ${check("search-first", s.search_first, "Search for the new message's words first", "Before the model starts, search the chats it may read for the words of your new message and show it what that finds")}
        ${check("think", s.think, "Think", "Let the model reason before each step: slower, and sometimes better")}
        ${check("other-personas", s.other_personas, "Chats as other personas", "Also read chats you played only as another persona")}
      </div>
    </div>
    <div id="agentic-gates"></div>
  </details>`;
}

const _checkedTools = () => Array.from(_el("tools").querySelectorAll("input:checked"), (box) => box.value);

/** A library query reads every chat: fix the reach to that while it is checked, and give back what was chosen after. */
function _syncReach(tools) {
  const select = _el("chats");
  const fixed = tools.includes("query_library");
  if (fixed && !select.disabled) {
    select.dataset.chosen = select.value;
    select.value = "every_chat";
  } else if (!fixed && select.disabled) select.value = select.dataset.chosen;
  select.disabled = fixed;
}

function _hint(tools) {
  const bits = [];
  if (!tools.length) bits.push("With no tools, it only thinks about what it is shown.");
  if (tools.includes("query_library")) {
    bits.push(
      "A library query can read every chat, so this is fixed to Every chat while “Query the library” is checked.",
    );
  } else if (_any(tools, CHAT_TOOLS)) bits.push(CHATS_HINTS[_el("chats").value]);
  if (tools.includes("search_web")) bits.push("Its search words leave this machine.");
  const limited =
    document.getElementById("interactive-frag-condition").value.trim() ||
    Number(document.getElementById("interactive-frag-cooldown").value) > 0;
  bits.push(
    _el("inject").value === "writer"
      ? "It runs beside the Director, which plans without what it hands over."
      : `The Director waits for it${limited ? "" : ", which slows down every turn; a condition or a cooldown makes it run less often"}.`,
  );
  return bits.filter(Boolean).join(" ");
}

/** Show the agentic parts for an agentic fragment, and say what its settings do. */
export function syncAgenticControls() {
  const settings = _el("settings");
  const gates = document.getElementById("interactive-frag-gates");
  if (!settings || !gates) return;
  const on = document.getElementById("interactive-frag-type").value === "agentic";
  for (const part of [settings, _el("advanced"), _el("work-on")]) part.style.display = on ? "" : "none";
  // One condition field serves every type that has a condition.
  if (on) _el("gates").append(gates);
  else document.getElementById("interactive-frag-desc-row").after(gates);
  if (!on) return;
  const tools = _checkedTools();
  const show = (id, shown) => {
    _el(id).style.display = shown ? "" : "none";
  };
  _syncReach(tools);
  const readsChats = _any(tools, CHAT_TOOLS);
  show("chats-row", readsChats);
  show("search-first-row", tools.includes("search_messages"));
  show("other-personas-row", readsChats && _el("chats").value === "character_chats");
  show("no-server", tools.includes("search_web") && !S.settings?.searxng_url);
  _el("no-server").textContent =
    `No search server is set, so ${tools.every((name) => WEB_TOOLS.includes(name)) ? "this fragment is skipped" : "its web search will not work"}. Set a SearXNG URL in the Assistant's options.`;
  _el("hint").textContent = _hint(tools);
}

for (const type of ["change", "input"]) {
  document.addEventListener(type, (e) => {
    if (e.target.closest?.("[data-agentic], #interactive-frag-condition, #interactive-frag-cooldown"))
      syncAgenticControls();
  });
}

/** Unfold Advanced, for a problem with one of its fields. */
export function openAgenticAdvanced() {
  _el("advanced").open = true;
}

/** What the form sends. The server keeps every stored setting that is not named here. */
export function readAgenticFields() {
  const tools = _checkedTools();
  return {
    state_inject: _el("inject").value,
    agentic: {
      tools,
      chats: _el("chats").value,
      // Hidden without the tool it searches with, so it does not stay on unseen.
      search_first: tools.includes("search_messages") && _el("search-first").checked,
      situation: _el("situation").value.trim() || DEFAULT_SITUATION,
      tool_limit: Number(_el("tool-limit").value || DEFAULTS.tool_limit),
      wait_seconds: Number(_el("wait").value || DEFAULTS.wait_seconds),
      think: _el("think").checked,
      other_personas: _el("other-personas").checked,
    },
  };
}

// -- Permission --

/** Whether *f* is an agentic fragment that waits for the user's permission. */
export function needsPermission(f) {
  return f?.field_type === "agentic" && ["none", "changed"].includes(f.agentic_grant?.state);
}

function _host(url) {
  try {
    return new URL(url).host;
  } catch {
    return url || "";
  }
}

function _agentHost() {
  const id = S.agentSameAsWriter ? S.activeEndpointId : S.agentEndpointId || S.activeEndpointId;
  return _host(S.endpoints.find((e) => e.id === id)?.url);
}

const _list = (items) => new Intl.ListFormat("en").format(items);

// What the tools outside chats and the web read, as the permission dialog names it.
const READS = [
  ["character cards", ["read_character"]],
  ["personas", ["list_personas"]],
  ["lore", ["list_active_lore_entries", "list_lore_entries"]],
  ["documents", ["read_document"]],
  ["fragments", ["list_fragments", "read_fragment"]],
  ["prompt layout", ["list_prompt_blocks", "read_prompt_block"]],
  ["pipeline switches and samplers", ["read_settings"]],
];

/** Which chats *tools* read, and what of them; each entry is HTML. */
function _chatReach(tools, { chats, other_personas: others, search_first: searchFirst, situation }) {
  if (!_any(tools, CHAT_TOOLS)) {
    const shown = situation === DEFAULT_SITUATION ? "the recent messages of this chat" : "the text below";
    return [`It cannot open your chats by itself. It gets only what it is shown first: ${shown}.`];
  }
  const details = [
    ...(tools.includes("read_chat_state") ? ["what the state fragments hold"] : []),
    ...(tools.includes("read_context") ? ["the cast, the worlds and the size"] : []),
  ];
  const messages = _any(tools, MESSAGE_TOOLS);
  const what = messages ? "" : `${_list(details)} of `;
  const lines = [];
  if (chats === "this_chat") {
    const branch = messages ? ": the branch you are on, from the first message to your newest one" : "";
    lines.push(`It reads ${what}the chat it runs in${branch}. It cannot read your other chats.`);
  } else if (chats === "character_chats") {
    lines.push(
      `<b>It reads ${what}every chat with this character</b>, not only the open one: whichever character you are talking to. In a group, it reads every chat with every current member, other groups included.`,
      others
        ? "That includes chats you played as other personas."
        : "Chats you played only as another persona are left out. Older and imported chats do not say which persona was used, so it reads those.",
    );
  } else {
    lines.push(
      `<b>It reads ${what}every chat in your library</b>, whoever it is with and whichever persona you played.`,
    );
  }
  if (messages && details.length) lines.push(`There it also reads ${_list(details)}.`);
  if (searchFirst && tools.includes("search_messages"))
    lines.push(
      "Before it starts, the words of your new message are searched for there, and it is shown what that finds.",
    );
  if (chats !== "this_chat") lines.push("What it finds can turn up in this chat's replies.");
  return lines;
}

/** What *tools* do on the web; each entry is HTML. */
function _webReach(tools) {
  const named = "pages whose address is in its instructions or in your message";
  const opens = tools.includes("read_web_page");
  if (!tools.includes("search_web")) return opens ? [`It opens web ${named}.`] : [];
  const server = S.settings?.searxng_url;
  return [
    `It searches the web through your search server${server ? ` (<b>${esc(_host(server))}</b>)` : ", once you set one"}${opens ? `, and opens pages from the results and ${named}` : ""}.`,
    "<b>Its search words leave this machine, and they can reflect what happens in this chat.</b>",
  ];
}

/** What allowing *f* lets it do, in plain words; each entry is HTML. */
function _reach(f) {
  const settings = _settings(f);
  const { tools } = settings;
  const host = _agentHost();
  const reads = READS.flatMap(([what, names]) => (_any(tools, names) ? [what] : []));
  return [
    ..._chatReach(tools, settings),
    ...(tools.includes("query_library")
      ? [
          "<b>It can search your whole library</b>: chats, characters, personas, worlds and their lore, documents and the phrase bank.",
        ]
      : []),
    ...(reads.length ? [`It can read all of your ${_list(reads)}.`] : []),
    ..._webReach(tools),
    `Everything it is shown or reads goes to the model that runs the Agent${host ? `, now <b>${esc(host)}</b>` : ""}. If you change that model, it goes to the new one.`,
    "It runs by itself before replies, whenever it is switched on, and when you work on it in the Assistant's panel. Its tools only read: they change nothing.",
  ];
}

/** The risk of *tools* together, or "": only a web search carries words out, and only a page can ask for them. */
function _riskHtml(tools) {
  if (!tools.includes("search_web") || tools.every((name) => WEB_TOOLS.includes(name))) return "";
  return `<p class="agentic-risk"><b>It searches the web and also reads from your chats or library.</b> A web page could contain text that tricks the model into putting private text, such as lines from your chats, into a search. Allow this only if you accept that.</p>`;
}

function _toolListHtml(tools) {
  if (!tools.length) return `<p>None. It only thinks about what it is shown.</p>`;
  const names = tools.map((name) => `<span title="${escAttr(name)}">${esc(TOOL_LABELS.get(name) || name)}</span>`);
  return `<p>${names.join(" · ")}</p>`;
}

/**
 * Ask whether *f*, a row as the server returned it, may run. Allowing names the definition shown here, so one that was changed
 * meanwhile is refused. *onChange* gets the row the server answers with, or null when the list has to be read again.
 */
export function showPermissionDialog(f, onChange) {
  const s = _settings(f);
  const changed = f.agentic_grant.state === "changed";
  showModal(
    `<h2>Allow “${esc(f.label)}” to run?</h2>
    <div class="modal-confirm-body agentic-permission">
      ${changed ? `<p class="field-warning">It has changed since you allowed it.</p>` : ""}
      <ul>${_reach(f)
        .map((line) => `<li>${line}</li>`)
        .join("")}</ul>
      ${_riskHtml(s.tools)}
      <div class="inspect-subhead">Its tools</div>
      ${_toolListHtml(s.tools)}
      <div class="inspect-subhead">Its instructions</div>
      <div class="inspect-raw">${esc(f.description)}</div>
      <details${s.situation === DEFAULT_SITUATION ? "" : " open"}><summary><span class="reasoning-summary-arrow">${CHEVRON_RIGHT_ICON}</span>What it is shown first</summary><div class="inspect-raw">${esc(s.situation)}</div></details>
      <p class="field-hint">You are asked again if its instructions, its tools, the chats it may read or what it is shown changes.</p>
    </div>
    <div class="modal-actions">
      <button class="btn" data-wf-action="modal:close">Not now</button>
      <button class="btn btn-accent" id="agentic-allow">Allow</button>
    </div>`,
    // Its first control is far down: focusing that would scroll what it says out of view.
    { focusFirst: false },
  );
  document.getElementById("agentic-allow").addEventListener("click", async (e) => {
    e.currentTarget.disabled = true;
    try {
      const row = await api.put(`/interactive-fragments/${f.id}/grant`, { digest: f.agentic_grant.digest });
      closeModal();
      onChange(row);
      toast(`${f.label} is allowed to run`);
    } catch (error) {
      closeModal();
      onChange(null);
      toast(error.message, true);
    }
  });
}
