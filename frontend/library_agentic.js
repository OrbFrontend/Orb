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
  toolset: "this_chat",
  situation: DEFAULT_SITUATION,
  tool_limit: 6,
  wait_seconds: 10,
  think: false,
  other_personas: false,
};
const DEFAULT_INJECT = "writer";

const TOOLSETS = [
  ["this_chat", "This chat"],
  ["character_chats", "This character's chats"],
  ["web", "Web"],
];
const INJECTS = [
  ["director", "Director"],
  ["writer", "Writer"],
  ["both", "Both"],
];
const TOOLSET_HINTS = {
  this_chat: "Searches and reads this chat, including what no longer fits the context.",
  character_chats: "Searches and reads every chat with this character; in a group, with every current member.",
  web: "Searches the web and reads the pages it finds. Its search words leave this machine.",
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

// -- The form --

const GRANT_NOTES = {
  none: "You have not allowed this fragment to run yet, so it is skipped. Saving asks for your permission.",
  changed: "This fragment has changed since you allowed it, so it is skipped. Saving asks for your permission again.",
};

/** What a fragment looks in and who reads its Answer: the part above its task. */
export function agenticSettingsHtml(d) {
  const grant = d.field_type === "agentic" ? d.agentic_grant : null;
  const note = grant?.state === "invalid" ? `This version cannot run it: ${grant.problem}` : GRANT_NOTES[grant?.state];
  return `<div id="agentic-settings" style="${d.field_type === "agentic" ? "" : "display:none"}">
    ${note ? `<div class="field-warning agentic-note">${esc(note)}</div>` : ""}
    <div class="field-row">
      <div class="field"><label>Looks in</label>
        <select id="agentic-toolset" data-agentic>${_options(TOOLSETS, _settings(d).toolset)}</select></div>
      <div class="field"><label>Goes to</label>
        <select id="agentic-inject" data-agentic>${_options(INJECTS, (d.field_type === "agentic" && d.state_inject) || DEFAULT_INJECT)}</select></div>
    </div>
    <div class="field-hint" id="agentic-hint"></div>
    <div class="field-warning agentic-note" id="agentic-no-server" style="display:none">
      No search server is set, so this fragment is skipped. Set a SearXNG URL in the Assistant's options.
    </div>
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
        <input id="agentic-tool-limit" type="number" min="1" max="12" step="1" value="${escAttr(s.tool_limit)}" title="The most searches and reads of one run"></div>
      <div class="field field-narrow"><label for="agentic-wait">Wait at most (s)</label>
        <input id="agentic-wait" type="number" min="2" max="60" step="1" value="${escAttr(s.wait_seconds)}" title="How long the turn waits for it once it has nothing else to do. After that the reply goes on without it."></div>
      <div class="field agentic-checks">
        ${check("think", s.think, "Think", "Let the model reason before each step: slower, and sometimes better")}
        ${check("other-personas", s.other_personas, "Chats as other personas", "Also read chats you played only as another persona")}
      </div>
    </div>
    <div id="agentic-gates"></div>
  </details>`;
}

/** Show the agentic parts for an agentic fragment, and say what its settings do. */
export function syncAgenticControls() {
  const settings = _el("settings");
  const gates = document.getElementById("interactive-frag-gates");
  if (!settings || !gates) return;
  const on = document.getElementById("interactive-frag-type").value === "agentic";
  for (const part of [settings, _el("advanced")]) part.style.display = on ? "" : "none";
  // One condition field serves every type that has a condition.
  if (on) _el("gates").append(gates);
  else document.getElementById("interactive-frag-desc-row").after(gates);
  if (!on) return;
  const toolset = _el("toolset").value;
  _el("other-personas-row").style.display = toolset === "character_chats" ? "" : "none";
  _el("no-server").style.display = toolset === "web" && !S.settings?.searxng_url ? "" : "none";
  const limited =
    document.getElementById("interactive-frag-condition").value.trim() ||
    Number(document.getElementById("interactive-frag-cooldown").value) > 0;
  const order =
    _el("inject").value === "writer"
      ? "It runs beside the Director, which plans without what it finds."
      : `The Director waits for it${limited ? "" : ", which slows down every turn; a condition or a cooldown makes it run less often"}.`;
  _el("hint").textContent = [TOOLSET_HINTS[toolset], order].filter(Boolean).join(" ");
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
  return {
    state_inject: _el("inject").value,
    agentic: {
      toolset: _el("toolset").value,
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

/** What allowing *f* lets it do, in plain words; each entry is HTML. */
function _reach(f) {
  const { toolset, other_personas: others } = _settings(f);
  const host = _agentHost();
  const model = `the model that runs the Agent${host ? `, now <b>${esc(host)}</b>` : ""}. If you change that model, it goes to the new one`;
  const shared = "It runs by itself before replies, whenever it is switched on. It can only read: it changes nothing.";
  if (toolset === "web") {
    const server = S.settings?.searxng_url;
    return [
      `It searches the web ${server ? `through your search server (<b>${esc(_host(server))}</b>)` : "through your search server, once you set one,"} and opens pages from the results.`,
      "<b>Its search words leave this machine, and they can reflect what happens in this chat.</b>",
      `The recent messages of this chat and the pages it opens go to ${model}.`,
      "It cannot read your other chats.",
      shared,
    ];
  }
  if (toolset === "character_chats") {
    return [
      "<b>It reads every chat with this character</b>, not only the open one: whichever character you are talking to. In a group, it reads every chat with every current member, other groups included.",
      others
        ? "That includes chats you played as other personas."
        : "Chats you played only as another persona are left out. Older and imported chats do not say which persona was used, so it reads those.",
      `What it reads goes to ${model}.`,
      "What it finds can turn up in this chat's replies.",
      shared,
    ];
  }
  return [
    "It reads the chat it runs in: the branch you are on, from the first message to your newest one. It cannot read your other chats.",
    `What it reads goes to ${model}.`,
    shared,
  ];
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
      <div class="inspect-subhead">Its task</div>
      <div class="inspect-raw">${esc(f.description)}</div>
      <details${s.situation === DEFAULT_SITUATION ? "" : " open"}><summary><span class="reasoning-summary-arrow">${CHEVRON_RIGHT_ICON}</span>What it is shown first</summary><div class="inspect-raw">${esc(s.situation)}</div></details>
      <p class="field-hint">You are asked again if the task, what it looks in or what it is shown changes.</p>
    </div>
    <div class="modal-actions">
      <button class="btn" data-wf-action="modal:close">Not now</button>
      <button class="btn btn-accent" id="agentic-allow">Allow</button>
    </div>`,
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
