import { agenticProposalsHtml } from "./agentic_proposals.js";
import { api, apiFetch } from "./api.js";
import { messageDisplaySource } from "./card_scripts.js";
import { renderTurnError } from "./chat_error.js";
import { reconcileChildren, topVisibleRow } from "./dom_reconcile.js";
import { activeExpressionPlayback } from "./expression_playback.js";
import { sceneEmptyStateHtml, speakerAvatarCell, speakerLabel } from "./group_cast.js";
import { CHEVRON_LEFT_ICON, CHEVRON_RIGHT_ICON, EDIT_ICON_PATHS } from "./icons.js";
import { fitMessageCards } from "./message_fit.js";
import { renderMessageDiffHtml, renderMessageHtml } from "./message_html.js";
import {
  ensureInspections,
  inlineInspectorHtml,
  renderLiveInspector,
  restoreBoxScrolls,
  setInlineInspectorRepaint,
} from "./message_inspector.js";
import { preserveScrollDistance } from "./scroll_follow.js";
import {
  effectiveWorkflowEnabled,
  localMlReady,
  notify,
  S,
  sendBlocker,
  streamBusy,
  streamingHidden,
  subscribe,
  turnActive,
  turnWriting,
} from "./state.js";
import { requestSendPermission } from "./tabLock.js";
import {
  $,
  avatarCell,
  avatarUrl,
  esc,
  escAttr,
  formatBytes,
  resolvePlaceholders,
  toast,
  userAttachmentSrc,
} from "./utils.js";
import { segmentBody } from "./workflow_segmentation.js";
import { markClickable } from "./workflow_text_interaction.js";
import { messageProposalsHtml } from "./world_proposals.js";

// The chat renderer owns the slots; the workflow feature supplies their
// content during boot, keeping the renderer independent of workflow actions.
let _renderWorkflowArtifacts = () => "";
let _renderWorkflowRejection = () => "";
let _refreshWorkflowViewportObserver = () => {};

export function setWorkflowMessagePresentation({ renderArtifacts, renderRejection, refreshViewport }) {
  _renderWorkflowArtifacts = renderArtifacts;
  _renderWorkflowRejection = renderRejection;
  _refreshWorkflowViewportObserver = refreshViewport;
}

/**
 * Does the conversation's stream hold off this action? While a reply is being written that is plain to see; once it shows as
 * finished and only the steps after it run, say so.
 */
export function streamBlocks() {
  if (!streamBusy()) return false;
  if (turnActive() && !turnWriting()) toast("Wait for the last updates to finish, or press Stop to skip them");
  return true;
}

export function canStartGeneration() {
  const blocker = sendBlocker();
  if (blocker === "loading") toast("Conversation is still loading", true);
  else if (blocker === "edits") toast("Save or discard pending edits first", true);
  else if (blocker === "busy") streamBlocks();
  return !blocker && requestSendPermission();
}

// Settings the message list paints from.
const MESSAGE_SETTINGS = [
  "show_editor_diff",
  "show_chat_avatars",
  "hide_streaming_until_baked",
  "inspector_inline",
  "show_mood_injection",
  "expression_rendering",
  "local_ml_enabled",
  "workflows_globally_enabled",
  "workflow_enabled",
];

subscribe("cast", () => renderMessages());
subscribe("expression-playback", () => renderMessages(true));
subscribe("settings", (patch) => MESSAGE_SETTINGS.some((key) => key in patch) && renderMessages());
subscribe("local-ml", () => turnWriting() || renderMessages()); // the prose rewrite button gates on it
subscribe("personas", () => renderMessages());
subscribe("attachments", () => renderMessages());

function normalizeMessages(msgs) {
  if (!Array.isArray(msgs)) return msgs;
  for (const m of msgs) {
    for (const field of ["user_attachments", "workflow_attachments"]) {
      const list = m[field];
      if (!Array.isArray(list)) continue;
      for (const att of list) {
        if (att.mime_type != null && att.mime == null) att.mime = att.mime_type;
        if (typeof att.consumption_metadata === "string") {
          try {
            att.consumption_metadata = JSON.parse(att.consumption_metadata);
          } catch (e) {
            console.warn("workflow attachment", att.id, "has malformed consumption_metadata:", e);
            att.consumption_metadata = null;
          }
        }
      }
    }
  }
  return msgs;
}

