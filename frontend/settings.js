import { registerActions } from "./actions.js";
import { api, reloadPage } from "./api.js";
import { expressionPlaybackEnabled } from "./expression_playback.js";
import { CHEVRON_RIGHT_ICON, CLOSE_ICON } from "./icons.js";
import { closeModal, confirmDelete, setModalDismiss, showModal, showSubConfirmModal } from "./modal.js";
import { closeUtilityPanel, isUtilityPanelOpen, openUtilityPanel } from "./panels.js";
import { loadAgentModelConfigs, loadEndpoints, loadJudgeConfig, renderEndpoints } from "./settings_models.js";
import { loadPersonas, updateUserBtn } from "./settings_personas.js";
import { applySettings, loadSettingsRow, persistSettings } from "./settings_store.js";
import { effectiveWorkflowEnabled, localMlReady, notify, S } from "./state.js";
import { $, bumpThumbnails, esc, escAttr, formatBytes, plural, toast } from "./utils.js";
import { validate } from "./validate.js";

let _themes = null;

const DEFAULT_THEME = "camono";

function applyTheme(name) {
  if (_themes && !_themes.includes(name)) name = DEFAULT_THEME;
  $("theme-link").href = `/static/themes/${name}.css`;
  localStorage.setItem("ar-theme", name);
  const sel = $("theme-select");
  if (sel) sel.value = name;
}

export function initTheme() {
  applyTheme(localStorage.getItem("ar-theme") || DEFAULT_THEME);
}

export async function initThemeList() {
  const { themes } = await api.get("/themes");
  _themes = themes;
  const sel = $("theme-select");
  if (!sel) return;
  const current = localStorage.getItem("ar-theme") || DEFAULT_THEME;
  sel.innerHTML = themes
    .map((t) => `<option value="${t}">${t.replace(/_/g, " ").replace(/\b\w/g, (c) => c.toUpperCase())}</option>`)
    .join("");
  sel.value = _themes.includes(current) ? current : DEFAULT_THEME;
}

export async function loadSettings() {
  await loadSettingsRow();
  await loadAgentModelConfigs();

  renderSettings();
  await loadEndpoints();
  renderEndpoints();
  // After the endpoints, so the Judge lane can name the endpoint its stored id
  // points at rather than painting a blank URL and then correcting itself.
  loadJudgeConfig();
  renderToolsPanel();
  await loadPersonas();
  updateUserBtn();
}

const divider = (label) => `<div class="tools-divider"><span>${label}</span></div>`;

function toggleCard(on, name, inputAttrs, body, cardAttrs = "", labelAttrs = "") {
  return `<div class="tool-card"${cardAttrs}>
    <div class="tool-card-header">
      <span class="tool-card-name">${name}</span>
      <label class="tog"${labelAttrs}>
        <input type="checkbox" ${on ? "checked" : ""} ${inputAttrs}>
        <span class="tog-slider"></span>
      </label>
    </div>
    ${body}
  </div>`;
}

function renderSettings() {
  $("settings-form").innerHTML = `
    ${toggleCard(S.hideUntilBaked, "Hide replies until complete", 'data-setting-toggle="hideUntilBaked"', '<div class="tool-card-desc" data-hide-until-baked-desc>Show each reply once generation finishes.</div>', "", " data-setting-stop")}
    ${toggleCard(S.preventPromptOverrides, "Prevent prompt overrides", 'data-setting-toggle="preventPromptOverrides"', '<div class="tool-card-desc">Ignore system prompts and post-history instructions from character cards.</div>', "", " data-setting-stop")}
    ${toggleCard(S.lorebookRecursiveScan, "Recursive lorebook scan", 'data-setting-toggle="lorebookRecursiveScan"', '<div class="tool-card-desc">Keywords in active lorebook entries can trigger other entries.</div>', "", " data-setting-stop")}
    ${toggleCard(S.showChatAvatars, "Show avatars in chat", 'data-setting-toggle="showChatAvatars"', '<div class="tool-card-desc">Show the speaker\'s portrait beside each message.</div>', "", " data-setting-stop")}
    ${toggleCard(S.inspectorInline, "Show Inspector in chat", 'data-setting-toggle="inspectorInline"', '<div class="tool-card-desc">Show turn details above each reply.</div>', "", " data-setting-stop")}
    ${toggleCard(S.showMoodInjection, "Show mood prompts", 'data-setting-toggle="showMoodInjection"', '<div class="tool-card-desc">Include mood prompts in the Inspector\'s Injection Block.</div>', "", " data-setting-stop")}
    ${divider("Expression Playback")}
    <div id="expression-playback-settings" class="expression-settings"><div class="tool-card-desc">Loading…</div></div>
    ${divider("Local ML")}
    <div id="local-ml-section"><div class="tool-card-desc">Loading…</div></div>
    ${divider("Password")}
    <div id="access-settings"><div class="tool-card-desc">Loading…</div></div>
    ${divider("Data")}
    <div class="field" style="display:flex;flex-direction:column;gap:8px">
      <button class="btn btn-block btn-sm" id="cleanup-btn">🧹 Data Hygiene</button>
      <button class="btn btn-block btn-sm" data-wf-action="backups:open">💾 Backups</button>
    </div>
  `;
  $("cleanup-btn").addEventListener("click", showCleanupModal);
  wireSettingsToggles($("settings-form"));
  syncHideUntilBakedCard();
  loadLocalMLSection();
  void loadAccessSection();
}

async function loadAccessSection() {
  try {
    renderAccessSection(await api.get("/access"));
  } catch (_e) {
    const el = $("access-settings");
    if (el) el.innerHTML = '<div class="tool-card-desc">Could not load password status.</div>';
  }
}

function renderAccessSection({ password_set: on }) {
  const el = $("access-settings");
  if (!el) return;
  el.innerHTML = `
    <div class="tool-card-desc">${on ? "On. Check app.db if forgot password." : "Off. Anyone who can reach this address can open Orb."}</div>
    <div class="access-password-row">
      <input type="password" id="access-password" placeholder="${on ? "New password" : "Password"}" autocomplete="new-password" aria-label="${on ? "New password" : "Password"}" style="flex:1;min-width:0" data-wf-action="settings:accessPasswordKey" data-wf-on="keydown">
      <button class="btn btn-sm" data-wf-action="settings:accessPasswordSet">Set</button>
    </div>
  `;
}

async function setAccessPassword() {
  let state;
  try {
    state = await api.put("/access/password", { password: $("access-password").value });
  } catch (e) {
    return toast(e.message, true);
  }
  renderAccessSection(state);
  toast(state.password_set ? "Password set. Other browsers must sign in." : "Password off.");
}

// Expression-based rendering always holds replies from characters with
// expressions; this choice still covers characters without them.
function syncHideUntilBakedCard() {
  const desc = $("settings-form")?.querySelector("[data-hide-until-baked-desc]");
  if (!desc) return;
  desc.textContent = expressionPlaybackEnabled()
    ? "Show each reply once generation finishes. This always applies to characters with expressions."
    : "Show each reply once generation finishes.";
}

