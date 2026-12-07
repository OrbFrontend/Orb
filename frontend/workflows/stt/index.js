import {
  api,
  esc,
  escAttr,
  getActiveConvId,
  insertComposerText,
  localMlReady,
  refreshLocalMlStatus,
  registerAction,
  registerWorkflowComposerControl,
  registerWorkflowToolsPanelCard,
  submitComposer,
  subscribe,
  toast,
} from "/static/workflow_api.js";
import { chunks, micAvailable, openRecording, pcmBase64 } from "./recorder.js";

const WORKFLOW_ID = "stt";
const FEATURE = "speech_recognizer";
const CARD_BODY_ID = "stt-card-config";
const MAX_MS = 5 * 60 * 1000;
const MIN_SECONDS = 0.4;
// The click a touch release fires lands within this many milliseconds of it.
const TOUCH_CLICK_MS = 700;
const MIC_ICON = `<svg class="ui-icon" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round" width="18" height="18" aria-hidden="true" focusable="false"><rect x="9" y="3" width="6" height="11" rx="3"/><path d="M5 11a7 7 0 0 0 14 0M12 18v3"/></svg>`;

let phase = "idle"; // idle | opening | recording
let mode = "toggle"; // hold (touch) | toggle (mouse, pen, keyboard)
let session = null;
let releaseWhileOpening = "";
let limitTimer = null;
let lastTouchEnd = 0;
let pending = 0;
let queue = Promise.resolve();

let config = { language: "", auto_send: false };
let languages = [];
let status = null;
let busy = "";

function micTitle() {
  if (phase !== "idle") return `${mode === "hold" ? "Release" : "Click"} to ${config.auto_send ? "send" : "finish"}`;
  return "Dictate";
}

function micHtml() {
  if (!localMlReady(FEATURE) || !micAvailable()) return "";
  return `<button type="button" class="stt-mic ui-send" data-composer-replaces-send data-stt-mic
    data-wf-action="${WORKFLOW_ID}:mic" data-wf-on="click pointerdown pointerup pointercancel contextmenu">${MIC_ICON}</button>`;
}

function paintMic() {
  for (const el of document.querySelectorAll("[data-stt-mic]")) {
    el.classList.toggle("ui-send", phase === "idle");
    el.classList.toggle("ui-stop", phase !== "idle");
    el.classList.toggle("stt-busy", phase === "idle" && pending > 0);
    el.title = micTitle();
    el.setAttribute("aria-label", micTitle());
    el.setAttribute("aria-pressed", String(phase !== "idle"));
  }
}

function micError(e) {
  if (e?.name === "NotAllowedError") return "Microphone access was refused.";
  if (e?.name === "NotFoundError") return "No microphone was found.";
  return e?.message || "Could not open the microphone.";
}

async function begin(how) {
  if (phase !== "idle") return;
  const convId = getActiveConvId();
  if (convId == null) return;
  mode = how;
  phase = "opening";
  releaseWhileOpening = "";
  paintMic();
  let opened;
  try {
    opened = await openRecording();
  } catch (e) {
    phase = "idle";
    paintMic();
    toast(micError(e), true);
    return;
  }
  session = { ...opened, convId };
  phase = "recording";
  paintMic();
  if (releaseWhileOpening) end(releaseWhileOpening === "cancel");
  else limitTimer = setTimeout(() => end(false, "Recording stopped at 5 minutes."), MAX_MS);
}

function end(cancel, note = "") {
  if (phase === "opening") {
    releaseWhileOpening = cancel ? "cancel" : "finish";
    return;
  }
  if (phase !== "recording") return;
  clearTimeout(limitTimer);
  const take = session;
  session = null;
  phase = "idle";
  paintMic();
  if (cancel) {
    take.cancel();
    return;
  }
  if (take.seconds() < MIN_SECONDS) {
    take.cancel();
    if (mode === "hold") toast("Hold to speak.");
    return;
  }
  if (note) toast(note);
  // The microphone closes now; only the transcription waits its turn behind earlier takes.
  const samples = take.finish();
  samples.catch(() => {});
  pending++;
  paintMic();
  queue = queue.then(() => transcribe(samples, take.convId));
}

/** Drop a recording in progress, saying so when *why* is given. */
function discard(why = "") {
  if (phase === "idle") return;
  end(true);
  if (why) toast(why);
}