export function setMessages(serverMsgs, state = S) {
  const normalized = normalizeMessages(serverMsgs);
  if (turnActive(state)) {
    const pending = state.messages.filter((m) => !m.id);
    state.messages = pending.length ? [...normalized, ...pending] : normalized;
  } else {
    state.messages = normalized;
  }
  const liveIds = new Set(state.messages.map((m) => m.id).filter((id) => id != null));
  state.rejectedWorkflowAtts = state.rejectedWorkflowAtts.filter((r) => liveIds.has(r.message_id));
}

export const ICON_EDIT = `<svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.8" stroke-linecap="round" stroke-linejoin="round" width="15" height="15">${EDIT_ICON_PATHS}</svg>`;
export const ICON_REGEN = `<svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.8" stroke-linecap="round" stroke-linejoin="round" width="15" height="15"><polyline points="1 4 1 10 7 10"/><path d="M3.51 15a9 9 0 1 0 .49-4.5"/></svg>`;
export const ICON_REROLL = `<svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.8" stroke-linecap="round" stroke-linejoin="round" width="15" height="15"><rect x="3" y="3" width="18" height="18" rx="3"/><circle cx="8" cy="8" r="1.4" fill="currentColor" stroke="none"/><circle cx="16" cy="8" r="1.4" fill="currentColor" stroke="none"/><circle cx="12" cy="12" r="1.4" fill="currentColor" stroke="none"/><circle cx="8" cy="16" r="1.4" fill="currentColor" stroke="none"/><circle cx="16" cy="16" r="1.4" fill="currentColor" stroke="none"/></svg>`;
export const ICON_DEL = `<svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.8" stroke-linecap="round" stroke-linejoin="round" width="15" height="15"><polyline points="3 6 5 6 21 6"/><path d="M19 6l-1 14a2 2 0 0 1-2 2H8a2 2 0 0 1-2-2L5 6"/><path d="M10 11v6"/><path d="M14 11v6"/><path d="M9 6V4a1 1 0 0 1 1-1h4a1 1 0 0 1 1 1v2"/></svg>`;
const ICON_CLEAR = `<svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.8" stroke-linecap="round" stroke-linejoin="round" width="15" height="15"><path d="m7 21-4.3-4.3c-1-1-1-2.5 0-3.4l9.6-9.6c1-1 2.5-1 3.4 0l5.6 5.6c1 1 1 2.5 0 3.4L13 21"/><path d="M22 21H7"/><path d="m5 11 9 9"/></svg>`;
const ICON_SUPER_REGEN = `<svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.8" stroke-linecap="round" stroke-linejoin="round" width="15" height="15"><polyline points="16 3 21 3 21 8"/><line x1="4" y1="20" x2="21" y2="3"/><polyline points="21 16 21 21 16 21"/><line x1="15" y1="15" x2="21" y2="21"/><line x1="4" y1="4" x2="9" y2="9"/></svg>`;
const ICON_INFO = `<svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.8" stroke-linecap="round" stroke-linejoin="round" width="15" height="15"><circle cx="12" cy="12" r="10"/><path d="M10.5 11H12v6"/><path d="M10 17h4"/><circle cx="12" cy="7.3" r="1.4" fill="currentColor" stroke="none"/></svg>`;
const ICON_MAGIC = `<svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.8" stroke-linecap="round" stroke-linejoin="round" width="15" height="15"><path d="M15 4V2"/><path d="M15 16v-2"/><path d="M8 9h2"/><path d="M20 9h2"/><path d="M17.8 11.8 19 13"/><path d="M15 9h.01"/><path d="M17.8 6.2 19 5"/><path d="m3 21 9-9"/><path d="M12.2 6.2 11 5"/></svg>`;
const ICON_PROSE_REWRITE = `<svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.8" stroke-linecap="round" stroke-linejoin="round" width="15" height="15"><path d="M4 5.5A2.5 2.5 0 0 1 6.5 3H18v14H6.5A2.5 2.5 0 0 0 4 19.5z"/><path d="M4 5.5v14"/><path d="M8 7h6"/><path d="M8 11h4"/><path d="m15 19 1.5 1.5L21 16"/></svg>`;
const ICON_SEND = `<svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.8" stroke-linecap="round" stroke-linejoin="round" width="15" height="15"><line x1="22" y1="2" x2="11" y2="13"/><polygon points="22 2 15 22 11 13 2 9 22 2"/></svg>`;
export const ICON_CHEVRON = `<svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.8" stroke-linecap="round" stroke-linejoin="round" width="15" height="15"><polyline points="6 9 12 15 18 9"/></svg>`;
const ICON_FORK = `<svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.8" stroke-linecap="round" stroke-linejoin="round" width="15" height="15"><line x1="6" y1="3" x2="6" y2="15"/><circle cx="18" cy="6" r="3"/><circle cx="6" cy="18" r="3"/><path d="M18 9a9 9 0 0 1-9 9"/></svg>`;

