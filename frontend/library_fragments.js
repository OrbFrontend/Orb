import { registerActions } from "./actions.js";
import { api } from "./api.js";
import { decisionConfig, loadDecisionConfig } from "./decisions.js";
import { initDragReorder } from "./drag_reorder.js";
import { GRIP_ICON } from "./icons.js";
import {
  agenticAdvancedHtml,
  agenticSettingsHtml,
  needsPermission,
  openAgenticAdvanced,
  readAgenticFields,
  showPermissionDialog,
  syncAgenticControls,
} from "./library_agentic.js";
import {
  applyDecisionProblems,
  decisionDraftProblems,
  decisionSectionHtml,
  fitDecisionTextareas,
  initDecisionDraft,
  readDecisionFields,
  repaintDecisionSection,
} from "./library_decisions.js";
import { closeModal, closeSubModal, confirmDelete, showModal, showSubModal } from "./modal.js";
import { notify, S, subscribe, upgradeLegacyFragment } from "./state.js";
import { refreshState, updateStateTab } from "./state_panel.js";
import { $, boolFlag, esc, escAttr, toast } from "./utils.js";
import { validate } from "./validate.js";

const _dragAndDropContainers = new WeakSet();

export async function loadMoodFragments() {
  try {
    S.moodFragments = await api.get("/fragments");
    renderMoodFragments();
  } catch (error) {
    console.error("Failed to load mood fragments:", error);
    throw error;
  }
}

export function renderMoodFragments() {
  const cardHtml = _cardMoodSidepanelHtml();
  const addBtn = `<button class="btn btn-block btn-sm" data-wf-action="fragments:addMood" style="margin-top:6px">+ Add Mood Fragment</button>`;
  if ((!S.moodFragments || S.moodFragments.length === 0) && !cardHtml) {
    $("frag-list").innerHTML =
      `<div style="color:var(--text-muted);font-size:var(--fs-sm);padding:4px 0;">No mood fragments</div>${addBtn}`;
    return;
  }

  const html = (S.moodFragments || [])
    .map((f) => {
      const enabled = boolFlag(f.enabled);
      const toggleId = `frag-toggle-${f.id}`;
      return `
    <div class="fragment-item" style="cursor:pointer" title="${escAttr(f.description)}" data-wf-action="fragments:openMood" data-frag-id="${escAttr(f.id)}">
      <div style="flex:1; min-width:0;">
        <span class="frag-label">${esc(f.label)}</span>
      </div>
      <div class="frag-toggle-wrapper">
        <label class="tog" for="${toggleId}">
          <input type="checkbox" id="${toggleId}" ${enabled ? "checked" : ""}
                 data-wf-action="fragments:toggleMood" data-wf-on="change" data-frag-id="${escAttr(f.id)}">
          <span class="tog-slider"></span>
        </label>
      </div>
    </div>`;
    })
    .join("");

  $("frag-list").innerHTML = html + addBtn + cardHtml;
}

function _moodFragFormHtml(d, lockId) {
  return `<div class="align-controls">
    <div class="field-row">
      <div class="field"><label>ID <span style="font-size:var(--fs-xs);color:var(--text-muted)">(For tool-calling)</span></label>
        <input id="frag-id" value="${escAttr(d.id)}" ${lockId ? "disabled" : ""} placeholder="terse"></div>
      <div class="field"><label>Label <span style="font-size:var(--fs-xs);color:var(--text-muted)">(For display only)</span></label>
        <input id="frag-label" value="${escAttr(d.label)}" placeholder="Terse"></div>
    </div>
    <div class="field"><label>Description <span style="font-size:var(--fs-xs);color:var(--text-muted)">(tells the Director when to activate)</span></label>
      <input id="frag-desc" value="${escAttr(d.description)}" placeholder="The scene is finalizing and deserves a spontaneous haiku."></div>
    <div class="field"><label>Prompt Text <span style="font-size:var(--fs-xs);color:var(--text-muted)">(injected into the writer context when this mood is active)</span></label>
      <textarea id="frag-text" class="autosize" style="--rows:4" placeholder="Write the reply like a haiku, strictly following haiku format (5-7-5).">${esc(d.prompt_text)}</textarea></div>
    <div class="field">
      <label>Negative Prompt <span style="font-size:var(--fs-xs);color:var(--text-muted)">(injected if this fragment is removed next turn)</span></label>
      <textarea id="frag-neg" class="autosize" style="--rows:3" placeholder="Stop writing like it's a haiku.">${esc(d.negative_prompt || "")}</textarea>
    </div>
    <div class="field-row">
      <div class="field"><label>Cooldown (turns)</label>
        <input id="frag-cooldown" type="number" min="0" step="1" value="${escAttr(d.cooldown_turns || 0)}"></div>
    </div>
  </div>`;
}

function _readMoodFragForm() {
  return {
    id: $("frag-id").value.trim(),
    label: $("frag-label").value.trim(),
    description: $("frag-desc").value.trim(),
    prompt_text: $("frag-text").value.trim(),
    negative_prompt: $("frag-neg").value.trim(),
    cooldown_turns: parseInt($("frag-cooldown").value, 10) || 0,
  };
}

function showMoodFragmentModal(fragId = null) {
  const f = fragId ? S.moodFragments.find((x) => x.id === fragId) : null;
  const isEdit = !!f;
  const d = f || { id: "", label: "", description: "", prompt_text: "", negative_prompt: "", cooldown_turns: 0 };

  showModal(
    `
    <h2>${isEdit ? "Edit Mood Fragment" : "New Mood Fragment"}</h2>
    ${_moodFragFormHtml(d, false)}
    <div class="modal-actions">
      ${isEdit ? `<button class="btn btn-danger" data-wf-action="fragments:deleteMood" data-frag-id="${escAttr(d.id)}">Delete</button>` : ""}
      <button class="btn" data-wf-action="modal:close">Cancel</button>
      <button class="btn btn-accent" data-wf-action="fragments:saveMood" data-frag-id="${escAttr(d.id)}">${isEdit ? "Save" : "Create"}</button>
    </div>`,
    { focusFirst: !isEdit },
  );
}

async function saveMoodFragment(editId) {
  const d = _readMoodFragForm();
  const validation = validate.validateMoodFragment(d);
  if (!validation.valid) {
    toast(validation.error, true);
    return;
  }
  try {
    if (editId) await api.put(`/fragments/${editId}`, d);
    else await api.post("/fragments", d);
    closeModal();
    await loadMoodFragments();
    toast("Mood fragment saved");
  } catch (e) {
    toast(e.message, true);
  }
}

async function deleteMoodFragment(id) {
  const label = S.moodFragments.find((f) => f.id === id)?.label;
  confirmDelete(
    "Mood Fragment",
    `Delete ${label ? `"${esc(label)}"` : "this mood fragment"}? This cannot be undone.`,
    async () => {
      try {
        await api.del(`/fragments/${id}`);
        await loadMoodFragments();
        toast("Mood fragment deleted");
      } catch (e) {
        toast(e.message, true);
      }
    },
  );
}

async function toggleMoodFragmentEnabled(id, newEnabled) {
  try {
    await api.put(`/fragments/${id}`, { enabled: newEnabled });
    const frag = S.moodFragments.find((f) => f.id === id);
    if (frag) frag.enabled = newEnabled;
    renderMoodFragments();
    toast(newEnabled ? "Mood fragment enabled" : "Mood fragment disabled");
  } catch (e) {
    toast(e.message, true);
  }
}

// Group interactive fragments by stage: Judge & Director, State, and Editor.
const EDITOR_LANE_FIELD_TYPES = new Set(["feedback", "recast", "rewrite"]);
// Editor edits of the reply, which a Judge question can gate.
const GATED_FIELD_TYPES = new Set(["recast", "rewrite"]);
// Mirrors backend STRICT_MAX_RETRIES.
const STRICT_MAX_RETRIES = 3;

const INTERACTIVE_LANES = [
  {
    id: "director",
    label: "Judge & Director",
    hint: "Runs top to bottom: the Director directs the scene the writer works from, and a decision asks the Judge at its place",
  },
  {
    id: "state",
    label: "State",
    hint: "Kept across turns; updated by the Agent or by you in the Inspector's State tab",
  },
  { id: "editor", label: "Editor", hint: "Acts on the reply after it is written" },
];

// In the Director's lane for their order, but never fields it fills; mirrors backend is_director_fragment.
const BESIDE_DIRECTOR_TYPES = new Set(["decision", "agentic"]);
const _isDirectorFragment = (f) => _interactiveLane(f) === "director" && !BESIDE_DIRECTOR_TYPES.has(f.field_type);
const CARD_AGENTIC_SKIP = "Skipped: Orb does not run agentic fragments that come with a character";

