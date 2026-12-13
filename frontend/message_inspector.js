// Build shared panel and in-chat Inspector sections from live turn state or cached
// director logs. Open states are shared except the chat's Reasoning block.
import { api } from "./api.js";
import { decisionOutcomes, decisionsHtml } from "./chat_decisions.js";
import { turnHistory } from "./chat_turn.js";
import { CHEVRON_RIGHT_ICON } from "./icons.js";
import { sectionHtml } from "./inspector_section.js";
import { preserveScroll } from "./scroll_follow.js";
import { saveSettings } from "./settings_store.js";
import { interactiveFragmentsView, moodFragmentsView, restingCooldowns, S, subscribe, turnActive } from "./state.js";
import { localPx } from "./ui_sizing.js";
import { convUrl, esc, escAttr } from "./utils.js";

export const REASONING_PASSES = [
  { key: "director", label: "Director", color: "var(--accent-dim)" },
  { key: "writer", label: "Writer", color: "var(--accent-dim)" },
  { key: "editor", label: "Editor", color: "var(--accent-dim)" },
];

export const REASONING_BOTTOM_THRESHOLD = 20;

const passOn = (i) => S.reasoningEnabled[REASONING_PASSES[i].key] !== false;

/**
 * The pass a Reasoning view follows on its own: the newest pass with reasoning, preferring passes whose reasoning is on
 * (when `preferOn`); with none yet, the first pass from `from` whose reasoning is on, else the first that is on.
 */
export function autoReasoningPass(textOf, { from = 0, preferOn = true } = {}) {
  const all = REASONING_PASSES.map((_, i) => i);
  const withText = all.filter((i) => textOf(REASONING_PASSES[i].key));
  const newest = (preferOn ? withText.findLast(passOn) : undefined) ?? withText.at(-1);
  return newest ?? all.find((i) => i >= from && passOn(i)) ?? all.find(passOn) ?? from;
}

/** The live turn's reasoning for one built-in pass. */
export const liveReasoningText = (key) => S[`reasoning${key.charAt(0).toUpperCase()}${key.slice(1)}`] || "";

/** The pass the live turn's Reasoning views follow unless the reader picked one. */
export const autoLiveReasoningPass = () =>
  autoReasoningPass(liveReasoningText, { from: turnActive() ? S.reasoningPassActive : 0 });

/** The pass the live turn's Reasoning views show. */
export const liveReasoningPass = () => (S.reasoningUserOverride ? S.reasoningPassSelected : autoLiveReasoningPass());

// -- Open states --

// `data-inspect-section` key (also the saved `inspector_open_states` key) -> its `S` flag.
const OPEN_STATE_FIELDS = {
  inline: "inlineInspectorOpen",
  inline_reasoning: "inlineReasoningOpen",
  reasoning: "reasoningOpen",
  tool_calls: "toolCallsOpen",
  injection_block: "injectionBlockOpen",
  latency: "latencyOpen",
  decisions: "decisionsOpen",
  feedback: "feedbackOpen",
  state_changes: "stateChangesOpen",
};

function saveInspectorOpenStates() {
  const states = {};
  for (const [key, field] of Object.entries(OPEN_STATE_FIELDS)) states[key] = S[field];
  saveSettings({ inspector_open_states: states }).catch(() => {});
}

subscribe("settings", ({ inspector_open_states: saved }) => {
  for (const [key, field] of Object.entries(OPEN_STATE_FIELDS)) {
    if (typeof saved?.[key] === "boolean") S[field] = saved[key];
  }
});

const isOpen = (key) => Boolean(S[OPEN_STATE_FIELDS[key]]);
const openAttr = (key) => (isOpen(key) ? " open" : "");

// Whoever owns the message list repaints it; this module sits below it.
let repaintMessages = () => {};
export function setInlineInspectorRepaint(fn) {
  repaintMessages = fn;
}

// `toggle` does not bubble, so it is caught in the capture phase. Firefox also fires it for a `<details open>` set
// through innerHTML; sections render from these flags, so comparing first makes a repaint's event a no-op.
document.addEventListener(
  "toggle",
  (e) => {
    const el = e.target;
    const field = OPEN_STATE_FIELDS[el?.dataset?.inspectSection];
    if (!field || S[field] === el.open) return;
    S[field] = el.open;
    saveInspectorOpenStates();
    syncChatSections(el, el.dataset.inspectSection);
  },
  true,
);

