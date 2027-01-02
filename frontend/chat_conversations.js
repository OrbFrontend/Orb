import { registerActions } from "./actions.js";
import { api } from "./api.js";
import { onConvSwitch, stopAll as stopAllAudio } from "./audio_player.js";
import {
  ensureIndexInWindow,
  renderMessages,
  resetRenderWindow,
  setMessages,
  updateContextCounter,
} from "./chat_core.js";
import { clearInspectedMessage, renderInspector } from "./chat_inspector.js";
import { setLookups } from "./chat_lookups.js";
import { inspectMessage } from "./chat_messages.js";
import { cancelStreamingPaint, restoreStreamingView, syncSendButton, syncStreamControls } from "./chat_stream.js";
import { resetWorkflowViewportState } from "./chat_workflow.js";
import { sseError } from "./errors.js";
import { groupFamily, groupRootId } from "./group_cast.js";
import { loadGroupCast, renderGroupCast, renderGroupList } from "./group_setup.js";
import { CHEVRON_LEFT_ICON, CHEVRON_RIGHT_ICON } from "./icons.js";
import { renderInteractiveFragments, renderMoodFragments } from "./library_fragments.js";
import { chatHeaderAvatarHtml, refreshCharacters, renderCharacters } from "./library_sidebar.js";
import { reflectConversationWorldActivation, renderWorldsSidebar } from "./lorebooks.js";
import { closePanelOverChat, closeSidebarDrawer } from "./mobile.js";
import { closeModal, setModalDismiss, showConfirmModal, showModal, switchTab } from "./modal.js";
import { begin, beginStream, finish, ownsView, runningFor, settle, streamEvents } from "./operations.js";
import { updateUserBtn } from "./settings_personas.js";
import { unescapeSSE } from "./sse.js";
import {
  charactersView,
  conversationState,
  forgetRetainedView,
  notify,
  releaseConversationState,
  S,
  streamBusy,
  turnActive,
  upgradeLegacyFragment,
} from "./state.js";
import { refreshState } from "./state_panel.js";
import { countWords } from "./text_segmentation.js";
import {
  $,
  CHAT_AVATAR_ICON,
  convUrl,
  esc,
  formatRelativeDate,
  HOME_AVATAR_HTML,
  plural,
  scrollToBottom,
  scrollToMessage,
  setChatFollowing,
  setChatTitle,
  toast,
} from "./utils.js";
import { clearTextEffect } from "./workflow_text_effects.js";

export async function loadConversations() {
  S.conversations = await api.get("/conversations");
  // A rename from elsewhere (the assistant, a card edit) reaches the open chat's title here.
  const active = S.conversations.find((c) => c.id === S.activeConvId);
  if (active) setChatTitle(active.title || active.character_name || "");
  notify("conversations");
}

document.addEventListener("group-created", async (event) => {
  await loadConversations();
  await selectConversation(event.detail);
});
document.addEventListener("group-selected", (event) => selectConversation(event.detail));
document.addEventListener("group-delete-request", (event) => _deleteGroupFamily(event.detail));
document.addEventListener("group-cast-updated", () => refreshSceneCardFragments());
document.addEventListener("chat-view-resumed", () => {
  restoreStreamingView();
  syncStreamControls();
  renderMessages();
  renderInspector();
});

/** Adopt the scene's *cards*. *refreshStateTab* false when the caller already started the State tab's read. */
export function stashSceneCards(cards, { refreshStateTab = true } = {}) {
  const list = (Array.isArray(cards) ? cards : [cards]).filter(Boolean);
  const merge = (pick, globals) => {
    const claimed = new Set(globals.map((g) => g.id));
    const out = [];
    for (const card of list) {
      const frags = pick(card?.extensions?.orb?.fragments);
      for (const f of Array.isArray(frags) ? frags : []) {
        if (!f?.id || f.enabled === false || claimed.has(f.id)) continue;
        // A card's agentic fragment is listed but skipped, so it does not take the id from another card.
        if (f.field_type !== "agentic") claimed.add(f.id);
        out.push(upgradeLegacyFragment(f));
      }
    }
    return out;
  };
  S.cardMoodFragments = merge((frags) => frags?.mood, S.moodFragments);
  S.cardInteractiveFragments = merge((frags) => frags?.interactive, S.interactiveFragments);
  S.sceneIntro = sceneIntroFrom(list);
  renderMoodFragments();
  renderInteractiveFragments();
  // The scene's cards carry state fragments too: re-read the State tab on a
  // conversation switch, a cast edit, and a card save alike.
  if (refreshStateTab) refreshState();
}

// Refresh solo-card framing with the card. Groups use their scene settings instead.
function sceneIntroFrom(cards) {
  const conv = S.conversations.find((c) => c.id === S.activeConvId);
  if (!conv || conv.kind === "group") return null;
  const card = cards.find((c) => c.id === conv.character_card_id);
  if (!card) return null;
  return { convId: conv.id, scenario: card.scenario || "", creatorNotes: card.creator_notes || "" };
}

function sceneCardIds(conv) {
  if (conv?.kind === "group") {
    return [...new Set((S.groupCast?.members || []).map((member) => member.character_card_id).filter(Boolean))];
  }
  return conv?.character_card_id ? [conv.character_card_id] : [];
}

export async function refreshSceneCardFragments() {
  const conv = S.conversations.find((c) => c.id === S.activeConvId);
  const token = S.conversationViewToken;
  const cards = await fetchSceneCards(sceneCardIds(conv));
  if (ownsView(token, conv?.id)) stashSceneCards(cards);
}

/** Close the open chat, keeping its draft, and show the home screen. A running turn carries on in the background. */
export function goHome() {
  const previousId = S.activeConvId;
  if (previousId) {
    cancelStreamingPaint();
    const draft = $("chat-input").value;
    conversationState(previousId).draft = draft;
    localStorage.setItem(`orb-chat-draft:${previousId}`, draft);
    S.conversationViewToken++;
  }
  resetChatUI();
  $("chat-input").value = "";
  if (previousId) releaseConversationState(previousId);
}