const SETTING_TOGGLES = {
  hideUntilBaked: "hide_streaming_until_baked",
  showChatAvatars: "show_chat_avatars",
  inspectorInline: "inspector_inline",
  showMoodInjection: "show_mood_injection",
  preventPromptOverrides: "prevent_prompt_overrides",
  lorebookRecursiveScan: "lorebook_recursive_scan",
};

function wireSettingsToggles(el) {
  if (el.dataset.togglesWired) return;
  el.dataset.togglesWired = "1";
  el.addEventListener("click", (ev) => {
    if (ev.target.closest("[data-setting-stop]")) ev.stopPropagation();
  });
  el.addEventListener("change", (ev) => {
    const input = ev.target.closest("[data-setting-toggle]");
    const key = SETTING_TOGGLES[input?.dataset.settingToggle];
    if (key) void persistSettings({ [key]: input.checked }, renderSettings);
    if (ev.target.matches("[data-expression-rendering]")) {
      void persistSettings({ expression_rendering: ev.target.value }, syncHideUntilBakedCard);
    }
  });
}

const LOCAL_ML_LABELS = {
  autocomplete: "Input Autocomplete",
  slop_classifier: "AI-Slop Classifier",
  emotion_classifier: "Character Expressions",
  pov_classifier: "Auto-POV",
  markup_classifier: "Markup Classifier",
  subjects_classifier: "Subject Analyzer",
  head_detector: "Avatar Head Snap",
};
const LOCAL_ML_DESCS = {
  autocomplete: "Autocomplete input as you type.",
  slop_classifier: "Unlock AI slop scorer.",
  emotion_classifier: "Track a character's mood with expression images.",
  pov_classifier: "For image-gen and format consistency.",
  markup_classifier: "For more accurate format consistency.",
  subjects_classifier: "For the subject fixation audit.",
  head_detector: "Crop avatars to the character's head.",
};

// Models are managed where they are used: Spark-TTS, ZONOS3 and the vocal separator in the TTS cloned-voice control, the speech
// recognizer there and in the Speech-to-Text card, the Prose Rewriter in its workflow card.
const LOCAL_ML_MANAGED_ELSEWHERE = new Set([
  "spark_tts_llm",
  "spark_tts_codec",
  "spark_tts_reference",
  "speech_recognizer",
  "vocal_separator",
  "zonos_tts",
  "zonos_reference",
  "prose_rewriter",
  "emotion_classifier",
]);

// Shown as its own card: at 930 MB it outweighs the grouped small models three times over, so it is not in their one Download.
const LOCAL_ML_STANDALONE = new Set(["autocomplete"]);

const settingsFeatures = (features) =>
  Object.fromEntries(Object.entries(features).filter(([f]) => !LOCAL_ML_MANAGED_ELSEWHERE.has(f)));

/** Publish local model status and repaint dependent surfaces. */
function publishLocalMlFeatures(features) {
  const before = mlReadySignature();
  const snapped = before && localMlReady("head_detector");
  S.localMlFeatures = features || {};
  if (mlReadySignature() === before) return;
  // The server decides each thumbnail's crop; the first status only reports what it has been serving all along.
  if (before && localMlReady("head_detector") !== snapped) bumpThumbnails();
  renderToolsPanel();
  notify("local-ml");
}

const mlReadySignature = () =>
  Object.keys(S.localMlFeatures)
    .sort()
    .map((f) => `${f}:${localMlReady(f) ? 1 : 0}`)
    .join(",");

let statusSeq = 0;

/** Fetch local model status and publish it to every gate that reads it; a reply that lost a race is not published. */
export async function refreshLocalMlStatus() {
  const seq = ++statusSeq;
  const st = await api.get("/local-ml/status");
  if (seq === statusSeq) publishLocalMlFeatures(st.features);
  return st;
}

// Features with a Download in flight, so a repaint after one finishes keeps the others busy.
const mlDownloads = new Set();
let runtimeFetch = null;
let sectionStatus = null;
let sectionSeq = 0;

async function loadLocalMLSection() {
  const el = $("local-ml-section");
  if (!el) return;
  const seq = ++sectionSeq;
  let st;
  try {
    st = await refreshLocalMlStatus(); // every feature: gates elsewhere read the ones not shown here
  } catch (_e) {
    if (seq !== sectionSeq) return;
    el.innerHTML = '<div class="tool-card-desc">Could not load Local ML status.</div>';
    const expressions = $("expression-playback-settings");
    if (expressions)
      expressions.innerHTML = '<div class="tool-card-desc">Could not load expression model status.</div>';
    return;
  }
  if (seq !== sectionSeq) return;
  sectionStatus = st;
  renderLocalMlSection(el, st);
}

function renderLocalMlSection(el, st) {
  renderExpressionPlaybackSettings(st);
  const shown = settingsFeatures(st.features);
  if (!st.deps_ok) {
    const names = Object.keys(shown)
      .map((f) => `<li>${esc(LOCAL_ML_LABELS[f] || f)}</li>`)
      .join("");
    el.innerHTML = `<div class="tool-card" style="opacity:0.5">
      <div class="tool-card-desc">Opt in to unlock:<ul style="margin:4px 0 0;padding-left:18px">${names}</ul></div>
      <div class="tool-card-desc" style="-webkit-user-select:all;user-select:all;word-break:break-all">${esc(st.install_cmd || "pip install -r requirements.txt")}</div>
    </div>`;
    return;
  }
  const standalone = Object.entries(shown).filter(([f]) => LOCAL_ML_STANDALONE.has(f));
  const grouped = Object.entries(shown).filter(([f]) => !LOCAL_ML_STANDALONE.has(f));
  el.innerHTML =
    standalone.map(([f, info]) => localMlCard(f, info)).join("") + (grouped.length ? localMlGroupCard(grouped) : "");
  wireLocalMLSection(el);
}

function renderExpressionPlaybackSettings(st) {
  const el = $("expression-playback-settings");
  if (!el) return;
  const info = st.features?.emotion_classifier;
  const model = !st.deps_ok
    ? `<div class="tool-card"><div class="tool-card-desc">Install local model support to enable expressions.</div><div class="tool-card-desc">${esc(st.install_cmd || "pip install -r requirements.txt")}</div></div>`
    : info
      ? localMlCard("emotion_classifier", info)
      : '<div class="tool-card-desc">Expression model unavailable.</div>';
  // Rendering is an expressions setting: it only shows while they are on.
  const rendering = localMlReady("emotion_classifier")
    ? `<div class="field"><label for="expression-rendering">Text rendering</label>
      <select id="expression-rendering" data-expression-rendering>
        <option value="classic" ${S.settings.expression_rendering !== "expression" ? "selected" : ""}>Classic</option>
        <option value="expression" ${S.settings.expression_rendering === "expression" ? "selected" : ""}>Expression-based</option>
      </select>
    </div>`
    : "";
  el.innerHTML = `${model}${rendering}`;
  wireLocalMLSection(el);
  syncHideUntilBakedCard();
}