function _interactiveLane(f) {
  if (f.field_type === "state") return "state";
  return EDITOR_LANE_FIELD_TYPES.has(f.field_type) ? "editor" : "director";
}

export async function loadInteractiveFragments() {
  try {
    // Load config before opening the editor so its controls are ready to render.
    loadDecisionConfig();
    S.interactiveFragments = await api.get("/interactive-fragments");
    renderInteractiveFragments();
    refreshState();
  } catch (error) {
    console.error("Failed to load interactive fragments:", error);
    throw error;
  }
}

// The Pre-Writer and Post-Writer Fragments switches gate the fragments on their side of the Writer, which the fragment list notes.
subscribe(
  "settings",
  (patch) =>
    ("enable_agent" in patch || "enabled_tools" in patch || "editor_reply_edits_enabled" in patch) &&
    renderInteractiveFragments(),
);

function _bySortOrder(fragments) {
  return [...fragments].sort((a, b) => {
    const orderA = a.sort_order || 0;
    const orderB = b.sort_order || 0;
    if (orderA !== orderB) return orderA - orderB;
    // Code-unit order, as the server breaks the same tie.
    return a.id < b.id ? -1 : a.id > b.id ? 1 : 0;
  });
}

export function renderInteractiveFragments() {
  updateStateTab();
  notify("interactive-fragments");
  const el = document.getElementById("interactive-frag-list");
  if (!el) return;
  const cardHtml = _cardInteractiveSidepanelHtml();
  const addBtn = `<button class="btn btn-block btn-sm" data-wf-action="fragments:addInteractive" style="margin-top:6px">+ Add Interactive Fragment</button>`;
  if ((!S.interactiveFragments || S.interactiveFragments.length === 0) && !cardHtml) {
    el.innerHTML = `<div style="color:var(--text-muted);font-size:var(--fs-sm);padding:4px 0;">No interactive fragments</div>${addBtn}`;
    return;
  }

  const sorted = _bySortOrder(S.interactiveFragments || []);

  const lanes = INTERACTIVE_LANES.map((lane) => ({
    ...lane,
    items: sorted.filter((f) => _interactiveLane(f) === lane.id),
  })).filter((lane) => lane.items.length);
  // Only one lane in play needs no grouping at all: the section header already
  // accounts for it, and tinting every row would be decoration without a point.
  const grouped = lanes.length > 1;

  const skips = _positionSkips(sorted);
  const html = lanes
    .map((lane) => {
      const rows = lane.items.map((f) => _interactiveFragmentRowHtml(f, skips.get(f.id))).join("");
      if (!grouped) return rows;
      // One band behind the whole lane, rather than a tint per row: the rows
      // keep the same shape and spacing they have under Mood Fragments.
      return `<div class="frag-lane frag-lane-${lane.id}">
      <div class="frag-lane-heading" title="${escAttr(lane.hint)}">${esc(lane.label)}</div>${rows}
    </div>`;
    })
    .join("");

  el.innerHTML = html + addBtn + cardHtml;
  setupDragAndDrop(el);
}

const SCENE_GUIDANCE_MACRO = /\{\{\s*scene_guidance\s*\}\}/i;

/**
 * Why each enabled decision's place in *rows* makes the Judge skip it, by id. Ahead of every Director fragment the plan does
 * not exist yet; after the last one the Director has already run. *enabled* reads a row's switch.
 */
function _positionSkips(rows, enabled = (f) => boolFlag(f.enabled)) {
  const live = rows.filter((f) => enabled(f) && _interactiveLane(f) === "director");
  const directors = live.flatMap((f, i) => (_isDirectorFragment(f) ? [i] : []));
  const skips = new Map();
  live.forEach((f, i) => {
    if (f.field_type !== "decision") return;
    if ((!directors.length || i < directors[0]) && SCENE_GUIDANCE_MACRO.test(f.decision_state_template || "")) {
      skips.set(f.id, "Skipped: its Situation reads {{scene_guidance}}, but it runs before any Director fragment");
    } else if (directors.length && i > directors.at(-1) && f.decision_inject === "director") {
      skips.set(f.id, "Skipped: it injects into the Director, but it runs after the last Director fragment");
    }
  });
  return skips;
}

/** What an agentic fragment that is switched on still needs before it runs: the user's permission, or a fix. */
function _permissionHtml(f) {
  if (f.field_type !== "agentic" || !boolFlag(f.enabled)) return "";
  if (f.agentic_grant?.state === "invalid")
    return _skipBadge(`Skipped: this version cannot run it: ${f.agentic_grant.problem}`);
  return needsPermission(f)
    ? ` <button type="button" class="btn btn-xs frag-allow" data-wf-action="fragments:allow" data-frag-id="${escAttr(f.id)}" title="Skipped until you allow it to run">Allow…</button>`
    : "";
}

function _skipBadge(skip) {
  return skip ? ` <span class="frag-type-badge frag-skip-badge" title="${escAttr(skip)}">!</span>` : "";
}

/** Move the skip marks to where a reorder left the decisions, keeping the rows (and a keyboard reorder's focus) in place. */
function _repaintSkipMarks(container, skips = _positionSkips(_bySortOrder(S.interactiveFragments || []))) {
  for (const item of container.querySelectorAll(".fragment-item[data-id]")) {
    item.querySelector(".frag-skip-badge")?.remove();
    item
      .querySelector(".frag-label")
      ?.parentElement?.insertAdjacentHTML("beforeend", _skipBadge(skips.get(item.dataset.id)));
  }
}

function _interactiveFragmentRowHtml(f, skip = "") {
  const enabled = boolFlag(f.enabled);
  const toggleId = `interactive-frag-toggle-${f.id}`;
  const userBadge = _interactiveTypeBadge(f) + _skipBadge(skip);
  const { disabled: featureDisabled, title: itemTitle } = _featureGate(f);
  return `
    <div class="fragment-item${featureDisabled ? " frag-feature-disabled" : ""}" data-id="${escAttr(f.id)}" title="${escAttr(itemTitle)}" data-wf-action="fragments:openInteractive" data-frag-id="${escAttr(f.id)}">
      <button type="button" class="frag-drag-handle" title="Drag, or use the arrow keys, to reorder" aria-label="Reorder ${escAttr(f.label)}">${GRIP_ICON}</button>
      <div style="flex:1; min-width:0;">
        <span class="frag-label">${esc(f.label)}</span>${userBadge}${_permissionHtml(f)}
      </div>
      <div class="frag-toggle-wrapper">
        <label class="tog" for="${toggleId}">
          <input type="checkbox" id="${toggleId}" ${enabled ? "checked" : ""}
                 data-wf-action="fragments:toggleInteractive" data-wf-on="change" data-frag-id="${escAttr(f.id)}">
          <span class="tog-slider"></span>
        </label>
      </div>
    </div>`;
}

function setupDragAndDrop(container) {
  if (_dragAndDropContainers.has(container)) return;
  _dragAndDropContainers.add(container);
  initDragReorder(container, {
    itemSelector: ".fragment-item",
    handleSelector: ".frag-drag-handle",
    itemContainer: (item, root) => item.closest(".frag-lane") || root,
    onReorder: updateFragmentOrder,
  });
}

function updateFragmentOrder(container) {
  const ids = Array.from(container.querySelectorAll(".fragment-item"), (item) => item.dataset.id);
  api
    .put("/interactive-fragments/reorder", { ids })
    .then(({ sort_orders }) => {
      for (const frag of S.interactiveFragments) {
        if (frag.id in sort_orders) frag.sort_order = sort_orders[frag.id];
      }
      _repaintSkipMarks(container);
      toast("Interactive fragments reordered");
    })
    .catch((e) => {
      console.error("Reorder failed", e);
      toast("Failed to save order", true);
      renderInteractiveFragments();
    });
}

