import { registerActions } from "./actions.js";
import { api } from "./api.js";
import { createChipInput } from "./chips.js";
import { CLOSE_ICON, EDIT_ICON } from "./icons.js";
import { closeModal, isModalOpen, showConfirmModal, showModal } from "./modal.js";
import { charactersView, notify, S } from "./state.js";
import { $, boolFlag, downloadBlob, esc, fromMessageBody, plural, toast } from "./utils.js";
import { changesetRowHtml, isOpen, operationEditHtml, readOperationEdit } from "./world_proposals.js";

let _worlds = [];
let _worldSearch = "";
let _worldsExpanded = false; // show all Worlds instead of recent ones
const RECENT_LIMIT = 5; // Worlds shown before search is needed
let _lorebookOpen = false;

document.addEventListener("keydown", (e) => {
  if (e.key === "Escape" && _lorebookOpen && !isModalOpen()) closeLorebook();
});
let _focusWorldId = null;
const _entries = {}; // world id -> entries
let _entrySearch = ""; // entry name/content filter
let _selectedEntryId = null;
let _dirty = false;
// The open entry changed on the server while the reader had unsaved edits to it; their draft is kept, and the editor says so.
let _changedElsewhere = false;

const _emptyDraft = () => ({
  name: "",
  content: "",
  keywords: [],
  priority: 100,
  case_insensitive: true,
  constant: false,
  at_depth: false,
  enabled: true,
  use_regex: false,
  selective: false,
  secondary_keys: [],
  exclude_recursion: false,
  prevent_recursion: false,
  delay_until_recursion: 0, // 0 off, else the recursion level
  probability: 100,
});

const _draftFromEntry = (e) => ({
  name: e.name,
  content: e.content || "",
  keywords: [...(e.keywords || [])],
  priority: e.priority ?? 100,
  case_insensitive: boolFlag(e.case_insensitive),
  constant: boolFlag(e.constant),
  at_depth: boolFlag(e.at_depth),
  enabled: boolFlag(e.enabled),
  use_regex: boolFlag(e.use_regex),
  selective: boolFlag(e.selective),
  secondary_keys: [...(e.secondary_keys || [])],
  exclude_recursion: boolFlag(e.exclude_recursion),
  prevent_recursion: boolFlag(e.prevent_recursion),
  delay_until_recursion: Number(e.delay_until_recursion) || 0,
  probability: e.probability ?? 100,
});

let _draft = _emptyDraft();

const _keywordChips = createChipInput({
  wrapId: "lb-chip-wrap",
  inputId: "lb-chip-text",
  placeholder: "Add keyword…",
  disabledPlaceholder: "Keywords disabled — Constant entry",
  getItems: () => _draft.keywords,
  setItems: (v) => {
    _draft.keywords = v;
  },
  onChange: _markDirty,
  isDisabled: () => _draft.constant,
});

const _secondaryChips = createChipInput({
  wrapId: "lb-sec-chip-wrap",
  inputId: "lb-sec-chip-text",
  placeholder: "Add secondary keyword…",
  getItems: () => _draft.secondary_keys,
  setItems: (v) => {
    _draft.secondary_keys = v;
  },
  onChange: _markDirty,
});

export async function loadWorlds() {
  try {
    _worlds = await api.get("/worlds");
    renderWorldsSidebar();
  } catch (e) {
    console.error("Failed to load worlds:", e);
  }
}

async function _loadEntries(worldId) {
  _entries[worldId] = await api.get(`/worlds/${worldId}/entries`);
}

const _isWorldEnabled = (w) => S.activeConvId != null && S.activeWorldIds.has(w.id);
const _worldRecencyTs = (w) => Date.parse(w.updated_at || w.created_at || "") || 0;
const _byRecency = (a, b) => _worldRecencyTs(b) - _worldRecencyTs(a);

/** The loaded World's name, or "" when it is not loaded. */
export function worldName(worldId) {
  return _worlds.find((w) => w.id === worldId)?.name || "";
}

// The selected character's linked World leads the panel, enabled or not.
function _linkedWorld() {
  const worldId = S.activeCharId && charactersView().find((c) => c.id === S.activeCharId)?.world_id;
  return (worldId && _worlds.find((w) => w.id === worldId)) || null;
}

function _visibleWorlds() {
  const q = _worldSearch.trim().toLowerCase();
  const linked = _linkedWorld();
  const rest = _worlds.filter((w) => w !== linked);
  const pinned = linked ? [linked] : [];
  const active = [...pinned, ...rest.filter(_isWorldEnabled).sort(_byRecency)];
  const inactive = rest.filter((w) => !_isWorldEnabled(w)).sort(_byRecency);
  if (q) {
    const match = (w) => w.name.toLowerCase().includes(q);
    return { shown: [...active.filter(match), ...inactive.filter(match)], hidden: 0 };
  }
  if (_worldsExpanded) return { shown: [...active, ...inactive], hidden: 0 };
  const recent = inactive.slice(0, Math.max(0, RECENT_LIMIT - active.length));
  const shown = [...active, ...recent];
  return { shown, hidden: _worlds.length - shown.length };
}

function _worldItemHtml(w) {
  const initials = w.name.slice(0, 2).toUpperCase();
  const enabled = _isWorldEnabled(w);
  const active = _lorebookOpen && _focusWorldId === w.id;
  const toggleId = `world-toggle-${w.id}`;
  const mainAction = active
    ? `data-wf-action="lorebook:close"`
    : `data-wf-action="lorebook:open" data-world-id="${w.id}"`;
  const pending = _pendingCount(w.id);
  const dynamic = boolFlag(w.dynamic_enabled);
  const haloClass = dynamic ? " avatar-halo" : "";
  const haloTitle = dynamic ? ' title="Dynamic World — the Agent may propose new lore from what happens in play"' : "";
  return `
  <div class="world-item${active ? " active" : ""}">
    <div class="world-item-main" ${mainAction}>
      <div class="world-avatar ui-avatar${haloClass}"${haloTitle}>${esc(initials)}</div>
      <span class="world-name">${esc(w.name)}</span>
      ${pending ? `<span class="world-pending" title="World changes awaiting review">${pending}</span>` : ""}
    </div>
    <div class="frag-toggle-wrapper">
      <label class="tog" for="${toggleId}">
        <input type="checkbox" id="${toggleId}" ${enabled ? "checked" : ""} ${!S.activeConvId ? "disabled" : ""}
               data-wf-action="lorebook:toggleWorld" data-wf-on="change" data-world-id="${w.id}">
        <span class="tog-slider"></span>
      </label>
    </div>
  </div>`;
}