export function resetChatUI() {
  stopAllAudio();
  clearTextEffect();
  markRevalidating(false);
  S.activeCharId = null;
  S.activeConvId = null;
  notify("conversations");
  renderCharacters();
  S.groupCast = null;
  S.pinnedSpeakerId = null;
  S.consumedSpeakerId = null;
  stashSceneCards(null);
  S.messages = [];
  S.lastDirectorData = null;
  S.lastFeedback = null;
  S.lastState = null;
  S.lastDecisions = null;
  setLookups(S, null);
  S.directorState = null;
  S.inspectedMsgId = null;
  S.inspectedDirectorData = null;
  paintHomeHeader();
  // A turn left running in the background keeps its Stop button and streaming look off the home screen.
  syncStreamControls();
  $("chat-input").disabled = true;
  $("send-btn").disabled = true;
  renderMessages();
  renderInspector();
  renderWorldsSidebar();
  updateUserBtn(); // no active character -> drop any locked-to-character icon
}

export async function selectChar(id, source = "recent") {
  if (S.activeCharId === id || S._selectCharLock) return;
  S._selectCharLock = true;
  try {
    S.activeCharId = id;
    refreshCharacters();
    const existing = S.conversations.find((c) => c.character_card_id === id);
    if (existing) {
      if (source === "library") {
        // Only the recent-chats order reads the touch, so the open does not wait for it.
        existing.last_accessed_at = new Date().toISOString();
        api.post(`/conversations/${existing.id}/touch`).catch((e) => console.warn("Failed to touch conversation:", e));
      }
      await selectConversation(existing.id);
    } else {
      try {
        await openCreatedConversation(await api.post("/conversations", { character_card_id: id }));
      } catch (e) {
        toast(e.message, true);
      }
    }
    refreshCharacters();
  } finally {
    S._selectCharLock = false;
  }
}

async function newConvForChar(id) {
  try {
    const conv = await api.post("/conversations", { character_card_id: id });
    S.activeCharId = id;
    renderCharacters();
    await openCreatedConversation(conv);
  } catch (e) {
    toast(e.message, true);
  }
}

async function newConversationHere() {
  const conv = S.conversations.find((c) => c.id === S.activeConvId);
  if (conv?.kind !== "group") {
    if (!S.activeCharId) {
      toast("Select a character first", true);
      return;
    }
    await newConvForChar(S.activeCharId);
    return;
  }
  try {
    await openCreatedConversation(await api.post(convUrl(conv.id, "group-conversation")));
  } catch (e) {
    toast(e.message, true);
  }
}

/**
 * Open *conv*, a conversation row the server just created. It joins the list provisionally, so the open runs beside the full
 * list reload (the slowest read in the app) instead of after it; the reload then replaces the row with its listed form.
 */
async function openCreatedConversation(conv) {
  if (!S.conversations.some((c) => c.id === conv.id)) S.conversations = [conv, ...S.conversations];
  const listed = loadConversations();
  await selectConversation(conv.id);
  await listed;
}

// A press on a chat link starts its reads before the click lands, and hovering one with a mouse does after a short dwell.
// The open that follows takes them while they are fresh; older ones are refetched rather than trusted.
const PREFETCH_TTL_MS = 4000;
const HOVER_PREFETCH_MS = 90;
const prefetched = new Map(); // cid -> { at, data }

function fetchSceneCards(cardIds) {
  return Promise.all(cardIds.map((cardId) => api.get(`/characters/${cardId}`).catch(() => null)));
}

/**
 * Start the reads that open chat *id*, its scene cards included: a solo chat names its card, and the conversation list
 * carries a group's active cast cards, so neither waits for the cast to load. ``cards`` maps card id to card.
 */
function fetchConversationData(id) {
  const conv = S.conversations.find((c) => c.id === id);
  const core = Promise.all([
    conv ? api.get(convUrl(id, "worlds")) : null,
    api.get(convUrl(id, "messages")),
    api.get(convUrl(id, "director")),
  ]);
  // An open superseded before it awaits these, or a prefetch never taken, must not surface as an unhandled rejection; the
  // open that does await them still sees the error.
  core.catch(() => {});
  const cardIds = conv?.kind === "group" ? conv.group_card_ids || [] : sceneCardIds(conv);
  const cards = fetchSceneCards(cardIds).then((list) => new Map(cardIds.map((cardId, i) => [cardId, list[i]])));
  return { core, cards };
}

/** The scene's cards in *cardIds* order, from those *fetched* up front; any the cast added since are read now. */
function sceneCardsFrom(fetched, cardIds) {
  return Promise.all(
    cardIds.map((cardId) =>
      fetched.has(cardId) ? fetched.get(cardId) : api.get(`/characters/${cardId}`).catch(() => null),
    ),
  );
}

function prefetchConversation(id) {
  if (!id || id === S.activeConvId) return;
  // A chat with a stream running is reread when opened: its rows change under any copy taken now.
  const state = S.conversationStates.get(id);
  if (state && streamBusy(state)) return;
  const now = performance.now();
  // Hovering down a long list leaves prefetches nobody opens; each holds a whole message list.
  for (const [cid, entry] of prefetched) if (now - entry.at >= PREFETCH_TTL_MS) prefetched.delete(cid);
  if (prefetched.has(id)) return;
  const data = fetchConversationData(id);
  prefetched.set(id, { at: now, data });
  data.core.catch(() => {
    if (prefetched.get(id)?.data === data) prefetched.delete(id);
  });
}

/** The reads for opening chat *id*, which is now the active one: a fresh prefetch if there is one, else new requests. */
function takeConversationData(id) {
  const hit = prefetched.get(id);
  prefetched.delete(id);
  return hit && performance.now() - hit.at < PREFETCH_TTL_MS && !streamBusy() ? hit.data : fetchConversationData(id);
}

/** The chat a press on *target* would open, if it is a link to one other than the open chat. */
function prefetchTargetOf(target) {
  const el = target?.closest?.("[data-wf-action], [data-group-conversation-id], button");
  if (!el) return null;
  if (el.dataset.groupConversationId) return el.dataset.groupConversationId;
  const action = el.dataset.wfAction;
  if (action === "conversations:open") return el.dataset.convId;
  if (action === "conversations:selectChar" && el.dataset.charId !== S.activeCharId) {
    return S.conversations.find((c) => c.character_card_id === el.dataset.charId)?.id ?? null;
  }
  return null;
}