const INTERACTIVE_FRAGMENT_EXAMPLES = {
  string: {
    id: "e.g. pacing",
    label: "e.g. Pacing",
    injection_label: "e.g. Pacing",
    description: "Set the pace of the narration, e.g. 'slow', 'fast', 'time-skip'",
    inj_hint: "sent to the writer",
    desc_hint: "tells the Director what this is about",
  },
  array: {
    id: "e.g. plot_threads",
    label: "e.g. Plot Threads",
    injection_label: "e.g. Active Threads",
    description: "List the active plot threads, e.g. 'unresolved rivalry', 'looming deadline'",
    inj_hint: "sent to the writer",
    desc_hint: "tells the Director what this is about",
  },
  state: {
    id: "e.g. trust",
    label: "e.g. Trust",
    injection_label: "e.g. Trust",
    description:
      "How far the character trusts the user now, and what earned or cost it, e.g. 'wary: the user lied about the key'",
    inj_hint: "state block heading",
    desc_hint: "tells the Agent what to record",
  },
  feedback: {
    id: "e.g. next_actions",
    label: "e.g. Next Actions",
    injection_label: "e.g. What you could do next",
    description:
      "A short out-of-character note shown to you after each reply, e.g. 'suggest what the player could do or say next'",
    inj_hint: "shown to you",
    desc_hint: "tells the Editor what this is about",
  },
  decision: {
    id: "e.g. outcome",
    label: "e.g. Outcome",
    injection_label: "e.g. Outcome",
    inj_hint: "for Director & Writer",
  },
  agentic: {
    id: "e.g. long_memory",
    label: "e.g. Long Memory",
    injection_label: "e.g. From earlier chats",
    description:
      "What to do before each reply, what to hand over, and when to hand over nothing, e.g. 'Find what earlier chats say about the people and places the new message names. Hand over the facts that matter now, in two sentences. Hand over nothing when it names none.'",
    inj_hint: "heading of what it hands over",
    desc_hint: "what to do before each reply, what to hand over, and when to hand over nothing",
  },
  recast: {
    id: "e.g. tighten_dialogue",
    label: "e.g. Tighten Dialogue",
    injection_label: "e.g. Tighten Dialogue",
    description:
      "Rewrite spoken dialogue to be shorter and more natural. Preserve meaning and characterization; do not change narration.",
    inj_hint: "sent to the Editor",
    desc_hint: "editing instruction for the Editor",
  },
  rewrite: {
    id: "e.g. trim",
    label: "e.g. Trim",
    injection_label: "e.g. Trim",
    description:
      "Combine wordy phrases into fewer, more impactful words, and drop filler and loose beats that add nothing to the scene.",
    inj_hint: "sent to the Editor",
    desc_hint: "rewriting instruction for the Editor",
  },
};

// What saving the open fragment as another type clears, by its stored type.
const TYPE_CHANGE_CLEARS = {
  decision: "the question, its outcomes and its guidance",
  agentic: "its tools, the chats it may read, its Advanced settings and its permission",
};
let _editingStoredType = "";

function _openDecisionDraft(fragment) {
  _editingStoredType = fragment.id ? fragment.field_type : "";
  initDecisionDraft(fragment);
  loadDecisionConfig().then((config) => {
    repaintDecisionSection(config);
    _repaintGateNote();
  });
}

// Only a loaded config saying so counts: loading or a failed fetch is unknown.
function _judgeKnownUnconfigured() {
  return decisionConfig()?.configured === false;
}

function _repaintGateNote() {
  const note = document.getElementById("interactive-frag-gate-note");
  if (note) note.style.display = _judgeKnownUnconfigured() ? "" : "none";
  _repaintGateSummary();
}

// What the condition means, from the server's check: null until a new form's first answer, "" when it could not say.
let _conditionMeaning = null;

/** The gates as they are set, said as what will happen: when the fragment runs and when a
 * strict fragment edits again. Mirrors the backend's gate order and retry rules. */
function _gateSummary({ every, gated, condition, meaning, question, judgeReady, strictCondition, strictJudge }) {
  const holds = meaning || "the condition holds";
  const judge = gated && !!question && judgeReady;
  const reJudge = judge && strictJudge;
  let when = `Runs on every ${every}`;
  if (condition && judge) when = `Runs when ${holds} and then the Judge says yes`;
  else if (condition) when = `Runs when ${holds}`;
  else if (judge) when = "Runs when the Judge says yes";
  if (gated && ((condition && strictCondition) || reJudge)) {
    const stop = condition && reJudge ? "either gate fails" : reJudge ? "the Judge says no" : "the condition fails";
    when += `, and keeps editing until ${stop}`;
  }
  return `${when}.`;
}

function _repaintGateSummary() {
  const el = document.getElementById("interactive-frag-gates-summary");
  if (!el) return;
  const value = (id) => document.getElementById(id)?.value.trim() || "";
  const checked = (id) => !!document.getElementById(id)?.checked;
  const condition = value("interactive-frag-condition");
  const problem = document.getElementById("interactive-frag-condition-error")?.style.display !== "none";
  // An unchecked or broken condition has nothing to say yet; its error says the rest.
  if (condition && (_conditionMeaning === null || problem)) {
    el.style.display = "none";
    return;
  }
  const fieldType = value("interactive-frag-type");
  el.textContent = _gateSummary({
    every: fieldType === "agentic" ? "turn" : "reply",
    gated: GATED_FIELD_TYPES.has(fieldType),
    condition,
    meaning: _conditionMeaning,
    question: value("interactive-frag-gate"),
    judgeReady: !_judgeKnownUnconfigured(),
    strictCondition: checked("interactive-frag-condition-strict"),
    strictJudge: checked("interactive-frag-gate-strict"),
  });
  el.style.display = "";
}

document.addEventListener("change", (e) => {
  if (e.target.closest?.("#interactive-frag-gates")) _repaintGateSummary();
});

// History only matters once there is a question to ask.
function _syncGateHistory() {
  const asked = !!document.getElementById("interactive-frag-gate")?.value.trim();
  const history = document.getElementById("interactive-frag-gate-history");
  if (history) history.style.display = asked ? "" : "none";
  _syncStrict("interactive-frag-gate-strict", "interactive-frag-gate");
  _repaintGateSummary();
}

document.addEventListener("input", (e) => {
  if (e.target.closest?.("[data-gate-question]")) _syncGateHistory();
});

const CONDITION_GUIDE = "https://orbfrontend.github.io/Orb/features/fragment-conditions/";
const CONDITION_TYPE_PROBLEM = "Condition must be text.";

// The Strict box in a gate card's head; *gated* says whether the fragment's type can edit again at all. An empty gate
// has nothing to be strict about, so its box starts unchecked and stays disabled until the gate has text.
function _strictToggleHtml(id, checked, gate, gated, set) {
  return `<label class="modal-checkbox-label ifrag-strict" id="${id}-wrap" style="${gated ? "" : "display:none"}"
      title="After each edit, check the ${gate} again, and edit again while it still triggers (up to ${STRICT_MAX_RETRIES} retries).">
      <input type="checkbox" id="${id}" ${checked && set ? "checked" : ""} ${set ? "" : "disabled"}> Strict</label>`;
}

function _syncStrict(boxId, inputId) {
  const box = document.getElementById(boxId);
  if (box) box.disabled = !document.getElementById(inputId)?.value.trim();
}

// An agentic fragment runs before the reply, so its condition reads the user's message.
const _conditionExample = (fieldType) => (fieldType === "agentic" ? "user(0).words > 5" : "ai(0).words > 240");

function _conditionRowHtml(d) {
  const malformed = Object.hasOwn(d, "gate_script") && typeof d.gate_script !== "string";
  const script = malformed ? JSON.stringify(d.gate_script) : d.gate_script || "";
  return `<div class="ifrag-gate" id="interactive-frag-condition-row">
      <div class="ifrag-gate-head">
        <label for="interactive-frag-condition">Condition gate <a href="${CONDITION_GUIDE}" target="_blank" rel="noopener noreferrer" class="ifrag-gate-link">syntax guide</a></label>
        ${_strictToggleHtml("interactive-frag-condition-strict", d.gate_script_strict, "condition", GATED_FIELD_TYPES.has(d.field_type), !!script.trim())}
      </div>
      <div class="cb-root"><input id="interactive-frag-condition" data-condition-script ${malformed ? "data-malformed-condition" : ""} type="text" spellcheck="false" autocomplete="off" placeholder="${_conditionExample(d.field_type)}" value="${escAttr(script)}">
        <div class="cb-dropdown" id="interactive-frag-condition-suggest" hidden><div class="cb-list"></div></div></div>
      <div class="field-warning" id="interactive-frag-condition-error" style="display:none"></div>
    </div>`;
}

function _setConditionProblem(problem, meaning = "") {
  const el = document.getElementById("interactive-frag-condition-error");
  if (!el) return;
  el.textContent = problem;
  el.style.display = problem ? "" : "none";
  _conditionMeaning = meaning;
  _repaintGateSummary();
}

// Live check: the server's own validator, so the form and the save agree. A newer keystroke drops an older answer.
let _conditionCheckTimer = null;
let _conditionCheckSeq = 0;

