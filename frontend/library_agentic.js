// An agentic fragment's part of the fragment form.
import { CHEVRON_RIGHT_ICON } from "./icons.js";
import { S } from "./state.js";
import { esc, escAttr } from "./utils.js";

// Mirrors the backend's AGENTIC_DEFAULTS.
const DEFAULT_SITUATION = "Recent messages:\n{{recent_history}}\n\nThe user's new message:\n{{last_message}}";
const DEFAULTS = {
  run: "before_writer",
  inject: "writer",
  tools: ["chats"],
  changes: false,
  situation: DEFAULT_SITUATION,
  wait_seconds: 10,
  think: false,
};

// Mirrors the backend's AGENTIC_TOOLS, as [name, label, what it does].
const TOOLS = [
  [
    "chats",
    "Chats and messages",
    "Search chat history and read messages and state fragments. Orb first searches chats with the current cast for words from your latest message.",
  ],
  ["characters", "Characters and personas", "Read character cards and personas."],
  ["lore", "Worlds and lore", "Read active lorebook entries or all entries in a world."],
  ["web", "Web", "Search the web and read web pages."],
  ["library", "Library", "Run read-only queries across your library, including chats, and read saved documents."],
];

// Those with something the fragment may propose to change; mirrors the backend's AGENTIC_CHANGE_TOOLS.
const CHANGEABLE = ["characters", "lore"];

const RUNS = [
  ["before_writer", "Before the Writer"],
  ["after_reply", "After the reply"],
];
const INJECTS = [
  ["director", "Director"],
  ["writer", "Writer"],
  ["both", "Both"],
];
const INJECT_HINTS = {
  writer:
    "Adds the answer to the Writer's Scene Guidance. The fragment can run alongside the Director if the Agent endpoint has a free slot.",
  director: "The Director waits for the answer before planning the reply.",
  both: "The Director waits for the answer before planning the reply. The Writer receives it in Scene Guidance.",
};
const INJECT_HINTS_AFTER = {
  writer: "Adds the answer to the Writer's Scene Guidance for the next reply.",
  director: "The Director receives the answer on the next turn.",
  both: "The Director and the Writer's Scene Guidance receive the answer on the next turn.",
};
const SITUATION_MACROS = ["recent_history", "recent_history::10", "last_message", "description", "state"];

// A value from a newer version stays listed, so opening and saving the form cannot replace it.
function _options(choices, value) {
  const known = choices.some(([key]) => key === value);
  return [...choices, ...(known ? [] : [[value, `${value} (unsupported)`]])]
    .map(([key, text]) => `<option value="${escAttr(key)}" ${key === value ? "selected" : ""}>${esc(text)}</option>`)
    .join("");
}

const _settings = (d) => ({ ...DEFAULTS, ...(d.agentic || {}) });
const _el = (id) => document.getElementById(`agentic-${id}`);

// -- The form --

// The checklist of tools. One from a newer version stays listed and checked, so saving the form cannot drop it unseen.
function _toolsHtml(chosen) {
  const unknown = chosen.filter((name) => !TOOLS.some(([known]) => known === name));
  return [...TOOLS, ...unknown.map((name) => [name, `${name} (unsupported)`, ""])]
    .map(
      ([name, label, about]) =>
        `<label class="modal-checkbox-label" title="${escAttr(about)}"><input type="checkbox" value="${escAttr(name)}" ${chosen.includes(name) ? "checked" : ""}> ${esc(label)}</label>`,
    )
    .join("");
}