let hoverPrefetch = null;
document.addEventListener("pointerdown", (event) => prefetchConversation(prefetchTargetOf(event.target)), {
  capture: true,
  passive: true,
});
document.addEventListener(
  "pointerover",
  (event) => {
    if (event.pointerType !== "mouse") return;
    const id = prefetchTargetOf(event.target);
    if (id === hoverPrefetch?.id) return;
    clearTimeout(hoverPrefetch?.timer);
    hoverPrefetch = id ? { id, timer: setTimeout(() => prefetchConversation(id), HOVER_PREFETCH_MS) } : null;
  },
  { passive: true },
);

/** The header with no chat open: the app's mark and a prompt to pick a character, with no chat details to open. */
function paintHomeHeader() {
  setChatTitle("Select a character");
  const title = $("chat-header-title");
  title.disabled = true;
  title.removeAttribute("title");
  const av = $("chat-avatar");
  av.innerHTML = HOME_AVATAR_HTML;
  av.style.cursor = "";
  av.classList.remove("avatar-halo");
}

/** Show *conv*'s title and avatar in the chat header, and mark its character in the sidebar. */
function paintChatHeader(conv) {
  const title = $("chat-header-title");
  title.disabled = false;
  title.title = "Show chat details";
  const prevCharId = S.activeCharId;
  if (conv?.kind === "group") S.activeCharId = null;
  else if (conv?.character_card_id) S.activeCharId = conv.character_card_id;
  if (S.activeCharId !== prevCharId) refreshCharacters();
  renderGroupList();
  updateUserBtn();
  setChatTitle(conv ? conv.title || conv.character_name : "");
  const av = $("chat-avatar");
  av.style.cursor = conv?.kind === "group" ? "pointer" : "";
  if (conv?.kind === "group") {
    av.textContent = "👥";
  } else if (conv?.character_card_id) {
    // The library's bust token, not a fresh timestamp: an avatar edit bumps it, and otherwise the header reuses the
    // cached image instead of downloading it again on every switch.
    av.innerHTML = chatHeaderAvatarHtml(conv.character_card_id);
  } else {
    av.textContent = CHAT_AVATAR_ICON;
  }
  const expressive = (cardId) => Boolean(charactersView().find((c) => c.id === cardId)?.has_expressions);
  const hasExpr = conv?.kind === "group" ? sceneCardIds(conv).some(expressive) : expressive(conv?.character_card_id);
  av.classList.toggle("avatar-halo", hasExpr);
}

/** Drop what the previous chat left in the view: open editors, the render window, playing audio, text effects. */
function enterConversationView() {
  resetRenderWindow();
  S.editingMsgId = null;
  S.magicInputMsgId = null;
  resetWorkflowViewportState();
  clearTextEffect();
  onConvSwitch();
  setChatFollowing(true);
}

/**
 * Paint the chat's messages at the bottom and inspect its latest reply. *reinspect* false keeps the inspection when the
 * latest reply is the one already inspected, as after a cached paint the server copy only confirmed.
 */
function paintConversationView({ reinspect = true } = {}) {
  restoreStreamingView();
  renderMessages(true, { deferSegments: true });
  scrollToBottom();
  const lastAsst = S.messages.findLast((m) => m.role === "assistant" && m.id);
  if (turnActive()) {
    renderInspector();
  } else if (lastAsst) {
    if (reinspect || lastAsst.id !== S.inspectedMsgId) inspectMessage(lastAsst.id);
  } else {
    clearInspectedMessage();
  }
}

/** Resolves once a frame has been drawn and handed to the compositor: one frame did not always start a slide. */
function afterNextFrame() {
  return new Promise((resolve) => requestAnimationFrame(() => requestAnimationFrame(() => setTimeout(resolve, 0))));
}

/** While a cached view waits for the server copy, its rows take no actions: their ids may be about to change. */
function markRevalidating(on) {
  $("chat-messages").classList.toggle("revalidating", on);
}

export async function selectConversation(id) {
  cancelStreamingPaint();
  markRevalidating(false);
  const previousId = S.activeConvId;
  if (previousId) {
    const draft = $("chat-input").value;
    conversationState(previousId).draft = draft;
    localStorage.setItem(`orb-chat-draft:${previousId}`, draft);
  }
  const token = ++S.conversationViewToken;
  $("chat-input").disabled = true;
  $("send-btn").disabled = true;
  S.activeConvId = id;
  notify("conversations");
  if (previousId !== id) releaseConversationState(previousId);
  // A chat viewed recently still holds the view it showed: paint that at once, and let the server copy replace it.
  const cached = Boolean(conversationState(id).viewLoaded) && !turnActive();
  S.conversationLoading = true;
  const conv = S.conversations.find((c) => c.id === id);
  // Started before the group cast loads, so the two run side by side.
  const data = takeConversationData(id);
  // The server builds the State tab from its own copy of the cards, so its read need not wait for the client's.
  refreshState();
  // Opened with the narrow layout's drawer over the chat: close it, show the chat's header over a blank list, and paint
  // the rows only once a frame has started the slide, so a long chat's paint runs under the slide rather than holding the
  // drawer open. The old rows are hidden rather than removed: emptying the list would scroll it to the top and backfill.
  if (closeSidebarDrawer()) {
    paintChatHeader(conv);
    $("chat-messages").classList.add("switching");
    await afterNextFrame();
    if (!ownsView(token, id)) return;
  }
  try {
    if (!turnActive()) {
      S.lastDirectorData = null;
      S.lastFeedback = null;
      S.lastState = null;
      S.lastDecisions = null;
      setLookups(S, null);
      S.reasoningDirector = "";
      S.reasoningWriter = "";
      S.reasoningEditor = "";
      S.reasoningByPass = {};
      S.reasoningPassActive = 0;
      S.reasoningPassSelected = 0;
      S.reasoningUserOverride = false;
    }
    $("chat-input").value = conversationState(id).draft || localStorage.getItem(`orb-chat-draft:${id}`) || "";
    syncStreamControls();
    if (cached) {
      paintChatHeader(conv);
      renderGroupCast();
      renderMoodFragments();
      renderInteractiveFragments();
      renderWorldsSidebar();
      enterConversationView();
      // Typing can start now; Send stays blocked by conversationLoading until the server copy lands.
      $("chat-input").disabled = false;
      markRevalidating(true);
      paintConversationView();
    }
    await loadGroupCast(conv);
    if (!ownsView(token, id)) return;
    if (!cached || conv?.kind === "group") paintChatHeader(conv);

    // Navigation reads scene choices without changing any World defaults.
    const [[activation, msgs, directorState], fetchedCards] = await Promise.all([data.core, data.cards]);
    const cards = await sceneCardsFrom(fetchedCards, sceneCardIds(conv));
    if (!ownsView(token, id)) return;
    S.conversationLoading = false;
    $("chat-input").disabled = false;
    syncSendButton();
    if (activation) reflectConversationWorldActivation(activation.world_ids);
    setMessages(msgs);
    S.directorState = directorState;
    stashSceneCards(cards, { refreshStateTab: false });
    conversationState(id).viewLoaded = true;
    if (cached) {
      // The server copy may have more rows than the cached one; unchanged rows keep their nodes.
      resetRenderWindow();
      markRevalidating(false);
    } else {
      enterConversationView();
    }
    paintConversationView({ reinspect: !cached });
    if (conv?.kind === "group" && !S.messages.length) $("chat-input").focus();
  } catch (error) {
    if (ownsView(token, id)) {
      S.conversationLoading = true;
      $("chat-input").disabled = true;
      $("send-btn").disabled = true;
      toast(`Conversation failed to load: ${error.message}`, true);
    }
  }
}