// Repaint every reply's copy of the section, holding the clicked reply still.
function syncChatSections(toggled, key) {
  const chat = document.getElementById("chat-messages");
  if (!chat?.querySelector(`[data-inspect-section="${key}"]`)) return;
  const anchor = chat.contains(toggled) ? toggled.closest(".message[data-msg-id]") : null;
  const anchorId = anchor?.dataset.msgId;
  const before = anchor?.getBoundingClientRect().top;
  repaintMessages();
  renderLiveInspector();
  if (anchorId == null) return;
  const now = chat.querySelector(`.message[data-msg-id="${CSS.escape(anchorId)}"]`);
  if (now) chat.scrollTop += localPx(chat, now.getBoundingClientRect().top - before);
}

// -- Turn views --

/** Moods of a `director-log` payload or the streaming turn's director data. */
export function moodsOf(data, resting) {
  const known = data?.mood_data_available !== false && Array.isArray(data?.active_moods);
  return { known, activeIds: known ? data.active_moods : [], resting };
}

/** The injection block the Inspector shows; a turn without a mood-free copy shows it whole. */
export function shownInjection(data) {
  return ((S.showMoodInjection ? null : data?.injection_block_without_moods) ?? data?.injection_block) || "";
}

// *msgId* is null for the streaming reply.
function turnView(msgId, data, resting, rest) {
  return {
    msgId,
    live: msgId == null,
    moods: moodsOf(data, resting),
    toolCalls: data?.tool_calls || [],
    injection: shownInjection(data),
    latency: data?.agent_latency_ms || 0,
    latencyBreakdown: data?.latency_breakdown || [],
    ...rest,
  };
}

/** A saved reply's view, from its `director-log` payload. */
function turnViewFromLog(msgId, data) {
  return turnView(msgId, data, restingCooldowns(msgId), {
    reasoning: Object.fromEntries(REASONING_PASSES.map(({ key }) => [key, data?.[`reasoning_${key}`] || ""])),
    decisions: data?.decision_evaluations,
    feedback: data?.feedback,
    state: data?.state,
  });
}

function liveTurnView() {
  // The reply before this turn carries the cooldowns the Director read.
  const history = turnHistory(S.turn, S.messages);
  const resting = history.findLast((message) => message.role === "assistant")?.fragment_cooldowns || {};
  return turnView(null, S.lastDirectorData, resting, {
    reasoning: { director: S.reasoningDirector, writer: S.reasoningWriter, editor: S.reasoningEditor },
    decisions: S.lastDecisions,
    feedback: S.lastFeedback?.values,
    state: S.lastState,
  });
}

// -- Sections --

function moodTags({ known, activeIds, resting }) {
  if (!known) return [];
  const fragments = [...moodFragmentsView()];
  for (const id of activeIds) if (!fragments.some((fragment) => fragment.id === id)) fragments.push({ id, label: id });
  return fragments.map(({ id, label }) => {
    const active = activeIds.includes(id);
    return { label, active, className: active ? " active" : Number(resting[id]) >= 1 ? " resting" : "" };
  });
}

/** The Moods section; only the panel (*showNone*) shows it with no moods. */
export function moodsHtml(moods, { showNone = false } = {}) {
  const tags = moodTags(moods);
  if (!tags.length && !showNone) return "";
  const badges = tags.map((tag) => `<span class="inspect-chip${tag.className}">${esc(tag.label)}</span>`).join("");
  const none = moods.known ? '<span class="inspect-empty">None</span>' : "";
  return sectionHtml({ title: "Moods", body: badges ? `<div class="inspect-chips">${badges}</div>` : none });
}

export function buildFeedbackHtml(values) {
  const frags = interactiveFragmentsView();
  const rows = Object.entries(values && typeof values === "object" ? values : {})
    .filter(([, v]) => v && (!Array.isArray(v) || v.length))
    .map(([id, value]) => {
      const frag = frags.find((f) => f.id === id);
      const valHtml = Array.isArray(value)
        ? `<ul>${value.map((it) => `<li>${esc(String(it))}</li>`).join("")}</ul>`
        : esc(String(value));
      return `<div class="feedback-row">
        <span class="feedback-row-label">${esc(frag?.injection_label || frag?.label || id)}</span>
        <div class="feedback-row-value">${valHtml}</div>
      </div>`;
    });
  if (!rows.length) return "";
  return sectionHtml({ key: "feedback", open: isOpen("feedback"), title: "Feedback", body: rows.join("") });
}