export function renderWorldsSidebar() {
  const el = $("worlds-list");
  if (!el) return;

  const countEl = $("worlds-active-count");
  if (countEl) {
    const activeCount = _worlds.filter(_isWorldEnabled).length;
    countEl.textContent = activeCount;
    countEl.style.display = activeCount > 0 ? "" : "none";
  }

  const searchWrap = $("worlds-search-wrap");
  if (searchWrap) {
    searchWrap.style.display = _worlds.length > RECENT_LIMIT || _worldSearch.trim() ? "" : "none";
  }
  const searchInp = $("worlds-search");
  if (searchInp && searchInp.value !== _worldSearch) searchInp.value = _worldSearch;

  if (!_worlds.length) {
    el.innerHTML = `<div class="worlds-empty">No worlds yet</div>`;
    return;
  }

  const { shown, hidden } = _visibleWorlds();
  if (!shown.length) {
    el.innerHTML = `<div class="worlds-empty">No worlds match “${esc(_worldSearch.trim())}”</div>`;
    return;
  }

  let html = shown.map(_worldItemHtml).join("");
  if (!_worldSearch.trim()) {
    if (hidden > 0) {
      html += `<button type="button" class="worlds-more" data-wf-action="lorebook:expandWorlds">+${hidden} more — show all</button>`;
    } else if (_worldsExpanded && _worlds.length > RECENT_LIMIT) {
      html += `<button type="button" class="worlds-more" data-wf-action="lorebook:collapseWorlds">Show less</button>`;
    }
  }
  el.innerHTML = html;
}

function onWorldSearch(value) {
  _worldSearch = value;
  renderWorldsSidebar();
}

function expandWorlds() {
  _worldsExpanded = true;
  renderWorldsSidebar();
}

function collapseWorlds() {
  _worldsExpanded = false;
  renderWorldsSidebar();
}

export function reflectConversationWorldActivation(worldIds) {
  S.activeWorldIds = new Set(worldIds || []);
  renderWorldsSidebar();
}

/** Change the World choices of the chat in view; show the result if it still is. */
async function updateSceneWorlds(change) {
  const cid = S.activeConvId;
  const token = S.conversationViewToken;
  if (!cid) return;
  const { world_ids } = await change(cid);
  if (S.activeConvId === cid && S.conversationViewToken === token) reflectConversationWorldActivation(world_ids);
}

/** Show chat *cid*'s World choices as the server has them now, while it is the chat in view; any other chat paints nothing. */
export async function refreshChatWorlds(cid) {
  if (!cid || S.activeConvId !== cid) return;
  try {
    await updateSceneWorlds((id) => api.get(`/conversations/${id}/worlds`));
  } catch (e) {
    console.error("Failed to refresh the chat's worlds:", e);
  }
}

function showRenameWorldModal(worldId) {
  const world = _getWorld(worldId);
  if (!world) return;
  showModal(
    `
    <h2>Rename lorebook</h2>
    <div class="field">
      <label>Name</label>
      <input id="rename-world-inp" value="${esc(world.name)}" autofocus>
    </div>
    <div class="modal-actions">
      <button class="btn" data-wf-action="modal:close">Cancel</button>
      <button class="btn btn-accent" data-wf-action="lorebook:submitRename" data-world-id="${worldId}">Rename</button>
    </div>`,
    { size: "narrow" },
  );
  setTimeout(() => {
    const inp = $("rename-world-inp");
    if (inp) {
      inp.focus();
      inp.select();
    }
  }, 50);
}

async function renameWorld(worldId) {
  const name = $("rename-world-inp")?.value?.trim();
  if (!name) {
    toast("Name is required", true);
    return;
  }
  try {
    _mergeWorld(worldId, await api.put(`/worlds/${worldId}`, { name }));
    closeModal();
    renderWorldsSidebar();
    if (_focusWorldId === worldId) renderLorebookDrawer();
  } catch (_e) {
    toast("Failed to rename lorebook", true);
  }
}

async function showCreateWorldModal() {
  showModal(
    `
    <h2>New world</h2>
    <div class="field">
      <label>Name</label>
      <input id="world-name-inp" placeholder="e.g. Hamlet" autofocus>
    </div>
    <div class="modal-actions">
      <button class="btn" data-wf-action="modal:close">Cancel</button>
      <button class="btn btn-accent" data-wf-action="lorebook:submitCreate">Create</button>
    </div>`,
    { size: "narrow" },
  );
  setTimeout(() => $("world-name-inp")?.focus(), 50);
}

async function createWorld() {
  const input = $("world-name-inp");
  const name = input?.value?.trim();
  if (!name) {
    toast("Name is required", true);
    return;
  }
  try {
    const w = await api.post("/worlds", { name });
    await updateSceneWorlds((cid) => api.put(`/conversations/${cid}/worlds/${w.id}`, { enabled: true }));
    _worlds.push(w);
    renderWorldsSidebar();
    if (input.isConnected) {
      closeModal();
      _openDrawer(w.id);
    }
  } catch (_e) {
    toast("Failed to create world", true);
  }
}

async function toggleWorldEnabled(worldId, enabled) {
  try {
    await updateSceneWorlds((cid) => api.put(`/conversations/${cid}/worlds/${worldId}`, { enabled }));
  } catch (_e) {
    toast("Failed to update world", true);
  }
  renderWorldsSidebar();
}

async function deleteWorld(worldId) {
  const world = _worlds.find((w) => w.id === worldId);
  const count = _entries[worldId]?.length;
  const entries = count == null ? "all its entries" : `its ${plural(count, "entry", "entries")}`;
  const linked = charactersView().filter((c) => c.world_id === worldId);
  const names = linked.slice(0, 3).map((c) => esc(c.name));
  if (linked.length > 3) names.push(plural(linked.length - 3, "more character"));
  const who = names.length > 1 ? `${names.slice(0, -1).join(", ")} and ${names.at(-1)}` : names[0];
  const unlink = linked.length ? ` ${who} will be unlinked from it.` : "";
  showConfirmModal(
    {
      title: "Delete lorebook",
      message: `Delete ${world ? `"${esc(world.name)}"` : "this lorebook"} and ${entries}? This cannot be undone.${unlink}`,
      confirmText: "Delete",
    },
    async () => {
      try {
        await api.del(`/worlds/${worldId}`);
        forgetWorld(worldId);
      } catch (_e) {
        toast("Failed to delete lorebook", true);
      }
    },
  );
}