export function buildMsgToolbar(m) {
  const isAssistant = m.role === "assistant";
  const isGreeting = isAssistant && !m.parent_id;
  const canRegen = !isGreeting && (isAssistant || !!m.id);

  const editAction = m.id
    ? `data-wf-action="messages:edit" data-msg-id="${m.id}"`
    : `data-wf-action="messages:editPending"`;
  const editBtn = `<button ${editAction} title="Edit">${ICON_EDIT}</button>`;

  const forkBtn =
    m.role === "user" && m.id
      ? `<button data-wf-action="messages:forkEdit" data-msg-id="${m.id}" title="Edit &amp; Fork">${ICON_FORK}</button>`
      : "";

  // Resolve the reply target on click: branch changes can leave a reused user row with a stale id.
  const regenAction = isAssistant
    ? m.id
      ? `data-wf-action="chat:regenerate" data-msg-id="${m.id}"`
      : `data-wf-action="chat:continue"`
    : `data-wf-action="chat:regenerateFromUser" data-msg-id="${m.id}"`;
  const regenBtn = isGreeting
    ? ""
    : !canRegen
      ? `<button disabled>${ICON_REGEN}</button>`
      : `<button ${regenAction} title="Regenerate">${ICON_REGEN}</button>`;

  const superRegenBtn =
    isAssistant && m.id
      ? `<button data-wf-action="chat:superRegenerate" data-msg-id="${m.id}" title="Super Regenerate">${ICON_SUPER_REGEN}</button>`
      : "";

  const magicBtn =
    isAssistant && m.id
      ? `<button class="msg-btn-magic" data-wf-action="chat:toggleMagic" data-msg-id="${m.id}" title="Magic Rewrite">${ICON_MAGIC}</button>`
      : "";

  const canProseRewrite =
    isAssistant &&
    m.id &&
    (m.content || "").trim() &&
    effectiveWorkflowEnabled("prose_rewriter") &&
    localMlReady("prose_rewriter");
  const proseRewriteTitle = `Rewrite ${m.has_writer_draft ? "saved pre-rewriter draft" : "this message"} or the selected text`;
  const proseRewriteBtn = canProseRewrite
    ? `<button class="msg-btn-prose-rewrite" data-wf-action="messages:proseRewrite" data-msg-id="${m.id}" title="${proseRewriteTitle}"${S.proseRewriteMsgId ? " disabled" : ""}>${ICON_PROSE_REWRITE}</button>`
    : "";

  const magicInput =
    isAssistant && m.id && S.magicInputMsgId === m.id
      ? `<span class="magic-input-wrap" id="magic-wrap-${m.id}"><input class="magic-input" type="text" placeholder="Direction/Fix..." id="magic-input-${m.id}" data-wf-action="chat:magicKey" data-wf-on="keydown" data-msg-id="${m.id}" autofocus><button class="magic-apply" data-wf-action="chat:submitMagic" data-msg-id="${m.id}" title="Apply">${ICON_SEND}</button></span>`
      : "";

  const slopBtn =
    isAssistant && m.id && S.settings?.local_ml_enabled?.slop_classifier !== false
      ? `<button class="msg-btn-slop" data-wf-action="slop:score" data-msg-id="${m.id}" title="Score AI-slop">%</button>`
      : "";

  const infoBtn =
    isAssistant && m.id
      ? `<button class="msg-btn-info" data-wf-action="messages:info" data-msg-id="${m.id}" title="Info">${ICON_INFO}</button>`
      : "";

  const delBtn = !m.id
    ? `<button disabled class="msg-btn-del">${ICON_DEL}</button>`
    : isGreeting
      ? ""
      : `<button data-wf-action="messages:delete" data-msg-id="${m.id}" title="Delete message, siblings, and all children" class="msg-btn-del">${ICON_DEL}</button>`;

  const diffBtn =
    S.pendingRefineDiff?.msgId && m.id === S.pendingRefineDiff.msgId && S.showEditorDiff
      ? `<button data-wf-action="inspector:clearDiff" title="Clear diff highlights" class="btn-clear-diff">${ICON_CLEAR}</button>`
      : "";

  return `${editBtn}${forkBtn}${regenBtn}${superRegenBtn}${magicBtn}${proseRewriteBtn}${magicInput}${slopBtn}${infoBtn}${_renderExtraButtons(m)}${delBtn}${diffBtn}`;
}

