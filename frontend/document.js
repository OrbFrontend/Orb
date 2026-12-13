import { registerActions } from "./actions.js";
import { api, apiFetch } from "./api.js";
import { initDocAudit, onGenerationEnd, renderDocAuditPane, syncDocAudit } from "./document_audit.js";
import {
  caretAfter,
  computeCaretOffset,
  ensureTrailingFiller,
  installPlainTextGuards,
  offsetOfPosition,
  rangeForOffsets,
  renderEditor,
  serializeEditor,
  setCaretOffset,
  spliceSpans,
} from "./document_editor.js";
import {
  addDelta,
  addToken,
  beginRun,
  clearPending,
  commitRun,
  hideProbPopup,
  initDocProbs,
  runAt,
  swapRunToken,
  syncContent,
} from "./document_probs.js";
import { createDocumentSaveQueue } from "./document_saves.js";
import { sseError } from "./errors.js";
import { CLOSE_ICON, EDIT_ICON } from "./icons.js";
import { closeModal, confirmDelete, showConfirmModal } from "./modal.js";
import { beginStream, finish, streamEvents } from "./operations.js";
import { closeUtilityPanel, isUtilityPanelOpen } from "./panels.js";
import { createScrollFollow } from "./scroll_follow.js";
import { renderToolsPanel } from "./settings.js";
import { unescapeSSE } from "./sse.js";
import { localMlReady, notify, S, subscribe } from "./state.js";
import { $, esc, escAttr, formatRelativeDate, toast } from "./utils.js";

const LS_MODE = "orb-doc-mode";
const LS_ACTIVE = "orb-active-doc";
const LS_ASSISTED = "orb-doc-assisted"; // Raw (0) or Assisted (1)
const LS_PROBS = "orb-doc-probs"; // capture token alternatives
const draftKey = (id) => `orb-doc-draft:${id}`;
const SAVE_DEBOUNCE_MS = 1500;
const STREAM_FLUSH_MS = 5000; // save interval during streaming
const HISTORY_DEBOUNCE_MS = 800; // one undo step per typing burst
const HISTORY_MAX = 100;
const MOBILE = window.matchMedia("(max-width: 900px)"); // document breakpoint
const DOC_LIMIT = 10; // documents shown before "show all"
const REVEAL_HIGHLIGHT = "doc-audit-reveal";
const REWRITE_HIGHLIGHT = "doc-rewrite-pending";

let _docSearch = "";
let _docsExpanded = false;
let saveTimer = null;
let flushInterval = null;
let anchorTextNode = null; // text node receiving generated tokens
let docAssisted = false; // Raw vs Assisted mode
let docProbsOn = false; // capture token alternatives
let rewriteRange = null; // the last non-collapsed selection inside the page

// The local draft is a crash backup (null drops it): storage that is full or
// blocked must never stop the server save it backs up.
function keepDraft(id, draft) {
  try {
    if (draft) localStorage.setItem(draftKey(id), JSON.stringify(draft));
    else localStorage.removeItem(draftKey(id));
  } catch {}
}

function setSaveState(text) {
  const el = $("doc-save-state");
  if (el) el.textContent = text;
}
function setUndoEnabled(on) {
  const b = $("doc-undo-btn");
  if (b) b.disabled = !on;
}
function swapGenButtons(streaming) {
  $("doc-generate-btn")?.classList.toggle("hidden", streaming);
  $("doc-stop-btn")?.classList.toggle("hidden", !streaming);
}

function lockEditor(locked) {
  const page = $("doc-page");
  page.setAttribute("contenteditable", locked ? "false" : "true");
  page.classList.toggle("generating", locked);
  swapGenButtons(locked);
}
function updateTokenCount() {
  const page = $("doc-page");
  const len = page ? serializeEditor(page).content.length : 0;
  const el = $("doc-token-count");
  if (el) el.textContent = `~${Math.round(len / 4)} tokens`;
}

let docHistory = [];
let docHistoryIndex = -1;
let docHistoryTimer = null;

function updateUndoButton() {
  setUndoEnabled(!S.docStreaming && (docHistoryIndex > 0 || docHistoryTimer !== null));
}

function docHistoryReset() {
  clearTimeout(docHistoryTimer);
  docHistoryTimer = null;
  docHistory = [];
  docHistoryIndex = -1;
  updateUndoButton();
}

function docCheckpoint() {
  clearTimeout(docHistoryTimer);
  docHistoryTimer = null;
  const page = $("doc-page");
  if (!page || !S.activeDocId) return;
  const { content, spans } = serializeEditor(page);
  const cur = docHistory[docHistoryIndex];
  if (!cur || cur.content !== content || JSON.stringify(cur.spans) !== JSON.stringify(spans)) {
    docHistory.length = docHistoryIndex + 1;
    docHistory.push({ content, spans });
    if (docHistory.length > HISTORY_MAX) docHistory.shift();
    docHistoryIndex = docHistory.length - 1;
  }
  updateUndoButton();
}

