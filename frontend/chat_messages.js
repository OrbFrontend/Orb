import { registerActions } from "./actions.js";
import { api } from "./api.js";
import { messageDisplaySource } from "./card_scripts.js";
import {
  canStartGeneration,
  ensureIndexInWindow,
  RENDER_WINDOW_SIZE,
  renderMessages,
  setMessages,
  streamBlocks,
} from "./chat_core.js";
import {
  clearInspectedMessage,
  clearWorkflowPhase,
  followInspectorToView,
  inspectMessage,
  setWorkflowPhase,
} from "./chat_inspector.js";
import {
  beginStreamOperation,
  endStreamOperation,
  runStreamRequest,
  syncSendButton,
  turnPayload,
} from "./chat_stream.js";
import { refreshConversationMessages, replayAttachmentInvalidations } from "./chat_workflow.js";
import { responseError, sseError } from "./errors.js";
import { fitMessageCards } from "./message_fit.js";
import { renderMessageHtml } from "./message_html.js";
import { toggleMessageInfo } from "./message_info.js";
import { pressedSelection } from "./message_selection.js";
import { confirmDelete } from "./modal.js";
import { sseEvents, streamPost } from "./sse.js";
import { conversationState, isViewing, S, streamBusy, turnActive } from "./state.js";
import { refreshState } from "./state_panel.js";
import { requestSendPermission } from "./tabLock.js";
import { localPx } from "./ui_sizing.js";
import {
  $,
  convUrl,
  initChatScrollFollow,
  markChatProgrammaticScroll,
  messageBody,
  resolvePlaceholders,
  scrollToBottom,
  scrollToMessage,
  setChatFollowing,
  toast,
} from "./utils.js";
import { validate } from "./validate.js";

function startEdit(msgId) {
  S.editingMsgId = msgId;
  S.forkEditMsgId = null;
  S.editingPendingUserMsg = false;
  ensureIndexInWindow(S.messages.findIndex((m) => m.id === msgId));
  renderMessages();
  focusEditTextarea($(`edit-textarea-${msgId}`), cancelEdit);
  scrollToMessage(msgId);
}

function cancelEdit() {
  const msgId = S.editingMsgId;
  S.editingMsgId = null;
  replayAttachmentInvalidations();
  S.editingPendingUserMsg = false;
  renderMessages();
  if (msgId != null) scrollToMessage(msgId);
}

function startForkEdit(msgId) {
  S.forkEditMsgId = msgId;
  S.editingMsgId = null;
  replayAttachmentInvalidations();
  S.editingPendingUserMsg = false;
  ensureIndexInWindow(S.messages.findIndex((m) => m.id === msgId));
  renderMessages();
  focusEditTextarea($(`edit-textarea-${msgId}`), cancelForkEdit);
  scrollToMessage(msgId);
  const childAssistant = S.messages.find((c) => c.parent_id === msgId && c.role === "assistant");
  if (childAssistant) inspectMessage(childAssistant.id);
}

function cancelForkEdit() {
  const msgId = S.forkEditMsgId;
  S.forkEditMsgId = null;
  renderMessages();
  if (msgId != null) scrollToMessage(msgId);
}

// A manual state edit lands on the branch's latest message. When the Inspector
// shows that reply, re-read it so its state block lists the edit.
document.addEventListener("state-changed", () => {
  const leaf = S.messages.at(-1);
  if (leaf?.role !== "assistant" || !leaf.id) return;
  if (S.inspectedMsgId == null || S.inspectedMsgId === leaf.id) inspectMessage(leaf.id);
});

function focusEditTextarea(ta, onEscape) {
  if (!ta) return;
  ta.addEventListener("keydown", (e) => {
    if (e.key === "Escape") {
      e.preventDefault();
      onEscape();
    }
  });
  ta.focus({ preventScroll: true });
  ta.selectionStart = ta.selectionEnd = ta.value.length;
}

/** Fit an edit box to its text, growing and shrinking, without moving the chat's scroll. */
function fitEditTextarea(ta) {
  // Hold the area's height while the box collapses to measure, so the chat never shrinks and nothing scrolls.
  const area = ta.parentElement;
  area.style.minHeight = `${area.offsetHeight}px`;
  const before = ta.style.height;
  ta.style.height = "auto";
  const lineH = parseFloat(getComputedStyle(ta).lineHeight) || 20;
  const border = ta.offsetHeight - ta.clientHeight;
  ta.style.height = `${Math.max(lineH * 3, ta.scrollHeight) + border}px`;
  area.style.minHeight = "";
  if (ta.style.height === before) return;
  const messageEl = ta.closest(".message");
  if (messageEl) messageEl.style.containIntrinsicSize = `auto ${messageEl.offsetHeight}px`;
}