const STATE_OP_LABELS = { add: "Added", revise: "Changed", retire: "Retired" };
// What an operation that did not apply tried to do.
const STATE_ATTEMPT_LABELS = { set: "Set", add: "Add", revise: "Change", retire: "Retire", clear: "Clear" };
// Changes the Agent did not make carry a badge naming who did.
const STATE_SOURCE_BADGES = { user: "You", carried: "Carried" };

function stateFragmentLabel(fragmentId, fallback) {
  return fallback || interactiveFragmentsView().find((f) => f.id === fragmentId)?.label || fragmentId || "State";
}

function stateRowHtml(label, op, text, { source = "agent", detail = "" } = {}) {
  const who = STATE_SOURCE_BADGES[source];
  const badge = who ? ` <span class="inspect-chip pill">${who}</span>` : "";
  const body = text ? `: ${esc(String(text))}` : "";
  const why = detail ? `<div class="state-change-detail">${esc(detail)}</div>` : "";
  return `<div class="feedback-row${who ? " user-note" : ""}">
    <span class="feedback-row-label">${esc(label)}${badge}</span>
    <div class="feedback-row-value"><span class="state-change-op">${esc(op)}</span>${body}${why}</div>
  </div>`;
}

/**
 * One turn's state: the changes it made, the operations it refused, and the
 * carried corrections that could no longer apply. *state* is the `state` SSE
 * payload or the director log's `state`.
 */
export function buildStateHtml(state) {
  const list = (key) => (Array.isArray(state?.[key]) ? state[key] : []);
  const rows = (items, row) => items.map(row).join("");
  const blocks = [];
  const changes = list("changes");
  if (changes.length) {
    const row = (c) =>
      stateRowHtml(stateFragmentLabel(c.fragment_id, c.fragment_label), STATE_OP_LABELS[c.op] || c.op, c.text, {
        source: c.source,
      });
    blocks.push(rows(changes, row));
  }
  const rejected = list("rejected");
  if (rejected.length) {
    const row = (r) =>
      stateRowHtml(stateFragmentLabel(r.fragment_id), STATE_ATTEMPT_LABELS[r.op] || r.op || "Rejected", r.text, {
        detail: r.detail || r.reason,
      });
    blocks.push(`<div class="inspect-subhead">Rejected</div><div class="state-rejected">${rows(rejected, row)}</div>`);
  }
  const dropped = list("dropped");
  if (dropped.length) {
    const row = (d) =>
      stateRowHtml(
        stateFragmentLabel(d.fragment_id, d.fragment_label),
        d.op === "retire" ? "Retire" : "Change",
        d.text,
      );
    blocks.push(`<div class="inspect-subhead">Corrections not carried over</div>
       <div class="state-note">They changed entries from the discarded reply.</div>
       <div class="state-rejected">${rows(dropped, row)}</div>`);
  }
  return blocks.length
    ? sectionHtml({
        key: "state_changes",
        open: isOpen("state_changes"),
        title: "State (this reply)",
        body: blocks.join(""),
      })
    : "";
}

// Raw text the turn sent or received, shown as sent.
function rawSectionHtml(key, title, text, meta = "") {
  return sectionHtml({ key, open: isOpen(key), title, meta, body: `<div class="inspect-raw">${esc(text)}</div>` });
}

export function toolCallsHtml(toolCalls) {
  if (!toolCalls?.length) return "";
  const text = toolCalls.map((c) => JSON.stringify(c)).join("\n\n");
  return rawSectionHtml("tool_calls", "Tool Calls", text, String(toolCalls.length));
}

export function injectionHtml(injection) {
  return injection ? rawSectionHtml("injection_block", "Injection Block", injection) : "";
}

function latencyTime(ms) {
  return ms < 1000
    ? `${ms.toLocaleString()} ms`
    : `${(ms / 1000).toLocaleString(undefined, { maximumFractionDigits: 2 })} s`;
}