function docRestore(snap) {
  const page = $("doc-page");
  const before = serializeEditor(page).content;
  let caret = 0;
  const max = Math.min(before.length, snap.content.length);
  while (caret < max && before[caret] === snap.content[caret]) caret++;
  renderEditor(page, snap.content, snap.spans);
  if (S.activeDocId) {
    syncContent(S.activeDocId, snap.content);
    syncDocAudit(snap.content);
  }
  setCaretOffset(page, caret);
  if (MOBILE.matches) page.blur();
  S.docDirty = true;
  setSaveState("Unsaved…");
  updateTokenCount();
  scheduleSave();
  updateUndoButton();
}

function docUndo() {
  if (S.docStreaming || !S.activeDocId) return;
  docCheckpoint();
  if (docHistoryIndex <= 0) return;
  docHistoryIndex--;
  docRestore(docHistory[docHistoryIndex]);
}

function docRedo() {
  if (S.docStreaming || !S.activeDocId) return;
  docCheckpoint();
  if (docHistoryIndex >= docHistory.length - 1) return;
  docHistoryIndex++;
  docRestore(docHistory[docHistoryIndex]);
}

function setDocumentMode(on) {
  S.documentMode = on;
  notify("documents");
  document.getElementById("app")?.classList.toggle("document-mode", on);
  localStorage.setItem(LS_MODE, on ? "1" : "0");
  if (!on) document.dispatchEvent(new window.Event("chat-view-resumed"));
  if (isUtilityPanelOpen("tools-panel")) {
    if (on) renderDocAuditPane();
    else renderToolsPanel();
  }
}

function enterDocumentMode() {
  if (!S.documentMode) setDocumentMode(true);
}

/** Back to the chat view, saving the open page first. False while a generation still writes to the page. */
export function leaveDocumentMode() {
  if (!S.documentMode) return true;
  if (S.docStreaming) {
    toast("Stop generation first", true);
    return false;
  }
  if (S.docDirty) flushSave();
  setDocumentMode(false);
  return true;
}

function reflectAssistedToggle() {
  $("doc-mode-raw")?.classList.toggle("active", !docAssisted);
  $("doc-mode-assisted")?.classList.toggle("active", docAssisted);
  const assisted = $("doc-help-assisted");
  if (assisted) assisted.hidden = !docAssisted;
  const raw = $("doc-help-raw");
  if (raw) raw.hidden = docAssisted;
  const summary = $("doc-help-summary");
  if (summary) summary.textContent = `How to prompt (${docAssisted ? "Assisted" : "Raw"})`;
  const cap = $("doc-help-maxtok");
  if (cap) {
    const cfg = S.modelConfigs?.find((m) => m.id === S.activeModelConfigId);
    cap.textContent = cfg?.max_tokens || 512;
  }
}

function setDocAssisted(on) {
  docAssisted = !!on;
  localStorage.setItem(LS_ASSISTED, docAssisted ? "1" : "0");
  reflectAssistedToggle();
}

function reflectProbsToggle() {
  $("doc-probs-btn")?.classList.toggle("active", docProbsOn);
}

function setDocProbs(on) {
  docProbsOn = !!on;
  localStorage.setItem(LS_PROBS, docProbsOn ? "1" : "0");
  reflectProbsToggle();
}

const _docItemHtml = (
  d,
) => `<div class="doc-item${S.activeDocId === d.id ? " active" : ""}" data-wf-action="document:open" data-doc-id="${d.id}">
      <div class="doc-item-info">
        <div class="doc-item-name">${esc(d.title)}</div>
        <div class="doc-item-meta">${formatRelativeDate(d.updated_at)}</div>
      </div>
      <div class="doc-item-actions">
        <button data-wf-action="document:rename" data-doc-id="${d.id}" title="Rename" aria-label="Rename document">${EDIT_ICON}</button>
        <button class="del-btn" data-wf-action="document:delete" data-doc-id="${d.id}" title="Delete" aria-label="Delete document">${CLOSE_ICON}</button>
      </div>
    </div>`;