function _renderExtraButtons(msg) {
  if (!S.workflowMessageButtonRenderers.length) return "";
  let html = "";
  for (const { workflowId, render } of S.workflowMessageButtonRenderers) {
    if (!effectiveWorkflowEnabled(workflowId)) continue;
    try {
      const piece = render(msg);
      if (typeof piece === "string" && piece) html += piece;
    } catch (e) {
      console.error("workflow message button renderer threw:", e);
    }
  }
  return html;
}

function renderUserAttachments(userAtts) {
  if (!userAtts || userAtts.length === 0) return "";
  const items = userAtts
    .map((att) => {
      // Filename and MIME are untrusted attribute values; escape quotes with escAttr.
      const src = escAttr(userAttachmentSrc(att));
      const filename = escAttr(att.filename || "image");
      const size = Number.isFinite(att.size) && att.size > 0 ? att.size : 0;
      return `
    <div class="attachment-item">
      <img loading="lazy" decoding="async" src="${src}" alt="${filename}">
      <div class="attachment-info">
        <div class="attachment-name">${filename}</div>
        <div class="attachment-size">${formatBytes(size)}</div>
      </div>
    </div>
  `;
    })
    .join("");
  return `<div class="attachments">${items}</div>`;
}

export function getCharName() {
  const c = S.conversations.find((c) => c.id === S.activeConvId);
  return c?.character_name || "Assistant";
}

function formatStatNum(n) {
  if (n >= 1e6) return `${(n / 1e6).toFixed(1).replace(/\.0$/, "")}M`;
  if (n >= 1e3) return `${(n / 1e3).toFixed(1).replace(/\.0$/, "")}k`;
  return String(n);
}

// Reuse stats across home-screen repaints during page load, keeping the spotlight stable.
const HOME_STATS_REUSE_MS = 10_000;
let homeStatsFetch = null; // { at, promise }

function fetchHomeStats() {
  const now = Date.now();
  if (!homeStatsFetch || now - homeStatsFetch.at > HOME_STATS_REUSE_MS) {
    const promise = api.get("/stats");
    homeStatsFetch = { at: now, promise };
    promise.catch(() => {
      if (homeStatsFetch?.promise === promise) homeStatsFetch = null;
    });
  }
  return homeStatsFetch.promise;
}

// The way into Document mode, last on the home screen so it shows whether or not the stats load.
const HOME_DOCUMENT_CARD = `<button type="button" class="stat-card stat-card-clickable home-doc-card" data-wf-action="document:enter">
    <span class="home-doc-icon" aria-hidden="true">📄</span>
    <span class="stat-fav-text">
      <span class="stat-fav-name">Document mode</span>
      <span class="stat-fav-count">Raw text continuation rather than turn-based chat</span>
    </span>
  </button>`;

// The markup last written into the home stats grid: a repaint that would write the same leaves the grid, and the
// spotlight's avatar, in place.
let paintedHomeStats = { grid: null, html: "" };