/** Show message *msgId* of chat *id*, opening the chat if it is another one. */
async function openMessage(id, msgId) {
  if (S.activeConvId !== id) {
    if (!S.conversations.some((c) => c.id === id)) return toast("That chat was deleted", true);
    await selectConversation(id);
    if (S.activeConvId !== id) return;
  }
  const index = S.messages.findIndex((m) => m.id === msgId);
  if (index < 0) return toast("That message is not on the branch this chat shows", true);
  if (ensureIndexInWindow(index)) renderMessages();
  closePanelOverChat();
  requestAnimationFrame(() => scrollToMessage(msgId));
}

/** Let go of chat *id*, deleted on the server: if it is the one open, the chat view empties. */
function closeDeletedConversation(id) {
  forgetRetainedView(id);
  prefetched.delete(id);
  if (S.activeConvId !== id) return;
  const wasGroup = S.conversations.find((item) => item.id === id)?.kind === "group";
  S.activeConvId = null;
  notify("conversations");
  S.messages = [];
  $("chat-input").disabled = true;
  $("send-btn").disabled = true;
  if (wasGroup) {
    S.groupCast = null;
    S.pinnedSpeakerId = null;
    S.consumedSpeakerId = null;
    paintHomeHeader();
    renderGroupCast();
  }
  renderMessages();
}

/** A chat deleted elsewhere, by the assistant's Apply: closed if open, then gone from the chat list. */
export async function forgetConversation(id) {
  closeDeletedConversation(id);
  await loadConversations();
}

function confirmDeleteConversation(id, msgCount, afterDelete) {
  const what = msgCount ? `this conversation and its ${plural(msgCount, "message")}` : "this conversation";
  showConfirmModal(
    {
      title: "Delete conversation",
      message: `Delete ${what}? This cannot be undone. ${runningFor("conversationId", id)
        .map((op) => `${op.kind} will be stopped and settled first.`)
        .join(" ")}`,
      confirmText: "Delete",
    },
    async () => {
      try {
        await api.del(`/conversations/${id}`);
        closeDeletedConversation(id);
        await afterDelete();
      } catch (e) {
        toast(e.message, true);
      }
    },
  );
}

async function _deleteGroupFamily(rootId) {
  const family = groupFamily(S.conversations, rootId);
  if (!family.length) return;
  const root = family.find((conv) => conv.id === rootId) || family[0];
  const messages = family.reduce((total, conv) => total + (conv.message_count ?? 0), 0);
  const scale =
    family.length > 1
      ? `${plural(family.length, "conversation")} (${plural(messages, "message")})`
      : plural(messages, "message");
  showConfirmModal(
    {
      title: "Delete group",
      message: `Delete "${esc(root.title)}" and its ${scale}? This cannot be undone. ${family
        .flatMap((conv) => runningFor("conversationId", conv.id))
        .map((op) => `${op.kind} will be stopped and settled first.`)
        .join(" ")}`,
      confirmText: "Delete",
    },
    async () => {
      try {
        await api.del(convUrl(root.id, "group"));
        if (family.some((conv) => conv.id === S.activeConvId)) resetChatUI();
        for (const conv of family) closeDeletedConversation(conv.id);
        await loadConversations();
      } catch (e) {
        toast(e.message, true);
      }
    },
  );
}

async function deleteConversationFromModal(id, rootId = "") {
  const conv = S.conversations.find((c) => c.id === id);
  confirmDeleteConversation(id, conv?.message_count ?? null, () =>
    showConvHistoryModal(rootId ? { groupRootId: rootId } : null),
  );
}

function convHistoryScope() {
  const conv = S.conversations.find((c) => c.id === S.activeConvId);
  if (conv?.kind === "group") return { groupRootId: groupRootId(conv) };
  return S.activeCharId ? { charId: S.activeCharId } : null;
}