function renderDocuments() {
  const list = $("documents-list");
  if (!list) return;

  const searchWrap = $("documents-search-wrap");
  if (searchWrap) {
    searchWrap.style.display = S.documents.length > DOC_LIMIT || _docSearch.trim() ? "" : "none";
  }
  const searchInp = $("documents-search");
  if (searchInp && searchInp.value !== _docSearch) searchInp.value = _docSearch;

  if (!S.documents.length) {
    list.innerHTML =
      '<div style="color:var(--text-muted);font-size:var(--fs-sm);padding:4px 0;">No documents yet.</div>';
    return;
  }

  const q = _docSearch.trim().toLowerCase();
  const matched = q ? S.documents.filter((d) => d.title.toLowerCase().includes(q)) : S.documents;
  if (q && !matched.length) {
    list.innerHTML = `<div class="worlds-empty">No documents match “${esc(_docSearch.trim())}”</div>`;
    return;
  }

  const collapsed = !q && !_docsExpanded && matched.length > DOC_LIMIT;
  const shown = collapsed ? matched.slice(0, DOC_LIMIT) : matched;
  let html = shown.map(_docItemHtml).join("");
  if (!q) {
    if (collapsed) {
      html += `<button type="button" class="worlds-more" data-wf-action="document:expandList">+${matched.length - DOC_LIMIT} more — show all</button>`;
    } else if (_docsExpanded && matched.length > DOC_LIMIT) {
      html += `<button type="button" class="worlds-more" data-wf-action="document:collapseList">Show less</button>`;
    }
  }
  list.innerHTML = html;
}

function onDocSearch(value) {
  _docSearch = value;
  renderDocuments();
}

function expandDocs() {
  _docsExpanded = true;
  renderDocuments();
}

function collapseDocs() {
  _docsExpanded = false;
  renderDocuments();
}

function updateDocInList(row) {
  const entry = { id: row.id, title: row.title, created_at: row.created_at, updated_at: row.updated_at };
  const i = S.documents.findIndex((d) => d.id === row.id);
  if (i >= 0) S.documents[i] = entry;
  else S.documents.unshift(entry);
  S.documents.sort((a, b) => (a.updated_at < b.updated_at ? 1 : a.updated_at > b.updated_at ? -1 : 0));
  renderDocuments();
}

export async function loadDocuments() {
  S.documents = await api.get("/documents");
  renderDocuments();
  if (localStorage.getItem(LS_MODE) === "1") {
    const savedId = localStorage.getItem(LS_ACTIVE);
    if (savedId && S.documents.some((d) => d.id === savedId)) await openDocument(savedId);
    else setDocumentMode(true);
  }
}

/**
 * Save the open document's unsaved text, so whoever reads or changes the saved copy next meets what the editor shows.
 * False when it could not be saved, or a generation is still writing into the page.
 */
export function saveOpenDocument() {
  if (!S.activeDocId) return true;
  return S.docStreaming ? false : flushSave();
}

/**
 * Read document *id* again after a change made outside the editor: its row in the list, and the page while it is the one
 * open. The new text becomes one undo step. Unsaved typing is never replaced: it meets the save-conflict choice instead.
 */
export async function refreshDocument(id) {
  let doc;
  try {
    doc = await api.get(`/documents/${id}`);
  } catch {
    return;
  }
  updateDocInList(doc);
  const session = S.documentSessions.get(id);
  if (S.activeDocId !== id || S.docStreaming || session?.row.revision === doc.revision) return;
  $("doc-title-text").textContent = doc.title;
  if (S.docDirty) {
    if (session) showSaveConflict(id, session, doc);
    return;
  }
  if (session) session.discard(doc);
  else S.documentSessions.set(id, createSession(doc));
  docCheckpoint();
  renderEditor($("doc-page"), doc.content, doc.generated_spans || []);
  syncContent(id, doc.content);
  syncDocAudit(doc.content);
  docCheckpoint();
  keepDraft(id, null);
  setSaveState("Saved");
  updateTokenCount();
  syncRewriteButton();
}

async function createDocument() {
  try {
    const doc = await api.post("/documents", {});
    updateDocInList(doc);
    await openDocument(doc.id);
  } catch (e) {
    toast(`Create failed: ${e.message}`, true);
  }
}