for (const type of ["input", "focusin"]) {
  $("chat-messages").addEventListener(type, (e) => {
    if (e.target.matches?.(".msg-edit-area textarea")) fitEditTextarea(e.target);
  });
}
// Rewrapping at a new width changes the text's height, and the box hides its overflow. A mobile keyboard resizes
// only the height, which leaves the wrap alone.
let fitWidth = window.innerWidth;
window.addEventListener("resize", () => {
  if (window.innerWidth === fitWidth) return;
  fitWidth = window.innerWidth;
  for (const ta of document.querySelectorAll(".msg-edit-area textarea")) fitEditTextarea(ta);
});

async function deleteMessage(msgId) {
  if (streamBlocks() || S.conversationLoading) return;
  if (!requestSendPermission()) return;
  const cid = S.activeConvId;
  const token = S.conversationViewToken;
  const state = conversationState(cid);
  let detail = "Delete this message, all its siblings, and all their children?";
  if (S.groupCast) {
    try {
      const preview = await api.get(convUrl(cid, "messages", msgId, "delete-preview"));
      const count = preview.assistant_count || 0;
      detail = `Delete this message, all its siblings, and all their children? This removes ${count} group ${count === 1 ? "reply" : "replies"}.`;
    } catch (_e) {}
  }
  confirmDelete("message", detail, async () => {
    try {
      if (streamBusy(state)) return;
      const msgs = await api.del(convUrl(cid, "messages", msgId));
      setMessages(msgs, state);
      if (S.activeConvId !== cid || S.conversationViewToken !== token) return;
      S.lastDirectorData = null;
      S.lastFeedback = null;
      S.lastState = null;
      const directorState = await api.get(convUrl(cid, "director"));
      if (S.activeConvId !== cid || S.conversationViewToken !== token) return;
      S.directorState = directorState;
      renderMessages();
      clearInspectedMessage();
      await refreshState();
      setChatFollowing(true);
      scrollToBottom();
      toast("Message deleted");
    } catch (e) {
      toast(e.message, true);
    }
  });
}

const PROSE_REWRITE_CHANNEL = "prose-rewrite";

async function rewriteMessageProse(msgId, button) {
  if (!S.activeConvId || streamBlocks()) return;
  const source = S.messages.find((m) => m.id === msgId)?.content || "";
  const selection = pressedSelection(button, msgId);
  if (selection === false) {
    toast("Couldn't match the selection to this message's text", true);
    return;
  }
  if (!requestSendPermission()) return;
  const op = beginStreamOperation(S.activeConvId);
  const state = op.state;
  const sendBtn = $("send-btn");
  const stopBtn = $("stop-btn");
  // The server's final word: the saved text, and whether the replacement committed.
  let result = null;
  S.proseRewriteMsgId = msgId;
  sendBtn.disabled = true;
  sendBtn.style.display = "none";
  stopBtn.style.display = "flex";
  stopBtn.title = "Stop prose rewrite";
  renderMessages();
  setWorkflowPhase(PROSE_REWRITE_CHANNEL, "Rewriting prose…");
  try {
    const response = await streamPost(
      `${convUrl(op.convId, "messages", msgId, "prose-rewrite")}?operation_id=${op.record.id}`,
      selection ? { selection } : {},
      op.signal,
    );
    if (!response.ok) throw await responseError(response);
    for await (const { event, data } of sseEvents(response.body, { signal: op.signal })) {
      if (event === "prose_rewrite_update") {
        // Previews hold still once Stop is pressed; the saved row replaces them.
        if (op.stopping) continue;
        try {
          if (isViewing(state)) applyProseRewriteSnapshot(msgId, JSON.parse(data).draft);
        } catch (_) {}
      } else if (event === "prose_rewrite_done") {
        result = JSON.parse(data);
        if (result.aborted) toast("Prose rewrite stopped");
        else if (result.warning) toast(`Prose rewriter didn't run: ${result.warning}`, true);
        else toast(result.changed ? "Rewritten" : "No prose changes needed");
      } else if (event === "error") {
        throw sseError(data, "Prose rewrite failed");
      }
    }
    if (!result) throw new Error("Prose rewrite stream ended before completion");
  } catch (e) {
    if (op.stopping || e?.name === "AbortError") toast("Prose rewrite stopped");
    else if (e.status === 503) toast("Turn on the Prose Rewriter and download a model in Workflow → Secondary");
    else {
      console.error("prose rewrite failed", e);
      toast(e.message || "Prose rewrite failed", true);
    }
    // A broken stream may leave the server still writing, so drop it and let
    // settle() ask /stop. A refused request (an HTTP status) never opened one.
    if (e.status == null) op.disconnect();
  } finally {
    // Whether or not the replacement committed before the stream ended, the
    // saved row decides what the message shows once the server has settled.
    await op.settle();
    try {
      const token = S.conversationViewToken;
      const msgs = await api.get(convUrl(op.convId, "messages"));
      setMessages(msgs, state);
      if (isViewing(state) && token === S.conversationViewToken) renderMessages();
    } catch (error) {
      toast(`Failed to sync messages: ${error.message}`, true);
      if (isViewing(state)) applyProseRewriteSnapshot(msgId, result && !result.aborted ? result.content : source);
    }
    endStreamOperation(op);
    state.proseRewriteMsgId = null;
    clearWorkflowPhase(PROSE_REWRITE_CHANNEL, state);
    if (isViewing(state)) {
      syncSendButton(state);
      sendBtn.style.display = "flex";
      stopBtn.style.display = "none";
      stopBtn.title = "Stop generation";
      renderMessages();
      if (result) scrollToMessage(msgId);
    }
  }
}