function localMlCard(f, info) {
  const name = esc(LOCAL_ML_LABELS[f] || f);
  const desc = LOCAL_ML_DESCS[f] || "";
  const descHtml = desc ? `<div class="tool-card-desc">${desc}</div>` : "";
  if (!info.present || info.runtime_ok === false) {
    const act = info.present ? "runtime" : "download";
    const busy = mlDownloads.has(f);
    return `<div class="tool-card${busy ? " ml-busy" : ""}"${busy ? ' aria-busy="true"' : ""}>
      <div class="tool-card-header"><span class="tool-card-name">${name}</span>
        <button class="btn btn-sm" data-ml-act="${act}" data-ml-feature="${escAttr(f)}"${busy ? " disabled" : ""}>${busy ? "Downloading…" : act === "download" && info.size_mb ? `Download · ${formatBytes(info.size_mb * 1024 * 1024)}` : "Download"}</button></div>
      ${descHtml}
    </div>`;
  }
  return `<div class="tool-card">
    <div class="tool-card-header"><span class="tool-card-name">${name}</span>
      <label class="tog" data-ml-act="stop">
        <input type="checkbox" ${info.enabled ? "checked" : ""} data-ml-act="enabled" data-ml-feature="${escAttr(f)}">
        <span class="tog-slider"></span>
      </label></div>
    ${descHtml}
  </div>`;
}

// A feature still to fetch: its model, or the shared runtime it runs on.
const mlNeedsDownload = (info) => !info.present || info.runtime_ok === false;

/**
 * The small models share one card: one Download for whatever is missing, then a checkbox each. Rows still to fetch show
 * their description and size, so a first look says what the button buys; fetched rows are plain checkboxes.
 */
function localMlGroupCard(entries) {
  const missing = entries.filter(([, info]) => mlNeedsDownload(info));
  const busy = missing.filter(([f]) => mlDownloads.has(f)).length;
  const missingMb = missing.reduce((mb, [, info]) => mb + (info.present ? 0 : info.size_mb || 0), 0);
  const sizeLabel = missingMb ? ` · ${formatBytes(missingMb * 1024 * 1024)}` : "";
  let button = "";
  if (busy) button = `<button class="btn btn-sm" disabled>Downloading… ${busy} left</button>`;
  else if (missing.length)
    button = `<button class="btn btn-sm" data-ml-act="download-group">${missing.length < entries.length ? `Download ${missing.length} more` : "Download all"}${sizeLabel}</button>`;
  const rows = entries
    .map(([f, info]) => {
      const name = esc(LOCAL_ML_LABELS[f] || f);
      const desc = LOCAL_ML_DESCS[f] || "";
      if (mlNeedsDownload(info))
        return `<div class="ml-group-item">
          <span class="ml-group-name">${name}</span>
          ${info.present ? "" : `<span class="ml-group-size">${formatBytes((info.size_mb || 0) * 1024 * 1024)}</span>`}
          ${desc ? `<span class="ml-group-desc">${esc(desc)}</span>` : ""}
        </div>`;
      return `<label class="lg-enforce-label" title="${escAttr(desc)}">
          <input type="checkbox" ${info.enabled ? "checked" : ""} data-ml-act="enabled" data-ml-feature="${escAttr(f)}">
          ${name}
        </label>`;
    })
    .join("");
  return `<div class="tool-card${busy ? " ml-busy" : ""}"${busy ? ' aria-busy="true"' : ""}>
    <div class="tool-card-header"><span class="tool-card-name">Small Models</span>${button}</div>
    <div class="tool-card-desc">Lightweight models that run on this machine.</div>
    <div class="ml-group-list">${rows}</div>
  </div>`;
}

function wireLocalMLSection(el) {
  if (el.dataset.mlWired) return;
  el.dataset.mlWired = "1";
  el.addEventListener("click", onLocalMLClick);
  el.addEventListener("change", onLocalMLChange);
}

function onLocalMLClick(ev) {
  const target = ev.target.closest("[data-ml-act]");
  if (!target) return;
  const { mlAct: act, mlFeature: feature } = target.dataset;
  if (act === "stop") return ev.stopPropagation();
  if (act === "download") return downloadLocalMlModel(feature);
  if (act === "runtime") return downloadLocalMlModel(feature, { runtimeOnly: true });
  if (act === "download-group") return downloadLocalMlGroup();
}

function onLocalMLChange(ev) {
  const target = ev.target.closest("[data-ml-act]");
  if (target?.dataset.mlAct === "enabled") return toggleLocalMlEnabled(target.dataset.mlFeature, target.checked);
}

function applyLocalMlResponse(res) {
  if (!res || typeof res !== "object") return;
  if (typeof res.local_ml_enabled === "object") applySettings({ local_ml_enabled: res.local_ml_enabled });
}

/** One shared runtime fetch however many cards need it; the server queues the model downloads behind it. */
function fetchLocalMlRuntime() {
  runtimeFetch ??= api.post("/local-ml/runtime", {}).finally(() => {
    runtimeFetch = null;
  });
  return runtimeFetch;
}

async function downloadLocalMlModel(feature, { runtimeOnly = false } = {}) {
  if (mlDownloads.has(feature)) return;
  mlDownloads.add(feature);
  const el = $("local-ml-section");
  if (el && sectionStatus) renderLocalMlSection(el, sectionStatus);
  try {
    if (S.localMlFeatures[feature]?.runtime_ok === false) await fetchLocalMlRuntime();
    if (!runtimeOnly) applyLocalMlResponse(await api.post(`/local-ml/${feature}/download`, {}));
  } catch (e) {
    toast(e.message || "Download failed", true);
  }
  mlDownloads.delete(feature);
  await loadLocalMLSection(); // flips the card to a toggle
}

/** Fetch every small model still missing, one after another; the server takes one download at a time anyway. */
async function downloadLocalMlGroup() {
  const todo = Object.entries(settingsFeatures(S.localMlFeatures))
    .filter(([f, info]) => !LOCAL_ML_STANDALONE.has(f) && mlNeedsDownload(info) && !mlDownloads.has(f))
    .map(([f]) => f);
  if (!todo.length) return;
  for (const f of todo) mlDownloads.add(f);
  const el = $("local-ml-section");
  if (el && sectionStatus) renderLocalMlSection(el, sectionStatus);
  const failed = [];
  try {
    if (todo.some((f) => S.localMlFeatures[f]?.runtime_ok === false)) await fetchLocalMlRuntime();
  } catch (e) {
    toast(e.message || "Runtime download failed", true);
    for (const f of todo) mlDownloads.delete(f);
    return loadLocalMLSection();
  }
  for (const f of todo) {
    try {
      if (!S.localMlFeatures[f]?.present) applyLocalMlResponse(await api.post(`/local-ml/${f}/download`, {}));
    } catch (_e) {
      failed.push(LOCAL_ML_LABELS[f] || f);
    }
    mlDownloads.delete(f);
    await loadLocalMLSection().catch(() => {}); // each row turns into a checkbox as its model lands
  }
  if (failed.length) toast(`Download failed: ${failed.join(", ")}`, true);
}