async function openDocument(id) {
  if (S.activeDocId === id && !S.docStreaming) return;
  if (S.docStreaming) {
    showConfirmModal(
      {
        title: "Stop document generation?",
        message: "Stop and save the current run before opening another document.",
        confirmText: "Stop and open",
      },
      async () => {
        docStop();
        await S.docOperation?.completion;
        if (!S.docStreaming) await openDocument(id);
      },
    );
    return;
  }
  const token = ++S.documentViewToken;
  hideProbPopup();
  if (S.activeDocId && S.activeDocId !== id && S.docDirty && !(await flushSave())) return;
  if (token !== S.documentViewToken) return;
  let doc;
  try {
    doc = await api.get(`/documents/${id}`);
  } catch (e) {
    toast(`Failed to open: ${e.message}`, true);
    return;
  }
  if (token !== S.documentViewToken) return;
  S.activeDocId = id;
  notify("documents");
  let session = S.documentSessions.get(id);
  if (!session?.draft) session = createSession(doc);
  else if (session.row.revision !== doc.revision) session.rebase(doc);
  S.documentSessions.set(id, session);
  localStorage.setItem(LS_ACTIVE, id);
  $("app")?.classList.add("doc-open");
  if (!S.documentMode) setDocumentMode(true);

  const page = $("doc-page");
  renderEditor(page, doc.content, doc.generated_spans || []);
  syncContent(id, doc.content);
  page.setAttribute("contenteditable", "true");
  $("doc-generate-btn").disabled = false;
  $("doc-title-text").textContent = doc.title;
  docHistoryReset();
  docCheckpoint();
  S.docDirty = false;
  setSaveState("Saved");
  updateTokenCount();
  syncRewriteButton();
  renderDocuments();
  const recovered = localStorage.getItem(draftKey(id));
  if (recovered) {
    try {
      const draft = JSON.parse(recovered);
      if (
        draft.content === doc.content &&
        JSON.stringify(draft.generated_spans || []) === JSON.stringify(doc.generated_spans || [])
      ) {
        keepDraft(id, null);
        return;
      }
      showConfirmModal(
        {
          title: draft.base_revision === doc.revision ? "Recover unsaved draft?" : "Recover conflicting draft?",
          message: "A local draft was kept before the page closed. Recover it into the editor?",
          confirmText: "Recover",
          cancelText: "Use saved",
        },
        () => {
          if (S.activeDocId !== id || token !== S.documentViewToken) return;
          renderEditor(page, draft.content, draft.generated_spans || []);
          S.docDirty = true;
          setSaveState("Recovered draft — unsaved");
          if (draft.base_revision !== doc.revision) showSaveConflict(id, session, doc);
          else flushSave();
        },
      );
    } catch {
      /* A malformed local draft cannot replace the saved document. */
    }
  }
}

function clearEditor() {
  S.activeDocId = null;
  notify("documents");
  localStorage.removeItem(LS_ACTIVE);
  $("app")?.classList.remove("doc-open");
  const page = $("doc-page");
  if (page) {
    page.textContent = "";
    page.setAttribute("contenteditable", "false");
  }
  $("doc-title-text").textContent = "No document";
  $("doc-generate-btn").disabled = true;
  docHistoryReset();
  S.docDirty = false;
  setSaveState("");
  updateTokenCount();
  syncRewriteButton();
}

function renameDocument(id) {
  const doc = S.documents.find((d) => d.id === id);
  if (!doc) return;
  showConfirmModal(
    {
      title: "Rename document",
      message: "",
      confirmText: "Save",
      confirmClass: "btn-accent",
      extraHtml: `<div class="field"><input id="doc-rename-input" type="text" autofocus maxlength="200" value="${escAttr(doc.title)}" style="width:100%;padding:8px"></div>`,
    },
    async () => {
      const val = $("doc-rename-input")?.value.trim();
      if (!val) return;
      try {
        let session = S.documentSessions.get(id);
        if (!session) {
          session = createSession(await api.get(`/documents/${id}`));
          S.documentSessions.set(id, session);
        }
        await session.save({ title: val });
        const row = session.row;
        updateDocInList(row);
        if (S.activeDocId === id) $("doc-title-text").textContent = row.title;
      } catch (e) {
        toast(e.message, true);
      }
    },
  );
}

function renameActiveDocument() {
  if (S.activeDocId) renameDocument(S.activeDocId);
}

function deleteDocument(id) {
  const doc = S.documents.find((d) => d.id === id);
  confirmDelete(
    "document",
    `Delete "${esc(doc ? doc.title : "this document")}"? This cannot be undone. ${S.docStreaming && S.activeDocId === id ? "Document generation will be stopped and settled first." : ""}`,
    async () => {
      try {
        if (S.docStreaming && S.activeDocId === id) {
          const operation = S.docOperation;
          operation?.stop();
          await operation?.completion;
          if (S.docStreaming) throw new Error("Document generation has not settled yet");
        }
        await api.del(`/documents/${id}`);
        forgetDocument(id);
        toast("Deleted");
      } catch (e) {
        toast(e.message, true);
      }
    },
  );
}

/** Let go of document *id*, deleted on the server: gone from the list, and the editor cleared if it is the one open. */
function forgetDocument(id) {
  S.documents = S.documents.filter((d) => d.id !== id);
  if (S.activeDocId === id) clearEditor();
  renderDocuments();
}

function scheduleSave() {
  clearTimeout(saveTimer);
  saveTimer = setTimeout(() => flushSave(), SAVE_DEBOUNCE_MS);
}