async function renderHomeStats() {
  const grid = $("home-stats-grid");
  if (!grid) return;
  let s;
  try {
    s = await fetchHomeStats();
  } catch {
    return;
  }
  if ($("home-stats-grid") !== grid) return;
  if (s.total_conversations > 0) {
    $("home-greeting")?.remove();
    $("home-greeting-icon")?.remove();
  }
  const cards = [
    ["Conversations", s.total_conversations],
    ["Messages", s.total_messages],
    ["Words written", s.total_words],
    ["~Tokens generated", s.estimated_tokens],
  ];
  if (s.storage_bytes > 0) {
    cards.push(["Storage used", formatBytes(s.storage_bytes)]);
  }
  if (s.avg_latency_ms != null) {
    cards.push(["Avg response time", `${(s.avg_latency_ms / 1000).toFixed(1)}s`]);
  }
  const numericCards = cards
    .filter(([, v]) => typeof v !== "number" || v > 0)
    .map(
      ([label, v]) =>
        `<div class="stat-card"><div class="stat-card-value">${
          typeof v === "number" ? formatStatNum(v) : esc(v)
        }</div><div class="stat-card-label">${esc(label)}</div></div>`,
    )
    .join("");
  const html = renderSpotlightCard(s.character_spotlight) + numericCards + HOME_DOCUMENT_CARD;
  if (paintedHomeStats.grid === grid && paintedHomeStats.html === html) return;
  grid.innerHTML = html;
  paintedHomeStats = { grid, html };
}

const SPOTLIGHT_EYEBROWS = {
  favorite: "★ Favorite character",
  missed: "💔 Misses you",
};
function renderSpotlightCard(sp) {
  if (!sp?.name) return "";
  const av = sp.card_id
    ? avatarCell(escAttr(avatarUrl(sp.card_id)), { attrs: 'loading="lazy" decoding="async"' })
    : "👤";
  const msgs = `${formatStatNum(sp.messages)} message${sp.messages === 1 ? "" : "s"}`;
  const convs = `${formatStatNum(sp.conversations)} conversation${sp.conversations === 1 ? "" : "s"}`;
  const clickable = sp.card_id
    ? ` role="button" tabindex="0" data-wf-action="conversations:selectChar" data-char-id="${escAttr(sp.card_id)}" data-source="library"`
    : "";
  const eyebrow = SPOTLIGHT_EYEBROWS[sp.theme] ?? SPOTLIGHT_EYEBROWS.favorite;
  return `<div class="stat-card stat-card-favorite stat-card-spotlight-${esc(sp.theme)}${sp.card_id ? " stat-card-clickable" : ""}"${clickable}>
      <div class="stat-fav-eyebrow">${esc(eyebrow)}</div>
      <div class="stat-fav-body">
        <div class="stat-fav-avatar ui-avatar">${av}</div>
        <div class="stat-fav-text">
          <div class="stat-fav-name">${esc(sp.name)}</div>
          <div class="stat-fav-count">${msgs} · ${convs}</div>
        </div>
      </div>
    </div>`;
}

export const RENDER_WINDOW_SIZE = 30;

export function resetRenderWindow() {
  S.renderWindowStart = Math.max(0, S.messages.length - RENDER_WINDOW_SIZE);
}

export function ensureIndexInWindow(idx) {
  if (idx >= 0 && idx < S.renderWindowStart) {
    S.renderWindowStart = idx;
    return true;
  }
  return false;
}

// The branch pager. finalizeStreamingDiv grafts this onto the bubble it just
// baked instead of repainting the list, so both paths build it from here.
export function swipeNavHtml(m) {
  const bc = m.branch_count || 1;
  if (bc <= 1) return "";
  const bi = m.branch_index || 0;
  return `<span class="swipe-nav">
          <button data-wf-action="messages:switchBranch" data-branch-id="${m.prev_branch_id}" ${!m.prev_branch_id ? "disabled" : ""} title="Previous branch" aria-label="Previous branch">${CHEVRON_LEFT_ICON}</button>
          <span class="swipe-counter">${bi + 1}/${bc}</span>
          <button data-wf-action="messages:switchBranch" data-branch-id="${m.next_branch_id}" ${!m.next_branch_id ? "disabled" : ""} title="Next branch" aria-label="Next branch">${CHEVRON_RIGHT_ICON}</button>
        </span>`;
}