async function showConvHistoryModal(scope = null) {
  const target = scope || convHistoryScope();
  if (!target) {
    toast("Select a character first", true);
    return;
  }
  await loadConversations();
  const convs = target.groupRootId
    ? groupFamily(S.conversations, target.groupRootId)
    : S.conversations.filter((c) => c.character_card_id === target.charId);
  if (!convs.length) {
    toast("No conversations yet", true);
    return;
  }
  const scopeName = target.groupRootId
    ? convs.find((c) => c.id === target.groupRootId)?.title || convs[0].title || "Group"
    : charactersView().find((c) => c.id === target.charId)?.name || "Character";
  const rootAttr = target.groupRootId || "";
  const items = convs
    .map((c) => {
      const isActive = c.id === S.activeConvId;
      const preview = esc((c.last_message_preview || "").substring(0, 80));
      const title = esc(c.title || c.character_name || "Untitled");
      const ts = c.updated_at || c.created_at;
      const count = c.message_count ?? 0;
      const pinnedPersona = c.persona_lock_id
        ? (S.personas || []).find((p) => p.id === c.persona_lock_id)?.name || null
        : null;
      const meta = [`${count} message${count !== 1 ? "s" : ""}`];
      if (pinnedPersona) meta.push(`💬 ${esc(pinnedPersona)}`);
      return `<div class="conv-history-item${isActive ? " active-conv" : ""}" data-wf-action="conversations:open" data-conv-id="${c.id}">
      <div class="conv-history-meta">
        <span class="conv-history-title">${title}</span>
        <span class="conv-history-date">${formatRelativeDate(ts)}</span>
        <button class="conv-history-delete" title="Delete conversation" data-wf-action="conversations:delete" data-conv-id="${c.id}" data-root-id="${rootAttr}">&#x2715;</button>
      </div>
      ${
        preview
          ? `<div class="conv-history-preview">${preview}</div>`
          : `<div class="conv-history-preview" style="color:var(--text-muted);font-style:italic">No messages yet</div>`
      }
      <div class="conv-history-info">${meta.join('<span class="conv-history-info-sep">·</span>')}</div>
    </div>`;
    })
    .join("");
  showModal(`
    <h2>Conversations — ${esc(scopeName)}</h2>
    <div class="modal-list">${items}</div>`);
}

async function createCheckpoint() {
  if (!S.activeConvId) {
    toast("No active conversation", true);
    return;
  }
  if (turnActive()) {
    toast("Stop generation before creating a checkpoint", true);
    return;
  }
  const cid = S.activeConvId;
  const token = S.conversationViewToken;
  try {
    const conv = await api.post(`/conversations/${cid}/checkpoint`, {});
    await loadConversations();
    toast(`Checkpoint created: ${conv.title}`);
    if (ownsView(token, cid)) await showConvHistoryModal();
  } catch (e) {
    toast(`Failed to create checkpoint: ${e.message}`, true);
  }
}

function rerollMacros() {
  if (!S.activeConvId) {
    toast("No active conversation", true);
    return;
  }
  if (turnActive()) {
    toast("Stop generation before rerolling macros", true);
    return;
  }
  const cid = S.activeConvId;
  showConfirmModal(
    {
      title: "Reroll macros",
      message: "Reroll every macro this conversation keeps fixed?",
      confirmText: "Reroll",
    },
    async () => {
      try {
        await api.post(`/conversations/${cid}/reroll-macros`, {});
        toast("Macros rerolled");
      } catch (e) {
        toast(`Failed to reroll macros: ${e.message}`, true);
      }
    },
  );
}

// Most people settle on one way to shorten a chat, so a chat without Rolling Compression reopens on the tab last chosen.
const LS_STORY_TAB = "orb-story-so-far-tab";

/**
 * Story So Far: one dialog for both ways of shortening a long chat, each in its own tab with its own actions. Rolling
 * Compression is a setting of this conversation; Compress History is a one-off that continues in a new one. It opens on
 * the tab asked for, else Rolling Compression while it is on here, else the tab last chosen, else Compress History.
 */
async function showStorySoFar(tab = null) {
  const cid = S.activeConvId;
  const token = S.conversationViewToken;
  if (!cid) return toast("Open a conversation first", true);
  if (turnActive()) return toast("Wait for the reply to finish", true);
  let data;
  try {
    data = await api.get(`/conversations/${cid}/rolling-compression`);
  } catch (e) {
    if (ownsView(token, cid)) toast(e.message, true);
    return;
  }
  if (!ownsView(token, cid) || turnActive()) return;
  const compress = prepareCompression();
  const remembered = localStorage.getItem(LS_STORY_TAB);
  const open =
    tab || (data.threshold && "rolling") || (["rolling", "compress"].includes(remembered) && remembered) || "compress";
  const tabHtml = (name, label) =>
    `<div class="tab${name === open ? " active" : ""}" role="tab" tabindex="0" aria-selected="${name === open}" data-story-tab="${name}">${label}</div>`;
  const paneHtml = (name, html) =>
    `<div class="tab-content${name === open ? " active" : ""}" id="story-${name}" role="tabpanel">${html}</div>`;
  showModal(`
    <h2 class="modal-title-flush">Story So Far</h2>
    <div class="tabs" role="tablist">
      ${tabHtml("rolling", "Rolling Compression")}
      ${tabHtml("compress", "Compress History")}
    </div>
    ${paneHtml("rolling", rollingPaneHtml(data))}
    ${paneHtml("compress", compress.html)}`);
  $("rolling-save").snapshot = { cid, token, data };
  setModalDismiss(cancelCompression);
  if (compress.ready) paintCompressionTake();
  const tabs = [...document.querySelectorAll("[data-story-tab]")];
  for (const el of tabs) {
    const select = () => {
      switchTab(el, `story-${el.dataset.storyTab}`);
      localStorage.setItem(LS_STORY_TAB, el.dataset.storyTab);
      for (const other of tabs) other.setAttribute("aria-selected", String(other === el));
    };
    el.addEventListener("click", select);
    el.addEventListener("keydown", (e) => {
      if (e.key !== "Enter" && e.key !== " ") return;
      e.preventDefault();
      select();
    });
  }
}