async function toggleLocalMlEnabled(feature, on) {
  try {
    applyLocalMlResponse(await api.post(`/local-ml/${feature}/enabled`, { enabled: on }));
  } catch (_e) {
    toast("Failed to toggle", true);
  }
  loadLocalMLSection();
}

const TOOL_DEFS = [
  {
    id: "direct_scene",
    name: "Pre-Writer Fragments",
    desc: "Runs mood, scene, decision, and agentic fragments. Updates state set to “Before the Writer.”",
  },
  {
    id: "editor_apply_patch",
    name: "Output Auditor",
    desc: "Checks the draft for unwanted phrases and repetition, then edits the flagged text.",
  },
];

export const AUDIT_TYPE_DEFS = [
  { key: "banned_phrases", label: "Banned phrases", title: "Flag phrases from the Phrase Bank." },
  {
    key: "repetitive_openers",
    label: "Repetitive openers",
    title: "Flag many consecutive sentences that start the same way.",
  },
  {
    key: "repetitive_templates",
    label: "Repetitive templates",
    title: "Flag sentences sharing the same structural template.",
  },
  { key: "contrastive_negation", label: "Contrastive negation", title: "Flag `not X, but Y` constructions." },
  { key: "phrase_repetition", label: "Phrase repetition", title: "Flag exact phrases echoed across recent messages." },
  {
    key: "structural_repetition",
    label: "Structural repetition",
    title: "Flag messages that share a similar block structure.",
  },
  {
    key: "anti_echo",
    label: "Anti-echo",
    title: 'Flag questions that parrot the user\'s last message back (e.g. "Ice cream?").',
  },
  {
    key: "negated_narration",
    label: "Negated narration",
    title: "Flag repeated negative descriptions in narration, such as “She doesn't answer.”",
  },
  {
    key: "subject_fixation",
    label: "Subject fixation",
    title:
      "Reduce repeated descriptions (e.g. violet eyes) and recurring incidental mentions in narration. Preserve important actions and dialogue. Needs the Subject Analyzer.",
  },
];

function toggleToolsPanel() {
  if (isUtilityPanelOpen("tools-panel")) {
    closeUtilityPanel("tools-panel");
  } else {
    openUtilityPanel("tools-panel", renderToolsPanel);
  }
}

async function toggleWorkflowEnabled(wid, on) {
  try {
    const res = await api.post(`/workflows/${wid}/enabled`, { enabled: on });
    if (res && typeof res.workflow_enabled === "object") applySettings({ workflow_enabled: res.workflow_enabled });
  } catch (_e) {
    toast("Could not save the workflow setting.", true);
  }
  renderToolsPanel();
}

function buildWorkflowToggleRows() {
  if (!S.workflowManifest.length) return "";
  const g = S.settings?.workflows_globally_enabled;
  const globalOn = g === undefined ? true : Boolean(g);

  const masterRow = toggleCard(
    globalOn,
    "Secondary Workflows",
    'data-wf-action="settings:workflowsGlobal" data-wf-on="change"',
    '<div class="tool-card-desc">Enables the workflows selected below.</div>',
  );

  const panels = new Map(S.workflowToolsPanelRenderers.map(({ workflowId, render }) => [workflowId, render]));

  const workflowRows = S.workflowManifest
    .map((w) => {
      const effOn = effectiveWorkflowEnabled(w.id);
      let body = "";
      if (!globalOn) {
        body = '<div class="tool-card-desc"><em>Secondary Workflows is off.</em></div>';
      } else if (effOn && panels.has(w.id)) {
        try {
          const piece = panels.get(w.id)();
          if (typeof piece === "string") body = piece;
        } catch (e) {
          console.error("workflow tools-panel renderer threw:", e);
        }
      }
      return toggleCard(
        effOn,
        esc(w.display_name || w.id),
        `${globalOn ? "" : "disabled"} data-wf-action="settings:workflowEnabled" data-wf-on="change" data-workflow-id="${w.id}"`,
        body,
        globalOn ? "" : ' style="opacity:0.5"',
      );
    })
    .join("");

  return masterRow + workflowRows;
}

// A pass's "Individual fragment processing" box: one LLM call per fragment instead of one combined call.
function individualFragmentsBox(what, checked, action) {
  return `<div class="lg-config">
             <label class="lg-enforce-label" title="${what} This can improve focus but takes longer.">
               <input type="checkbox" ${checked ? "checked" : ""} data-wf-action="settings:${action}" data-wf-on="change">
               Individual fragment processing
             </label>
           </div>`;
}

export function renderToolsPanel() {
  $("agent-enable-chk").checked = S.agentEnabled;
  $("tools-panel-btn").style.opacity = S.agentEnabled ? "1" : "0.5";

  const alOn = S.agenticLorebookEnabled;
  const agenticLorebookCard = toggleCard(
    alOn,
    "Agentic Lorebook",
    'data-wf-action="settings:agenticLorebook" data-wf-on="change"',
    '<div class="tool-card-desc">The Director selects lorebook entries using the scene, entry names, and keywords.</div>',
  );

  const cardById = {};
  for (const t of TOOL_DEFS) {
    const on = !!S.enabledTools[t.id];
    const auditChecks = AUDIT_TYPE_DEFS.map(
      (a) => `<label class="lg-enforce-label" title="${a.title}">
               <input type="checkbox" ${S.editorAuditToggles[a.key] !== false ? "checked" : ""} data-wf-action="settings:auditType" data-wf-on="change" data-audit-key="${a.key}">
               ${a.label}
             </label>`,
    ).join("");
    let extras = "";
    if (t.id === "editor_apply_patch" && on)
      extras = `<div class="lg-config">
             <div class="audit-types">${auditChecks}</div>
             <div class="audit-options">
               <label class="lg-enforce-label" title="Show additions in green and deletions in red with a strikethrough.">
                 <input type="checkbox" ${S.showEditorDiff ? "checked" : ""} data-wf-action="settings:editorDiff" data-wf-on="change">
                 Show diff highlights
               </label>
               <label class="lg-enforce-label" title="Check the reply after the Editor applies recast and rewrite fragments.">
                 <input type="checkbox" ${S.editorAuditAfterFragments ? "checked" : ""} data-wf-action="settings:editorAuditAfterFragments" data-wf-on="change">
                 Run after Fragments
               </label>
             </div>
           </div>`;
    else if (t.id === "direct_scene" && on)
      extras = individualFragmentsBox(
        "The Director makes a separate model call for each scene fragment.",
        S.directorIndividualFragments,
        "individualFragments",
      );
    cardById[t.id] = toggleCard(
      on,
      t.name,
      `data-wf-action="settings:toolEnabled" data-wf-on="change" data-tool-id="${t.id}"`,
      `<div class="tool-card-desc">${t.desc}</div>${extras}`,
    );
  }

  const editorOn = S.editorReplyEditsEnabled;
  const editorCard = toggleCard(
    editorOn,
    "Post-Writer Fragments",
    'data-wf-action="settings:editorEnabled" data-wf-on="change"',
    `<div class="tool-card-desc">Runs recast, rewrite, and feedback fragments. Updates state set to “After the reply.”</div>${
      editorOn
        ? individualFragmentsBox(
            "The Editor makes a separate model call for each fragment.",
            S.editorIndividualFragments,
            "editorIndividualFragments",
          )
        : ""
    }`,
  );

  $("tools-list").classList.toggle("workflows-off", !S.agentEnabled);
  $("tools-list").innerHTML =
    divider("Director") +
    cardById.direct_scene +
    agenticLorebookCard +
    divider("Editor") +
    editorCard +
    cardById.editor_apply_patch;

  const secEl = $("tools-list-secondary");
  if (secEl) {
    secEl.innerHTML =
      buildWorkflowToggleRows() ||
      `<div style="color:var(--text-muted);font-size:var(--fs-sm);padding:8px 0;">No workflows registered.</div>`;
  }
}