// The turn's 1-based position in the conversation, beside the speaker's name.
// With the avatar gutter on, the stylesheet moves it under the avatar instead.
export function msgNumHtml(n) {
  return `<span class="msg-num">#${n}</span>`;
}

// Card metadata above the greeting, shown only at the conversation start. These blocks have no message id or toolbar.
const SCENE_INTRO_BLOCKS = [
  ["notes", "Creator's Note", "creatorNotes"],
  ["scenario", "Scenario", "scenario"],
];

function sceneIntroEntries() {
  const intro = S.sceneIntro;
  if (!intro || intro.convId !== S.activeConvId) return [];
  const entries = [];
  for (const [kind, label, field] of SCENE_INTRO_BLOCKS) {
    const text = (intro[field] || "").trim();
    if (!text) continue;
    entries.push({
      key: `scene-${kind}`,
      html: `<div class="message scene-intro scene-intro-${kind}">
        <div class="msg-role">${esc(label)}</div>
        <div class="msg-body">${renderMessageHtml(resolvePlaceholders(text))}</div>
      </div>`,
    });
  }
  return entries;
}

function _messageHtml(m, num, avatars, playback) {
  const part = playback?.rows.find((row) => row.id === m.id);
  const advanceHtml =
    part && part === playback.rows[playback.rowIndex] && !playback.complete
      ? `<div class="expression-playback-control"><button type="button" class="btn btn-sm" data-wf-action="expression-playback:advance" ${playback.loading ? "disabled" : ""}>${playback.loading ? "Preparing expressions…" : "Next · Space"}</button></div>`
      : "";
  const isForkEditing = S.forkEditMsgId !== null && S.forkEditMsgId === m.id;
  const isEditing =
    (S.editingMsgId !== null && S.editingMsgId === m.id) || (!m.id && S.editingPendingUserMsg) || isForkEditing;
  const branchHtml = swipeNavHtml(m);
  const pendingEdit =
    m.id in S.queuedEdits && !turnActive()
      ? `<div class="msg-edit-unsaved">Edit not saved <button data-wf-action="queued-edit:retry">Retry</button> <button data-wf-action="queued-edit:discard" data-msg-id="${m.id}">Discard</button></div>`
      : "";
  const toolbar = isEditing ? pendingEdit : `${pendingEdit}<div class="msg-toolbar">${buildMsgToolbar(m)}</div>`;
  const taId = m.id ? `edit-textarea-${m.id}` : `edit-textarea-pending`;
  const [cancelAction, commitAction, commitLabel] = isForkEditing
    ? ["messages:cancelForkEdit", "messages:saveForkEdit", "Fork"]
    : m.id
      ? ["messages:cancelEdit", "messages:saveEdit", "Save"]
      : ["messages:cancelEditPending", "messages:saveEditPending", "Save"];
  const msgAttrs = m.id ? ` data-msg-id="${m.id}"` : "";
  const editActions = `<button class="btn btn-sm" data-wf-action="${cancelAction}">Cancel</button>
            <button class="btn btn-sm btn-accent" data-wf-action="${commitAction}"${msgAttrs}>${commitLabel}</button>`;
  const body = isEditing
    ? `
        <div class="msg-edit-area">
          <textarea id="${taId}" rows="5">${esc(m.content)}</textarea>
          <div class="msg-edit-actions">
            ${editActions}
          </div>
        </div>`
    : `<div class="msg-body">${
        part
          ? renderMessageHtml(part.source.slice(0, part.visibleEnd))
          : S.pendingRefineDiff?.msgId && m.id === S.pendingRefineDiff.msgId && S.showEditorDiff
            ? renderMessageDiffHtml(S.pendingRefineDiff.ops)
            : renderMessageHtml(messageDisplaySource(m))
      }</div>`;
  const attachmentsHtml = renderUserAttachments(m.user_attachments);
  const workflowArtifactsHtml = _renderWorkflowArtifacts(m);
  const rejectionHtml = _renderWorkflowRejection(m);
  const proposalsHtml = messageProposalsHtml(m) + agenticProposalsHtml(m);
  const isProseRewriting = !!m.id && m.id === S.proseRewriteMsgId;
  const rewritingHtml = isProseRewriting
    ? `<span class="msg-rewriting"><span class="dot"></span>Rewriting prose…</span>`
    : "";
  return `<div class="message ${m.role}${isProseRewriting ? " prose-rewriting" : ""}" data-msg-id="${m.id}">
        ${avatars ? speakerAvatarCell(m) : ""}<div class="msg-role">${esc(speakerLabel(m))} ${msgNumHtml(num)}${branchHtml}${rewritingHtml}</div>
        ${inlineInspectorHtml(m)}${body}${advanceHtml}${attachmentsHtml}${workflowArtifactsHtml}${rejectionHtml}${proposalsHtml}${toolbar}
      </div>`;
}