function rollingPaneHtml(data) {
  const recent = data.message_count - data.covered;
  return `
    <p class="modal-subtitle">The Writer summarizes older messages in this chat whenever the prompt reaches the effective context, keeping about half the space for recent ones. Your messages are never changed.</p>
    <div class="field setting-row">
      <label for="rolling-enabled">Use in this conversation</label>
      <label class="tog"><input type="checkbox" id="rolling-enabled" ${data.threshold ? "checked" : ""}
        data-wf-action="conversations:rollingToggle" data-wf-on="change"><span class="tog-slider"></span></label>
    </div>
    <div class="field setting-row">
      <label for="rolling-threshold" title="The length your model still handles well, often far below the context it advertises. Older exchanges are summarized when the prompt reaches it.">Effective context (estimated tokens)</label>
      <input type="number" inputmode="numeric" required min="2048" max="1000000" id="rolling-threshold"
        value="${data.threshold ?? 20000}" ${data.threshold ? "" : "disabled"}>
    </div>
    <p class="modal-subtitle">Includes the system prompt, card, persona, recap and messages.</p>
    ${
      data.summary
        ? `
      <div class="field">
        <label for="rolling-text">Story so far · messages 1–${data.covered}</label>
        <textarea id="rolling-text" class="modal-textarea-lg" spellcheck="false">${esc(data.summary)}</textarea>
        <p class="modal-hint">${plural(recent, "recent message")} kept in full. Edits carry into the next recap. Turning this off restores full history and keeps the recap for later.</p>
      </div>`
        : `<p class="modal-hint">The first recap will appear here when the chat reaches the threshold. You can edit it at any time.</p>`
    }
    <div class="modal-actions">
      <button class="btn" data-wf-action="chat-compression:cancel">Cancel</button>
      <button class="btn btn-accent" id="rolling-save" data-wf-action="conversations:rollingSave">Save</button>
    </div>`;
}

async function saveRollingCompression(button) {
  const { cid, token, data } = button.snapshot;
  const input = $("rolling-threshold");
  if (!ownsView(token, cid) || !input.reportValidity()) return;
  const threshold = input.disabled ? null : input.valueAsNumber;
  const text = $("rolling-text")?.value.trim();
  const body = { threshold };
  if (data.summary && data.summary !== text) {
    if (!text) return toast("The recap cannot be empty", true);
    Object.assign(body, { summary: text, expected_summary: data.summary, message_id: data.message_id });
  }
  button.disabled = true;
  try {
    await api.put(`/conversations/${cid}/rolling-compression`, body);
    if (ownsView(token, cid)) updateContextCounter();
    if (button.isConnected) cancelCompression();
  } catch (e) {
    button.disabled = false;
    if (button.isConnected) toast(e.message, true);
  }
}

// The compress dialog's takes. Each Generate, Regenerate or Revise adds one, the way a reply gains swipes, and a hand edit
// stays on its take. They outlive the dialog: reopening it on the same history brings them back.
let _compressKeepCount = 4;
let _compress = null; // { cid, history, total, instructions, takes: [{ text, keep, instructions }], index }
let _compressOperation = null;
let _compressDialogToken = 0;

// Changes whenever the active path or any message on it does, so a take is only offered back for the history it summarized.
function compressionHistory() {
  return (S.messages || []).map((m) => `${m.id}:${(m.content || "").length}`).join(",");
}

const COMPRESS_HISTORY_INTRO =
  "The Writer summarizes older messages once and continues in a new conversation with the most recent ones. This chat is never changed.";

/** The Compress History tab: its markup, or why it cannot run yet, with its takes restored for an unchanged history. */
function prepareCompression() {
  const unavailable = (reason) => ({
    ready: false,
    html: `<p class="modal-subtitle">${COMPRESS_HISTORY_INTRO}</p>
      <p class="modal-hint">${reason}</p>
      <div class="modal-actions"><button class="btn" data-wf-action="chat-compression:cancel">Close</button></div>`,
  });
  if ((S.messages || []).length < 4) return unavailable("Not enough messages to compress yet.");
  if (runningFor("conversationId", S.activeConvId).some((op) => op.kind.startsWith("compression"))) {
    return unavailable("The previous summary is still settling. Reopen this in a moment.");
  }
  _compressDialogToken++;
  _compressOperation = null;
  const history = compressionHistory();
  if (_compress?.cid !== S.activeConvId || _compress.history !== history) {
    _compress = {
      cid: S.activeConvId,
      history,
      total: S.messages.length,
      instructions: "",
      takes: [],
      index: 0,
    };
  }
  const c = _compress;
  const validOptions = [2, 4, 6, 8].filter((n) => n < c.total);
  const preferred = c.takes[c.index]?.keep ?? _compressKeepCount;
  const keep = validOptions.includes(preferred) ? preferred : validOptions[validOptions.length - 1];
  return {
    ready: true,
    html: `
    <p class="modal-subtitle">${COMPRESS_HISTORY_INTRO}</p>
    <div class="field">
      <label for="compress-instructions">Instructions (optional)</label>
      <textarea id="compress-instructions" class="modal-textarea" rows="2" spellcheck="false" placeholder="e.g. Past tense, omit small talk...">${esc(c.instructions)}</textarea>
    </div>
    <div class="field">
      <label for="compress-keep-select">Keep last</label>
      <select id="compress-keep-select" data-wf-action="chat-compression:keep" data-wf-on="change">
        ${validOptions.map((n) => `<option value="${n}"${keep === n ? " selected" : ""}>${n} messages</option>`).join("")}
      </select>
      <p class="modal-hint" id="compress-split"></p>
    </div>
    <div class="compress-draft" id="compress-draft" hidden>
      <div class="compress-draft-head">
        <span class="swipe-nav">
          <button id="compress-prev" data-wf-action="chat-compression:prev" title="Previous take" aria-label="Previous take">${CHEVRON_LEFT_ICON}</button>
          <span class="swipe-counter" id="compress-counter"></span>
          <button id="compress-next" data-wf-action="chat-compression:next" title="Next take" aria-label="Next take">${CHEVRON_RIGHT_ICON}</button>
        </span>
        <span class="compress-draft-meta" id="compress-meta"></span>
      </div>
      <textarea id="compress-textarea" class="modal-textarea-lg" spellcheck="false" data-wf-action="chat-compression:edit" data-wf-on="input"></textarea>
      <div class="compress-revise">
        <input id="compress-revise" type="text" spellcheck="false" placeholder="Revise, e.g. shorter, keep the ring scene..." data-wf-action="chat-compression:reviseKey" data-wf-on="keydown">
        <button class="btn" id="compress-revise-btn" data-wf-action="chat-compression:revise">Revise</button>
      </div>
    </div>
    <div class="modal-actions compress-actions">
      <span id="compress-status" class="modal-action-status" role="status" aria-live="polite"></span>
      <button class="btn" data-wf-action="chat-compression:cancel">Cancel</button>
      <button class="btn" id="compress-gen-btn" data-wf-action="chat-compression:generate">Generate</button>
      <button class="btn" id="compress-apply-btn" data-wf-action="chat-compression:apply">Create New Conversation</button>
    </div>`,
  };
}