async function transcribe(samples, convId) {
  let parts;
  try {
    parts = chunks(await samples);
  } catch (e) {
    console.warn("stt: recording could not be decoded", e);
    toast(e?.message || "The recording could not be read.", true);
    pending--;
    paintMic();
    return;
  }
  let failed = 0;
  let reason = "";
  let wrote = false;
  for (const piece of parts) {
    try {
      const { text } = await api.post(`/workflows/${WORKFLOW_ID}/query`, {
        action: "transcribe",
        audio: await pcmBase64(piece),
      });
      if (text && !insertComposerText(text, convId)) {
        toast("That conversation was deleted, so the dictation was dropped.", true);
        break;
      }
      wrote ||= Boolean(text);
    } catch (e) {
      console.warn("stt: transcription failed", e);
      failed++;
      reason ||= e?.message || "Transcription failed.";
    }
  }
  pending--;
  paintMic();
  if (failed)
    toast(parts.length > 1 ? `${failed} of ${parts.length} parts were not transcribed. ${reason}` : reason, true);
  // A partial transcript stays in the box to fix; a later take, recording or queued, sends everything when it finishes.
  else if (wrote && config.auto_send && pending === 0 && phase === "idle") submitComposer(convId);
}

function onMic(el, e) {
  if (e.type === "contextmenu") {
    e.preventDefault();
    return;
  }
  if (e.type === "pointerdown") {
    // Focus stays in the message box, so Enter sends and each insertion is one undo step.
    e.preventDefault();
    if (e.pointerType !== "touch") return;
    el.setPointerCapture?.(e.pointerId);
    begin("hold");
    return;
  }
  if (e.type === "pointerup" || e.type === "pointercancel") {
    if (e.pointerType !== "touch") return;
    lastTouchEnd = performance.now();
    end(e.type === "pointercancel");
    return;
  }
  if (performance.now() - lastTouchEnd < TOUCH_CLICK_MS) return;
  if (phase === "idle") begin("toggle");
  else end(false);
}

// ---- Tools panel card -----------------------------------------------------------------------------------------------

const info = () => status?.features?.[FEATURE];

const languageName = (() => {
  let names = null;
  try {
    names = new Intl.DisplayNames([navigator.language || "en"], { type: "language" });
  } catch (_e) {}
  return (code) => {
    try {
      return names?.of(code) || code;
    } catch (_e) {
      return code;
    }
  };
})();

function setupHtml() {
  const f = info();
  if (!f) return "";
  if (!f.deps_ok)
    return `<div class="tool-card-desc"><em>${esc(f.reason || "ML extras are not installed.")}</em></div>`;
  if (busy) return `<div class="tool-card-desc"><em>${esc(busy)}</em></div>`;
  if (!f.present)
    return `<button class="btn btn-sm tool-card-btn" data-wf-action="${WORKFLOW_ID}:setup">Download speech recognizer (${f.size_mb} MB)</button>`;
  if (f.enabled === false)
    return `<button class="btn btn-sm tool-card-btn" data-wf-action="${WORKFLOW_ID}:setup">Turn on speech recognizer</button>`;
  return "";
}

function micNote() {
  if (micAvailable()) return "";
  const why = window.isSecureContext ? "This browser cannot record audio." : "Microphone needs HTTPS or localhost.";
  return `<div class="tool-card-desc"><em>${why}</em></div>`;
}

function languageHtml() {
  if (!localMlReady(FEATURE) || !languages.length) return "";
  const options = languages
    .map((code) => [code, languageName(code)])
    .sort((a, b) => a[1].localeCompare(b[1]))
    .map(
      ([code, name]) =>
        `<option value="${escAttr(code)}"${code === config.language ? " selected" : ""}>${esc(name)}</option>`,
    )
    .join("");
  return `<label class="stt-language">Language
      <select data-wf-action="${WORKFLOW_ID}:language" data-wf-on="change">
        <option value=""${config.language ? "" : " selected"}>Detect</option>${options}
      </select>
    </label>`;
}

function autoSendHtml() {
  if (!localMlReady(FEATURE)) return "";
  return `<label class="lg-enforce-label" title="Off: the transcript waits in the message box for you to send it.">
    <input type="checkbox"${config.auto_send ? " checked" : ""} data-wf-action="${WORKFLOW_ID}:autoSend" data-wf-on="change">
    Auto-send when dictation finishes
  </label>`;
}