export async function showPhraseBankModal() {
  const groups = await api.get("/phrase-bank");

  const groupRows = groups
    .map((g) => {
      const isRegex = g.kind === "regex";
      const body = isRegex
        ? `<code class="phrase-regex-pattern">${esc(g.pattern)}</code>`
        : g.variants.map((v) => `<span class="phrase-variant">${esc(v)}</span>`).join("");
      const shape = isRegex ? "regex" : `${g.variants.length} variant${g.variants.length !== 1 ? "s" : ""}`;
      const occurrences = g.min_occurrences > 1 ? `${g.min_occurrences}+ per reply` : "";
      const count = [shape, occurrences, g.instruction ? "custom edit" : ""].filter(Boolean).join(" · ");
      const title = [isRegex ? g.pattern : "", g.instruction ? `Edit instruction: ${g.instruction}` : ""]
        .filter(Boolean)
        .join("\n");
      return `
    <div class="phrase-group-item" data-wf-action="settings:editPhraseGroup" data-id="${g.id}"${title ? ` title="${escAttr(title)}"` : ""}>
      <div class="phrase-group-variants">${body}</div>
      <div class="phrase-group-count">${count}</div>
    </div>
  `;
    })
    .join("");

  showModal(`
    <div class="modal-title-row">
      <div>
        <h2>Phrase Bank</h2>
        <p class="modal-subtitle">Manage banned/overused phrase groups. Click a group to edit it.</p>
      </div>
      <div class="modal-title-actions">
        <button class="btn btn-sm" data-wf-action="settings:newPhraseGroup">+ New group</button>
      </div>
    </div>

    <div id="phrase-bank-list" class="phrase-group-list">
      ${groupRows.length ? groupRows : '<div class="phrase-bank-empty">No phrase groups yet</div>'}
    </div>

    <div id="phrase-suggest-section" class="phrase-suggest-section"></div>
  `);
  _loadSuggestions();
}

// -- Suggested: phrases and shapes mined from model replies across every chat --

const SUGGESTION_POLL_MS = 4000;
const LS_SUGGESTIONS_OPEN = "ar-phrase-suggest-open";
let _suggestions = new Map();
let _suggestionLoad = 0;

function _suggestionsOpen() {
  return localStorage.getItem(LS_SUGGESTIONS_OPEN) !== "0";
}

function togglePhraseSuggestions(header) {
  const open = header.getAttribute("aria-expanded") !== "true";
  header.setAttribute("aria-expanded", String(open));
  document.getElementById("phrase-suggest-body")?.toggleAttribute("hidden", !open);
  try {
    localStorage.setItem(LS_SUGGESTIONS_OPEN, open ? "1" : "0");
  } catch {}
}

function _ordinal(n) {
  return ["1st", "2nd", "3rd"][n] || `${n + 1}th`;
}

function _suggestionCard(s) {
  const { stats } = s;
  const badge =
    s.lane === "new"
      ? '<span class="phrase-suggest-badge phrase-suggest-new">New</span>'
      : '<span class="phrase-suggest-badge">Long-standing</span>';
  const examples = s.examples.map((e) => `<li>${esc(e)}</li>`).join("");
  const slots = s.fillers.filter((f) => f.top.length);
  const fillers = slots
    .map((f, i) => {
      const top = f.top.slice(0, 5).map(([text, n]) => `${esc(text)} ${n}`);
      return `<div>${slots.length > 1 ? `${_ordinal(i)} … ` : ""}${top.join(" · ")}</div>`;
    })
    .join("");
  return `
    <div class="phrase-suggest-item">
      <div class="phrase-suggest-head"><span class="phrase-suggest-label">${esc(s.label)}</span>${badge}</div>
      <div>${stats.spread} characters · ${stats.card_observed} in card text, ${stats.card_expected.toFixed(1)} expected</div>
      ${examples ? `<ul class="phrase-suggest-examples">${examples}</ul>` : ""}
      ${fillers}
      <div class="phrase-suggest-actions">
        <button class="btn btn-sm" data-wf-action="phrase-suggestion:dismiss" data-suggestion-id="${s.id}">Dismiss</button>
        <button class="btn btn-sm btn-accent" data-wf-action="phrase-suggestion:add" data-suggestion-id="${s.id}">Add</button>
      </div>
    </div>`;
}

function _suggestionStatus(data) {
  if (data.refreshing) return "Searching your chats…";
  const status = data.last_run?.last_status || "";
  if (status.startsWith("skipped: ")) return `Not enough data yet: ${status.slice(9)}.`;
  if (status.startsWith("error: ")) return "The last search failed. Details are in the server log.";
  if (data.last_run?.last_run_at) {
    const when = new Date(data.last_run.last_run_at).toLocaleString();
    return data.suggestions.length ? `Last searched ${when}.` : `No new suggestions. Last searched ${when}.`;
  }
  return "Find phrases and sentence patterns the model overuses across your chats.";
}

async function _loadSuggestions() {
  const load = ++_suggestionLoad;
  let data;
  try {
    data = await api.get("/phrase-bank/suggestions");
  } catch {
    return;
  }
  const section = document.getElementById("phrase-suggest-section");
  // A newer load owns the section, or the modal has closed.
  if (load !== _suggestionLoad || !section) return;
  _suggestions = new Map(data.suggestions.map((s) => [s.id, s]));
  const open = _suggestionsOpen();
  const count = data.suggestions.length ? `<span class="phrase-suggest-count">${data.suggestions.length}</span>` : "";
  section.innerHTML = `
    <div class="modal-heading" role="heading" aria-level="3">
      <button type="button" class="phrase-suggest-toggle" aria-expanded="${open}" aria-controls="phrase-suggest-body"
        data-wf-action="phrase-suggestion:toggle"><span class="phrase-suggest-arrow">${CHEVRON_RIGHT_ICON}</span>Suggested${count}</button>
    </div>
    <div id="phrase-suggest-body" class="phrase-suggest-body"${open ? "" : " hidden"}>
      <div class="phrase-suggest-bar">
        <span>${esc(_suggestionStatus(data))}</span>
        <button class="btn btn-sm" data-wf-action="phrase-suggestion:refresh"${data.refreshing ? " disabled" : ""}>Find suggestions</button>
      </div>
      ${data.suggestions.map(_suggestionCard).join("")}
    </div>`;
  if (data.refreshing) setTimeout(() => load === _suggestionLoad && _loadSuggestions(), SUGGESTION_POLL_MS);
}