function syncStreamingAvatar(el, avatars) {
  const cell = el.querySelector(":scope > .msg-avatar");
  if (avatars && !cell) {
    const msg = { role: "assistant", speaker_member_id: S.turn.speaker?.member_id ?? null };
    el.insertAdjacentHTML("afterbegin", speakerAvatarCell(msg));
  } else if (!avatars && cell) {
    cell.remove();
  }
}

// Force off-screen bubbles visible before measuring. Batch reads and writes to avoid per-message layouts.
function _measureIntrinsicSizes(nodes) {
  if (!nodes.length) return;
  for (const el of nodes) el.classList.add("msg-measuring");
  const heights = nodes.map((el) => el.offsetHeight);
  for (let i = 0; i < nodes.length; i++) {
    // A render while the chat pane is hidden measures everything as 0. Leave the
    // stylesheet's placeholder in place rather than pinning the bubble to zero.
    if (heights[i] > 0) nodes[i].style.containIntrinsicSize = `auto ${heights[i]}px`;
    nodes[i].classList.remove("msg-measuring");
  }
}

/**
 * Paint the chat's message list. *deferSegments* paints first and adds the workflow click targets after the frame: an open
 * paints a whole fresh window, and wrapping its every word was the largest piece of that first frame. The spans change no
 * layout, so the list looks the same either way.
 */
export function renderMessages(forceBottom = false, { deferSegments = false } = {}) {
  const ct = $("chat-messages");
  ct.classList.remove("switching"); // a chat opened from the mobile drawer blanks the list until it paints
  let renderedMsgs = null;
  const avatars = S.showChatAvatars;
  ct.dataset.avatars = avatars ? "on" : "off";
  preserveScrollDistance(
    () => ct,
    50,
    () => {
      let streamingEl = null;
      let badgeEl = null;
      if (turnActive()) {
        streamingEl = S.turn.bodyEl?.closest(".message") ?? null;
        badgeEl = document.getElementById("active-director-badge");
      }
      if (!S.activeConvId) {
        // Settings the message list paints from repaint it on the home screen too, where none of them shows: keep the
        // home screen already there, so a toggle does not replay its entrance or reload the spotlight's avatar.
        if (!ct.querySelector(":scope > .empty-state > #home-stats-grid")) {
          ct.innerHTML =
            '<div class="empty-state"><div class="icon" id="home-greeting-icon">📜</div><div id="home-greeting">Select a character to begin</div><div class="stats-grid" id="home-stats-grid">' +
            HOME_DOCUMENT_CARD +
            "</div></div>";
        }
        renderHomeStats();
      } else if (!S.messages.length) {
        ct.innerHTML = S.groupCast
          ? sceneEmptyStateHtml()
          : '<div class="empty-state"><div class="icon">📜</div><div>Start writing to begin the scene</div></div>';
      } else {
        let msgs = S.messages;
        if (turnActive() && S.turn.cutoffIndex != null) {
          msgs = S.messages.slice(0, S.turn.cutoffIndex);
        }
        const start = Math.min(Math.max(S.renderWindowStart | 0, 0), msgs.length);
        if (start > 0) msgs = msgs.slice(start);
        renderedMsgs = msgs;
        // Expression playback holds back group replies the reader has not reached.
        const playback = activeExpressionPlayback();
        const unrevealed = new Set(playback?.rows.slice(playback.rowIndex + 1).map((row) => row.id));
        // Reuse the bubbles whose markup did not change. A branch swipe or a mid-stream repaint then rebuilds only the
        // rows that actually differ, instead of replaying the whole list's entrance animation and layout.
        const fresh = reconcileChildren(
          ct,
          [
            ...(start === 0 ? sceneIntroEntries() : []),
            // An aborted turn can leave two id-less rows in the list (the pending user
            // message and the unpersisted reply), so they key by position, not by role.
            ...msgs.flatMap((m, i) =>
              unrevealed.has(m.id)
                ? []
                : [{ key: m.id ? `m${m.id}` : `p${i}`, html: _messageHtml(m, start + i + 1, avatars, playback) }],
            ),
          ],
          "msg-swap",
        );
        // Rescue desktop-width card layouts first: it changes a collapsed bubble's height by thousands of pixels, so it
        // has to settle before anything records that height.
        fitMessageCards(fresh);
        // The reply the turn's last steps report on: its row holds an empty slot for the live blocks.
        if (S.turn.liveId != null) renderLiveInspector();
        // Seed the new bubbles' intrinsic sizes before the scroll math below reads scrollHeight, or a node that has
        // never been rendered still counts as the 300px placeholder and the restore lands short.
        _measureIntrinsicSizes(fresh);
        for (const el of fresh) restoreBoxScrolls(el);
      }
      if (badgeEl) ct.appendChild(badgeEl);
      if (streamingEl && !streamingHidden()) {
        syncStreamingAvatar(streamingEl, avatars);
        ct.appendChild(streamingEl);
      }
      renderTurnError(ct);
    },
    { forceBottom, anchor: topVisibleRow },
  );
  if (!turnActive()) updateContextCounter();
  _refreshWorkflowViewportObserver();
  const segmentPass = ++_segmentPass;
  if (deferSegments) {
    // A later render segments for itself, so this pass yields to it.
    requestAnimationFrame(() => setTimeout(() => segmentPass === _segmentPass && _segmentRenderedMessages(S.messages)));
  } else {
    _segmentRenderedMessages(renderedMsgs);
  }
  ensureInspections(renderedMsgs);
}