export function latencyHtml(latency, breakdown = []) {
  const entries = (Array.isArray(breakdown) ? breakdown : []).filter(
    (entry) => entry && typeof entry.label === "string" && Number.isFinite(entry.elapsed_ms) && entry.elapsed_ms >= 0,
  );
  if (!latency && !entries.length) return "";
  const phases = { director: "Director", lorebook: "Lorebook", writer: "Writer", editor: "Editor" };
  const groups = new Map();
  for (const entry of entries) {
    const phase = phases[entry.phase] || "Other steps";
    if (!groups.has(phase)) groups.set(phase, []);
    groups.get(phase).push(entry);
  }
  const statusLabels = { failed: "Failed", stopped: "Stopped", skipped: "Skipped by gate" };
  const body = [...groups]
    .map(([phase, rows]) => {
      const total = rows.reduce((sum, entry) => sum + entry.elapsed_ms, 0);
      const heading = `<div class="latency-group-head"><span>${phase}</span><span class="latency-group-total"><span class="latency-total-label">Total</span> ${latencyTime(total)}</span></div>`;
      const items = rows
        .map((entry) => {
          const status = statusLabels[entry.status];
          return `<div class="latency-row"><dt>${esc(entry.label)}${status ? `<span class="latency-status">${status}</span>` : ""}</dt><dd>${latencyTime(entry.elapsed_ms)}</dd></div>`;
        })
        .join("");
      return `<div class="latency-group">${heading}<dl class="latency-rows">${items}</dl></div>`;
    })
    .join("");
  return sectionHtml({
    key: "latency",
    open: isOpen("latency"),
    title: "Agent Latency",
    meta: latencyTime(latency),
    className: "inspector-latency",
    body: body
      ? `<div class="latency-breakdown">${body}</div>`
      : '<div class="inspect-empty">No timing breakdown was recorded for this reply.</div>',
  });
}

// -- The in-chat blocks --

// The pass a saved reply's Reasoning block shows, by message id. Unset means its last pass.
const selectedPassByMsg = new Map();

/** A reply's Reasoning block, or "" when no pass has reasoning to show. */
function reasoningBlockHtml(view) {
  // The streaming reply also lists the running pass, so its box is there for the first delta.
  const shown = REASONING_PASSES.flatMap(({ key }, i) =>
    view.reasoning[key] ||
    (view.live && turnActive() && i === S.reasoningPassActive && S.reasoningEnabled[key] !== false)
      ? [i]
      : [],
  );
  if (!shown.length) return "";
  const wanted = view.live ? liveReasoningPass() : selectedPassByMsg.get(view.msgId);
  const selected = shown.includes(wanted) ? wanted : shown[shown.length - 1];
  const tabs = shown.map((i) => {
    const label = esc(REASONING_PASSES[i].label);
    return shown.length > 1
      ? `<button type="button" class="inspect-chip${i === selected ? " active" : ""}" data-inspect-pass="${i}">${label}</button>`
      : `<span class="inspect-chip active">${label}</span>`;
  });
  // The streaming reply's box is the one reasoning deltas append to.
  const boxId = view.live ? ' id="reasoning-box"' : "";
  return `<details class="msg-inspect msg-reasoning" data-inspect-section="inline_reasoning"${openAttr("inline_reasoning")}>
    <summary class="msg-inspect-summary">
      <span class="reasoning-summary-arrow">${CHEVRON_RIGHT_ICON}</span>
      <span class="msg-inspect-title">Reasoning</span>
    </summary>
    <div class="msg-reasoning-body">
      <div class="inspect-chips">${tabs.join("")}</div>
      <div class="inspect-raw"${boxId} data-reasoning-pass="${selected}">${esc(view.reasoning[REASONING_PASSES[selected].key])}</div>
    </div>
  </details>`;
}

/** A reply's Inspector block, or "" when none of its sections has anything to show. */
function inspectorBlockHtml(view) {
  const stored = !view.live;
  // Keep latency near the top so the breakdown is easy to reach in a reply.
  const sections = [
    moodsHtml(view.moods),
    latencyHtml(view.latency, view.latencyBreakdown),
    decisionsHtml(view.decisions, { stored }),
    buildFeedbackHtml(view.feedback),
    buildStateHtml(view.state),
    toolCallsHtml(view.toolCalls),
    injectionHtml(view.injection),
  ].join("");
  if (!sections) return "";
  // The collapsed line shows active moods and decision values; hovering a value names its decision.
  const chips = [
    ...moodTags(view.moods)
      .filter((tag) => tag.active)
      .map((tag) => `<span class="inspect-chip active">${esc(tag.label)}</span>`),
    ...decisionOutcomes(view.decisions, { stored }).map(
      ({ label, outcome }) =>
        `<span class="inspect-chip" title="${escAttr(`${label}: ${outcome}`)}">${esc(outcome)}</span>`,
    ),
  ];
  return `<details class="msg-inspect" data-inspect-section="inline"${openAttr("inline")}>
    <summary class="msg-inspect-summary">
      <span class="reasoning-summary-arrow">${CHEVRON_RIGHT_ICON}</span>
      <span class="msg-inspect-title">Inspector</span>
      <span class="msg-inspect-chips">${chips.join("")}</span>
    </summary>
    <div class="msg-inspect-body">${sections}</div>
  </details>`;
}