/** Let go of World *worldId*, deleted on the server: gone from the sidebar, its drawer closed, its characters unlinked. */
export function forgetWorld(worldId) {
  _worlds = _worlds.filter((w) => w.id !== worldId);
  delete _entries[worldId];
  for (const c of charactersView()) {
    if (c.world_id === worldId) c.world_id = null;
  }
  if (_focusWorldId === worldId) _closeDrawer();
  renderWorldsSidebar();
}

function _guardDirty(proceed, message, confirmText) {
  if (!_dirty) {
    proceed();
    return;
  }
  showConfirmModal({ title: "Unsaved changes", message, confirmText, confirmClass: "btn-danger" }, proceed);
}

async function openLorebook(worldId) {
  _guardDirty(
    () => _openDrawer(worldId),
    "Discard changes to this entry and open another lorebook?",
    "Discard & switch",
  );
}

async function _openDrawer(worldId) {
  _focusWorldId = worldId;
  _lorebookOpen = true;
  _selectedEntryId = null;
  _entrySearch = "";
  _dirty = false;
  _changedElsewhere = false;
  _draft = _emptyDraft();
  _drawerTab = "entries";
  renderWorldsSidebar();
  try {
    await Promise.all([_loadEntries(worldId), _loadChangesets(worldId)]);
  } catch (_e) {
    toast("Failed to load entries", true);
  }
  renderLorebookDrawer();
  $("lorebook-drawer")?.classList.remove("hidden");
}

function closeLorebook() {
  _guardDirty(_closeDrawer, "Discard changes to this entry and close the lorebook?", "Discard & close");
}

function _closeDrawer() {
  _lorebookOpen = false;
  notify("lorebook");
  _dirty = false;
  $("lorebook-drawer")?.classList.add("hidden");
  renderWorldsSidebar();
}

function _getWorld(worldId) {
  return _worlds.find((w) => w.id === worldId);
}

/**
 * The world the drawer has open and the saved entry selected in it, which a request to the assistant is about; null while
 * the drawer is closed. An entry is named only on the Entries tab, where the reader sees it.
 */
export function lorebookFocus() {
  if (!_lorebookOpen || !_focusWorldId) return null;
  const entry = _drawerTab === "entries" && _selectedEntryId != null ? _getEntry(_selectedEntryId) : null;
  const saved = Number.isSafeInteger(entry?.id) && entry.id > 0;
  return {
    worldId: _focusWorldId,
    worldName: _getWorld(_focusWorldId)?.name || "",
    entryId: saved ? entry.id : null,
    entryName: saved ? entry.name || "" : "",
  };
}

function _mergeWorld(worldId, updated) {
  const idx = _worlds.findIndex((w) => w.id === worldId);
  if (idx !== -1) _worlds[idx] = { ..._worlds[idx], ...updated };
}

function _getEntry(entryId) {
  for (const entries of Object.values(_entries)) {
    const e = entries.find((e) => e.id === entryId);
    if (e) return e;
  }
  return null;
}

// The entry rows of the open World, filtered by the drawer's search.
function _entryListHtml(liveEntries) {
  const q = _entrySearch.trim().toLowerCase();
  const entries = q
    ? liveEntries.filter((e) => (e.name || "").toLowerCase().includes(q) || (e.content || "").toLowerCase().includes(q))
    : liveEntries;

  return entries.length
    ? entries
        .map((e) => {
          const enabled = boolFlag(e.enabled);
          const sel = _selectedEntryId === e.id;
          const toggleId = `lb-entry-toggle-${e.id}`;
          const dirtyDot = _dirty && _selectedEntryId === e.id ? `<span class="lb-dirty-dot"></span>` : "";
          const layerTag =
            e.entry_layer === "dynamic"
              ? `<span class="lb-layer lb-layer-dynamic" title="Agent-managed">Dynamic</span>`
              : "";
          return `
      <div class="lb-entry-item${sel ? " active" : ""}${!enabled ? " lb-disabled" : ""}" data-wf-action="lorebook:selectEntry" data-entry-id="${e.id}">
        ${dirtyDot}
        <span class="lb-entry-name">${esc(e.name || e.keywords?.[0] || "")}</span>
        ${layerTag}
        <div class="frag-toggle-wrapper">
          <label class="tog" for="${toggleId}">
            <input type="checkbox" id="${toggleId}" ${enabled ? "checked" : ""}
                   data-wf-action="lorebook:toggleEntry" data-wf-on="change" data-entry-id="${e.id}">
            <span class="tog-slider"></span>
          </label>
        </div>
      </div>`;
        })
        .join("")
    : `<div class="lb-empty-state">${q ? "No matching entries" : "No entries yet"}</div>`;
}