let _segmentPass = 0;

setInlineInspectorRepaint(() => renderMessages());

export function applyWorkflowTextSegments(bodyEl, msg) {
  // Segment click targets up front; text effects segment on activation to avoid unused word spans.
  if (!S.workflowClickHandlers.length && bodyEl.dataset.segApplied !== "1") return;
  segmentBody(bodyEl);
  markClickable(bodyEl, msg);
}

function _segmentRenderedMessages(renderedMsgs) {
  if (!S.workflowTextEffects.length && !S.workflowClickHandlers.length) return;
  if (!renderedMsgs) return;
  const byId = new Map();
  for (const m of renderedMsgs) if (m.id) byId.set(m.id, m);
  for (const el of document.querySelectorAll("#chat-messages .message[data-msg-id]")) {
    const msgId = Number(el.dataset.msgId);
    if (!Number.isInteger(msgId) || msgId <= 0) continue;
    if (S.pendingRefineDiff?.msgId === msgId && S.showEditorDiff) continue;
    const msg = byId.get(msgId);
    if (!msg) continue;
    const body = el.querySelector(".msg-body");
    if (body) applyWorkflowTextSegments(body, msg);
  }
}

let _contextCounterTimer = null;

// Coalesce expensive prompt-size estimates across repaints; only the latest answer matters.
export function updateContextCounter() {
  if (_contextCounterTimer) clearTimeout(_contextCounterTimer);
  _contextCounterTimer = setTimeout(() => {
    _contextCounterTimer = null;
    fetchContextSize();
  }, 250);
}

async function getContextSize(convId) {
  const r = await apiFetch(`/api/conversations/${convId}/context-size`);
  if (!r.ok) return null;
  return r.json();
}

async function fetchContextSize() {
  if (!S.activeConvId) return;
  try {
    const cid = S.activeConvId;
    const token = S.conversationViewToken;
    const data = await getContextSize(cid);
    if (S.activeConvId !== cid || S.conversationViewToken !== token) return;
    if (data) {
      S.contextSize = data;
      notify("context-size");
    }
  } catch (_e) {}
}