function createSession(row) {
  const id = row.id;
  return createDocumentSaveQueue(row, {
    put: (body) => api.put(`/documents/${id}`, body),
    acknowledged(saved, snapshot, latest) {
      updateDocInList(saved);
      if (latest) keepDraft(id, null);
      if (S.activeDocId !== id) return;
      const current = serializeEditor($("doc-page"));
      const matches =
        current.content === snapshot.content &&
        JSON.stringify(current.spans) === JSON.stringify(snapshot.generated_spans);
      if (latest && matches) {
        S.docDirty = false;
        setSaveState("Saved");
      }
    },
    failed(error) {
      if (S.activeDocId !== id) return;
      S.docDirty = true;
      setSaveState(error.status === 409 ? "Save conflict — draft kept" : "Save failed — draft kept");
      if (error.status === 409) {
        const current = JSON.parse(error.body)?.detail?.document;
        if (current) showSaveConflict(id, S.documentSessions.get(id), current);
      }
    },
  });
}

function showSaveConflict(id, session, current) {
  const token = S.documentViewToken;
  showConfirmModal(
    {
      title: "Document changed",
      message: "Your draft is kept. Keep mine replaces the latest saved version; Reload opens it.",
      confirmText: "Keep mine",
      cancelText: "Keep draft",
    },
    async () => {
      if (S.activeDocId !== id || S.documentViewToken !== token) return;
      session.rebase(current);
      await flushSave();
    },
  );
  // Use a separate explicit Reload control: dismissing the dialog keeps the draft.
  const actions = document.querySelector("#modal-root .modal-actions");
  if (actions) {
    const reload = document.createElement("button");
    reload.textContent = "Reload saved version";
    reload.className = "btn";
    reload.addEventListener("click", () => {
      if (S.activeDocId !== id || S.documentViewToken !== token) return;
      session.discard(current);
      renderEditor($("doc-page"), current.content, current.generated_spans);
      S.docDirty = false;
      keepDraft(id, null);
      setSaveState("Saved");
      closeModal();
    });
    actions.appendChild(reload);
  }
}

async function flushSave({ keepalive = false } = {}) {
  clearTimeout(saveTimer);
  saveTimer = null;
  const id = S.activeDocId;
  if (!id || !S.docDirty) return true;
  const session = S.documentSessions.get(id);
  if (!session) return false;
  const { content, spans } = serializeEditor($("doc-page"));
  const snapshot = { content, generated_spans: spans };
  keepDraft(id, { ...snapshot, base_revision: session.row.revision });
  if (keepalive) {
    apiFetch(`/api/documents/${id}`, {
      method: "PUT",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ ...snapshot, expected_revision: session.row.revision }),
      keepalive: true,
    }).catch(() => {});
    return false;
  }
  setSaveState("Saving…");
  try {
    await session.save(snapshot);
    return !S.docDirty || S.activeDocId !== id;
  } catch {
    return false;
  }
}

function onEditorInput() {
  ensureTrailingFiller($("doc-page"));
  S.docDirty = true;
  setSaveState("Unsaved…");
  updateTokenCount();
  window.CSS?.highlights?.delete(REVEAL_HIGHLIGHT);
  if (S.activeDocId) {
    const { content } = serializeEditor($("doc-page"));
    syncContent(S.activeDocId, content);
    syncDocAudit(content);
  }
  scheduleSave();
  clearTimeout(docHistoryTimer);
  docHistoryTimer = setTimeout(docCheckpoint, HISTORY_DEBOUNCE_MS);
  updateUndoButton();
}

function startFlushInterval() {
  stopFlushInterval();
  flushInterval = setInterval(() => {
    if (S.activeDocId && S.docDirty) flushSave();
  }, STREAM_FLUSH_MS);
}
function stopFlushInterval() {
  if (flushInterval) {
    clearInterval(flushInterval);
    flushInterval = null;
  }
}

// The text scrolls in the page once the reader has given it a height, else in the area around it. Scrolling the other
// one does nothing, so both are always driven.
const docScrollers = () => [$("doc-page"), $("doc-editor-scroll")];
let docScrollFollows = [];
function initDocAutoscroll() {
  docScrollFollows = docScrollers().map((el) =>
    createScrollFollow(el, { threshold: 40, debounceMs: 0, twoWayScroll: true }),
  );
}
function scrollAnchorIntoView() {
  for (const follow of docScrollFollows) follow.toBottom();
}

let genRunStart = 0;
let stopRequested = false;
let genFinish = ""; // finish reason from the SSE done event
let genErrored = false;

/** Run one streamed document operation; `run(record, did)` owns S.docStreaming from here on. */
function startDocOperation(run) {
  const did = S.activeDocId;
  // Reserved before the dirty save, so a second click cannot start another run.
  const record = beginStream("document", { documentId: did }, `/documents/${did}/stop`);
  S.docStreaming = true;
  S.docOperation = record;
  // Waiters on `completion` (open another, delete) see the operation already released.
  record.completion = run(record, did).finally(() => {
    finish(record);
    if (S.docOperation === record) S.docOperation = null;
  });
  return record.completion;
}