function renderLorebookDrawer() {
  notify("lorebook");
  const drawer = $("lorebook-drawer");
  if (!drawer) return;

  const world = _getWorld(_focusWorldId);
  if (!world) {
    _closeDrawer();
    return;
  }

  const allEntries = _entries[_focusWorldId] || [];
  const liveEntries = allEntries.filter((e) => !boolFlag(e.archived));
  const activeCount = liveEntries.filter((e) => boolFlag(e.enabled)).length;
  const dynamicOn = boolFlag(world.dynamic_enabled);
  const dynamicCount = liveEntries.filter((e) => e.entry_layer === "dynamic").length;
  const pendingCount = _pendingCount(_focusWorldId);

  const entryListHtml = _entryListHtml(liveEntries);

  const editorHtml = _selectedEntryId
    ? _buildEditorHtml()
    : `<div class="lb-empty-state">Select an entry to edit</div>`;

  const tab = (id, label, badge = 0) =>
    `<button type="button" class="lb-tab${_drawerTab === id ? " active" : ""}" data-lb-tab="${id}">${esc(label)}${
      badge ? `<span class="lb-tab-badge">${badge}</span>` : ""
    }</button>`;

  const list = _CHANGESET_TABS[_drawerTab];
  const rightPane = list ? `<div class="wc-list">${_changesetListHtml(_focusWorldId, ...list)}</div>` : editorHtml;

  const prevScrollTop = drawer.querySelector(".lb-entries-scroll")?.scrollTop ?? 0;

  drawer.innerHTML = `
    <div class="lb-header">
      <span class="lb-header-title">Lorebook</span>
      <button type="button" class="btn btn-sm asst-launch lb-assistant-btn" id="lb-assistant-btn" data-wf-action="assistant:toggle" title="Assistant" aria-controls="assistant-panel">🤖 Assistant<span class="asst-launch-mark" aria-hidden="true"></span></button>
      <button class="btn btn-sm btn-square lb-close-btn" data-wf-action="lorebook:close" title="Close" aria-label="Close lorebook">${CLOSE_ICON}</button>
    </div>
    <div class="lb-body">
      <div class="lb-entry-list">
        <div class="lb-world-header">
          <span class="lb-world-name" title="${esc(world.name)}">${esc(world.name)}</span>
          <button class="btn btn-sm lb-rename-btn" data-wf-action="lorebook:rename" data-world-id="${_focusWorldId}" title="Rename lorebook" aria-label="Rename lorebook">${EDIT_ICON}</button>
          <span class="lb-active-count">${activeCount} active</span>
        </div>
        <div class="lb-dynamic-row">
          <span class="lb-dynamic-label">Use in every chat</span>
          <label class="tog" for="lb-global-toggle">
            <input type="checkbox" id="lb-global-toggle" ${boolFlag(world.is_global) ? "checked" : ""}>
            <span class="tog-slider"></span>
          </label>
        </div>
        <div class="lb-dynamic-row">
          <span class="lb-dynamic-label" title="Let the Agent propose world changes from what happens in play">Dynamic World</span>
          ${dynamicCount ? `<button type="button" class="btn btn-sm lb-reset-btn" title="Retire every Agent-managed entry">Reset</button>` : ""}
          <label class="tog" for="lb-dynamic-toggle" title="Let the Agent propose world changes from what happens in play">
            <input type="checkbox" id="lb-dynamic-toggle" ${dynamicOn ? "checked" : ""}>
            <span class="tog-slider"></span>
          </label>
        </div>
        <div class="lb-entry-search">
          <input id="lb-entry-search-inp" class="lb-entry-search-inp" type="text"
                 placeholder="Search entries…" value="${esc(_entrySearch)}"
                 data-wf-action="lorebook:entrySearch" data-wf-on="input">
        </div>
        <div class="lb-entries-scroll">
          ${entryListHtml}
        </div>
        <div class="lb-entry-list-footer">
          <button class="btn btn-sm btn-block" data-wf-action="lorebook:addEntry">+ New Entry</button>
          <div style="display:flex;gap:4px;margin-top:4px">
            <button class="btn btn-sm lb-export-btn" style="flex:1;justify-content:center" title="Export your authored entries as JSON">⬇ Export JSON</button>
            <button class="btn btn-sm" style="flex:1;justify-content:center;color:var(--red)" data-wf-action="lorebook:deleteWorld" data-world-id="${_focusWorldId}">Delete Lorebook</button>
          </div>
        </div>
      </div>
      <div class="lb-editor" id="lb-editor" data-has-selection="${!!_selectedEntryId}">
        <div class="lb-tabs">
          ${tab("entries", "Entry")}
          ${tab("pending", "Pending", pendingCount)}
          ${tab("history", "History")}
        </div>
        ${rightPane}
      </div>
    </div>`;

  const scrollEl = drawer.querySelector(".lb-entries-scroll");
  if (scrollEl) scrollEl.scrollTop = prevScrollTop;

  const exportBtn = drawer.querySelector(".lb-export-btn");
  if (exportBtn) exportBtn.onclick = () => lbExportJson("authored");
  $("lb-global-toggle")?.addEventListener("change", async (event) => {
    try {
      _mergeWorld(world.id, await api.put(`/worlds/${world.id}`, { is_global: event.target.checked }));
      await updateSceneWorlds((cid) => api.get(`/conversations/${cid}/worlds`));
    } catch (error) {
      toast(error.message, true);
    }
  });
  const dynamicToggle = $("lb-dynamic-toggle");
  if (dynamicToggle) dynamicToggle.onchange = (e) => toggleWorldDynamic(_focusWorldId, e.target.checked);
  const resetBtn = drawer.querySelector(".lb-reset-btn");
  if (resetBtn) resetBtn.onclick = () => resetWorldToAuthored(_focusWorldId);
  for (const el of drawer.querySelectorAll("[data-lb-tab]")) {
    el.onclick = () => lbSelectTab(el.dataset.lbTab);
  }
  const regexCb = $("lb-use-regex");
  if (regexCb) regexCb.onchange = (e) => lbDraftChange("use_regex", e.target.checked);
  const selectiveCb = $("lb-selective");
  if (selectiveCb) selectiveCb.onchange = (e) => lbToggleSelective(e.target.checked);
  const atDepthCb = $("lb-at-depth");
  if (atDepthCb) atDepthCb.onchange = (e) => lbDraftChange("at_depth", e.target.checked);

  if (_selectedEntryId && _drawerTab === "entries") {
    const kwWrap = $("lb-chip-wrap");
    if (kwWrap && !_draft.constant) kwWrap.onclick = () => $("lb-chip-text")?.focus();
    _keywordChips.render();
    if (_draft.selective && !_draft.constant) {
      const secWrap = $("lb-sec-chip-wrap");
      if (secWrap) secWrap.onclick = () => $("lb-sec-chip-text")?.focus();
      _secondaryChips.render();
    }
  }
}

const _CHANGED_ELSEWHERE = `<div class="lb-layer-banner lb-changed-elsewhere" role="status">A field you are editing was
  changed elsewhere too. Save keeps your version of it; Discard loads the new one.</div>`;

function _optionFlag(field, label, title, disabled = false) {
  return `<label class="lb-case-check" title="${title}">
            <input type="checkbox" ${_draft[field] ? "checked" : ""} ${disabled ? "disabled" : ""}
                   data-wf-action="lorebook:draftFlag" data-wf-on="change" data-field="${field}">
            <span>${label}</span>
          </label>`;
}

