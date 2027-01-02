// A reply's info popover: the models it ran on, its estimated size, and the turn's step timings.
import { loadInspection, rememberedInspection } from "./message_inspector.js";
import { S } from "./state.js";
import { esc, estimateTokens } from "./utils.js";

let popover = null; // { el, msgId, close }
let opening = 0; // the newest open request; an older one finishing late stays shut

function latencyTime(ms) {
  return ms < 1000
    ? `${ms.toLocaleString()} ms`
    : `${(ms / 1000).toLocaleString(undefined, { maximumFractionDigits: 2 })} s`;
}

const PHASES = {
  agentic: "Agentic fragments",
  director: "Director",
  lorebook: "Lorebook",
  writer: "Writer",
  editor: "Editor",
};
const STATUS_LABELS = { failed: "Failed", stopped: "Stopped", skipped: "Skipped by gate", user_skipped: "Skipped" };

function breakdownHtml(breakdown) {
  const entries = (Array.isArray(breakdown) ? breakdown : []).filter(
    (entry) => entry && typeof entry.label === "string" && Number.isFinite(entry.elapsed_ms) && entry.elapsed_ms >= 0,
  );
  const groups = new Map();
  for (const entry of entries) {
    const phase = PHASES[entry.phase] || "Other steps";
    if (!groups.has(phase)) groups.set(phase, []);
    groups.get(phase).push(entry);
  }
  const body = [...groups]
    .map(([phase, rows]) => {
      const total = rows.reduce((sum, entry) => sum + entry.elapsed_ms, 0);
      const heading = `<div class="latency-group-head"><span>${phase}</span><span class="latency-group-total"><span class="latency-total-label">Total</span> ${latencyTime(total)}</span></div>`;
      const items = rows
        .map((entry) => {
          const status = STATUS_LABELS[entry.status];
          return `<div class="latency-row"><dt>${esc(entry.label)}${status ? `<span class="latency-status">${status}</span>` : ""}</dt><dd>${latencyTime(entry.elapsed_ms)}</dd></div>`;
        })
        .join("");
      return `<div class="latency-group">${heading}<dl class="latency-rows">${items}</dl></div>`;
    })
    .join("");
  return body ? `<div class="latency-breakdown">${body}</div>` : "";
}

/** The popover's markup for *message*, from its turn log (*data*, null when it has none). */
function infoHtml(message, data) {
  const rows = [];
  const models = data?.models || {};
  if (models.writer) rows.push([models.agent && models.agent !== models.writer ? "Writer" : "Model", models.writer]);
  if (models.agent && models.agent !== models.writer) rows.push(["Agent", models.agent]);
  rows.push(["Tokens", `~${estimateTokens((message.content || "").length).toLocaleString()}`]);
  const latency = data?.agent_latency_ms || 0;
  if (latency) rows.push(["Latency", latencyTime(latency)]);
  const list = rows.map(([label, value]) => `<dt>${label}</dt><dd>${esc(value)}</dd>`).join("");
  return `<dl class="msg-info-rows">${list}</dl>${latency ? breakdownHtml(data.latency_breakdown) : ""}`;
}

// The reply's button as the list shows it now: a repaint replaces the one that was clicked.
const infoButton = (msgId) => document.querySelector(`#chat-messages .msg-btn-info[data-msg-id="${msgId}"]`);

function place(el, msgId) {
  const anchor = infoButton(msgId);
  if (!anchor) return false;
  const a = anchor.getBoundingClientRect();
  const r = el.getBoundingClientRect();
  let left = a.left;
  let top = a.bottom + 4;
  if (left + r.width > window.innerWidth - 8) left = window.innerWidth - r.width - 8;
  if (top + r.height > window.innerHeight - 8) top = a.top - r.height - 4;
  el.style.left = `${Math.max(8, left)}px`;
  el.style.top = `${Math.max(8, top)}px`;
  return true;
}

function closeMessageInfo() {
  opening++;
  popover?.close();
}

/** Open the info popover of the reply *button* belongs to, or close it when it is already open. */
export async function toggleMessageInfo(button) {
  const msgId = Number(button.dataset.msgId);
  const open = popover?.msgId === msgId;
  closeMessageInfo();
  if (open) return;
  const token = opening;

  // The turn writing this reply has not logged it yet; its timings and models are the live ones.
  const live = msgId === S.turn.liveId;
  if (!live && rememberedInspection(msgId) === undefined) await loadInspection(S.activeConvId, msgId);
  const message = S.messages.find((m) => m.id === msgId);
  if (token !== opening || !message) return;
  const data = live ? S.lastDirectorData : rememberedInspection(msgId);

  const el = document.createElement("div");
  el.className = "msg-info-popover ui-popover";
  el.innerHTML = infoHtml(message, data);
  document.body.appendChild(el);
  if (!place(el, msgId)) return el.remove();

  // The button toggles through its own action, so a press on it is not an outside press.
  const onPointer = (e) => {
    if (!el.contains(e.target) && !e.target.closest?.(`.msg-btn-info[data-msg-id="${msgId}"]`)) close();
  };
  const onKey = (e) => {
    if (e.key !== "Escape") return;
    e.preventDefault();
    e.stopPropagation();
    close();
  };
  // The chat scrolls under it, by hand or following a stream: it stays on its button while the button is shown.
  const reposition = () => {
    if (!place(el, msgId)) close();
  };
  const follow = (e) => {
    if (!el.contains(e.target)) reposition();
  };
  function close() {
    document.removeEventListener("pointerdown", onPointer, true);
    document.removeEventListener("keydown", onKey, true);
    document.removeEventListener("scroll", follow, true);
    window.removeEventListener("resize", reposition);
    el.remove();
    if (popover?.el === el) popover = null;
  }
  document.addEventListener("pointerdown", onPointer, true);
  document.addEventListener("keydown", onKey, true);
  document.addEventListener("scroll", follow, true);
  window.addEventListener("resize", reposition);
  popover = { el, msgId, close };
}