const blocksHtml = (view) => reasoningBlockHtml(view) + inspectorBlockHtml(view);

// Raw-box scroll positions by reply, section and reasoning pass, restored after
// markup rebuilds. A streaming reply uses its row until it has a message id.
const boxScrolls = new Map();
const liveOwners = new WeakMap();
let liveOwnerCount = 0;

function boxScrollKey(box) {
  const row = box.closest(".message");
  const section = box.closest("[data-inspect-section]")?.dataset.inspectSection;
  if (!row || !section) return null;
  let owner = row.dataset.msgId;
  if (!owner) {
    if (!liveOwners.has(row)) liveOwners.set(row, `live${++liveOwnerCount}`);
    owner = liveOwners.get(row);
  }
  return `${owner}:${section}:${box.dataset.reasoningPass ?? ""}`;
}

function recordBoxScroll(box) {
  const key = boxScrollKey(box);
  // A box in a collapsed section has no position to keep.
  if (!key || !box.clientHeight) return;
  boxScrolls.set(key, {
    atBottom: box.scrollHeight - box.scrollTop - box.clientHeight <= REASONING_BOTTOM_THRESHOLD,
    scrollTop: box.scrollTop,
  });
}

// `scroll` does not bubble, so it is caught in the capture phase.
document.addEventListener(
  "scroll",
  (e) => {
    if (e.target.classList?.contains("inspect-raw")) recordBoxScroll(e.target);
  },
  true,
);

/** Record where the raw boxes under *row* sit, as the streamed reply takes its id. */
export function rememberBoxScrolls(row) {
  for (const box of row.querySelectorAll(".inspect-raw")) recordBoxScroll(box);
}

/** Put the raw boxes under *root* back where their reader left them; a box left at its bottom follows it. */
export function restoreBoxScrolls(root) {
  for (const box of root.querySelectorAll(".inspect-raw")) {
    const key = boxScrollKey(box);
    const saved = key && boxScrolls.get(key);
    if (!saved || !box.clientHeight) continue;
    box.scrollTop = saved.atBottom ? box.scrollHeight : saved.scrollTop;
  }
}

// -- Cache of saved replies' director logs --

// By message id, for one conversation. `null` marks a reply the server had no data for.
const inspections = new Map();
const inflight = new Set();
let cacheConvId = null;
const MAX_BATCH = 100; // the endpoint's own cap

function syncCacheConversation() {
  if (cacheConvId === S.activeConvId) return;
  inspections.clear();
  inflight.clear();
  selectedPassByMsg.clear();
  boxScrolls.clear();
  cacheConvId = S.activeConvId;
}

/** Store a reply's `director-log` payload. */
export function rememberInspection(msgId, data) {
  syncCacheConversation();
  inspections.set(msgId, data ?? null);
}

/** Read and store a reply's log ahead of the repaint that shows it. A failed read leaves the reply without blocks. */
export async function loadInspection(convId, msgId) {
  try {
    const data = await api.get(convUrl(convId, "messages", msgId, "director-log"));
    if (S.activeConvId === convId) rememberInspection(msgId, data);
  } catch (_) {}
}

/** A reply's cached `director-log` payload; undefined when not fetched yet. */
export function rememberedInspection(msgId) {
  syncCacheConversation();
  return inspections.get(msgId);
}

/** Message *m*'s in-chat blocks, or "" when the setting is off or there is nothing to show. */
export function inlineInspectorHtml(m) {
  if (!S.inspectorInline || m.role !== "assistant" || !m.id) return "";
  // Its log is stored when the turn ends; until then renderLiveInspector fills the slot.
  if (m.id === S.turn.liveId) return '<div class="msg-inspect-live"></div>';
  syncCacheConversation();
  const data = inspections.get(m.id);
  return data ? blocksHtml(turnViewFromLog(m.id, data)) : "";
}