function _buildEditorHtml() {
  const unsavedBadge = _dirty ? `<span class="lb-unsaved-badge">Unsaved changes</span>` : "";
  const discardBtn = _dirty
    ? `<button class="btn btn-sm lb-discard-btn" data-wf-action="lorebook:discard">Discard</button>`
    : "";
  const entry = _getEntry(_selectedEntryId);
  const layerBanner =
    entry?.entry_layer === "dynamic"
      ? `<div class="lb-layer-banner">Agent-managed entry${
          entry.supersedes_entry_id ? ` — replaces an entry you wrote` : ""
        }. Reset to Authored World retires it.</div>`
      : "";
  return `
    <div class="lb-editor-inner">
      ${_changedElsewhere ? _CHANGED_ELSEWHERE : ""}
      ${layerBanner}
      <div class="lb-editor-header">
        <input id="lb-entry-name" class="lb-entry-name-input" value="${esc(_draft.name)}"
               data-wf-action="lorebook:draftText" data-wf-on="input" data-field="name">
        <div class="lb-editor-header-right">
          ${unsavedBadge}
          <span class="lb-priority-label">Priority</span>
          <input id="lb-priority" class="lb-priority-input" type="number" value="${_draft.priority}"
                 data-wf-action="lorebook:draftPriority" data-wf-on="input">
          <span class="lb-priority-label"
                title="Chance this entry is inserted when it activates, rolled every reply. A Constant entry without @ Depth rolls once per chat">Trigger %</span>
          <input class="lb-priority-input lb-probability-input" type="number" min="0" max="100" step="1"
                 value="${_draft.probability}" data-wf-action="lorebook:draftProbability" data-wf-on="input">
        </div>
      </div>
      <div class="lb-editor-keywords${_draft.constant ? " lb-keywords-disabled" : ""}">
        <div class="lb-field-label">Trigger Keywords</div>
        <div class="lb-chip-wrap" id="lb-chip-wrap"></div>
        <div class="lb-keyword-footer">
          <label class="lb-case-check">
            <input type="checkbox" id="lb-case-insensitive" ${_draft.case_insensitive ? "checked" : ""}
                   ${_draft.constant ? "disabled" : ""}
                   data-wf-action="lorebook:draftFlag" data-wf-on="change" data-field="case_insensitive">
            <span>Case-insensitive</span>
          </label>
          <label class="lb-case-check" title="Treat each keyword as a regular expression">
            <input type="checkbox" id="lb-use-regex" ${_draft.use_regex ? "checked" : ""}
                   ${_draft.constant ? "disabled" : ""}>
            <span>Regex</span>
          </label>
          <label class="lb-case-check" title="Also require one of the secondary keywords to match">
            <input type="checkbox" id="lb-selective" ${_draft.selective ? "checked" : ""}
                   ${_draft.constant ? "disabled" : ""}>
            <span>Selective</span>
          </label>
          <label class="lb-case-check" title="Always inject this entry, regardless of keywords">
            <input type="checkbox" id="lb-constant" ${_draft.constant ? "checked" : ""}
                   data-wf-action="lorebook:toggleConstant" data-wf-on="change">
            <span>Constant</span>
          </label>
          ${
            _draft.constant
              ? `<label class="lb-case-check" title="Inject after the latest message instead of the system prompt — {{roll}} re-rolls every turn">
            <input type="checkbox" id="lb-at-depth" ${_draft.at_depth ? "checked" : ""}>
            <span>@ Depth</span>
          </label>`
              : ""
          }
          <span class="lb-keyword-hint">${_draft.constant ? "Always injected" : "Enter or , to add · Backspace to remove"}</span>
        </div>
      </div>
      ${
        _draft.selective && !_draft.constant
          ? `<div class="lb-editor-keywords">
        <div class="lb-field-label">Secondary Keywords</div>
        <div class="lb-chip-wrap" id="lb-sec-chip-wrap"></div>
        <div class="lb-keyword-footer">
          <span class="lb-keyword-hint">One of these must also match</span>
        </div>
      </div>`
          : ""
      }
      <div class="lb-editor-keywords lb-options-section">
        <div class="lb-keyword-footer lb-options-row">
          ${_optionFlag("exclude_recursion", "Non-recursable", "Other entries' text cannot trigger this entry", _draft.constant)}
          ${_optionFlag("prevent_recursion", "Prevent further recursion", "This entry's text does not trigger other entries")}
          <label class="lb-case-check" title="Only other entries' text can trigger this entry">
            <input type="checkbox" ${_draft.delay_until_recursion ? "checked" : ""} ${_draft.constant ? "disabled" : ""}
                   data-wf-action="lorebook:delayToggle" data-wf-on="change">
            <span>Delay until recursion</span>
          </label>
          <label class="lb-case-check${_draft.delay_until_recursion && !_draft.constant ? "" : " lb-option-off"}"
                 title="Level 2 and up wait until lower levels have stopped activating entries">
            <span>Level</span>
            <input type="number" class="lb-priority-input lb-delay-level" min="1" step="1"
                   value="${_draft.delay_until_recursion || 1}" ${_draft.delay_until_recursion && !_draft.constant ? "" : "disabled"}
                   data-wf-action="lorebook:delayLevel" data-wf-on="input">
          </label>
          ${S.lorebookRecursiveScan ? "" : `<span class="lb-keyword-hint">Recursion is off in Settings</span>`}
        </div>
      </div>
      <div class="lb-editor-content">
        <div class="lb-field-label">Injected Content</div>
        <textarea id="lb-content" class="lb-content-textarea"
                  data-wf-action="lorebook:draftText" data-wf-on="input" data-field="content">${esc(_draft.content)}</textarea>
      </div>
      <div class="lb-editor-actions">
        <button class="btn btn-sm" style="color:var(--red)" data-wf-action="lorebook:deleteEntry">Delete</button>
        <div style="display:flex;gap:6px;margin-left:auto">
          ${discardBtn}
          <button class="btn btn-sm${_dirty ? " btn-accent" : ""}" data-wf-action="lorebook:saveEntry">Save</button>
        </div>
      </div>
    </div>`;
}

function _markDirty() {
  if (_dirty) return;
  _dirty = true;

  const headerRight = document.querySelector(".lb-editor-header-right");
  if (headerRight && !headerRight.querySelector(".lb-unsaved-badge")) {
    const badge = document.createElement("span");
    badge.className = "lb-unsaved-badge";
    badge.textContent = "Unsaved changes";
    headerRight.insertBefore(badge, headerRight.firstChild);
  }

  const actions = document.querySelector(".lb-editor-actions > div");
  if (actions && !actions.querySelector(".lb-discard-btn")) {
    const saveBtn = actions.querySelector(".btn:last-child");
    const btn = document.createElement("button");
    btn.className = "btn btn-sm lb-discard-btn";
    btn.textContent = "Discard";
    btn.dataset.wfAction = "lorebook:discard";
    actions.insertBefore(btn, saveBtn);
    saveBtn?.classList.add("btn-accent");
  }

  const active = document.querySelector(".lb-entry-item.active");
  if (active && !active.querySelector(".lb-dirty-dot")) {
    const dot = document.createElement("span");
    dot.className = "lb-dirty-dot";
    active.insertBefore(dot, active.firstChild);
  }
}

function lbDraftChange(field, value) {
  _draft[field] = value;
  _markDirty();
}

function lbToggleConstant(checked) {
  _draft.constant = checked;
  _markDirty();
  renderLorebookDrawer();
}

function lbToggleSelective(checked) {
  _draft.selective = checked;
  _markDirty();
  renderLorebookDrawer();
}