/** Save pending edits before a run; false (with the operation released) when the run must not start. */
async function readyToRun(record, did) {
  hideProbPopup();
  if ((S.docDirty && !(await flushSave())) || S.activeDocId !== did || record.stream.stopping) {
    await record.stream.settle();
    S.docStreaming = false;
    syncRewriteButton();
    return false;
  }
  docCheckpoint();
  return true;
}

function docGenerate() {
  if (!S.activeDocId || S.docStreaming) return;
  return startDocOperation((record, did) => generate(record, did, docAssisted, docProbsOn));
}

async function generate(record, did, assisted, probs) {
  const page = $("doc-page");
  if (!(await readyToRun(record, did))) return;

  const caret = computeCaretOffset(page);
  const { content, spans } = serializeEditor(page);
  const prompt = content.slice(0, caret);
  beginRun(S.activeDocId, caret);
  genRunStart = caret;
  stopRequested = false;
  genFinish = "";
  genErrored = false;

  const anchor = renderEditor(page, content, spans, caret);
  anchorTextNode = anchor.firstChild;

  lockEditor(true);
  for (const follow of docScrollFollows) follow.setFollowing(true);
  updateUndoButton();
  syncRewriteButton();
  startFlushInterval();

  try {
    const body = { prompt, assisted, token_probs: probs };
    for await (const { event, data } of streamEvents(record, `/documents/${did}/generate`, body, "Generation")) {
      if (event === "token") {
        const delta = unescapeSSE(data);
        anchorTextNode.appendData(delta);
        if (delta) S.docDirty = true;
        addDelta(delta);
        updateTokenCount();
        scrollAnchorIntoView();
      } else if (event === "probs") {
        try {
          addToken(JSON.parse(data));
        } catch {}
      } else if (event === "error") {
        genErrored = true;
        toast(sseError(data).message, true);
        break;
      } else if (event === "done") {
        try {
          genFinish = JSON.parse(data).finish || "";
        } catch {
          genFinish = "";
        }
        break;
      }
    }
  } catch (e) {
    if (e.name !== "AbortError") {
      genErrored = true;
      toast(`Generation failed: ${e.message}`, true);
    }
  } finally {
    // The server only streams; whatever arrived is saved under the revision check.
    await record.stream.settle();
    if (S.docOperation === record) await finalizeGeneration();
  }
}

async function finalizeGeneration() {
  stopFlushInterval();
  anchorTextNode = null;
  const page = $("doc-page");
  lockEditor(false);

  const anchor = page.querySelector(".gen-active");
  let committedText = null;
  if (anchor) {
    anchor.classList.remove("gen-active");
    if (!anchor.textContent) {
      anchor.remove();
      clearPending();
      toast("No text was generated");
    } else {
      committedText = anchor.textContent;
      caretAfter(anchor);
    }
  } else {
    clearPending();
  }
  if (S.activeDocId) {
    syncContent(S.activeDocId, serializeEditor(page).content);
    if (committedText != null) commitRun(S.activeDocId, committedText);
  }
  if (MOBILE.matches) $("doc-page").blur();
  S.docDirty = true;
  await flushSave();
  S.docStreaming = false;
  updateTokenCount();
  docCheckpoint();
  syncRewriteButton();
  if (committedText != null && !genErrored && S.activeDocId) {
    onGenerationEnd({
      docId: S.activeDocId,
      runStart: genRunStart,
      draft: committedText,
      truncated: stopRequested || genFinish === "length",
      assisted: docAssisted,
    });
  }
}

function docStop() {
  if (!S.docStreaming) return;
  stopRequested = true;
  S.docOperation?.stop();
}

const rewriterReady = () => Boolean(S.settings?.document_prose_rewriter_enabled) && localMlReady("prose_rewriter");

function liveRewriteRange() {
  const r = rewriteRange;
  return r && !r.collapsed && $("doc-page")?.contains(r.commonAncestorContainer) ? r : null;
}

function syncRewriteButton() {
  const btn = $("doc-rewrite-btn");
  if (!btn) return;
  btn.classList.toggle("hidden", !rewriterReady());
  btn.disabled = S.docStreaming || !S.activeDocId || !liveRewriteRange();
  $("doc-footer")?.classList.toggle("doc-rewrite-ready", rewriterReady() && !btn.disabled);
}

// Kept past a tap on the button, which can collapse a touch selection before the click lands.
function onSelectionChange() {
  const sel = window.getSelection();
  if (sel?.rangeCount && $("doc-page")?.contains(sel.anchorNode)) {
    const range = sel.getRangeAt(0);
    rewriteRange = range.collapsed ? null : range.cloneRange();
  }
  syncRewriteButton();
}

function markRewrite(page, start, end) {
  window.CSS?.highlights?.set(REWRITE_HIGHLIGHT, new Highlight(rangeForOffsets(page, start, end)));
}