function applyProseRewriteSnapshot(msgId, content) {
  const message = S.messages.find((m) => m.id === msgId);
  if (message) message.content = content;
  const body = messageBody(msgId);
  if (!body) return;
  body.innerHTML = renderMessageHtml(messageDisplaySource(message || { role: "assistant", content }));
  fitMessageCards(body);
}

// Swipes arrive faster than the round trip they start, so responses can land out
// of order. Only the newest switch is allowed to touch the DOM.
let _branchSwitchSeq = 0;

async function switchBranch(msgId) {
  if (!msgId || streamBlocks() || S.conversationLoading) return;
  if (!requestSendPermission()) return;
  const seq = ++_branchSwitchSeq;
  const cid = S.activeConvId;
  const token = S.conversationViewToken;
  try {
    const currentBranchMsg = S.messages.find((m) => m.next_branch_id === msgId || m.prev_branch_id === msgId);
    const ct = $("chat-messages");
    const oldEl = currentBranchMsg?.id ? ct?.querySelector(`.message[data-msg-id="${currentBranchMsg.id}"]`) : null;
    // The swiped bubble's top holds its place, or lands at the viewport top when it was scrolled past. Positions
    // come from layout, not rects: the new bubble's entrance animation offsets its rect while it plays.
    const oldTop = oldEl?.offsetTop ?? null;
    const scrolledPast = oldEl
      ? Math.max(0, localPx(ct, ct.getBoundingClientRect().top - oldEl.getBoundingClientRect().top))
      : 0;
    const scrollTop = ct ? ct.scrollTop : 0;

    const switched = await api.post(convUrl(S.activeConvId, "messages", msgId, "switch-branch"), {});
    if (seq !== _branchSwitchSeq || S.activeConvId !== cid || S.conversationViewToken !== token) return;

    // Paint and restore scroll in one task to avoid a frame at the old offset. The jump is instant: a smooth
    // scroll would still sit at the old offset when the next repaint reads it.
    setMessages(switched);
    renderMessages();
    if (ct) {
      const newEl = oldTop !== null ? ct.querySelector(`.message[data-msg-id="${msgId}"]`) : null;
      markChatProgrammaticScroll();
      ct.scrollTo({
        top: newEl ? scrollTop + newEl.offsetTop - oldTop - scrolledPast : scrollTop,
        behavior: "instant",
      });
      setChatFollowing(ct.scrollHeight - ct.scrollTop - ct.clientHeight <= 20);
    }

    // Inspector-only state. It never feeds the message list, so it trails the
    // paint instead of holding it behind another round trip.
    await refreshBranchInspector(seq, cid, token, msgId);
  } catch (e) {
    toast(e.message, true);
  }
}

/** The Inspector's state for the branch chat *cid* now shows, while switch *seq* is still the newest and the view its own. */
async function refreshBranchInspector(seq, cid, token, inspectId) {
  S.lastDirectorData = null;
  S.lastFeedback = null;
  S.lastState = null;
  const directorState = await api.get(convUrl(cid, "director"));
  if (seq !== _branchSwitchSeq || S.activeConvId !== cid || S.conversationViewToken !== token) return;
  S.directorState = directorState;
  if (inspectId != null) await inspectMessage(inspectId);
  else clearInspectedMessage();
  await refreshState();
}