function lbEntrySearch(value) {
  _entrySearch = value;
  const inp = $("lb-entry-search-inp");
  const caret = inp?.selectionStart ?? value.length;
  renderLorebookDrawer();
  const newInp = $("lb-entry-search-inp");
  if (newInp) {
    newInp.focus();
    newInp.setSelectionRange(caret, caret);
  }
}

function lbSelectEntry(entryId) {
  if (_selectedEntryId === entryId) return;
  _guardDirty(() => _doSelectEntry(entryId), "Discard changes to this entry and continue?", "Discard & continue");
}

function lbBackToList() {
  _guardDirty(
    () => {
      _selectedEntryId = null;
      _dirty = false;
      renderLorebookDrawer();
    },
    "Discard changes to this entry and go back?",
    "Discard & go back",
  );
}

function _doSelectEntry(entryId) {
  _selectedEntryId = entryId;
  _dirty = false;
  _changedElsewhere = false;
  const entry = _getEntry(entryId);
  if (entry) _draft = _draftFromEntry(entry);
  renderLorebookDrawer();
}

async function lbToggleEntry(entryId, enabled) {
  const worldId = _focusWorldId;
  try {
    const updated = await api.put(`/worlds/${worldId}/entries/${entryId}`, { enabled });
    const idx = (_entries[worldId] || []).findIndex((e) => e.id === entryId);
    if (idx !== -1) _entries[worldId][idx] = { ..._entries[worldId][idx], ...updated };
    if (_selectedEntryId === entryId) _draft.enabled = enabled;
  } catch (_e) {
    toast("Failed to update entry", true);
  }
  _syncEntryRow(worldId, entryId);
}

function _syncEntryRow(worldId, entryId) {
  const entries = _entries[worldId] || [];
  const entry = entries.find((e) => e.id === entryId);
  const box = $(`lb-entry-toggle-${entryId}`);
  if (entry && box) {
    const on = boolFlag(entry.enabled);
    box.checked = on;
    box.closest(".lb-entry-item")?.classList.toggle("lb-disabled", !on);
  }
  const countEl = document.querySelector(".lb-active-count");
  if (countEl) countEl.textContent = `${entries.filter((e) => boolFlag(e.enabled)).length} active`;
}

async function lbSaveEntry() {
  if (!_selectedEntryId) return;
  const worldId = _focusWorldId;
  try {
    const updated = await api.put(`/worlds/${worldId}/entries/${_selectedEntryId}`, {
      name: _draft.name,
      content: _draft.content,
      keywords: _draft.keywords,
      case_insensitive: _draft.case_insensitive,
      constant: _draft.constant,
      at_depth: _draft.at_depth,
      use_regex: _draft.use_regex,
      selective: _draft.selective,
      secondary_keys: _draft.secondary_keys,
      exclude_recursion: _draft.exclude_recursion,
      prevent_recursion: _draft.prevent_recursion,
      delay_until_recursion: _draft.delay_until_recursion,
      probability: _draft.probability,
      priority: _draft.priority,
      enabled: _draft.enabled,
    });
    const idx = (_entries[worldId] || []).findIndex((e) => e.id === _selectedEntryId);
    if (idx !== -1) _entries[worldId][idx] = { ..._entries[worldId][idx], ...updated };
    _dirty = false;
    _changedElsewhere = false;
    renderLorebookDrawer();
    toast("Entry saved");
  } catch (_e) {
    toast("Failed to save entry", true);
  }
}

function lbDiscardChanges() {
  const entry = _getEntry(_selectedEntryId);
  if (entry) _draft = _draftFromEntry(entry);
  _dirty = false;
  _changedElsewhere = false;
  renderLorebookDrawer();
}

function lbDeleteEntry() {
  if (!_selectedEntryId) return;
  const worldId = _focusWorldId;
  showConfirmModal(
    {
      title: "Delete entry",
      message: "Delete this lorebook entry? This cannot be undone.",
      confirmText: "Delete",
    },
    async () => {
      try {
        await api.del(`/worlds/${worldId}/entries/${_selectedEntryId}`);
        _entries[worldId] = (_entries[worldId] || []).filter((e) => e.id !== _selectedEntryId);
        _selectedEntryId = null;
        _dirty = false;
        await _refreshAfterWorldChange(worldId);
        toast("Entry deleted");
      } catch (_e) {
        toast("Failed to delete entry", true);
      }
    },
  );
}

async function lbAddEntry() {
  const worldId = _focusWorldId;
  try {
    const entry = await api.post(`/worlds/${worldId}/entries`, {
      name: "New Entry",
      content: "",
      keywords: [],
      case_insensitive: true,
      constant: false,
      priority: 100,
      enabled: true,
    });
    if (!_entries[worldId]) _entries[worldId] = [];
    _entries[worldId].push(entry);
    _doSelectEntry(entry.id);
  } catch (_e) {
    toast("Failed to create entry", true);
  }
}

function lbExportJson(view = "authored") {
  const world = _getWorld(_focusWorldId);
  if (!world) return;
  const suffix = view === "authored" ? "" : ` (${view})`;
  downloadBlob(`${world.name}${suffix}.json`, `/api/worlds/${world.id}/export?view=${view}`);
}

const _changesets = {}; // world id -> changesets
let _drawerTab = "entries"; // entries, pending, or history

const _CHANGESET_TABS = {
  pending: [["pending", "stale"], "No proposals waiting for review"],
  history: [["applied", "rejected", "reverted", "superseded"], "No decided changes yet"],
};

async function _loadChangesets(worldId) {
  _changesets[worldId] = await api.get(`/worlds/${worldId}/changesets`);
}

function _pendingCount(worldId) {
  const world = _getWorld(worldId);
  const cached = _changesets[worldId];
  return cached ? cached.filter(isOpen).length : world?.pending_changesets || 0;
}

let _chatRefresh = null;

export function setWorldProposalRefresh(fn) {
  _chatRefresh = fn;
}

async function _refreshAfterWorldChange(worldId) {
  try {
    await Promise.all([_loadEntries(worldId), _loadChangesets(worldId)]);
    _worlds = await api.get("/worlds");
  } catch (e) {
    console.error("Failed to refresh world after change:", e);
  }
  renderWorldsSidebar();
  if (_focusWorldId === worldId) renderLorebookDrawer();
  try {
    await _chatRefresh?.();
  } catch (e) {
    console.error("Failed to refresh chat proposals:", e);
  }
}

/**
 * Read one World again after something outside the drawer changed it: the sidebar, its cached entries, and the open
 * drawer. While the reader is working in the drawer only its entry list is redrawn, so the field they are typing in
 * keeps focus and their unsaved draft stays as it is.
 */