function selectedKeep() {
  const el = document.getElementById("compress-keep-select");
  return el ? parseInt(el.value, 10) : _compressKeepCount;
}

function currentTake() {
  return _compress?.takes[_compress.index] || null;
}

/** Show the current take in the editor, then the controls around it. */
function paintCompressionTake() {
  const take = currentTake();
  const draft = document.getElementById("compress-draft");
  if (draft) draft.hidden = !take;
  const textarea = document.getElementById("compress-textarea");
  if (textarea && take) textarea.value = take.text;
  syncCompressionControls();
}

function syncCompressionControls() {
  const c = _compress;
  if (!c || !document.getElementById("compress-gen-btn")) return;
  const op = _compressOperation;
  const streaming = op?.kind === "compression";
  const take = currentTake();
  const keep = selectedKeep();
  // A take summarizes exactly the history before its own kept tail, so it can only be applied with that tail.
  const fits = !!take && take.keep === keep;

  $("compress-split").textContent = `${c.total - keep} summarized · ${keep} kept`;

  const gen = $("compress-gen-btn");
  gen.textContent = streaming ? "Stop" : take ? "Regenerate" : "Generate";
  gen.disabled = !!op && !streaming;
  gen.classList.toggle("btn-accent", !streaming && !fits);

  const apply = $("compress-apply-btn");
  apply.hidden = !take;
  apply.disabled = !!op || !fits || !take.text.trim();
  apply.classList.toggle("btn-accent", fits);

  if (!take) return;
  $("compress-counter").textContent = `${c.index + 1}/${c.takes.length}`;
  $("compress-prev").disabled = !!op || c.index === 0;
  $("compress-next").disabled = !!op || c.index === c.takes.length - 1;
  const words = countWords(take.text);
  const meta = [plural(words, "word"), `~${Math.round(take.text.length / 4)} tokens`];
  if (take.keep !== keep) meta.push(`keeps ${take.keep}`);
  $("compress-meta").textContent = meta.join(" · ");
  $("compress-textarea").readOnly = streaming;
  $("compress-revise").disabled = !!op;
  $("compress-revise-btn").disabled = !!op;
}

function setCompressionStatus(text, isError = false) {
  const el = document.getElementById("compress-status");
  if (!el) return;
  el.textContent = text;
  el.classList.toggle("is-error", isError);
}

function stepCompressionTake(delta) {
  const c = _compress;
  if (!c || _compressOperation) return;
  const next = c.index + delta;
  if (next < 0 || next >= c.takes.length) return;
  c.index = next;
  // Every take's keep is one of this history's options, so the select can always follow it.
  const select = document.getElementById("compress-keep-select");
  if (select) select.value = String(c.takes[next].keep);
  setCompressionStatus("");
  paintCompressionTake();
}

function editCompressionTake(el) {
  const take = currentTake();
  if (!take || _compressOperation) return;
  take.text = el.value;
  syncCompressionControls();
}

function saveCompressionInstructions() {
  const el = document.getElementById("compress-instructions");
  if (_compress && el) _compress.instructions = el.value;
}

function cancelCompression() {
  saveCompressionInstructions();
  _compressDialogToken++;
  _compressOperation?.stop?.();
  closeModal();
}

function generateOrStop() {
  if (_compressOperation?.kind === "compression") {
    _compressOperation.stop();
    return;
  }
  const instructions = (document.getElementById("compress-instructions")?.value || "").trim();
  saveCompressionInstructions();
  _compressKeepCount = selectedKeep();
  streamCompressionTake({ keep: _compressKeepCount, instructions });
}

function reviseCompressionTake() {
  const take = currentTake();
  const input = document.getElementById("compress-revise");
  if (!take || !input || _compressOperation) return;
  const request = input.value.trim();
  if (!request || !take.text.trim()) {
    input.focus();
    return;
  }
  // The revision replays the take's own request, so it reads the same history and shares its prompt prefix.
  streamCompressionTake({ keep: take.keep, instructions: take.instructions, draft: take.text, request });
}

async function streamCompressionTake({ keep, instructions, draft = null, request = null }) {
  const c = _compress;
  if (!c || _compressOperation) return;
  const cid = c.cid;
  const dialog = _compressDialogToken;
  const record = beginStream("compression", { conversationId: cid }, `/conversations/${cid}/stop`);
  _compressOperation = record;

  const take = { text: "", keep, instructions };
  const from = c.index;
  c.takes.push(take);
  c.index = c.takes.length - 1;
  setCompressionStatus(draft ? "Revising…" : "Summarizing…");
  paintCompressionTake();

  const textarea = document.getElementById("compress-textarea");
  const body = { keep_count: keep, custom_instructions: instructions || null };
  if (draft) Object.assign(body, { draft, revision: request });
  let failed = false;
  try {
    for await (const { event, data } of streamEvents(record, `/conversations/${cid}/summarize`, body, "Summary")) {
      if (event === "token") {
        take.text += unescapeSSE(data);
        if (textarea?.isConnected) {
          textarea.value = take.text;
          textarea.scrollTop = textarea.scrollHeight;
          syncCompressionControls();
        }
      } else if (event === "error") {
        throw sseError(data);
      }
    }
  } catch (e) {
    if (e.name !== "AbortError") {
      failed = true;
      if (dialog === _compressDialogToken) setCompressionStatus(e.message, true);
      else toast(`Summary failed: ${e.message}`, true);
    }
  } finally {
    // A Stop from a closed dialog still settles before this chat can summarize again.
    await settle(record);
    if (_compressOperation === record) _compressOperation = null;
    // A stopped take keeps what it wrote; one that wrote nothing is not a take, and the view returns to the take it came from.
    // Paging is locked while streaming, so this take is still the last one.
    if (!take.text.trim()) {
      c.takes.pop();
      c.index = from;
    }
    if (dialog === _compressDialogToken) {
      if (!failed) setCompressionStatus("");
      if (draft && !failed) {
        const input = document.getElementById("compress-revise");
        if (input) input.value = "";
      }
      paintCompressionTake();
    }
  }
}