/**
 * Show the branch chat *cid* is on after something outside the chat switched it, while that chat is still in view. The
 * message list repaints through the shared refresh, which waits while a message is being edited; a chat not in view paints
 * nothing. The Inspector, as after the arrows, shows a message the chat now shows: the one it had if that is still on the
 * branch, else the branch's last reply.
 */
export async function showBranchChange(cid) {
  if (S.activeConvId !== cid) return;
  const seq = ++_branchSwitchSeq;
  const token = S.conversationViewToken;
  try {
    if (!(await refreshConversationMessages(null, cid, { announce: false }))) return;
    if (seq !== _branchSwitchSeq || S.activeConvId !== cid || S.conversationViewToken !== token) return;
    const inspected = S.inspectedMsgId;
    const shown = inspected != null && S.messages.some((m) => m.id === inspected);
    const lastReply = S.messages.findLast((m) => m.role === "assistant" && m.id)?.id ?? null;
    await refreshBranchInspector(seq, cid, token, inspected == null ? null : shown ? inspected : lastReply);
  } catch (e) {
    console.error("Failed to show the switched branch:", e);
  }
}

function isChatNavBlocked(target) {
  if (S.documentMode) return true;
  if (target) {
    const tag = target.tagName;
    if (tag === "INPUT" || tag === "TEXTAREA" || tag === "SELECT" || target.isContentEditable) return true;
  }
  if ($("modal-root")?.innerHTML || $("modal-crop-root")?.innerHTML) return true;
  if (!S.activeConvId) return true;
  if (S.editingMsgId != null || S.forkEditMsgId != null || S.editingPendingUserMsg) return true;
  return false;
}

function navigateLastBranch(dir) {
  if (turnActive()) return false;
  const msgs = S.messages || [];
  for (let i = msgs.length - 1; i >= 0; i--) {
    const m = msgs[i];
    if ((m.branch_count || 1) > 1) {
      const target = dir < 0 ? m.prev_branch_id : m.next_branch_id;
      if (target) {
        switchBranch(target);
        return true;
      }
      return false;
    }
  }
  return false;
}

function handleChatKeyNav(e) {
  if (e.ctrlKey || e.metaKey || e.altKey || e.shiftKey) return;
  const key = e.key;
  if (key !== "ArrowLeft" && key !== "ArrowRight" && key !== "ArrowUp" && key !== "ArrowDown") return;
  if (isChatNavBlocked(e.target)) return;

  if (key === "ArrowLeft" || key === "ArrowRight") {
    if (navigateLastBranch(key === "ArrowLeft" ? -1 : 1)) e.preventDefault();
    return;
  }

  const ct = $("chat-messages");
  if (!ct) return;
  e.preventDefault();
  ct.scrollTop += key === "ArrowUp" ? -60 : 60;
}

export function initChatKeyNav() {
  document.addEventListener("keydown", handleChatKeyNav);
}

const BACKFILL_TRIGGER = 200; // px from top
export function initAutoscroll() {
  const ct = $("chat-messages");
  if (!ct) return;
  initChatScrollFollow(ct, {
    onScroll: () => {
      followInspectorToView();
      if (S.renderWindowStart > 0 && ct.scrollTop <= BACKFILL_TRIGGER) {
        S.renderWindowStart = Math.max(0, S.renderWindowStart - RENDER_WINDOW_SIZE);
        renderMessages();
      }
    },
  });
}

export function initChatSwipeNav() {
  const ct = $("chat-messages");
  if (!ct) return;

  const SWIPE_MIN_DX = 50; // minimum horizontal travel in px
  const SWIPE_MAX_DT = 600; // maximum gesture duration in ms
  const SWIPE_RATIO = 1.5; // horizontal-to-vertical travel ratio

  let startX = 0;
  let startY = 0;
  let startT = 0;
  let active = false;

  ct.addEventListener(
    "touchstart",
    (e) => {
      if (e.touches.length !== 1) {
        active = false;
        return;
      }
      const tgt = e.target;
      if (tgt?.closest?.(".swipe-nav, .msg-toolbar, .msg-edit-area, button, a, input, textarea")) {
        active = false;
        return;
      }
      if (isChatNavBlocked(tgt)) {
        active = false;
        return;
      }
      const t = e.touches[0];
      startX = t.clientX;
      startY = t.clientY;
      startT = Date.now();
      active = true;
    },
    { passive: true },
  );

  ct.addEventListener(
    "touchend",
    (e) => {
      if (!active) return;
      active = false;
      const t = e.changedTouches[0];
      if (!t) return;
      const dx = t.clientX - startX;
      const dy = t.clientY - startY;
      const dt = Date.now() - startT;
      if (dt > SWIPE_MAX_DT) return;
      if (Math.abs(dx) < SWIPE_MIN_DX) return;
      if (Math.abs(dx) < Math.abs(dy) * SWIPE_RATIO) return;
      if (isChatNavBlocked(e.target)) return;
      navigateLastBranch(dx < 0 ? 1 : -1);
    },
    { passive: true },
  );
}