export async function refreshWorld(worldId) {
  // The open entry as the editor last read it, to tell whether this refresh changed it.
  const before = _focusWorldId === worldId && _selectedEntryId != null ? _getEntry(_selectedEntryId) : null;
  try {
    const worlds = await api.get("/worlds");
    if (_entries[worldId] || _focusWorldId === worldId) await _loadEntries(worldId);
    _worlds = worlds;
  } catch (e) {
    console.error("Failed to refresh world:", e);
    return;
  }
  renderWorldsSidebar();
  if (!_lorebookOpen || _focusWorldId !== worldId) return;
  const drawer = $("lorebook-drawer");
  const after = before ? _getEntry(_selectedEntryId) : null;
  if (before && !after) {
    // The open entry was deleted elsewhere: there is nothing left for the editor, or its Save, to work on.
    _selectedEntryId = null;
    _dirty = false;
    _changedElsewhere = false;
    _draft = _emptyDraft();
    renderLorebookDrawer();
    return;
  }
  const changed = after && !_same(_draftFromEntry(before), _draftFromEntry(after));
  // Nothing unsaved: the editor takes the new text, so its next Save cannot send the old one back.
  if (changed && !_dirty) {
    _draft = _draftFromEntry(after);
    _renderDrawerKeepingFocus(drawer);
    return;
  }
  // Unsaved edits: field by field, what the reader left alone takes the new value, so Save cannot send the old one back over
  // a change made elsewhere, and what they changed stays theirs. Only a field changed in both places brings the notice.
  if (changed) {
    const { took, conflict } = _mergeElsewhere(_draftFromEntry(before), _draftFromEntry(after));
    if (conflict) _changedElsewhere = true;
    if (took || conflict) {
      _renderDrawerKeepingFocus(drawer);
      return;
    }
  }
  if (!drawer?.contains(document.activeElement)) {
    _renderDrawerKeepingFocus(drawer);
    return;
  }
  const live = (_entries[worldId] || []).filter((e) => !boolFlag(e.archived));
  const list = drawer.querySelector(".lb-entries-scroll");
  if (list) {
    const top = list.scrollTop;
    list.innerHTML = _entryListHtml(live);
    list.scrollTop = top;
  }
  const countEl = drawer.querySelector(".lb-active-count");
  if (countEl) countEl.textContent = `${live.filter((e) => boolFlag(e.enabled)).length} active`;
}

const _same = (a, b) => JSON.stringify(a) === JSON.stringify(b);

/**
 * Merge a change made elsewhere into the unsaved draft. *base* is the entry the draft was edited from and *theirs* the entry
 * now stored. A field the reader has not changed takes the stored value; one they changed is kept. Returns whether any field
 * was taken, and whether a field they changed was changed elsewhere too (to something else).
 */
function _mergeElsewhere(base, theirs) {
  let took = false;
  let conflict = false;
  for (const key of Object.keys(theirs)) {
    if (_same(base[key], theirs[key])) continue;
    if (_same(_draft[key], base[key])) {
      _draft[key] = theirs[key];
      took = true;
    } else if (!_same(_draft[key], theirs[key])) conflict = true;
  }
  return { took, conflict };
}

// Keyword text typed but not yet added as a chip: part of the reader's edit, though not yet in the draft.
const _CHIP_INPUTS = ["lb-chip-text", "lb-sec-chip-text"];

/**
 * Redraw the drawer, then put focus and the caret back in the field that had them, if it is still drawn, along with any
 * keyword typed and not yet added.
 */
function _renderDrawerKeepingFocus(drawer) {
  const focused = drawer?.contains(document.activeElement) ? document.activeElement : null;
  const id = focused?.id;
  const caret =
    id && typeof focused.selectionStart === "number" ? [focused.selectionStart, focused.selectionEnd] : null;
  const typed = _CHIP_INPUTS.map((key) => [key, $(key)?.value || ""]).filter(([, value]) => value);
  renderLorebookDrawer();
  for (const [key, value] of typed) {
    const input = $(key);
    if (input) input.value = value;
  }
  const again = id ? $(id) : null;
  if (!again) return;
  again.focus();
  if (caret) again.setSelectionRange(...caret);
}

function _findChangeset(worldId, id) {
  return (_changesets[worldId] || []).find((c) => String(c.id) === String(id)) || null;
}

async function _requireChangeset(worldId, id) {
  const cached = _findChangeset(worldId, id);
  if (cached) return cached;
  await _loadChangesets(worldId);
  return _findChangeset(worldId, id);
}

async function toggleWorldDynamic(worldId, enabled) {
  try {
    _mergeWorld(worldId, await api.put(`/worlds/${worldId}/dynamic`, { enabled }));
  } catch (_e) {
    toast("Failed to update Dynamic Worlds", true);
  }
  renderLorebookDrawer();
  renderWorldsSidebar();
}

async function _worldMutation(worldId, request, said) {
  try {
    const result = await request();
    if (said) toast(said(result));
  } catch (e) {
    toast(e.message, true);
  }
  await _refreshAfterWorldChange(worldId);
}

const _decideChangeset = (worldId, id, action, said, body = {}) =>
  _worldMutation(worldId, () => api.post(`/worlds/${worldId}/changesets/${id}/${action}`, body), said);

function resetWorldToAuthored(worldId) {
  showConfirmModal(
    {
      title: "Reset to Authored World",
      message:
        "Retire every Agent-managed entry, restoring this lorebook to the entries you wrote. " +
        "This reset can be undone from History.",
      confirmText: "Reset",
      confirmClass: "btn-danger",
    },
    () =>
      _worldMutation(
        worldId,
        () => api.post(`/worlds/${worldId}/reset`, {}),
        (r) => (r.reset ? "Reset to your authored world" : "Nothing to reset"),
      ),
  );
}