async function _conditionCheck(input, script) {
  if (input.hasAttribute("data-malformed-condition")) return { problem: CONDITION_TYPE_PROBLEM, meaning: "" };
  if (!script) return { problem: "", meaning: "" };
  // An agentic fragment runs before there is a reply to read.
  const before_reply = document.getElementById("interactive-frag-type")?.value === "agentic";
  const { problem, meaning } = await api.post("/interactive-fragments/condition-check", { script, before_reply });
  return { problem: problem || "", meaning: meaning || "" };
}

function _checkConditionSoon(input) {
  _syncStrict("interactive-frag-condition-strict", input.id);
  clearTimeout(_conditionCheckTimer);
  const seq = ++_conditionCheckSeq;
  const script = input.value.trim();
  if (!script || input.hasAttribute("data-malformed-condition")) {
    _setConditionProblem(input.hasAttribute("data-malformed-condition") ? CONDITION_TYPE_PROBLEM : "");
    return;
  }
  _conditionCheckTimer = setTimeout(async () => {
    try {
      const { problem, meaning } = await _conditionCheck(input, script);
      if (seq === _conditionCheckSeq && input.isConnected) _setConditionProblem(problem, meaning);
    } catch (_e) {
      // Unreachable server: the save still checks it. The meaning was of an older script, so the summary says less.
      if (seq === _conditionCheckSeq) _setConditionProblem("", "");
    }
  }, 300);
}

// Autocomplete over the names the server's parser accepts, fetched once.
let _conditionVocab = null;
let _conditionSuggest = { items: [], active: 0, start: 0, end: 0 };

function _loadConditionVocab() {
  _conditionVocab ||= api.get("/interactive-fragments/condition-vocabulary").catch(() => {
    _conditionVocab = null;
    return null;
  });
  return _conditionVocab;
}

function _insideQuotes(text) {
  let open = "";
  for (let i = 0; i < text.length; i++) {
    const c = text[i];
    if (open) {
      if (c === "\\") i++;
      else if (c === open) open = "";
    } else if (c === '"' || c === "'") open = c;
  }
  return !!open;
}

/** What the word at the caret could become, or null inside quotes or away from a name. */
function _conditionCompletions(vocab, value, caret) {
  const before = value.slice(0, caret);
  if (_insideQuotes(before)) return null;
  // A read names its messages, as ai(0). or user(1, 3). do, then may split them (each_paragraph.) and narrow them
  // (dialogue.), in that order, before what it measures.
  const m = /(?:([A-Za-z_]\w*)\([\d\s,]*\)\.(?:([A-Za-z_]\w*)\.)?(?:([A-Za-z_]\w*)\.)?)?([A-Za-z_]\w*)?$/.exec(before);
  if (!m || /[\w.)]/.test(before[m.index - 1] || "")) return null;
  const [, speaker, first, second, partial = ""] = m;
  const units = vocab.units;
  // first_words(3) and last_words(3) take a number of words, the other functions text.
  const measures = [
    ...vocab.metrics.map((n) => [n, "metric"]),
    ...vocab.functions.map((n) => [n, "function", vocab.word_functions.includes(n) ? "()" : '("")']),
  ];
  let pool;
  if (speaker) {
    if (!vocab.speakers.includes(speaker)) return null;
    const unit = units.includes(first) ? first : "";
    const part = vocab.parts.includes(second) ? second : !unit && vocab.parts.includes(first) ? first : "";
    if (first && !unit && !part) return null;
    if (second && !(unit && part)) return null;
    if (part) pool = measures;
    else if (unit) pool = [...vocab.parts.map((n) => [n, "part"]), ...measures];
    else pool = [...units.map((n) => [n, "unit"]), ...vocab.parts.map((n) => [n, "part"]), ...measures];
  } else {
    if (!partial) return null;
    pool = [
      ...vocab.speakers.map((n) => [n, "speaker"]),
      ...vocab.aggregates.map((n) => [n, "aggregate"]),
      ...vocab.chat.map((n) => [n, "metric"]),
      ...["and", "or", "not", "in"].map((n) => [n, "keyword"]),
    ];
  }
  const lower = partial.toLowerCase();
  const items = pool.filter(([n]) => n.startsWith(lower)).map(([name, kind, call]) => ({ name, kind, call }));
  const suffix = /^\w*/.exec(value.slice(caret))[0];
  // A finished name needs no list, unless typing on would add to it.
  if (
    items.length === 1 &&
    items[0].name === partial + suffix &&
    !["function", "speaker", "aggregate", "unit", "part"].includes(items[0].kind)
  )
    return null;
  return items.length ? { start: caret - partial.length, end: caret + suffix.length, items } : null;
}

function _hideConditionSuggest() {
  const box = document.getElementById("interactive-frag-condition-suggest");
  if (box) box.hidden = true;
  _conditionSuggest.items = [];
}

function _renderConditionSuggest() {
  const box = document.getElementById("interactive-frag-condition-suggest");
  if (!box) return;
  const { items, active } = _conditionSuggest;
  box.querySelector(".cb-list").innerHTML = items
    .map(
      (it, i) =>
        `<div class="cb-option${i === active ? " active" : ""}" data-condition-pick="${i}"><span class="cb-option-text">${esc(it.name)}</span><span style="color:var(--text-muted);font-size:var(--fs-xs)">${esc(it.kind)}</span></div>`,
    )
    .join("");
  box.hidden = !items.length;
  box.querySelector(".cb-option.active")?.scrollIntoView({ block: "nearest" });
}

async function _suggestCondition(input) {
  const vocab = await _loadConditionVocab();
  if (!vocab || document.activeElement !== input) return _hideConditionSuggest();
  const found = _conditionCompletions(vocab, input.value, input.selectionStart ?? input.value.length);
  if (!found) return _hideConditionSuggest();
  _conditionSuggest = { ...found, active: 0 };
  _renderConditionSuggest();
}