async function refreshPhraseSuggestions(el) {
  el.disabled = true;
  try {
    await api.post("/phrase-bank/suggestions/refresh", {});
  } catch (e) {
    el.disabled = false;
    toast(`Failed to start: ${e.message}`, true);
    return;
  }
  _loadSuggestions();
}

function addPhraseSuggestion(el) {
  const suggestion = _suggestions.get(Number(el.dataset.suggestionId));
  if (suggestion) showAddPhraseGroupModal(null, { kind: "regex", pattern: suggestion.pattern }, suggestion);
}

async function dismissPhraseSuggestion(el) {
  const id = Number(el.dataset.suggestionId);
  el.disabled = true;
  try {
    await api.post(`/phrase-bank/suggestions/${id}/dismiss`, {});
  } catch (e) {
    el.disabled = false;
    toast(`Failed to dismiss: ${e.message}`, true);
    return;
  }
  _suggestions.delete(id);
  el.closest(".phrase-suggest-item")?.remove();
  toast("Suggestion dismissed");
}

const PHRASE_OCCURRENCES_MAX = 99;

/** A group's occurrence count, clamped to 1..max; blank or junk reads as 1. */
function _clampOccurrences(value) {
  return Math.min(PHRASE_OCCURRENCES_MAX, Math.max(1, Math.round(Number(value)) || 1));
}

/** What a group's occurrence count means, in a few words. */
function _occurrenceHint(n) {
  if (n <= 1) return "Flagged every time.";
  return `Allowed ${{ 2: "once", 3: "twice" }[n] || `${n - 1} times`} per reply.`;
}

function _variantRow(v = "") {
  return `
    <div class="variant-row">
      <input type="text" class="variant-input" value="${escAttr(v)}" placeholder="e.g., a mix of" aria-label="Variant"
        data-wf-action="settings:variantKey" data-wf-on="keydown">
      <button type="button" class="btn-icon variant-remove" data-wf-action="settings:removeVariant" title="Remove" aria-label="Remove variant">${CLOSE_ICON}</button>
    </div>`;
}

const REGEX_CHEATSHEET = [
  ["(thick|heavy|charged)", "any one of these words"],
  ["colou?r", "<code>?</code> makes the character before it optional"],
  ["(ever so )?slightly", "<code>?</code> after a group makes the whole group optional"],
  ["\\s+", "flexible spacing"],
  ["\\bword\\b", "whole word only, not inside another"],
  ["\\w+", "one word"],
  [".*?", "any text in between, shortest match"],
  ["[.,!?]", "any one of the listed characters"],
  ["\\.\\.\\.", "escape special characters with <code>\\</code>, here a literal “...”"],
];

function showAddPhraseGroupModal(editId = null, group = null, suggestion = null) {
  const isEdit = editId !== null;
  const kind = group?.kind === "regex" ? "regex" : "literal";
  const variants = group?.variants || [];
  const pattern = group?.pattern || "";
  const instruction = group?.instruction || "";
  const occurrences = _clampOccurrences(group?.min_occurrences);

  const deleteButton = isEdit
    ? `<button class="btn btn-danger" data-wf-action="settings:deletePhraseGroup" data-id="${editId}">Delete</button>`
    : "";

  const subtitle = suggestion
    ? `Suggested from your chats: <span class="phrase-suggest-label">${esc(suggestion.label)}</span>`
    : "A group is either a set of equivalent literal variants <em>or</em> a single regular expression — never both.";

  const cheatsheet = REGEX_CHEATSHEET.map(([code, what]) => `<code>${esc(code)}</code><span>${what}</span>`).join("");

  showModal(`
    <h2>${isEdit ? "Edit" : "New"} phrase group</h2>
    <p class="modal-subtitle">${subtitle}</p>

    <div class="phrase-mode-toggle" id="phrase-mode-toggle"${suggestion ? " hidden" : ""}>
      <button type="button" class="phrase-mode-btn ${kind === "literal" ? "active" : ""}" data-mode="literal" data-wf-action="settings:phraseMode">Literal variants</button>
      <button type="button" class="phrase-mode-btn ${kind === "regex" ? "active" : ""}" data-mode="regex" data-wf-action="settings:phraseMode">Regular expression</button>
    </div>

    <section class="pg-section" id="phrase-literal-panel"${kind === "regex" ? " hidden" : ""}>
      <label>Variants</label>
      <div id="variant-list" class="pg-variants">
        ${variants.map((v) => _variantRow(v)).join("") || _variantRow("")}
      </div>
      <button type="button" class="pg-add-variant" data-wf-action="settings:addVariant">+ Add variant</button>
    </section>

    <section class="pg-section" id="phrase-regex-panel"${kind === "regex" ? "" : " hidden"}>
      <label for="phrase-regex-input">Pattern</label>
      <input type="text" id="phrase-regex-input" class="phrase-regex-input" spellcheck="false"
        value="${escAttr(pattern)}" placeholder="e.g., the air (is|was) (thick|heavy|charged)"
        data-wf-action="settings:phraseRegexInput" data-wf-on="input">
      <div id="phrase-regex-error" class="phrase-regex-error"></div>
      <details class="pg-cheatsheet">
        <summary><span class="phrase-suggest-arrow">${CHEVRON_RIGHT_ICON}</span>Regex cheatsheet</summary>
        <p>Matched case-insensitively, one sentence at a time.</p>
        <div class="pg-cheatsheet-grid">${cheatsheet}</div>
      </details>
    </section>

    <section class="pg-rules">
      <div class="pg-occurrence">
        <div class="pg-occurrence-text">
          <label for="phrase-occurrence-input">Flag at occurrence</label>
          <div class="pg-hint" id="phrase-occurrence-hint"></div>
        </div>
        <div class="pg-stepper">
          <button type="button" data-wf-action="settings:phraseOccurrenceStep" data-step="-1" aria-label="Fewer occurrences">−</button>
          <input type="number" id="phrase-occurrence-input" min="1" max="${PHRASE_OCCURRENCES_MAX}" step="1" inputmode="numeric"
            value="${occurrences}" data-wf-action="settings:phraseOccurrenceInput" data-wf-on="input change">
          <button type="button" data-wf-action="settings:phraseOccurrenceStep" data-step="1" aria-label="More occurrences">+</button>
        </div>
      </div>

      <div class="field pg-instruction">
        <label for="phrase-instruction-input">Edit instruction</label>
        <textarea id="phrase-instruction-input" class="autosize" style="--rows: 2" maxlength="500"
          placeholder="Optional, e.g. Replace it with a plain dialogue tag; keep the rest of the sentence.">${esc(instruction)}</textarea>
        <div class="pg-hint">Leave empty to rewrite the whole sentence.</div>
      </div>
    </section>

    <div class="modal-actions">
      ${deleteButton}
      <button class="btn" data-wf-action="settings:phraseBank">Cancel</button>
      <button class="btn btn-accent" id="phrase-save-btn" data-wf-action="settings:savePhraseGroup" data-id="${editId ?? ""}"${suggestion ? ` data-suggestion-id="${suggestion.id}"` : ""}>${isEdit ? "Save" : suggestion ? "Add" : "Create"}</button>
    </div>
  `);
  setModalDismiss(showPhraseBankModal);

  _syncPhraseOccurrences();
  _refreshPhraseSaveState();
}