function docRewrite() {
  const range = liveRewriteRange();
  if (!S.activeDocId || S.docStreaming || !range || !rewriterReady()) return;
  return startDocOperation((record, did) => rewriteSelection(record, did, range));
}

/** Stream a rewrite of *range* into the page; only a finished rewrite is kept and saved. */
async function rewriteSelection(record, did, range) {
  const page = $("doc-page");
  if (!(await readyToRun(record, did))) return;
  // Read after the save: the live range follows any typing that landed while it ran.
  const start = offsetOfPosition(page, range.startContainer, range.startOffset);
  const end = offsetOfPosition(page, range.endContainer, range.endOffset);
  const base = serializeEditor(page);
  const splice = (text) => base.content.slice(0, start) + text + base.content.slice(end);
  let result = null;
  lockEditor(true);
  updateUndoButton();
  syncRewriteButton();
  markRewrite(page, start, end);
  try {
    if (end <= start) return;
    const body = { text: base.content.slice(start, end), assisted: docAssisted };
    for await (const { event, data } of streamEvents(
      record,
      `/documents/${did}/prose-rewrite`,
      body,
      "Prose rewrite",
    )) {
      if (event === "rewrite_update") {
        if (record.stream.stopping) continue;
        const { text } = JSON.parse(data);
        renderEditor(page, splice(text), spliceSpans(base.spans, start, end, text.length));
        markRewrite(page, start, start + text.length);
      } else if (event === "done") {
        result = JSON.parse(data);
        break;
      } else if (event === "error") {
        toast(sseError(data).message, true);
        break;
      }
    }
  } catch (e) {
    // An HTTP refusal carries the server's own reason (rewriter off, no model, empty selection).
    if (e.name !== "AbortError") toast(e.status ? e.message : `Prose rewrite failed: ${e.message}`, true);
  } finally {
    await record.stream.settle();
    if (S.docOperation === record) await finalizeRewrite(record, base, start, end, splice, result);
  }
}

async function finalizeRewrite(record, base, start, end, splice, result) {
  const page = $("doc-page");
  window.CSS?.highlights?.delete(REWRITE_HIGHLIGHT);
  lockEditor(false);
  const kept = Boolean(result?.changed && !result.warning && !record.stream.stopping);
  const text = kept ? result.text : base.content.slice(start, end);
  if (kept) {
    const content = splice(text);
    renderEditor(page, content, spliceSpans(base.spans, start, end, text.length));
    syncContent(S.activeDocId, content);
    syncDocAudit(content);
    S.docDirty = true;
    setSaveState("Unsaved…");
    await flushSave();
  } else {
    renderEditor(page, base.content, base.spans);
  }
  if (record.stream.stopping) toast("Prose rewrite stopped");
  else if (result?.warning) toast(`Prose rewriter didn't run: ${result.warning}`, true);
  else if (result && !result.changed) toast("No prose changes — short lines and prompt lines stay as written");
  S.docStreaming = false;
  updateTokenCount();
  docCheckpoint();
  if (MOBILE.matches) page.blur();
  else if (end > start) {
    page.focus({ preventScroll: true });
    const sel = window.getSelection();
    sel?.removeAllRanges();
    sel?.addRange(rangeForOffsets(page, start, start + text.length));
  }
  syncRewriteButton();
}

function applyPatchedRun(run, newText) {
  const { runStart, draft: oldText } = run;
  const page = $("doc-page");
  if (!page || S.activeDocId !== run.docId || S.docAuditResults !== run || S.docStreaming) return false;
  const { content, spans } = serializeEditor(page);
  if (content.slice(runStart, runStart + oldText.length) !== oldText) return false;
  docCheckpoint();

  const oldEnd = runStart + oldText.length;
  const newContent = content.slice(0, runStart) + newText + content.slice(oldEnd);
  renderEditor(page, newContent, spliceSpans(spans, runStart, oldEnd, newText.length));
  syncContent(S.activeDocId, newContent);
  setCaretOffset(page, runStart + newText.length);
  S.docDirty = true;
  setSaveState("Unsaved…");
  updateTokenCount();
  flushSave();
  return true;
}

// Selects and marks text the Inspector points at; the mark outlives the selection when focus returns to the panel.
function selectDocRange(start, end) {
  const page = $("doc-page");
  if (!page || S.docStreaming) return;
  const range = rangeForOffsets(page, start, end);
  if (MOBILE.matches) closeUtilityPanel("tools-panel");
  else page.focus({ preventScroll: true });
  const sel = window.getSelection();
  sel?.removeAllRanges();
  sel?.addRange(range);
  window.CSS?.highlights?.set(REVEAL_HIGHLIGHT, new Highlight(range.cloneRange()));
  for (const scroll of docScrollers()) {
    const box = range.getBoundingClientRect();
    const view = scroll.getBoundingClientRect();
    if (box.top < view.top || box.bottom > view.bottom) {
      scroll.scrollTop += box.top - view.top - Math.max(0, (view.height - box.height) / 2);
    }
  }
}