function _acceptConditionSuggest(input, index) {
  const it = _conditionSuggest.items[index];
  if (!it) return;
  const { start, end } = _conditionSuggest;
  const rest = input.value.slice(end);
  let insert = it.name;
  let pos = start + insert.length;
  if (it.kind === "function") {
    const call = /^\s*\(/.exec(rest);
    if (call) pos += call[0].length;
    else {
      insert += it.call;
      pos += it.call.length / 2; // Between the quotes, or the parentheses.
    }
  } else if (it.kind === "speaker" || it.kind === "aggregate") {
    // The depth or the list comes next, as in ai(0) or any(ai(0)...); typing ai( and ")." brings the list back.
    if (!rest.startsWith("(")) insert += "(";
    pos++;
  } else if (it.kind === "part" || it.kind === "unit") {
    if (!rest.startsWith(".")) insert += ".";
    pos++;
  }
  input.value = input.value.slice(0, start) + insert + rest;
  input.removeAttribute("data-malformed-condition");
  input.setSelectionRange(pos, pos);
  _hideConditionSuggest();
  _checkConditionSoon(input);
  if (it.kind === "part" || it.kind === "unit") _suggestCondition(input);
}

document.addEventListener("input", (e) => {
  if (!e.target.matches?.("[data-condition-script]")) return;
  e.target.removeAttribute("data-malformed-condition");
  _checkConditionSoon(e.target);
  _suggestCondition(e.target);
});

document.addEventListener("focusout", (e) => {
  if (e.target.matches?.("[data-condition-script]")) _hideConditionSuggest();
});

// Capture phase, so an open list takes Enter, Tab and Escape before the modal does.
document.addEventListener(
  "keydown",
  (e) => {
    if (!e.target.matches?.("[data-condition-script]") || !_conditionSuggest.items.length) return;
    const n = _conditionSuggest.items.length;
    if (e.key === "ArrowDown" || e.key === "ArrowUp") {
      _conditionSuggest.active = (_conditionSuggest.active + (e.key === "ArrowDown" ? 1 : n - 1)) % n;
      _renderConditionSuggest();
    } else if (e.key === "Enter" || e.key === "Tab") {
      _acceptConditionSuggest(e.target, _conditionSuggest.active);
    } else if (e.key === "Escape") {
      _hideConditionSuggest();
    } else {
      return;
    }
    e.preventDefault();
    e.stopPropagation();
  },
  true,
);

// mousedown, not click: the input keeps focus, so the list is still there to pick from.
document.addEventListener("mousedown", (e) => {
  const opt = e.target.closest?.("[data-condition-pick]");
  if (!opt) return;
  e.preventDefault();
  const input = document.getElementById("interactive-frag-condition");
  if (input) _acceptConditionSuggest(input, Number(opt.dataset.conditionPick));
});

function _gateRowHtml(d) {
  const hidden = (d.gate_question || "").trim() ? "" : "display:none";
  return `<div class="ifrag-gate" id="interactive-frag-gate-row" style="${GATED_FIELD_TYPES.has(d.field_type) ? "" : "display:none"}">
      <div class="ifrag-gate-head">
        <label for="interactive-frag-gate">Judge gate <span class="ifrag-gate-sub">(yes/no question)</span></label>
        <span class="ifrag-gate-history" id="interactive-frag-gate-history" style="${hidden}" title="Previous replies to send to the Judge">
          <label for="interactive-frag-gate-replies">History</label>
          <input id="interactive-frag-gate-replies" type="number" min="0" max="10" step="1" value="${escAttr(d.gate_replies || 0)}"></span>
        ${_strictToggleHtml("interactive-frag-gate-strict", d.gate_question_strict, "Judge gate", true, !!(d.gate_question || "").trim())}
      </div>
      <textarea id="interactive-frag-gate" class="autosize" style="--rows:2" data-gate-question placeholder="Does the reply control the user's character ({{user}})?">${esc(d.gate_question || "")}</textarea>
      <div class="field-warning" id="interactive-frag-gate-note" style="${_judgeKnownUnconfigured() ? "" : "display:none"}">
        No Judge endpoint is configured, so the Judge question is skipped.
      </div>
    </div>`;
}

const _hasCondition = (fieldType) => EDITOR_LANE_FIELD_TYPES.has(fieldType) || fieldType === "agentic";

// Both gates of an Editor fragment, grouped under one heading; an agentic one has only the condition.
// A new form's summary waits for its condition's first check; one without a condition is filled in when it opens.
function _gatesSectionHtml(d) {
  _conditionMeaning = null;
  return `<div class="ifrag-gates" id="interactive-frag-gates" style="${_hasCondition(d.field_type) ? "" : "display:none"}">
      <div class="frag-divider">When it runs</div>
      ${_conditionRowHtml(d)}
      ${_gateRowHtml(d)}
      <div class="field-hint ifrag-gates-summary" id="interactive-frag-gates-summary" style="display:none"></div>
    </div>`;
}

const _descTitle = (fieldType) => (fieldType === "agentic" ? "Instructions" : "Description");

function updateInteractiveFragmentExample(fieldType) {
  const ex = INTERACTIVE_FRAGMENT_EXAMPLES[fieldType] || INTERACTIVE_FRAGMENT_EXAMPLES.string;
  const isDecision = fieldType === "decision";
  const set = (elId, placeholder) => {
    const el = document.getElementById(elId);
    if (el) el.placeholder = placeholder;
  };
  set("interactive-frag-id", ex.id);
  set("interactive-frag-label", ex.label);
  set("interactive-frag-inj-label", ex.injection_label);
  set("interactive-frag-desc", ex.description || "");
  set("interactive-frag-condition", _conditionExample(fieldType));
  const setHint = (elId, text) => {
    const el = document.getElementById(elId);
    if (el) el.textContent = `(${text})`;
  };
  setHint("interactive-frag-inj-hint", ex.inj_hint);
  setHint("interactive-frag-desc-hint", ex.desc_hint || "");
  const descTitle = document.getElementById("interactive-frag-desc-title");
  if (descTitle) descTitle.textContent = _descTitle(fieldType);
  // Decision definitions use their own question and outcome fields.
  const descRow = document.getElementById("interactive-frag-desc-row");
  if (descRow) descRow.style.display = isDecision ? "none" : "";
  const show = (elId, on) => {
    const el = document.getElementById(elId);
    if (el) el.style.display = on ? "" : "none";
  };
  show("interactive-frag-gates", _hasCondition(fieldType));
  // A feedback fragment edits nothing, so it has no Judge gate and nothing to be strict about.
  for (const elId of ["interactive-frag-gate-row", "interactive-frag-condition-strict-wrap"]) {
    show(elId, GATED_FIELD_TYPES.has(fieldType));
  }
  _repaintGateNote();
  _syncStateControls();
  syncAgenticControls();
  // The same condition may read a reply that another type runs before.
  const condition = document.getElementById("interactive-frag-condition");
  if (condition?.value.trim() && _hasCondition(fieldType)) _checkConditionSoon(condition);
  const decisionSection = document.getElementById("decision-section");
  if (decisionSection) decisionSection.style.display = isDecision ? "" : "none";
  if (isDecision) fitDecisionTextareas();
  const leaving = document.getElementById("interactive-frag-type-warning");
  const clears = fieldType === _editingStoredType ? "" : TYPE_CHANGE_CLEARS[_editingStoredType];
  if (leaving) {
    leaving.textContent = clears ? `Saving this as another field type clears ${clears}.` : "";
    leaving.style.display = clears ? "" : "none";
  }
}

// The state settings; new fragments start from the backend defaults.
const STATE_SETTING_KEYS = ["state_mode", "state_update", "state_inject", "state_max_entries"];
const STATE_DEFAULTS = { mode: "value", update: "after_reply", inject: "both" };
const STATE_CHOICES = {
  mode: [
    ["value", "One value"],
    ["entries", "Multiple entries"],
  ],
  update: [
    ["after_reply", "After the reply"],
    ["before_writer", "Before the Writer"],
    ["manual", "Manual only"],
  ],
  inject: [
    ["off", "Off"],
    ["director", "Director"],
    ["writer", "Writer"],
    ["both", "Both"],
  ],
};

/** Required applies where the Director fills the field: scene fields, and a value it sets before the Writer. */
function _requiredApplies(fieldType, mode, update) {
  if (fieldType === "state") return (mode || STATE_DEFAULTS.mode) === "value" && update === "before_writer";
  return !GATED_FIELD_TYPES.has(fieldType) && !BESIDE_DIRECTOR_TYPES.has(fieldType);
}

function _stateSelectValue(setting) {
  return document.getElementById(`interactive-frag-state-${setting}`)?.value || STATE_DEFAULTS[setting];
}

function _stateMaxEntries() {
  return Math.max(0, parseInt(document.getElementById("interactive-frag-state-max")?.value, 10) || 0);
}

/** What the chosen settings do, by their effect. */
function _stateHint(mode, update, maxEntries) {
  const modeText =
    mode === "entries"
      ? `Keeps ${maxEntries ? `up to ${maxEntries}` : "any number of"} entries; updates add new ones and retire stale ones.`
      : "Keeps one value; each update replaces it.";
  const updateText = {
    after_reply: "Updated after the reply, from what it actually showed.",
    before_writer: `Updated with the Director's scene direction, so it records intent the Writer may not carry out. Kept as is while the Agent or Pre-Writer Fragments is off.`,
    manual: "Only you change it, in the Inspector's State tab.",
  }[update];
  return `${modeText} ${updateText} Changing the mode keeps saved state.`;
}

function _stateSectionHtml(d) {
  const current = {
    mode: d.state_mode || STATE_DEFAULTS.mode,
    update: d.state_update || STATE_DEFAULTS.update,
    inject: d.state_inject || STATE_DEFAULTS.inject,
  };
  const maxEntries = d.state_max_entries || 0;
  const select = (setting, label) => `<div class="field"><label>${label}</label>
      <select id="interactive-frag-state-${setting}" data-state-setting="${setting}">
        ${STATE_CHOICES[setting].map(([value, text]) => `<option value="${value}" ${current[setting] === value ? "selected" : ""}>${text}</option>`).join("")}
      </select></div>`;
  return `<div id="interactive-frag-state-section" style="${d.field_type === "state" ? "" : "display:none"}">
    <div class="field-row">
      ${select("mode", "Mode")}
      ${select("update", "Update")}
      ${select("inject", "Inject")}
      <div class="field field-narrow ifrag-state-max" id="interactive-frag-state-max-row" style="${current.mode === "entries" ? "" : "display:none"}">
        <label>Max entries</label>
        <input id="interactive-frag-state-max" data-state-setting="max" type="number" min="0" max="1000" step="1" value="${maxEntries || ""}" placeholder="No limit" title="The most entries the list keeps; empty is no limit"></div>
    </div>
    <div class="field-hint" id="interactive-frag-state-hint">${esc(_stateHint(current.mode, current.update, maxEntries))}</div>
  </div>`;
}

/** Show the state settings for a state fragment, and Required only where it applies. */
function _syncStateControls() {
  const fieldType = document.getElementById("interactive-frag-type")?.value;
  const isState = fieldType === "state";
  const section = document.getElementById("interactive-frag-state-section");
  if (section) section.style.display = isState ? "" : "none";
  const mode = _stateSelectValue("mode");
  const update = _stateSelectValue("update");
  const maxRow = document.getElementById("interactive-frag-state-max-row");
  if (maxRow) maxRow.style.display = mode === "entries" ? "" : "none";
  const hint = document.getElementById("interactive-frag-state-hint");
  if (hint) hint.textContent = _stateHint(mode, update, _stateMaxEntries());
  const applies = _requiredApplies(fieldType, mode, update);
  const requiredRow = document.getElementById("interactive-frag-required-row");
  if (requiredRow) requiredRow.style.display = applies ? "" : "none";
  const required = document.getElementById("interactive-frag-required");
  if (required && !applies) required.checked = false;
}

for (const type of ["change", "input"]) {
  document.addEventListener(type, (e) => {
    if (e.target.closest?.("[data-state-setting]")) _syncStateControls();
  });
}

/** The form for *d*. A character's fragment (*card*) cannot be agentic: Orb does not run one that comes with a card. */
function _interactiveFragFormHtml(d, lockId, { card = false } = {}) {
  const ex = INTERACTIVE_FRAGMENT_EXAMPLES[d.field_type] || INTERACTIVE_FRAGMENT_EXAMPLES.string;
  return `<div class="ifrag-form align-controls">
    <div class="field-row">
      <div class="field"><label>ID <span style="font-size:var(--fs-xs);color:var(--text-muted)">(For tool-calling)</span></label>
        <input id="interactive-frag-id" value="${escAttr(d.id)}" ${lockId ? "disabled" : ""} placeholder="${escAttr(ex.id)}"></div>
      <div class="field"><label>Label <span style="font-size:var(--fs-xs);color:var(--text-muted)">(For display only)</span></label>
        <input id="interactive-frag-label" value="${escAttr(d.label)}" placeholder="${escAttr(ex.label)}"></div>
      <div class="field field-narrow"><label>Cooldown</label>
        <input id="interactive-frag-cooldown" type="number" min="0" step="1" value="${escAttr(d.cooldown_turns || 0)}" title="Turns to wait before this fragment can fire again"></div>
    </div>
    <div class="field-row">
      <div class="field"><label>Injection Label <span id="interactive-frag-inj-hint" style="font-size:var(--fs-xs);color:var(--text-muted)">(${esc(ex.inj_hint)})</span></label>
        <input id="interactive-frag-inj-label" value="${escAttr(d.injection_label)}" placeholder="${escAttr(ex.injection_label)}"></div>
      <div class="field"><label>Field Type</label>
        <select id="interactive-frag-type" data-wf-action="fragments:exampleType" data-wf-on="change">
          <option value="string" ${d.field_type === "string" ? "selected" : ""}>single</option>
          <option value="array" ${d.field_type === "array" ? "selected" : ""}>list</option>
          <option value="state" ${d.field_type === "state" ? "selected" : ""}>state (kept across turns)</option>
          <option value="feedback" ${d.field_type === "feedback" ? "selected" : ""}>feedback (note to you)</option>
          <option value="recast" ${d.field_type === "recast" ? "selected" : ""}>recast (patches reply)</option>
          <option value="rewrite" ${d.field_type === "rewrite" ? "selected" : ""}>rewrite (rewrites reply)</option>
          <option value="decision" ${d.field_type === "decision" ? "selected" : ""}>decision (asks the Judge)</option>
          ${card ? "" : `<option value="agentic" ${d.field_type === "agentic" ? "selected" : ""}>agentic (works with tools)</option>`}
        </select>
      </div>
    </div>
    ${_stateSectionHtml(d)}
    ${card ? "" : agenticSettingsHtml(d)}
    <div class="field" id="interactive-frag-desc-row" style="${d.field_type === "decision" ? "display:none" : ""}">
      <label><b class="ifrag-desc-title" id="interactive-frag-desc-title">${_descTitle(d.field_type)}</b> <span id="interactive-frag-desc-hint" style="font-size:var(--fs-xs);color:var(--text-muted)">(${esc(ex.desc_hint || "")})</span></label>
      <textarea id="interactive-frag-desc" class="autosize" style="--rows:4" placeholder="${escAttr(ex.description || "")}">${esc(d.description)}</textarea></div>
    ${_gatesSectionHtml(d)}
    ${card ? "" : agenticAdvancedHtml(d)}
    <div class="field-row" id="interactive-frag-required-row" style="${_requiredApplies(d.field_type, d.state_mode, d.state_update) ? "" : "display:none"}">
      <div class="field" style="align-self:flex-end;padding-bottom:4px">
        <label class="modal-checkbox-label">
          <input type="checkbox" id="interactive-frag-required" ${d.required ? "checked" : ""}> Required
        </label>
      </div>
    </div>
    <div class="field-warning" id="interactive-frag-type-warning" style="display:none"></div>
    ${decisionSectionHtml(d.field_type)}
  </div>`;
}

function _readInteractiveFragForm() {
  const fieldType = document.getElementById("interactive-frag-type").value;
  const gate = GATED_FIELD_TYPES.has(fieldType) ? document.getElementById("interactive-frag-gate").value.trim() : "";
  const condition = _hasCondition(fieldType) ? document.getElementById("interactive-frag-condition").value.trim() : "";
  const base = {
    id: document.getElementById("interactive-frag-id").value.trim(),
    label: document.getElementById("interactive-frag-label").value.trim(),
    description: fieldType === "decision" ? "" : document.getElementById("interactive-frag-desc").value.trim(),
    field_type: fieldType,
    required: _requiredApplies(fieldType, _stateSelectValue("mode"), _stateSelectValue("update"))
      ? document.getElementById("interactive-frag-required").checked
      : false,
    injection_label: document.getElementById("interactive-frag-inj-label").value.trim(),
    cooldown_turns: parseInt(document.getElementById("interactive-frag-cooldown").value, 10) || 0,
    // Always sent, so a type change also clears a card fragment's stale gate.
    gate_question: gate,
    gate_replies: gate ? parseInt(document.getElementById("interactive-frag-gate-replies").value, 10) || 0 : 0,
    gate_script: condition,
    gate_script_strict:
      GATED_FIELD_TYPES.has(fieldType) &&
      !!condition &&
      document.getElementById("interactive-frag-condition-strict").checked,
    gate_question_strict: !!gate && document.getElementById("interactive-frag-gate-strict").checked,
  };
  if (fieldType === "state") {
    base.state_mode = _stateSelectValue("mode");
    base.state_update = _stateSelectValue("update");
    base.state_inject = _stateSelectValue("inject");
    base.state_max_entries = base.state_mode === "entries" ? _stateMaxEntries() : 0;
  }
  if (fieldType === "agentic") Object.assign(base, readAgenticFields());
  // The backend clears decision and agentic fields when a write names another type.
  return fieldType === "decision" ? { ...base, ...readDecisionFields() } : base;
}

function showInteractiveFragmentModal(fragId = null) {
  const f = fragId ? S.interactiveFragments.find((x) => x.id === fragId) : null;
  const isEdit = !!f;
  const d = f || {
    id: "",
    label: "",
    description: "",
    field_type: "string",
    required: false,
    injection_label: "",
    cooldown_turns: 0,
  };
  _openDecisionDraft(d);

  showModal(
    `
    <h2>${isEdit ? "Edit" : "New"} Interactive Fragment</h2>
    ${_interactiveFragFormHtml(d, false)}
    <div class="modal-actions">
      ${isEdit ? `<button class="btn btn-danger" data-wf-action="fragments:deleteInteractive" data-frag-id="${escAttr(d.id)}">Delete</button>` : ""}
      <button class="btn" data-wf-action="modal:close">Cancel</button>
      <button class="btn" id="agentic-work-on" data-wf-action="assistant:saveFragment" data-frag-id="${escAttr(d.id)}" title="Save, then work with this fragment in the Assistant's panel">Save &amp; work on it</button>
      <button class="btn btn-accent" data-wf-action="fragments:saveInteractive" data-frag-id="${escAttr(d.id)}">${isEdit ? "Save" : "Create"}</button>
    </div>`,
    { size: "wide", focusFirst: !isEdit },
  );
  syncAgenticControls();
  if (_hasCondition(d.field_type)) _checkConditionSoon($("interactive-frag-condition"));
}

/** Ask whether fragment *id* may run, as the server has it now: an edit by the assistant may have changed it since the list loaded. */
async function askPermission(id) {
  await loadInteractiveFragments().catch((e) => toast(e.message, true));
  const f = S.interactiveFragments.find((row) => row.id === id);
  if (!f) return toast("That fragment was deleted");
  // A past reply's Inspector entry can still offer it.
  if (!needsPermission(f)) return toast(f.agentic_grant?.problem || `${f.label} is already allowed to run`);
  showPermissionDialog(f, (row) => {
    if (!row) return loadInteractiveFragments().catch(() => {});
    const at = S.interactiveFragments.findIndex((other) => other.id === row.id);
    if (at >= 0) S.interactiveFragments[at] = row;
    renderInteractiveFragments();
  });
}

/** Save the open form, as fragment *editId* or as a new one. Returns the saved row, or null when it was not saved. */
export async function saveInteractiveFragment(editId) {
  const d = _readInteractiveFragForm();
  const validation = validate.validateInteractiveFragment(d);
  if (!validation.valid) {
    toast(validation.error, true);
    return null;
  }
  // Option names collapse into the JSON objects the columns are sent as, so a blank or repeated one has to be caught
  // before the request or it is caught by nobody. Routed through the same renderer as a 422.
  if (d.field_type === "decision" && _showDecisionProblems(decisionDraftProblems())) return null;
  try {
    const saved = editId
      ? await api.put(`/interactive-fragments/${editId}`, d)
      : await api.post("/interactive-fragments", d);
    closeModal();
    toast("Interactive fragment saved");
    // Saving is not permission: that names the definition as it was saved.
    if (needsPermission(saved)) await askPermission(saved.id);
    else await loadInteractiveFragments();
    return saved;
  } catch (e) {
    // The whole definition is validated on the merged row and comes back as problems joined by "; ". Render them
    // against the fields they name -- a toast would scroll a rule away from the field it is about.
    if (e.status === 422 && d.field_type === "decision" && _showDecisionProblems(e.message)) return null;
    if (e.status === 422 && d.field_type === "agentic") openAgenticAdvanced();
    if (e.status === 422 && e.message.startsWith("Condition:")) _setConditionProblem(e.message.slice(10).trim());
    toast(e.message, true);
    return null;
  }
}

/** Render *detail*'s problems against the decision fields; false when there were none. */
function _showDecisionProblems(detail) {
  if (!applyDecisionProblems(detail)) return false;
  toast("This decision is not valid yet; see the highlighted fields", true);
  return true;
}

async function deleteInteractiveFragment(id) {
  const label = S.interactiveFragments.find((f) => f.id === id)?.label;
  const what = label ? `"${esc(label)}"` : "this interactive fragment";
  confirmDelete("Interactive Fragment", `Delete ${what}? This cannot be undone.`, async () => {
    try {
      await api.del(`/interactive-fragments/${id}`);
      await loadInteractiveFragments();
      toast("Interactive fragment deleted");
    } catch (e) {
      toast(e.message, true);
    }
  });
}

async function toggleInteractiveFragmentEnabled(id, newEnabled) {
  try {
    await api.put(`/interactive-fragments/${id}`, { enabled: newEnabled });
    const frag = S.interactiveFragments.find((f) => f.id === id);
    if (frag) frag.enabled = newEnabled;
    renderInteractiveFragments();
    // A disabled state fragment turns read-only in the Inspector's State tab.
    if (frag?.field_type === "state") refreshState();
    toast(newEnabled ? "Interactive fragment enabled" : "Interactive fragment disabled");
    if (newEnabled && needsPermission(frag)) await askPermission(id);
  } catch (e) {
    toast(e.message, true);
  }
}

function _interactiveTypeBadge(f) {
  return f.field_type === "feedback"
    ? ` <span class="frag-type-badge" title="Feedback fragment">F</span>`
    : f.field_type === "state"
      ? ` <span class="frag-type-badge" title="State fragment: ${f.state_mode === "entries" ? "multiple entries" : "one value"}">S</span>`
      : f.field_type === "recast"
        ? ` <span class="frag-type-badge" title="Recast fragment">R</span>`
        : f.field_type === "rewrite"
          ? ` <span class="frag-type-badge" title="Rewrite fragment">W</span>`
          : f.field_type === "decision"
            ? ` <span class="frag-type-badge" title="Decision fragment">?</span>`
            : f.field_type === "agentic"
              ? ` <span class="frag-type-badge" title="Agentic fragment">A</span>`
              : "";
}

/** Why a state fragment's automatic updates do not run, or "" when they do. */
function _stateUpdatesOffReason(f) {
  if (f.field_type !== "state" || f.state_update === "manual") return "";
  if (!S.agentEnabled) return "The Agent is off";
  if (f.state_update === "before_writer" && !S.enabledTools.direct_scene) return "Pre-Writer Fragments is off";
  if (f.state_update === "after_reply" && !S.editorReplyEditsEnabled) return "Post-Writer Fragments is off";
  return "";
}

/** The Workflows-panel switch a non-state fragment runs under, or "" when it has none. */
function _stageSwitchOff(f) {
  if (f.field_type === "state") return "";
  if (EDITOR_LANE_FIELD_TYPES.has(f.field_type)) return S.editorReplyEditsEnabled ? "" : "Post-Writer Fragments is off";
  return S.enabledTools.direct_scene ? "" : "Pre-Writer Fragments is off";
}

function _featureGate(f) {
  // Not disabled: the fragment is still injected and editable by hand.
  const stateUpdatesOff = _stateUpdatesOffReason(f);
  const agentOff = f.field_type !== "state" && !S.agentEnabled;
  const switchOff = !agentOff && _stageSwitchOff(f);
  // Without a Judge, decisions remain enabled but are skipped at runtime.
  const judgeOff = f.field_type === "decision" && decisionConfig()?.configured === false;
  const title = stateUpdatesOff
    ? `${stateUpdatesOff} -- this fragment is still injected and editable in the Inspector's State tab, but not updated automatically`
    : agentOff
      ? "Agent is disabled -- enable it to use this fragment"
      : switchOff
        ? `${switchOff} -- enable it in the Workflows panel to use this fragment`
        : judgeOff
          ? "No Judge endpoint is configured -- this decision is skipped"
          : f.description || "";
  return { disabled: Boolean(agentOff || switchOff), title };
}

function _cardMoodSidepanelHtml() {
  const frags = S.cardMoodFragments || [];
  if (!frags.length) return "";
  const items = frags.map((f) => `<span title="${escAttr(f.description || "")}">${esc(f.label)}</span>`).join("");
  return `<div class="frag-divider">From character</div><div class="frag-card-list">${items}</div>`;
}

function _cardInteractiveSidepanelHtml() {
  const frags = S.cardInteractiveFragments || [];
  if (!frags.length) return "";
  const items = frags
    .map((f) => {
      const skip = f.field_type === "agentic" ? CARD_AGENTIC_SKIP : "";
      const { disabled, title } = _featureGate(f);
      return `<span${disabled || skip ? ' class="frag-feature-disabled"' : ""} title="${escAttr(skip || title)}">${esc(f.label)}${_interactiveTypeBadge(f)}${_skipBadge(skip)}</span>`;
    })
    .join("");
  return `<div class="frag-divider">From character</div><div class="frag-card-list">${items}</div>`;
}

let _cardFragPending = null;

const _cardEnabled = (f) => f.enabled !== false;

/**
 * Card *entries* with each decision naming a legacy `decision_placement` moved to where its order means the same, and the
 * key dropped: the backend's card read upgrade, applied before the editor lets the order be dragged.
 */
function _upgradeDecisionOrder(entries) {
  if (!entries.some((f) => f && "decision_placement" in f)) return entries;
  const marks = entries.flatMap((f, i) => (_isDirectorFragment(f) ? [i] : []));
  const moved = (placement, wrongSide) =>
    marks.length ? entries.filter((f, i) => f.decision_placement === placement && wrongSide(i)) : [];
  const early = moved("before_director", (i) => i > marks[0]);
  const late = moved("after_director", (i) => i < marks.at(-1));
  const order = entries.filter((f) => !early.includes(f) && !late.includes(f));
  if (early.length) order.splice(order.findIndex(_isDirectorFragment), 0, ...early);
  if (late.length) order.splice(order.findLastIndex(_isDirectorFragment) + 1, 0, ...late);
  return order.map(({ decision_placement: _legacy, ...rest }) => rest);
}

export function initCardFragments(fragments) {
  _cardFragPending = {
    mood: Array.isArray(fragments?.mood) ? structuredClone(fragments.mood) : [],
    interactive: Array.isArray(fragments?.interactive)
      ? _upgradeDecisionOrder(structuredClone(fragments.interactive).map(upgradeLegacyFragment))
      : [],
  };
}

function _cardSkips() {
  const skips = _positionSkips(_cardFragPending.interactive, _cardEnabled);
  for (const f of _cardFragPending.interactive) if (f.field_type === "agentic") skips.set(f.id, CARD_AGENTIC_SKIP);
  return skips;
}

export function readCardFragments() {
  return _cardFragPending;
}

export function renderCardFragmentsTab() {
  const el = document.getElementById("ce-card-frag-list");
  if (!el || !_cardFragPending) return;
  const skips = _cardSkips();
  const row = (type, f) => `
    <div class="fragment-item" data-type="${escAttr(type)}" data-id="${escAttr(f.id)}">
      ${type === "mood" ? "" : `<button type="button" class="frag-drag-handle" title="Drag, or use the arrow keys, to reorder; fragments run top to bottom" aria-label="Reorder ${escAttr(f.label || f.id)}">${GRIP_ICON}</button>`}
      <div style="flex:1; min-width:0;">
        <span class="frag-label">${esc(f.label || f.id)}</span>${type === "mood" ? "" : _interactiveTypeBadge(f) + _skipBadge(skips.get(f.id))}
        ${f.description ? `<div class="frag-desc">${esc(f.description)}</div>` : ""}
      </div>
      <div class="frag-toggle-wrapper" data-action="toggle">
        <label class="tog">
          <input type="checkbox" ${f.enabled === false ? "" : "checked"}>
          <span class="tog-slider"></span>
        </label>
      </div>
    </div>`;
  const moods = _cardFragPending.mood.map((f) => row("mood", f)).join("");
  const interactive = _cardFragPending.interactive.map((f) => row("interactive", f)).join("");
  el.innerHTML =
    moods || interactive
      ? `${interactive ? `<div class="frag-divider">Interactive</div><div class="card-frag-interactive">${interactive}</div>` : ""}
         ${moods ? `<div class="frag-divider">Mood</div>${moods}` : ""}`
      : '<div class="card-frag-empty">No fragments on this character yet</div>';
  if (!el.dataset.wired) {
    el.dataset.wired = "1";
    el.addEventListener("click", (e) => {
      const item = e.target.closest("[data-id]");
      if (!item) return;
      if (e.target.closest("[data-action='toggle'], .frag-drag-handle")) return; // handled on change, or a reorder
      const { type, id } = item.dataset;
      // The form has no agentic settings for a character, and saving it would turn the entry into another type.
      if (_cardFragPending[type].find((f) => f.id === id)?.field_type === "agentic") toast(CARD_AGENTIC_SKIP);
      else if (type === "mood") showCardMoodFragmentModal(id);
      else showCardInteractiveFragmentModal(id);
    });
    el.addEventListener("change", (e) => {
      const item = e.target.closest("[data-id]");
      if (!item || e.target.type !== "checkbox") return;
      const f = _cardFragPending[item.dataset.type].find((x) => x.id === item.dataset.id);
      if (f) f.enabled = e.target.checked;
      if (item.dataset.type === "interactive") _repaintSkipMarks(el, _cardSkips());
    });
    initDragReorder(el, {
      itemSelector: ".fragment-item",
      handleSelector: ".frag-drag-handle",
      itemContainer: (item, root) => item.closest(".card-frag-interactive") || root,
      onReorder: (container) => {
        const byId = new Map(_cardFragPending.interactive.map((f) => [f.id, f]));
        const ids = Array.from(container.querySelectorAll(".fragment-item"), (item) => item.dataset.id);
        _cardFragPending.interactive = ids.map((id) => byId.get(id)).filter(Boolean);
        _repaintSkipMarks(container, _cardSkips());
      },
    });
  }
}

function _wireCardFragModal(type, isEdit, fragId) {
  $("card-frag-cancel").addEventListener("click", closeSubModal);
  if (isEdit) {
    $("card-frag-delete").addEventListener("click", () => {
      _cardFragPending[type] = _cardFragPending[type].filter((f) => f.id !== fragId);
      closeSubModal();
      renderCardFragmentsTab();
    });
  }
  $("card-frag-save").addEventListener("click", async () => {
    const d = type === "mood" ? _readMoodFragForm() : _readInteractiveFragForm();
    const validation = type === "mood" ? validate.validateMoodFragment(d) : validate.validateInteractiveFragment(d);
    if (!validation.valid) {
      toast(validation.error, true);
      return;
    }
    // Card fragments bypass the fragment routes, so the condition is checked here.
    if (EDITOR_LANE_FIELD_TYPES.has(d.field_type)) {
      const { problem, meaning } = await _conditionCheck($("interactive-frag-condition"), d.gate_script).catch((e) => ({
        problem: e.message,
        meaning: "",
      }));
      _setConditionProblem(problem, meaning);
      if (problem) return;
    }
    // Card decisions bypass fragment routes, so validate them before saving.
    if (d.field_type === "decision") {
      if (_showDecisionProblems(decisionDraftProblems())) return;
      try {
        await api.post("/decisions/validate", d);
      } catch (e) {
        if (!(e.status === 422 && _showDecisionProblems(e.message))) toast(e.message, true);
        return;
      }
    }
    const globals = type === "mood" ? S.moodFragments : S.interactiveFragments;
    if (!isEdit && (globals.some((g) => g.id === d.id) || _cardFragPending[type].some((f) => f.id === d.id))) {
      toast(`A ${type === "mood" ? "mood" : "interactive"} fragment with this ID already exists`, true);
      return;
    }
    const existing = isEdit ? _cardFragPending[type].find((f) => f.id === fragId) : null;
    d.enabled = existing ? existing.enabled !== false : true;
    if (existing && d.field_type !== "state") {
      for (const key of STATE_SETTING_KEYS) delete existing[key];
    }
    if (existing) Object.assign(existing, d);
    else if (d.field_type === "decision" && _cardFragPending.interactive.some(_isDirectorFragment)) {
      // As in the Library: a new decision asks the Judge ahead of the Director.
      _cardFragPending.interactive.splice(_cardFragPending.interactive.findIndex(_isDirectorFragment), 0, d);
    } else _cardFragPending[type].push(d);
    closeSubModal();
    renderCardFragmentsTab();
  });
}

function _showCardFragModal(type, kind, fragId, blank, formHtml) {
  const f = fragId ? _cardFragPending[type].find((x) => x.id === fragId) : null;
  const isEdit = !!f;
  if (type === "interactive") _openDecisionDraft(f || blank);
  showSubModal(
    `
    <h2>${isEdit ? "Edit" : "New"} Character ${kind} Fragment</h2>
    ${formHtml(f || blank, isEdit)}
    <div class="modal-actions">
      ${isEdit ? `<button class="btn btn-danger" id="card-frag-delete">Delete</button>` : ""}
      <button class="btn" id="card-frag-cancel">Cancel</button>
      <button class="btn btn-accent" id="card-frag-save">${isEdit ? "Save" : "Add"}</button>
    </div>`,
    { size: type === "interactive" ? "wide" : "", focusFirst: !isEdit },
  );
  _wireCardFragModal(type, isEdit, fragId);
  if (type === "interactive" && EDITOR_LANE_FIELD_TYPES.has(f?.field_type))
    _checkConditionSoon($("interactive-frag-condition"));
}

export function showCardMoodFragmentModal(fragId = null) {
  const blank = { id: "", label: "", description: "", prompt_text: "", negative_prompt: "", cooldown_turns: 0 };
  _showCardFragModal("mood", "Mood", fragId, blank, _moodFragFormHtml);
}

export function showCardInteractiveFragmentModal(fragId = null) {
  const blank = {
    id: "",
    label: "",
    description: "",
    field_type: "string",
    required: false,
    injection_label: "",
    cooldown_turns: 0,
  };
  const form = (d, lockId) => _interactiveFragFormHtml(d, lockId, { card: true });
  _showCardFragModal("interactive", "Interactive", fragId, blank, form);
}

// A row opens its editor; clicks on its toggle or drag handle are theirs alone.
const _onRowControl = (e) => e.target.closest(".frag-toggle-wrapper, .frag-drag-handle");

registerActions("fragments", {
  addMood: () => showMoodFragmentModal(),
  openMood: (el, e) => {
    if (!_onRowControl(e)) showMoodFragmentModal(el.dataset.fragId);
  },
  toggleMood: (el) => toggleMoodFragmentEnabled(el.dataset.fragId, el.checked),
  saveMood: (el) => saveMoodFragment(el.dataset.fragId),
  deleteMood: (el) => deleteMoodFragment(el.dataset.fragId),
  addInteractive: () => showInteractiveFragmentModal(),
  openInteractive: (el, e) => {
    if (!_onRowControl(e)) showInteractiveFragmentModal(el.dataset.fragId);
  },
  allow: (el) => askPermission(el.dataset.fragId),
  toggleInteractive: (el) => toggleInteractiveFragmentEnabled(el.dataset.fragId, el.checked),
  exampleType: (el) => updateInteractiveFragmentExample(el.value),
  saveInteractive: (el) => saveInteractiveFragment(el.dataset.fragId),
  deleteInteractive: (el) => deleteInteractiveFragment(el.dataset.fragId),
});