function readEditDraft(textareaId) {
  const ta = $(textareaId);
  if (!ta) return null;
  const validation = validate.validateEditMessage(ta.value);
  if (!validation.valid) {
    toast(validation.error, true);
    return null;
  }
  return ta.value;
}

async function saveEdit(msgId, _role) {
  if (!requestSendPermission()) return;
  const content = readEditDraft(`edit-textarea-${msgId}`);
  if (content === null) return;
  S.editingMsgId = null;
  replayAttachmentInvalidations();
  S.editingPendingUserMsg = false;

  if (turnActive()) {
    const idx = S.messages.findIndex((m) => m.id === msgId);
    if (idx >= 0) S.messages[idx].content = content;
    S.queuedEdits[msgId] = content;
    renderMessages();
    return;
  }

  try {
    await api.post(convUrl(S.activeConvId, "messages", msgId, "edit"), { content, regenerate: false });
    setMessages(await api.get(convUrl(S.activeConvId, "messages")));
    renderMessages();
    scrollToMessage(msgId);
    toast("Message edited");
  } catch (e) {
    toast(e.message, true);
  }
}

async function saveForkEdit(msgId) {
  const content = readEditDraft(`edit-textarea-${msgId}`);
  if (content === null) return;
  if (!S.activeConvId || !canStartGeneration()) return;

  const original = S.messages.find((m) => m.id === msgId);
  const resolved = resolvePlaceholders(content.trim());
  S.forkEditMsgId = null;

  const idx = S.messages.findIndex((m) => m.id === msgId);
  const userMsg = {
    role: "user",
    content: resolved,
    id: null,
    branch_count: 1,
    branch_index: 0,
    prev_branch_id: null,
    next_branch_id: null,
    user_attachments: original?.user_attachments ? [...original.user_attachments] : [],
  };

  await runStreamRequest(
    convUrl(S.activeConvId, "messages", msgId, "fork-edit"),
    { content: resolved, ...turnPayload() },
    {
      pendingUser: { msg: userMsg, at: idx >= 0 ? idx : S.messages.length },
      beforeRender: () => setChatFollowing(true),
      anchorStream: true,
      afterDone: renderMessages,
    },
  );
}

function startEditPending() {
  S.editingPendingUserMsg = true;
  S.editingMsgId = null;
  replayAttachmentInvalidations();
  S.forkEditMsgId = null;
  renderMessages();
  focusEditTextarea($("edit-textarea-pending"), cancelEditPending);
}

async function saveEditPending() {
  const content = readEditDraft("edit-textarea-pending");
  if (content === null) return;
  const trimmed = content.trim();
  S.editingPendingUserMsg = false;

  const pendingIdx = S.messages.findLastIndex((m) => m.role === "user" && !m.id);
  if (pendingIdx >= 0) {
    S.messages[pendingIdx].content = trimmed;
  }

  const lastUser = S.messages.findLast((m) => m.role === "user");
  if (lastUser?.id) {
    saveEdit(lastUser.id, "user");
    return;
  }
  S.pendingUserMsgEdit = trimmed;

  renderMessages();
}

function cancelEditPending() {
  S.editingPendingUserMsg = false;
  renderMessages();
}

export { inspectMessage } from "./chat_inspector.js";

registerActions("messages", {
  edit: (el) => startEdit(Number(el.dataset.msgId)),
  editPending: () => startEditPending(),
  forkEdit: (el) => startForkEdit(Number(el.dataset.msgId)),
  cancelEdit: () => cancelEdit(),
  saveEdit: (el) => saveEdit(Number(el.dataset.msgId)),
  cancelForkEdit: () => cancelForkEdit(),
  saveForkEdit: (el) => saveForkEdit(Number(el.dataset.msgId)),
  cancelEditPending: () => cancelEditPending(),
  saveEditPending: () => saveEditPending(),
  delete: (el) => deleteMessage(Number(el.dataset.msgId)),
  switchBranch: (el) => switchBranch(Number(el.dataset.branchId)),
  proseRewrite: (el) => rewriteMessageProse(Number(el.dataset.msgId), el),
  info: (el) => toggleMessageInfo(el),
});