function _openChangesetEditor(worldId, id, changeset) {
  const ops = changeset.operations || [];
  showModal(`
    <h2>Review world change</h2>
    <div class="field">
      <label>Summary</label>
      <input id="wc-edit-summary" value="${esc(changeset.summary || "")}">
    </div>
    <div class="wc-edit-ops">${ops.map((op, i) => operationEditHtml(op, i)).join("")}</div>
    <div class="modal-actions">
      <button class="btn" id="wc-edit-cancel">Cancel</button>
      <button class="btn" id="wc-edit-save">Save</button>
      <button class="btn btn-accent" id="wc-edit-apply">Save &amp; Apply</button>
    </div>`);

  const collect = () => {
    const edited = [];
    for (const [i, op] of ops.entries()) {
      const row = document.querySelector(`.wc-edit-op[data-wc-index="${i}"]`);
      if (!row) continue;
      const read = (field) => row.querySelector(`[data-wc-field="${field}"]`);
      const values = {
        include: read("include")?.checked ?? true,
        name: read("name")?.value,
        content: read("content")?.value,
        activation: read("activation")?.value,
        keywords: read("keywords")?.value,
      };
      const kept = readOperationEdit(op, values);
      if (kept) edited.push(kept);
    }
    return { summary: $("wc-edit-summary")?.value ?? changeset.summary, operations: edited };
  };

  const bind = (elId, fn) => {
    const el = $(elId);
    if (el) el.onclick = fn;
  };
  bind("wc-edit-cancel", closeModal);
  bind("wc-edit-save", () => {
    const body = collect();
    closeModal();
    return _worldMutation(
      worldId,
      () => api.put(`/worlds/${worldId}/changesets/${id}`, body),
      () => "Proposal updated",
    );
  });
  bind("wc-edit-apply", () => {
    const body = collect();
    closeModal();
    if (!body.operations.length) {
      toast("Nothing left to apply — reject it instead", true);
      return undefined;
    }
    return _decideChangeset(worldId, id, "apply", () => "World updated", body);
  });
}

const _WC_ACTIONS = {
  apply: (world, id) => _decideChangeset(world, id, "apply", () => "World updated"),
  reject: (world, id) => _decideChangeset(world, id, "reject"),
  "re-evaluate": (world, id) => {
    toast("Re-evaluating against the current world…");
    return _decideChangeset(world, id, "re-evaluate", (r) =>
      r.changeset ? "New proposal ready for review" : "Nothing left to propose",
    );
  },
  undo: (world, id) => _decideChangeset(world, id, "undo", () => "Change undone"),
  edit: async (world, id) => {
    let changeset;
    try {
      changeset = await _requireChangeset(world, id);
    } catch (e) {
      toast(e.message, true);
      return;
    }
    if (!changeset) {
      toast("That proposal is no longer there — reload to see the world as it stands", true);
      return;
    }
    _openChangesetEditor(world, id, changeset);
  },
};

export function initWorldProposalActions() {
  document.addEventListener("click", (e) => {
    const btn = e.target?.closest?.("[data-wc-action]");
    if (!btn || fromMessageBody(btn)) return;
    const host = btn.closest("[data-wc-id][data-wc-world]");
    if (!host) return;
    const handler = _WC_ACTIONS[btn.dataset.wcAction];
    if (!handler) return;
    e.preventDefault();
    e.stopPropagation();
    btn.disabled = true;
    Promise.resolve(handler(host.dataset.wcWorld, host.dataset.wcId)).finally(() => {
      btn.disabled = false;
    });
  });
}

function lbSelectTab(tab) {
  _drawerTab = tab;
  renderLorebookDrawer();
}

function _changesetListHtml(worldId, statuses, emptyText) {
  const rows = (_changesets[worldId] || []).filter((c) => statuses.includes(c.status));
  if (!rows.length) return `<div class="lb-empty-state">${esc(emptyText)}</div>`;
  return rows.map(changesetRowHtml).join("");
}

function lbImportJson() {
  const input = document.createElement("input");
  input.type = "file";
  input.accept = ".json,application/json";
  input.onchange = async () => {
    const file = input.files?.[0];
    if (!file) return;
    let parsed;
    try {
      parsed = JSON.parse(await file.text());
    } catch {
      toast("Invalid JSON file", true);
      return;
    }
    const payload = Array.isArray(parsed) ? { entries: parsed } : parsed;
    if (!payload.entries) {
      toast("No entries found in file", true);
      return;
    }
    const worldName = payload.name || file.name.replace(/\.json$/i, "") || "Imported Lorebook";
    if (_worlds.some((w) => w.name === worldName)) {
      toast(`A lorebook named "${worldName}" already exists`, true);
      return;
    }
    try {
      const world = await api.post("/worlds", { name: worldName });
      _worlds.push(world);
      const result = await api.post(`/worlds/${world.id}/import`, payload);
      _entries[world.id] = result.entries;
      renderWorldsSidebar();
      _openDrawer(world.id);
      toast(`Imported ${result.imported} ${result.imported === 1 ? "entry" : "entries"}`);
    } catch (_e) {
      toast("Import failed", true);
    }
  };
  input.click();
}

registerActions("lorebook", {
  create: () => showCreateWorldModal(),
  submitCreate: () => createWorld(),
  importJson: () => lbImportJson(),
  search: (el) => onWorldSearch(el.value),
  expandWorlds: () => expandWorlds(),
  collapseWorlds: () => collapseWorlds(),
  open: (el) => openLorebook(el.dataset.worldId),
  close: () => closeLorebook(),
  toggleWorld: (el) => toggleWorldEnabled(el.dataset.worldId, el.checked),
  rename: (el) => showRenameWorldModal(el.dataset.worldId),
  submitRename: (el) => renameWorld(el.dataset.worldId),
  deleteWorld: (el) => deleteWorld(el.dataset.worldId),
  entrySearch: (el) => lbEntrySearch(el.value),
  addEntry: () => lbAddEntry(),
  // A row selects its entry; a click on its toggle only toggles.
  selectEntry: (el, e) => {
    if (!e.target.closest(".frag-toggle-wrapper")) lbSelectEntry(Number(el.dataset.entryId));
  },
  toggleEntry: (el) => lbToggleEntry(Number(el.dataset.entryId), el.checked),
  backToList: () => lbBackToList(),
  draftText: (el) => lbDraftChange(el.dataset.field, el.value),
  draftPriority: (el) => lbDraftChange("priority", parseInt(el.value, 10) || 0),
  draftProbability: (el) => {
    const value = parseInt(el.value, 10);
    lbDraftChange("probability", Number.isNaN(value) ? 100 : Math.min(Math.max(value, 0), 100));
  },
  delayToggle: (el) => {
    lbDraftChange("delay_until_recursion", el.checked ? 1 : 0);
    renderLorebookDrawer();
  },
  delayLevel: (el) => lbDraftChange("delay_until_recursion", Math.max(parseInt(el.value, 10) || 1, 1)),
  draftFlag: (el) => lbDraftChange(el.dataset.field, el.checked),
  toggleConstant: (el) => lbToggleConstant(el.checked),
  discard: () => lbDiscardChanges(),
  deleteEntry: () => lbDeleteEntry(),
  saveEntry: () => lbSaveEntry(),
});