/** Fetch the logs of the rendered replies not cached yet, then repaint if any has a block. */
export function ensureInspections(msgs) {
  if (!S.inspectorInline || !S.activeConvId || !msgs?.length) return;
  syncCacheConversation();
  const ids = msgs
    .filter(
      (m) => m.role === "assistant" && m.id && m.id !== S.turn.liveId && !inspections.has(m.id) && !inflight.has(m.id),
    )
    .map((m) => m.id);
  const convId = S.activeConvId;
  for (let start = 0; start < ids.length; start += MAX_BATCH) {
    const batch = ids.slice(start, start + MAX_BATCH);
    for (const id of batch) inflight.add(id);
    api
      .get(`${convUrl(convId, "director-logs")}?ids=${batch.join(",")}`)
      .then((logs) => {
        if (cacheConvId !== convId) return;
        let visible = false;
        for (const id of batch) {
          inflight.delete(id);
          const data = logs?.[id] ?? null;
          inspections.set(id, data);
          visible ||= Boolean(data && blocksHtml(turnViewFromLog(id, data)));
        }
        if (visible) repaintMessages();
      })
      .catch(() => {
        // Left uncached, so the next repaint asks again.
        if (cacheConvId === convId) for (const id of batch) inflight.delete(id);
      });
  }
}

/**
 * Show a freshly stored reply's blocks. A bubble baked from the stream is not a
 * reconciled row yet, so its slot is filled in place rather than repainting.
 */
export function refreshInlineInspector(msgId) {
  if (!S.inspectorInline) return;
  const row = document.querySelector(`#chat-messages .message[data-msg-id="${msgId}"]`);
  const slot = row && !row.dataset.rkey ? row.querySelector(".msg-inspect-baked") : null;
  if (!slot) return repaintMessages();
  const message = S.messages.find((m) => m.id === msgId);
  slot.innerHTML = message ? inlineInspectorHtml(message) : "";
  restoreBoxScrolls(slot);
}

/** The row whose blocks follow the turn: the streaming bubble, or the reply saved from it. */
function liveRow() {
  if (S.turn.liveId == null) return S.turn.bodyEl?.closest(".message");
  return document.querySelector(`#chat-messages .message[data-msg-id="${S.turn.liveId}"]`);
}

/** Run *mutate* on the live blocks. The text of a saved reply is being read, so it stays put while the blocks above it grow. */
export function holdReplyText(mutate) {
  const text = S.turn.liveId != null ? liveRow()?.querySelector(":scope > .msg-body") : null;
  const chat = text?.closest("#chat-messages");
  const before = text?.getBoundingClientRect().top;
  mutate();
  if (!chat || before >= chat.getBoundingClientRect().bottom) return;
  const moved = text.getBoundingClientRect().top - before;
  if (moved) chat.scrollTop += localPx(chat, moved);
}

/** Repaint the live blocks. Returns whether the Reasoning block rendered. */
export function renderLiveInspector() {
  const slot = liveRow()?.querySelector(".msg-inspect-live");
  if (!slot) return false;
  const view = S.inspectorInline ? liveTurnView() : null;
  const reasoning = view ? reasoningBlockHtml(view) : "";
  holdReplyText(() =>
    preserveScroll(
      () => document.getElementById("reasoning-box"),
      REASONING_BOTTOM_THRESHOLD,
      () => {
        slot.innerHTML = view ? reasoning + inspectorBlockHtml(view) : "";
        restoreBoxScrolls(slot);
      },
    ),
  );
  return reasoning !== "";
}

// A saved reply's pass tabs switch only its own box; the streaming reply's tabs
// follow the panel's pass selection (chat_inspector.js).
document.addEventListener("click", (e) => {
  const tab = e.target.closest?.("button[data-inspect-pass]");
  if (!tab || tab.closest(".msg-inspect-live")) return;
  const msgId = Number(tab.closest(".message[data-msg-id]")?.dataset.msgId);
  const data = inspections.get(msgId);
  if (!data) return;
  selectedPassByMsg.set(msgId, Number(tab.dataset.inspectPass));
  const section = tab.closest('[data-inspect-section="inline_reasoning"]');
  if (!section) return;
  const row = section.closest(".message");
  section.outerHTML = reasoningBlockHtml(turnViewFromLog(msgId, data));
  restoreBoxScrolls(row);
});