function _phraseOccurrences() {
  return _clampOccurrences(document.getElementById("phrase-occurrence-input")?.value);
}

/** Match the stepper's buttons and hint to the count; *commit* also writes the clamped count back into the field. */
function _syncPhraseOccurrences({ commit = false } = {}) {
  const input = document.getElementById("phrase-occurrence-input");
  const n = _phraseOccurrences();
  if (commit) input.value = String(n);
  const [less, more] = input.parentElement.querySelectorAll("button");
  less.disabled = n <= 1;
  more.disabled = n >= PHRASE_OCCURRENCES_MAX;
  document.getElementById("phrase-occurrence-hint").textContent = _occurrenceHint(n);
}

function _stepPhraseOccurrences(el) {
  document.getElementById("phrase-occurrence-input").value = String(_phraseOccurrences() + Number(el.dataset.step));
  _syncPhraseOccurrences({ commit: true });
}

function _phraseMode() {
  const active = document.querySelector(".phrase-mode-btn.active");
  return active ? active.dataset.mode : "literal";
}

function _refreshPhraseSaveState() {
  const saveBtn = document.getElementById("phrase-save-btn");
  const errEl = document.getElementById("phrase-regex-error");
  const input = document.getElementById("phrase-regex-input");

  if (_phraseMode() !== "regex") {
    if (errEl) errEl.textContent = "";
    if (input) input.classList.remove("invalid");
    if (saveBtn) saveBtn.disabled = false;
    return;
  }

  const value = input ? input.value : "";
  const result = validate.validatePhraseRegex(value);
  const showError = !result.valid && value.trim().length > 0;
  if (errEl) errEl.textContent = showError ? result.error : "";
  if (input) input.classList.toggle("invalid", showError);
  if (saveBtn) saveBtn.disabled = !result.valid;
}

function _addVariantRow() {
  const container = document.getElementById("variant-list");
  container.insertAdjacentHTML("beforeend", _variantRow());
  const row = container.lastElementChild;
  row.querySelector(".variant-input").focus();
  row.scrollIntoView({ behavior: "smooth", block: "nearest" });
}

function _removeVariantRow(btn) {
  const row = btn.closest(".variant-row");
  const rows = document.querySelectorAll("#variant-list .variant-row");
  if (rows.length > 1) {
    const next = row.nextElementSibling || row.previousElementSibling;
    row.remove();
    next?.querySelector(".variant-input")?.focus();
  } else {
    row.querySelector(".variant-input").value = "";
  }
}

/** Enter in a variant moves to the next one, adding a row after the last; Backspace in an empty one removes it. */
function _variantKey(input, event) {
  const row = input.closest(".variant-row");
  if (event.key === "Enter") {
    event.preventDefault();
    const next = row.nextElementSibling?.querySelector(".variant-input");
    if (next) next.focus();
    else if (input.value.trim()) _addVariantRow();
  } else if (
    event.key === "Backspace" &&
    !input.value &&
    document.querySelectorAll("#variant-list .variant-row").length > 1
  ) {
    event.preventDefault();
    const prev = row.previousElementSibling?.querySelector(".variant-input");
    _removeVariantRow(row.querySelector(".variant-remove"));
    prev?.focus();
  }
}

function _setPhraseGroupMode(mode) {
  document.querySelectorAll(".phrase-mode-btn").forEach((b) => {
    b.classList.toggle("active", b.dataset.mode === mode);
  });
  document.getElementById("phrase-literal-panel")?.toggleAttribute("hidden", mode !== "literal");
  document.getElementById("phrase-regex-panel")?.toggleAttribute("hidden", mode !== "regex");
  _refreshPhraseSaveState();
  if (mode === "regex") {
    const input = document.getElementById("phrase-regex-input");
    if (input) input.focus();
  }
}

async function _editPhraseGroup(groupId) {
  const groups = await api.get("/phrase-bank");
  const group = groups.find((g) => g.id === groupId);
  if (group) {
    showAddPhraseGroupModal(groupId, group);
  }
}

function _deletePhraseGroup(groupId) {
  confirmDelete("phrase group", "Delete this phrase group? This cannot be undone.", async () => {
    try {
      await api.del(`/phrase-bank/${groupId}`);
      toast("Phrase group deleted");
      showPhraseBankModal();
    } catch (e) {
      toast(`Failed to delete: ${e.message}`, true);
    }
  });
}

async function _savePhraseGroup(editId) {
  const mode = _phraseMode();
  // Set when the editor was opened from a suggestion: saving accepts it.
  const suggestionId = document.getElementById("phrase-save-btn")?.dataset.suggestionId;
  const instruction = document.getElementById("phrase-instruction-input")?.value.trim() ?? "";
  const min_occurrences = _phraseOccurrences();
  let payload;

  if (mode === "regex") {
    const input = document.getElementById("phrase-regex-input");
    const pattern = input ? input.value.trim() : "";
    const result = validate.validatePhraseRegex(pattern);
    if (!result.valid) {
      toast(result.error, true);
      return;
    }
    payload = { kind: "regex", pattern, variants: [], instruction, min_occurrences };
  } else {
    const variantInputs = document.querySelectorAll("#variant-list .variant-input");
    const variants = Array.from(variantInputs)
      .map((input) => input.value.trim())
      .filter((v) => v.length > 0);

    if (variants.length === 0) {
      toast("At least one variant is required", true);
      return;
    }
    payload = { kind: "literal", variants, pattern: "", instruction, min_occurrences };
  }

  try {
    if (suggestionId) {
      await api.post(`/phrase-bank/suggestions/${suggestionId}/accept`, {
        pattern: payload.pattern,
        instruction,
        min_occurrences,
      });
      toast("Phrase group added");
    } else if (editId) {
      await api.put(`/phrase-bank/${editId}`, payload);
      toast("Phrase group updated");
    } else {
      await api.post("/phrase-bank", payload);
      toast("Phrase group added");
    }
    showPhraseBankModal(); // Refresh the main modal
  } catch (e) {
    toast(`Failed to save: ${e.message}`, true);
  }
}

const CLEANUP_AGES = [
  [0, "Now (everything)"],
  [7, "7 days"],
  [30, "30 days"],
  [90, "90 days"],
];

async function saveAttachmentBudget(el) {
  const mb = Math.max(50, Math.round(Number(el.value) || 0));
  el.value = String(mb);
  await persistSettings({ attachment_cache_budget_bytes: mb * 1048576 });
}