const cardBody = () => `${setupHtml()}${micNote()}${languageHtml()}${autoSendHtml()}`;

function refreshCard() {
  const el = document.getElementById(CARD_BODY_ID);
  if (el) el.innerHTML = cardBody();
}

async function loadLanguages() {
  if (!localMlReady(FEATURE)) {
    languages = [];
    return;
  }
  if (languages.length) return;
  try {
    languages = (await api.post(`/workflows/${WORKFLOW_ID}/query`, { action: "languages" }))?.languages || [];
  } catch (e) {
    console.warn("stt: languages failed", e);
  }
}

let statusLoading = null;
function loadStatus() {
  statusLoading ??= (async () => {
    try {
      status = await refreshLocalMlStatus();
    } catch (e) {
      console.warn("stt: status failed", e);
    }
    await loadLanguages();
    refreshCard();
  })().finally(() => {
    statusLoading = null;
  });
  return statusLoading;
}

async function loadConfig() {
  try {
    const saved = (await api.get(`/workflows/${WORKFLOW_ID}/config`))?.config;
    config = { language: saved?.language || "", auto_send: saved?.auto_send === true };
  } catch (e) {
    console.warn("stt: config load failed", e);
  }
  refreshCard();
}

async function setup() {
  if (busy) return;
  const f = info();
  try {
    if (!f?.present) {
      busy = `Downloading the speech recognizer (${f?.size_mb || "?"} MB).`;
      refreshCard();
      await api.post(`/local-ml/${FEATURE}/download`, {});
    }
    status = await refreshLocalMlStatus();
    if (info()?.enabled === false) await api.post(`/local-ml/${FEATURE}/enabled`, { enabled: true });
  } catch (e) {
    toast(e?.message || "Could not set up the speech recognizer.", true);
  } finally {
    busy = "";
  }
  await loadStatus();
}

/** Save *patch* over the whole config, which the server replaces; answers whether it was saved. */
async function saveConfig(patch, what) {
  try {
    const saved = (await api.put(`/workflows/${WORKFLOW_ID}/config`, { config: { ...config, ...patch } }))?.config;
    config = { language: saved?.language || "", auto_send: saved?.auto_send === true };
    paintMic();
    return true;
  } catch (e) {
    toast(e?.message || `Could not save ${what}.`, true);
    return false;
  }
}

async function saveLanguage(el) {
  if (!(await saveConfig({ language: el.value }, "the language"))) el.value = config.language;
}

async function saveAutoSend(el) {
  if (!(await saveConfig({ auto_send: el.checked }, "the setting"))) el.checked = config.auto_send;
}

function injectStyles() {
  if (document.getElementById("stt-workflow-styles")) return;
  const link = document.createElement("link");
  link.id = "stt-workflow-styles";
  link.rel = "stylesheet";
  link.href = `/static/workflows/${WORKFLOW_ID}/stt.css`;
  document.head.appendChild(link);
}

injectStyles();
registerAction(WORKFLOW_ID, "mic", onMic);
registerAction(WORKFLOW_ID, "setup", () => setup());
registerAction(WORKFLOW_ID, "language", (el) => saveLanguage(el));
registerAction(WORKFLOW_ID, "autoSend", (el) => saveAutoSend(el));
registerWorkflowComposerControl(WORKFLOW_ID, () => {
  queueMicrotask(paintMic);
  return micHtml();
});
registerWorkflowToolsPanelCard(WORKFLOW_ID, () => {
  queueMicrotask(loadStatus);
  return `<div class="tool-card-desc">Transcribes your voice into messages.</div>
    <div class="lg-config" id="${CARD_BODY_ID}">${cardBody()}</div>`;
});

loadStatus();
loadConfig();
subscribe("local-ml", () => loadLanguages().then(refreshCard));
subscribe("profile", loadConfig);

// The composer repaints first; a recording whose button it took away (workflow off, model gone) is dropped.
const dropOrphan = () => document.querySelector("[data-stt-mic]") || discard("Dictation stopped; nothing was kept.");
subscribe("settings", dropOrphan);
subscribe("local-ml", dropOrphan);

// Escape from the composer, where focus stays while recording, discards the take.
document.addEventListener("keydown", (e) => {
  if (e.key !== "Escape" || phase === "idle" || e.defaultPrevented) return;
  if (e.target !== document.body && !e.target.closest?.("#chat-input-wrap")) return;
  discard("Dictation discarded.");
});