function docSwapToken(run, tokenIndex, alt, target) {
  if (S.docStreaming || !S.activeDocId) return;
  if (target && (target.id !== S.activeDocId || target.token !== S.documentViewToken)) return;
  const page = $("doc-page");
  const { content, spans } = serializeEditor(page);

  let tokStart = run.start;
  for (let i = 0; i < tokenIndex; i++) tokStart += run.tokens[i].text.length;
  if (runAt(S.activeDocId, tokStart, content) !== run) {
    hideProbPopup();
    return;
  }
  hideProbPopup();
  docCheckpoint();

  const newContent = content.slice(0, tokStart) + alt.t;
  const newSpans = spans
    .filter((s) => s.start < tokStart)
    .map((s) => ({ start: s.start, end: Math.min(s.end, tokStart) }));
  newSpans.push({ start: tokStart, end: newContent.length });
  swapRunToken(S.activeDocId, run, tokenIndex, alt, newContent);

  renderEditor(page, newContent, newSpans);
  setCaretOffset(page, tokStart + alt.t.length);
  S.docDirty = true;
  setSaveState("Unsaved…");
  updateTokenCount();

  docGenerate();
}

function isOtherEditableTarget(t) {
  return t instanceof Element && t.id !== "doc-page" && (t.matches("input, textarea, select") || t.isContentEditable);
}

function onDocKeydown(e) {
  if (!S.documentMode) return;
  if ($("modal-root")?.innerHTML) return;
  const key = e.key.toLowerCase();
  if ((e.ctrlKey || e.metaKey) && e.key === "Enter") {
    e.preventDefault();
    docGenerate();
  } else if (e.key === "Escape" && S.docStreaming) {
    e.preventDefault();
    docStop();
  } else if ((e.ctrlKey || e.metaKey) && !e.altKey && (key === "z" || key === "y")) {
    if (isOtherEditableTarget(e.target)) return;
    e.preventDefault();
    if (key === "y" || e.shiftKey) docRedo();
    else docUndo();
  }
}

export function initDocumentMode() {
  const page = $("doc-page");
  if (!page) return;
  docAssisted = localStorage.getItem(LS_ASSISTED) === "1";
  reflectAssistedToggle();
  docProbsOn = localStorage.getItem(LS_PROBS) === "1";
  reflectProbsToggle();
  $("doc-help")?.addEventListener("toggle", (e) => e.target.open && reflectAssistedToggle());
  installPlainTextGuards(page);
  initDocAutoscroll();
  initDocProbs(page, {
    getDocId: () => S.activeDocId,
    isStreaming: () => S.docStreaming,
    requestSwap: docSwapToken,
    getTarget: () => ({ id: S.activeDocId, token: S.documentViewToken }),
  });
  initDocAudit({
    getContent: () => serializeEditor($("doc-page")).content,
    applyPatchedRun,
    selectRange: selectDocRange,
  });
  page.addEventListener("input", onEditorInput);
  page.addEventListener("beforeinput", (e) => {
    if (e.inputType === "historyUndo" || e.inputType === "historyRedo") {
      e.preventDefault();
      if (e.inputType === "historyUndo") docUndo();
      else docRedo();
    }
  });
  page.addEventListener("blur", () => {
    if (S.docDirty) flushSave();
  });
  document.addEventListener("keydown", onDocKeydown);
  document.addEventListener("selectionchange", onSelectionChange);
  // Pressing the button must not move focus or the selection it is about to rewrite.
  $("doc-rewrite-btn")?.addEventListener("mousedown", (e) => e.preventDefault());
  syncRewriteButton();
  subscribe("local-ml", syncRewriteButton);
  subscribe("settings", (patch) => {
    if ("document_prose_rewriter_enabled" in patch) syncRewriteButton();
  });
  window.addEventListener("beforeunload", () => {
    if (S.docDirty && S.activeDocId) flushSave({ keepalive: true });
  });
}

registerActions("document", {
  enter: () => enterDocumentMode(),
  create: () => createDocument(),
  search: (el) => onDocSearch(el.value),
  expandList: () => expandDocs(),
  collapseList: () => collapseDocs(),
  open: (el) => openDocument(el.dataset.docId),
  rename: (el) => renameDocument(el.dataset.docId),
  renameActive: () => renameActiveDocument(),
  delete: (el) => deleteDocument(el.dataset.docId),
  raw: () => setDocAssisted(false),
  assisted: () => setDocAssisted(true),
  toggleProbs: (el) => setDocProbs(!el.classList.contains("active")),
  generate: () => docGenerate(),
  rewrite: () => docRewrite(),
  stop: () => docStop(),
  undo: () => docUndo(),
});