/** When a fragment runs, which prompts get its answer, and its tools: the part above its instructions. */
export function agenticSettingsHtml(d) {
  const s = _settings(d);
  const problem = d.field_type === "agentic" ? d.agentic_problem : "";
  return `<div id="agentic-settings" style="${d.field_type === "agentic" ? "" : "display:none"}">
    ${problem ? `<div class="field-warning agentic-note">This fragment can't run. ${esc(problem)}</div>` : ""}
    <div class="field-row">
      <div class="field"><label for="agentic-run">Run</label>
        <select id="agentic-run" data-agentic>${_options(RUNS, s.run)}</select></div>
      <div class="field"><label for="agentic-inject" title="Which passes receive the fragment's answer">Inject</label>
        <select id="agentic-inject" data-agentic>${_options(INJECTS, s.inject)}</select></div>
    </div>
    <div class="field-hint agentic-note" id="agentic-inject-hint"></div>
    <div class="field">
      <label>Tools <span class="ifrag-label-hint">(at least one)</span></label>
      <div class="agentic-checks" id="agentic-tools" data-agentic>${_toolsHtml(s.tools)}</div>
    </div>
    <div class="field" id="agentic-changes-row" style="display:none">
      <label class="modal-checkbox-label" title="Propose edits to characters, personas, and lore entries, and propose deleting lore entries. You approve each change."><input type="checkbox" id="agentic-changes" ${s.changes ? "checked" : ""}> Allow changes</label>
    </div>
    <div class="field-hint" id="agentic-web-hint" style="display:none">SearXNG forwards search queries to search engines.</div>
    <div class="field-warning agentic-note" id="agentic-risk" style="display:none">A web page could trick the model into including private information in a search query. To limit that risk, use a separate fragment for web searches.</div>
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
  return `<details class="agentic-advanced" id="agentic-advanced" style="${d.field_type === "agentic" ? "" : "display:none"}">
    <summary><span class="reasoning-summary-arrow">${CHEVRON_RIGHT_ICON}</span>Advanced</summary>
    <div class="field">
      <label for="agentic-situation">Situation <span class="ifrag-label-hint">(context sent to the Agent)</span></label>
      <textarea id="agentic-situation" class="autosize" style="--rows:5" placeholder="${escAttr(DEFAULT_SITUATION)}">${esc(s.situation)}</textarea>
      <div class="decision-macros">${chips}</div>
    </div>
    <div class="field-row agentic-limits">
      <div class="field field-narrow"><label for="agentic-wait">Max wait (s)</label>
        <input id="agentic-wait" type="number" min="2" max="60" step="1" value="${escAttr(s.wait_seconds)}" title="Once Orb needs the answer, it waits up to this many seconds before continuing without it."></div>
      <div class="field agentic-checks">
        <label class="modal-checkbox-label" title="Let the model reason before each step. This can take longer."><input type="checkbox" id="agentic-think" ${s.think ? "checked" : ""}> Think</label>
      </div>
    </div>
    <div id="agentic-gates"></div>
  </details>`;
}

const _checkedTools = () => Array.from(_el("tools").querySelectorAll("input:checked"), (box) => box.value);

/** Whether the open form's fragment runs once the reply is saved. */
export const agenticRunsAfterReply = () => _el("run")?.value === "after_reply";

/** Explain who receives the answer. */
function _paintInjectHint() {
  const inject = _el("inject").value;
  if (agenticRunsAfterReply()) {
    _el("inject-hint").textContent = INJECT_HINTS_AFTER[inject] || "";
    return;
  }
  const limited =
    document.getElementById("interactive-frag-condition").value.trim() ||
    Number(document.getElementById("interactive-frag-cooldown").value) > 0;
  const slow =
    inject === "writer" || limited ? "" : " Use a cooldown or condition gate to run this fragment less often.";
  _el("inject-hint").textContent = `${INJECT_HINTS[inject] || ""}${slow}`;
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
  const tools = _checkedTools();
  const show = (id, shown) => {
    _el(id).style.display = shown ? "" : "none";
  };
  // Only a web search carries words out, and only a page can ask for them.
  const web = tools.includes("web");
  show("web-hint", web);
  show("risk", web && tools.length > 1);
  show("no-server", web && !S.settings?.searxng_url);
  show("changes-row", agenticRunsAfterReply() && tools.some((name) => CHANGEABLE.includes(name)));
  _el("no-server").textContent =
    tools.length === 1
      ? "Orb skips this web-only fragment until you set the SearXNG URL under Assistant → Options."
      : "Web search is unavailable. Set the SearXNG URL under Assistant → Options to enable it.";
  _paintInjectHint();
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
export function readAgenticSettings() {
  return {
    run: _el("run").value,
    inject: _el("inject").value,
    tools: _checkedTools(),
    changes: _el("changes").checked,
    situation: _el("situation").value.trim() || DEFAULT_SITUATION,
    wait_seconds: Number(_el("wait").value || DEFAULTS.wait_seconds),
    think: _el("think").checked,
  };
}