async function applyCompression() {
  const c = _compress;
  const take = currentTake();
  if (_compressOperation || !c || !take || take.keep !== selectedKeep()) return;
  const summary = take.text.trim();
  if (!summary) {
    toast("Summary is empty", true);
    return;
  }
  const cid = c.cid;
  const dialogToken = _compressDialogToken;
  const viewToken = S.conversationViewToken;
  const record = begin("compression-apply", { conversationId: cid });
  _compressOperation = record;
  setCompressionStatus("");
  syncCompressionControls();

  try {
    const result = await api.post(`/conversations/${cid}/compress`, { summary, keep_count: take.keep });
    if (_compress === c) _compress = null;
    if (dialogToken === _compressDialogToken) closeModal();
    await loadConversations();
    if (dialogToken !== _compressDialogToken || !ownsView(viewToken, cid)) return;
    await selectConversation(result.new_conversation_id);
    const title = S.conversations.find((x) => x.id === result.new_conversation_id)?.title;
    toast(title ? `Continued in ${title}` : "New conversation created from compression");
  } catch (e) {
    if (dialogToken === _compressDialogToken) setCompressionStatus(e.message, true);
    else toast(`Failed to apply compression: ${e.message}`, true);
  } finally {
    finish(record);
    if (_compressOperation === record) _compressOperation = null;
    if (dialogToken === _compressDialogToken) syncCompressionControls();
  }
}

let _titleEditBackup = "";

function startEditTitle() {
  if (!S.activeConvId) return;
  const conv = S.conversations.find((c) => c.id === S.activeConvId);
  if (!conv) return;
  const area = $("chat-title-text");
  if (!area) return;
  _titleEditBackup = area.textContent;

  const input = document.createElement("input");
  input.type = "text";
  input.id = "chat-title-input";
  input.className = "chat-title-input";
  input.value = _titleEditBackup;
  input.addEventListener("keydown", handleTitleEditKey);
  input.addEventListener("blur", saveTitleEdit);

  area.replaceWith(input);
  input.focus();
  input.select();
}

function handleTitleEditKey(e) {
  if (e.key === "Enter") {
    e.preventDefault();
    saveTitleEdit();
  }
  if (e.key === "Escape") {
    e.preventDefault();
    cancelTitleEdit();
  }
}

async function saveTitleEdit() {
  const inp = $("chat-title-input");
  if (!inp) return;
  const newTitle = inp.value.trim();
  if (!newTitle) {
    cancelTitleEdit();
    return;
  }
  if (newTitle === _titleEditBackup) {
    cancelTitleEdit();
    return;
  }
  try {
    const updated = await api.put(`/conversations/${S.activeConvId}`, { title: newTitle });
    const conv = S.conversations.find((c) => c.id === S.activeConvId);
    if (conv) conv.title = updated.title;
    notify("conversations");
    const div = document.createElement("div");
    div.className = "chat-title";
    div.id = "chat-title-text";
    inp.replaceWith(div);
    setChatTitle(updated.title || conv?.character_name || "");
    _titleEditBackup = "";
    toast("Title updated");
  } catch (e) {
    toast(e.message, true);
    cancelTitleEdit();
  }
}

async function aiTitle(button) {
  const convId = S.activeConvId;
  if (!convId || button.disabled) return;
  cancelTitleEdit();
  button.disabled = true;
  try {
    const { title } = await api.post(`/conversations/${convId}/title`, {});
    const conv = S.conversations.find((c) => c.id === convId);
    if (conv) conv.title = title;
    notify("conversations");
    if (S.activeConvId === convId) setChatTitle(title);
  } catch (e) {
    toast(e.message, true);
  } finally {
    button.disabled = false;
  }
}

function cancelTitleEdit() {
  const inp = $("chat-title-input");
  if (!inp) return;
  const div = document.createElement("div");
  div.className = "chat-title";
  div.id = "chat-title-text";
  div.textContent = _titleEditBackup;
  inp.replaceWith(div);
  _titleEditBackup = "";
}

registerActions("conversations", {
  open: (el) => {
    closeModal();
    selectConversation(el.dataset.convId);
  },
  delete: (el) => deleteConversationFromModal(el.dataset.convId, el.dataset.rootId),
  selectChar: (el) => selectChar(el.dataset.charId, el.dataset.source),
  newHere: () => newConversationHere(),
  openMessage: (el) => openMessage(el.dataset.convId, Number(el.dataset.msgId)),
  history: () => showConvHistoryModal(),
  storySoFar: () => showStorySoFar(),
  rolling: () => showStorySoFar("rolling"),
  rollingToggle: (el) => {
    $("rolling-threshold").disabled = !el.checked;
  },
  rollingSave: (el) => saveRollingCompression(el),
  checkpoint: () => createCheckpoint(),
  rerollMacros: () => rerollMacros(),
  editTitle: () => startEditTitle(),
  aiTitle: (el) => aiTitle(el),
});

registerActions("chat-compression", {
  generate: () => generateOrStop(),
  cancel: () => cancelCompression(),
  apply: () => applyCompression(),
  keep: () => syncCompressionControls(),
  prev: () => stepCompressionTake(-1),
  next: () => stepCompressionTake(1),
  edit: (el) => editCompressionTake(el),
  revise: () => reviseCompressionTake(),
  reviseKey: (_el, e) => {
    if (e.key === "Enter" && !e.isComposing) {
      e.preventDefault();
      reviseCompressionTake();
    }
  },
});