async function showCleanupModal() {
  showModal(`
    <h2>Data Hygiene</h2>
    <div class="field">
      <label for="attach-budget-mb">Image and audio cache limit (MB)</label>
      <input id="attach-budget-mb" type="number" min="50" step="50"
             value="${Math.round((S.settings?.attachment_cache_budget_bytes ?? 524288000) / 1048576)}">
    </div>
    <div class="modal-heading" role="heading" aria-level="3">Reclaim space</div>
    <div class="field">
      <label for="cleanup-days">Older than</label>
      <select id="cleanup-days">
        ${CLEANUP_AGES.map(([d, label]) => `<option value="${d}">${label}</option>`).join("")}
      </select>
    </div>
    <div class="field cleanup-targets">
      <label class="modal-checkbox-label">
        <input type="checkbox" id="cleanup-artifacts" checked>
        <span>Cached images and audio (can be recreated)<span class="cleanup-size" id="cleanup-artifacts-size">…</span></span>
      </label>
      <label class="modal-checkbox-label">
        <input type="checkbox" id="cleanup-logs">
        <span>Agent logs (permanently deleted)<span class="cleanup-size" id="cleanup-logs-size">…</span></span>
      </label>
    </div>
    <div class="modal-actions">
      <span class="modal-action-status" id="cleanup-db" role="status">…</span>
      <button class="btn btn-danger" id="cleanup-go">Clean Up</button>
    </div>
    <div class="modal-heading" role="heading" aria-level="3">Danger zone</div>
    <button class="btn btn-danger btn-block" id="cleanup-reset">⚠️ Reset to Defaults</button>`);

  $("attach-budget-mb").addEventListener("change", (e) => saveAttachmentBudget(e.target));
  $("cleanup-reset").addEventListener("click", showResetConfirmModal);

  const daysEl = $("cleanup-days");
  let stats = null;
  const paint = () => {
    if (!stats) return;
    const picked =
      ($("cleanup-artifacts").checked ? stats.artifacts.bytes : 0) + ($("cleanup-logs").checked ? stats.logs.bytes : 0);
    const total = picked + stats.free_bytes;
    $("cleanup-db").textContent =
      `Database ${formatBytes(stats.db_bytes)} · Estimated space to reclaim ${formatBytes(total)}`;
    $("cleanup-go").disabled = total === 0;
  };
  const refresh = async () => {
    try {
      stats = await api.get(`/storage?days=${daysEl.value}`);
      $("cleanup-artifacts-size").textContent =
        `${formatBytes(stats.artifacts.bytes)} · ${plural(stats.artifacts.count, "item")}`;
      $("cleanup-logs-size").textContent =
        `${formatBytes(stats.logs.bytes)} · ${plural(stats.logs.count, "entry", "entries")}`;
      paint();
    } catch (_e) {
      toast("Failed to read storage usage", true);
    }
  };

  daysEl.addEventListener("change", refresh);
  $("cleanup-artifacts").addEventListener("change", paint);
  $("cleanup-logs").addEventListener("change", paint);
  $("cleanup-go").addEventListener("click", async () => {
    const btn = $("cleanup-go");
    btn.disabled = true;
    btn.textContent = "Cleaning…";
    try {
      const r = await api.post("/storage/cleanup", {
        artifacts: $("cleanup-artifacts").checked,
        logs: $("cleanup-logs").checked,
        days: Number(daysEl.value),
      });
      closeModal();
      const tail = r.compacted ? "" : " in the database. Run cleanup again to shrink the file.";
      toast(`Freed ${formatBytes(r.bytes_reclaimed)}${tail}`);
      notify("attachments");
    } catch (e) {
      toast(`Cleanup failed: ${e.message}`, true);
      btn.disabled = false;
      btn.textContent = "Clean Up";
    }
  });
  await refresh();
}

async function showResetConfirmModal() {
  showSubConfirmModal(
    {
      title: "Reset to Defaults",
      message:
        "This will reset the active profile's fragments, phrase bank, Prompt Layout and switches, and all Settings and endpoints, to their original default values. Other profiles, characters, conversations and lorebooks are kept.",
      confirmText: "Reset",
    },
    async () => {
      try {
        await api.post("/reset", { confirm: true });
        toast("Reset successful — reloading…");
        reloadPage();
      } catch (e) {
        toast(`Failed to reset: ${e.message}`, true);
      }
    },
  );
}

// Shown as the whole map, sent as the one flag: the server keeps a concurrent change to any other tool, such as the
// assistant's, that this tab has not seen yet.
function saveToolFlag(id, on) {
  const shown = { enabled_tools: { ...S.enabledTools, [id]: on } };
  return persistSettings(shown, renderToolsPanel, { enabled_tools: { [id]: on } });
}

registerActions("settings", {
  theme: (el) => applyTheme(el.value),
  accessPasswordKey: (_el, e) => e.key === "Enter" && setAccessPassword(),
  accessPasswordSet: () => setAccessPassword(),
  toggleToolsPanel: () => toggleToolsPanel(),
  agentEnabled: (el) => persistSettings({ enable_agent: el.checked }, renderToolsPanel),
  toolEnabled: (el) => saveToolFlag(el.dataset.toolId, el.checked),
  auditType: (el) =>
    persistSettings(
      { editor_audit_toggles: { ...S.editorAuditToggles, [el.dataset.auditKey]: el.checked } },
      renderToolsPanel,
    ),
  editorDiff: (el) => persistSettings({ show_editor_diff: el.checked }, renderToolsPanel),
  individualFragments: (el) => persistSettings({ director_individual_fragments: el.checked }, renderToolsPanel),
  editorEnabled: (el) => persistSettings({ editor_reply_edits_enabled: el.checked }, renderToolsPanel),
  editorIndividualFragments: (el) => persistSettings({ editor_individual_fragments: el.checked }, renderToolsPanel),
  editorAuditAfterFragments: (el) => persistSettings({ editor_audit_after_fragments: el.checked }, renderToolsPanel),
  agenticLorebook: (el) => persistSettings({ agentic_lorebook_enabled: el.checked }, renderToolsPanel),
  workflowsGlobal: (el) => persistSettings({ workflows_globally_enabled: el.checked }, renderToolsPanel),
  workflowEnabled: (el) => toggleWorkflowEnabled(el.dataset.workflowId, el.checked),
  phraseBank: () => showPhraseBankModal(),
  newPhraseGroup: () => showAddPhraseGroupModal(),
  editPhraseGroup: (el) => _editPhraseGroup(Number(el.dataset.id)),
  deletePhraseGroup: (el) => _deletePhraseGroup(el.dataset.id),
  savePhraseGroup: (el) => _savePhraseGroup(el.dataset.id || null),
  phraseMode: (el) => _setPhraseGroupMode(el.dataset.mode),
  phraseRegexInput: () => _refreshPhraseSaveState(),
  addVariant: () => _addVariantRow(),
  removeVariant: (el) => _removeVariantRow(el),
  variantKey: (el, event) => _variantKey(el, event),
  phraseOccurrenceStep: (el) => _stepPhraseOccurrences(el),
  phraseOccurrenceInput: (_el, event) => _syncPhraseOccurrences({ commit: event.type === "change" }),
});

registerActions("phrase-suggestion", {
  toggle: (el) => togglePhraseSuggestions(el),
  refresh: (el) => refreshPhraseSuggestions(el),
  add: (el) => addPhraseSuggestion(el),
  dismiss: (el) => dismissPhraseSuggestion(el),
});
