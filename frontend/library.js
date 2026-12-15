import { registerActions } from "./actions.js";
import { api } from "./api.js";
import { loadConversations, refreshSceneCardFragments, renderMessages, resetChatUI, stashSceneCards } from "./chat.js";
import { createChipInput } from "./chips.js";
import { CLOSE_ICON, FOCUS_ICON } from "./icons.js";
import { mountCardScriptsEditor } from "./library_card_scripts.js";
import {
  initCardFragments,
  readCardFragments,
  renderCardFragmentsTab,
  showCardInteractiveFragmentModal,
  showCardMoodFragmentModal,
} from "./library_fragments.js";
import { chatHeaderAvatarHtml, loadCharacters } from "./library_sidebar.js";
import { loadWorlds, refreshWorld, renderWorldsSidebar } from "./lorebooks.js";
import {
  closeModal,
  setModalCloseGuard,
  showConfirmModal,
  showCropModal,
  showFocusModal,
  showModal,
  switchTab,
} from "./modal.js";
import { charactersView, S } from "./state.js";
import {
  $,
  avatarCell,
  avatarUrl,
  boolFlag,
  bumpAvatar,
  downloadBlob,
  esc,
  escAttr,
  NO_AVATAR_ICON,
  plural,
  toast,
} from "./utils.js";
import { validate } from "./validate.js";

export { loadInteractiveFragments, loadMoodFragments } from "./library_fragments.js";

let _pendingAvatar = null;
let _pendingImportId = null;
let _pendingImportSourceFormat = null;
let _pendingTags = null;
let _pendingCharacterBook = null;
let _pendingExtensions = null;
let _pendingReplacement = null;
let _readCardScripts = null;
// What the open editor last saved or loaded, so closing it asks before dropping edits.
let _charEditBaseline = null;
function triggerImport() {
  $("import-file-input").click();
}

async function handleImportFile(inp) {
  const f = inp.files[0];
  if (!f) return;
  inp.value = "";
  try {
    toast("Importing...");
    const r = await api.upload("/characters/import", f);
    showCharEditModal(r);
  } catch (e) {
    toast(`Import failed: ${e.message}`, true);
  }
}

async function handleUpdateFile(inp) {
  const file = inp.files[0];
  inp.value = "";
  if (!file) return;
  const id = inp.dataset.charId;
  try {
    const card = await api.upload("/characters/import", file);
    const [current, worlds] = await Promise.all([api.get(`/characters/${id}`), api.get("/worlds")]);
    const lorebookNotice = await importLorebookNotice(current, card, worlds);
    const message =
      (card.avatar_b64
        ? "Replace this character's fields and avatar with this file?"
        : "Replace this character's fields with this file? The current avatar will be kept.") +
      " Current unsaved edits will be replaced." +
      (lorebookNotice ? `\n\n${lorebookNotice}` : "");
    if (!window.confirm(message)) return;
    await showCharEditModal(id, card);
    toast("Character card loaded — review the character, then Save to apply the changes.");
  } catch (e) {
    toast(`Update failed: ${e.message}`, true);
  }
}

async function importLorebookNotice(character, replacement, worlds) {
  const name = replacement.character_book?.name;
  const world = worlds.find((world) => world.id === character.world_id);
  if (!name || !world || world.name !== name) return "";
  const [characters, entries] = await Promise.all([
    api.get("/characters"),
    api.get(`/worlds/${world.id}/entries?view=all`),
  ]);
  const others = characters.filter((card) => card.id !== character.id && card.world_id === world.id).length;
  const dynamicEntries = entries.filter((entry) => entry.entry_layer === "dynamic");
  const archivedCount = dynamicEntries.filter((entry) => boolFlag(entry.archived)).length;
  const notice = [
    `On Save, the contents${dynamicEntries.length ? " and Dynamic World setting" : ""} of lorebook “${name}” will be replaced by the uploaded card's lorebook.`,
  ];
  if (dynamicEntries.length) {
    notice.push(
      `This will remove ${plural(dynamicEntries.length, "existing dynamic entry", "existing dynamic entries")}` +
        (archivedCount ? `, including ${plural(archivedCount, "archived entry", "archived entries")}.` : "."),
    );
  }
  if (others) {
    notice.push(
      `This also affects ${plural(others, "other character")} linked to it, and any chats using this lorebook.`,
    );
  }
  return notice.join(" ");
}

async function deleteCharacter(id) {
  const charName = charactersView().find((c) => c.id === id)?.name;
  const usage = await api.get(`/characters/${id}/usage`).catch(() => null);
  // The choice only exists when there is something to take along. The server
  // deletes every group chat the card ever sat in, so the count says so.
  const groups = (usage?.active_groups ?? 0) + (usage?.historical_groups ?? 0);
  const taken = [];
  if (usage?.solo) taken.push(plural(usage.solo, "conversation"));
  if (groups) taken.push(plural(groups, "group chat"));
  const alsoDelete = taken.length
    ? `<label class="modal-checkbox-label">
        <input type="checkbox" id="delete-conversations-checkbox">
        Also delete ${taken.join(" and ")} they appear in
      </label>`
    : "";
  showConfirmModal(
    {
      title: "Delete character",
      message: `Delete ${charName ? `"${esc(charName)}"` : "this character card"}? This cannot be undone.`,
      confirmText: "Delete",
      extraHtml: alsoDelete,
    },
    () => performDeleteCharacter(id),
  );
}

async function performDeleteCharacter(id) {
  const deleteConversations = document.getElementById("delete-conversations-checkbox")?.checked || false;
  const url = `/characters/${id}${deleteConversations ? "?delete_conversations=true" : ""}`;
  try {
    await api.del(url);
    if (S.activeCharId === id) resetChatUI();
    await loadCharacters();
    await loadConversations();
    closeModal();
    toast("Deleted");
  } catch (e) {
    toast(e.message, true);
  }
}

function addAltGreeting(prefix) {
  const container = $(`${prefix}-ag-list`);
  if (!container) return;
  const row = document.createElement("div");
  row.className = "alt-greeting-row";
  row.innerHTML = `<textarea rows="3"></textarea><button class="btn btn-sm btn-square" data-wf-action="library:removeRow" title="Remove" aria-label="Remove">${CLOSE_ICON}</button>`;
  container.appendChild(row);
}

function _readAltGreetings(prefix) {
  const container = $(`${prefix}-ag-list`);
  if (!container) return [];
  return [...container.querySelectorAll("textarea")].map((t) => t.value.trim()).filter(Boolean);
}

function triggerAvatarCrop(prefix, _cardId) {
  showCropModal(
    ({ b64, mime }) => {
      _pendingAvatar = { b64, mime };
      const el = $(`${prefix}-avatar-preview`);
      if (el) el.innerHTML = `<img src="data:${mime};base64,${b64}">`;
      clearCharEditStatus(); // A new avatar is an unsaved edit like any other.
    },
    { kind: "character", ratio: "portrait" },
  );
}

function refreshAvatarSurfaces(id) {
  bumpAvatar(id);
  if (S.activeCharId === id) {
    const av = document.getElementById("chat-avatar");
    if (av) av.innerHTML = chatHeaderAvatarHtml(id);
  }
}

async function editAvatarFocus(id) {
  if (_pendingAvatar) {
    toast("Save the new avatar first.", true);
    return;
  }
  const store = async (request) => {
    try {
      await request();
    } catch (e) {
      toast(e.message, true);
      return;
    }
    refreshAvatarSurfaces(id);
    const preview = $("ce-avatar-preview");
    if (preview) preview.innerHTML = avatarCell(avatarUrl(id));
    await loadCharacters();
    renderMessages();
  };
  try {
    const { focus } = await api.get(`/characters/${id}/avatar/focus`);
    showFocusModal(
      avatarUrl(id, { full: true }),
      focus,
      (box) => store(() => api.put(`/characters/${id}/avatar/focus`, { focus: box })),
      () => store(() => api.del(`/characters/${id}/avatar/focus`)),
    );
  } catch (e) {
    toast(e.message, true);
  }
}

function exportCharacter(id, name) {
  downloadBlob(`${name || "character"}.png`, `/api/characters/${id}/export`);
}

async function handleExpressionsZip(inp, id) {
  const f = inp.files[0];
  if (!f) return;
  inp.value = "";
  const status = inp.parentElement.parentElement.querySelector('[id$="-expr-status"]');
  if (status) status.textContent = "Uploading…";
  try {
    const r = await api.upload(`/characters/${id}/expressions`, f);
    if (status) status.textContent = `${r.labels.length} expressions loaded`;
  } catch (e) {
    if (status) status.textContent = `Error: ${e.message}`;
  }
}

async function clearExpressions(id) {
  try {
    await api.del(`/characters/${id}/expressions`);
    const status = document.querySelector('[id$="-expr-status"]');
    if (status) status.textContent = "Cleared";
  } catch (e) {
    toast(e.message, true);
  }
}

const PUBLIC_APPEARANCE_PLACEHOLDER = "e.g. Tall, silver-haired, moves with a soldier's stiffness";
const PUBLIC_ROLE_PLACEHOLDER = "e.g. The caravan's hired scout, and the only one who knows the pass";

function charFormTabs(prefix, d, isEdit, worlds = []) {
  const publicProfile = d.extensions?.orb?.public_profile || {};
  const agHtml = (d.alternate_greetings || [])
    .map(
      (g) => `
    <div class="alt-greeting-row">
      <textarea rows="3">${esc(g)}</textarea>
      <button class="btn btn-sm btn-square" data-wf-action="library:removeRow" title="Remove" aria-label="Remove">${CLOSE_ICON}</button>
    </div>`,
    )
    .join("");

  const noneLabel = !d.world_id && d.character_book ? `(Import from embedded lorebook)` : `(None)`;
  const worldOptions = worlds
    .map((w) => `<option value="${esc(w.id)}" ${d.world_id === w.id ? "selected" : ""}>${esc(w.name)}</option>`)
    .join("");

  return `
    <div class="tabs">
      <div class="tab active" data-wf-action="modal:tab" data-tab-content="${prefix}-tp">Persona</div>
      <div class="tab" data-wf-action="modal:tab" data-tab-content="${prefix}-tm">Messages</div>
      ${isEdit ? `<div class="tab" data-wf-action="modal:tab" data-tab-content="${prefix}-ta">Advanced</div>` : ""}
      ${isEdit ? `<div class="tab" id="${prefix}-tab-frag">Fragments</div>` : ""}
    </div>
    <div id="${prefix}-tp" class="tab-content active">
      <div class="field field-grow"><label>Description</label><textarea id="${prefix}-desc" rows="8">${esc(d.description || "")}</textarea></div>
      <div class="field"><label>Personality</label><textarea id="${prefix}-personality" rows="3">${esc(d.personality || "")}</textarea></div>
      <div class="field"><label>Scenario</label><textarea id="${prefix}-scenario" rows="3">${esc(d.scenario || "")}</textarea></div>
    </div>
    <div id="${prefix}-tm" class="tab-content">
      <div class="field field-grow"><label>First Message</label><textarea id="${prefix}-first-mes" rows="5">${esc(d.first_mes || "")}</textarea></div>
      <div class="field"><label>Example Messages</label><textarea id="${prefix}-mes-example" rows="4">${esc(d.mes_example || "")}</textarea></div>
      <div class="field">
        <label>Alternate Greetings</label>
        <div id="${prefix}-ag-list">${agHtml}</div>
        <button class="btn btn-sm" style="margin-top:4px" data-wf-action="library:addGreeting" data-prefix="${prefix}">+ Add</button>
      </div>
    </div>
    ${
      isEdit
        ? `
    <div id="${prefix}-tf" class="tab-content">
      <div class="card-frag-hint">
        These fragments are stored with the card and its exported PNG. On import, they are merged into the Interactive and Mood fragment lists.
        If IDs collide, global fragments take precedence.
      </div>
      <div id="ce-card-frag-list"></div>
      <div class="card-frag-actions">
        <button class="btn btn-sm" id="ce-card-frag-add-interactive">+ Interactive</button>
        <button class="btn btn-sm" id="ce-card-frag-add-mood">+ Mood</button>
      </div>
    </div>
    <div id="${prefix}-ta" class="tab-content">
      <div class="field">
        <label>Tags</label>
        <div class="lb-chip-wrap" id="${prefix}-tag-wrap" data-wf-action="library:focusTags" data-prefix="${prefix}"></div>
        <div style="font-size:var(--fs-xs);color:var(--text-muted);margin-top:4px">, or Enter to add · Backspace to remove</div>
      </div>
      <div class="field"><label>Linked Lorebook</label>
        <select id="${prefix}-world-id">
          <option value="">${noneLabel}</option>
          ${worldOptions}
        </select>
      </div>
      <div class="field"><label>Creator's Note</label><textarea id="${prefix}-creator-notes" rows="1">${esc(d.creator_notes || "")}</textarea></div>
      <div class="field"><label>System Prompt Override</label><textarea id="${prefix}-sysprompt" rows="1">${esc(d.system_prompt || "")}</textarea></div>
      <div class="field"><label>Post-History Instructions</label><textarea id="${prefix}-posthist" rows="1">${esc(d.post_history_instructions || "")}</textarea></div>
      <div class="modal-heading" role="heading" aria-level="3">Card rendering</div>
      <div class="field"><label><input type="checkbox" id="${prefix}-scripts-enabled" ${d.extensions?.orb?.card_scripts_enabled === false ? "" : "checked"}> Enable card text scripts</label>
        <div class="modal-hint">Scripts change how messages are displayed or sent to the model, in list order. Saving re-renders history and may break the KV cache.</div>
      </div>
      <div id="${prefix}-scripts-editor"></div>
      <div class="field"><label>Message stylesheet (CSS)</label><textarea id="${prefix}-display-css" rows="4">${esc(d.extensions?.orb?.display_css || "")}</textarea>
        <div class="modal-hint">Styles assistant messages from this character. Copy any desired CSS from creator notes here.</div>
      </div>
      <div class="modal-heading" role="heading" aria-level="3">Group chat</div>
      <div class="field"><label>Public cast appearance</label><textarea id="${prefix}-public-appearance" rows="2" placeholder="${escAttr(PUBLIC_APPEARANCE_PLACEHOLDER)}">${esc(publicProfile.appearance || "")}</textarea></div>
      <div class="field"><label>Public cast role</label><textarea id="${prefix}-public-role" rows="2" placeholder="${escAttr(PUBLIC_ROLE_PLACEHOLDER)}">${esc(publicProfile.role || "")}</textarea></div>
      ${d.id ? `<button type="button" class="btn btn-sm" id="${prefix}-generate-public-profile">Generate editable draft</button><div class="modal-hint">Only these public fields enter a group's shared cast prompt.</div>` : ""}
      ${
        d.id
          ? `<div class="modal-heading" role="heading" aria-level="3">Expression images</div>
      <div class="field">
        <input type="file" id="${prefix}-expr-zip" accept=".zip" style="display:none" data-wf-action="library:expressionsZip" data-wf-on="change" data-char-id="${escAttr(d.id)}">
        <div>
          <button class="btn btn-sm" data-wf-action="library:pickExpressionsZip" data-prefix="${prefix}">Upload .zip</button>
          <button class="btn btn-sm" data-wf-action="library:clearExpressions" data-char-id="${escAttr(d.id)}">Clear</button>
        </div>
        <div id="${prefix}-expr-status" style="font-size:var(--fs-xs);color:var(--text-muted);margin-top:4px"></div>
      </div>`
          : ""
      }
      ${
        d.character_book
          ? `<div style="font-size:var(--fs-xs);color:var(--text-muted);margin-top:8px">Imported card contains an embedded lorebook (${(d.character_book.entries || []).length} entries). It will be imported as a new lorebook unless you select one above.</div>`
          : ""
      }
    </div>`
        : ""
    }
    `;
}

function showCharCreateModal() {
  _pendingAvatar = null;
  showModal(
    `
    <div class="modal-char-header">
      <div id="cc-avatar-preview" class="char-avatar-lg ui-avatar" data-wf-action="library:avatarCrop" data-prefix="cc"
           title="Click to set avatar" style="cursor:pointer">${NO_AVATAR_ICON}</div>
      <div style="flex:1">
        <div class="field" style="margin-bottom:4px">
          <input id="cc-name" placeholder="Character name…" style="font-size:var(--fs-2xl);font-weight:600;width:100%">
        </div>
        <div class="modal-char-hint">New character · click portrait to set avatar</div>
      </div>
    </div>
    ${charFormTabs("cc", {}, false)}
    <div class="modal-actions">
      <button class="btn" data-wf-action="modal:close">Cancel</button>
      <button class="btn btn-accent" data-wf-action="library:submitCreate">Create</button>
    </div>`,
    { size: "wide", tabbed: true },
  );
}

function _validateCharForm(prefix) {
  return validate.validateCharacterName($(`${prefix}-name`).value);
}

function _readCharEditForm() {
  const ext = structuredClone(_pendingExtensions || {});
  const scripts = _readCardScripts?.();
  if (scripts !== undefined) ext.regex_scripts = scripts;
  const frags = readCardFragments();
  if (frags && (frags.mood.length || frags.interactive.length)) {
    ext.orb = { ...(ext.orb || {}), fragments: frags };
  } else if (ext.orb) {
    delete ext.orb.fragments;
    if (!Object.keys(ext.orb).length) delete ext.orb;
  }
  if ($("ce-scripts-enabled")?.checked === false) {
    ext.orb = { ...(ext.orb || {}), card_scripts_enabled: false };
  } else if (ext.orb) {
    delete ext.orb.card_scripts_enabled;
  }
  const css = $("ce-display-css")?.value.trim() || "";
  if (css) {
    ext.orb = { ...(ext.orb || {}), display_css: css };
  } else if (ext.orb) {
    delete ext.orb.display_css;
  }
  if (ext.orb && !Object.keys(ext.orb).length) delete ext.orb;
  const appearance = $("ce-public-appearance")?.value.trim() || "";
  const role = $("ce-public-role")?.value.trim() || "";
  if (appearance || role) {
    ext.orb = { ...(ext.orb || {}), public_profile: { appearance, role } };
  } else if (ext.orb) {
    delete ext.orb.public_profile;
    if (!Object.keys(ext.orb).length) delete ext.orb;
  }
  return {
    name: $("ce-name").value.trim(),
    description: $("ce-desc").value.trim(),
    personality: $("ce-personality").value.trim(),
    scenario: $("ce-scenario").value.trim(),
    first_mes: $("ce-first-mes").value.trim(),
    mes_example: $("ce-mes-example").value.trim(),
    creator_notes: $("ce-creator-notes").value.trim(),
    system_prompt: $("ce-sysprompt").value.trim(),
    post_history_instructions: $("ce-posthist").value.trim(),
    tags: _pendingTags || [],
    alternate_greetings: _readAltGreetings("ce"),
    world_id: $("ce-world-id")?.value || null,
    extensions: ext,
  };
}

async function createCharacter() {
  const validation = _validateCharForm("cc");
  if (!validation.valid) {
    toast(validation.error, true);
    return;
  }
  const name = $("cc-name").value.trim();

  try {
    const payload = {
      name: name,
      description: $("cc-desc").value.trim(),
      personality: $("cc-personality").value.trim(),
      scenario: $("cc-scenario").value.trim(),
      first_mes: $("cc-first-mes").value.trim(),
      mes_example: $("cc-mes-example").value.trim(),
      alternate_greetings: _readAltGreetings("cc"),
    };
    if (_pendingAvatar) {
      payload.avatar_b64 = _pendingAvatar.b64;
      payload.avatar_mime = _pendingAvatar.mime;
    }
    _pendingAvatar = null;
    const _created = await api.post("/characters", payload);
    closeModal();
    await loadCharacters();
    toast("Created");
  } catch (e) {
    toast(e.message, true);
  }
}

const _charTagChips = createChipInput({
  wrapId: "ce-tag-wrap",
  inputId: "ce-tag-text",
  placeholder: "Add tag…",
  getItems: () => _pendingTags || [],
  setItems: (v) => {
    _pendingTags = v;
  },
});

function _charTagsHtml(tags) {
  return (tags || []).map((t) => `<span class="char-tag">${esc(t)}</span>`).join("");
}

export async function showCharEditModal(idOrData, replacement = null) {
  _pendingAvatar = null;
  _pendingReplacement = replacement;
  const isNew = typeof idOrData === "object";
  let c = isNew ? idOrData : await api.get(`/characters/${idOrData}`);
  if (replacement) c = { ...replacement, id: c.id, world_id: c.world_id, has_avatar: c.has_avatar };
  _pendingImportId = isNew ? c.id || null : null;
  _pendingImportSourceFormat = isNew ? c.source_format || null : null;

  let av;
  if ((isNew || replacement) && c.avatar_b64) {
    _pendingAvatar = { b64: c.avatar_b64, mime: c.avatar_mime || "image/png" };
    av = `<img src="data:${_pendingAvatar.mime};base64,${_pendingAvatar.b64}">`;
  } else {
    av = avatarCell(c.has_avatar ? avatarUrl(c.id) : "");
  }

  _pendingTags = c.tags || [];
  _pendingCharacterBook = isNew ? c.character_book || null : null;
  _pendingExtensions = structuredClone(c.extensions || {});
  initCardFragments(_pendingExtensions.orb?.fragments);

  let worlds = [];
  try {
    worlds = await api.get("/worlds");
  } catch (e) {
    console.error("Failed to load worlds:", e);
  }
  const lorebookNotice = replacement ? await importLorebookNotice(c, replacement, worlds) : "";

  showModal(
    `
    <div class="modal-char-header">
      <div class="char-avatar-edit">
        <div id="ce-avatar-preview" class="char-avatar-lg ui-avatar" data-wf-action="library:avatarCrop" data-prefix="ce"
             title="Click to change avatar" style="cursor:pointer">${av}</div>
        ${!isNew ? `<button type="button" class="btn btn-sm avatar-focus-btn" data-wf-action="library:avatarFocus" data-char-id="${escAttr(c.id)}" title="Choose the focus for avatars">${FOCUS_ICON}Focus</button>` : ""}
      </div>
      <div style="flex:1">
        <div class="field" style="margin-bottom:6px">
          <input id="ce-name" value="${esc(c.name)}" style="font-size:var(--fs-2xl);font-weight:600;width:100%">
        </div>
        ${c.creator ? `<div style="font-size:var(--fs-sm);color:var(--text-muted);margin-bottom:6px">by ${esc(c.creator)}</div>` : ""}
        <div class="char-tags" id="ce-header-tags"${c.tags?.length ? "" : " hidden"}>${_charTagsHtml(c.tags)}</div>
      </div>
    </div>
    ${charFormTabs("ce", c, true, worlds)}
    ${lorebookNotice ? `<p class="modal-hint">${esc(lorebookNotice)}</p>` : ""}
    <div class="modal-actions">
      ${!isNew ? `<button class="btn btn-danger" data-wf-action="library:delete" data-char-id="${escAttr(c.id)}">Delete</button>` : ""}
      ${!isNew ? `<span id="ce-save-status" class="modal-action-status" role="status" aria-live="polite"></span>` : ""}
      ${!isNew ? `<button class="btn" data-wf-action="library:export" data-char-id="${escAttr(c.id)}">Export PNG</button>` : ""}
      ${!isNew ? `<button class="btn" data-wf-action="library:updateFromFile">Update from PNG / JSON</button><input type="file" id="ce-update-file" accept=".png,.json,image/png,application/json" hidden data-wf-action="library:updateFile" data-wf-on="change" data-char-id="${escAttr(c.id)}">` : ""}
      <button class="btn" id="ce-cancel-btn" data-wf-action="modal:close">Cancel</button>
      ${
        isNew
          ? `<button class="btn btn-accent" data-wf-action="library:saveImported">Save</button>`
          : `<button class="btn btn-accent" data-wf-action="library:save" data-char-id="${escAttr(c.id)}">Save</button>`
      }
    </div>`,
    { size: "wide", tabbed: true },
  );
  _charTagChips.render();
  if (replacement && $("ce-world-id")) $("ce-world-id").disabled = true;
  _readCardScripts = mountCardScriptsEditor($("ce-scripts-editor"), _pendingExtensions.regex_scripts);
  renderCardFragmentsTab();
  $("ce-tab-frag")?.addEventListener("click", (e) => switchTab(e.currentTarget, "ce-tf"));
  $("ce-card-frag-add-mood")?.addEventListener("click", () => showCardMoodFragmentModal());
  $("ce-card-frag-add-interactive")?.addEventListener("click", () => showCardInteractiveFragmentModal());
  $("ce-generate-public-profile")?.addEventListener("click", async () => {
    try {
      const draft = await api.post(`/characters/${c.id}/public-profile/generate`);
      $("ce-public-appearance").value = draft.appearance || "";
      $("ce-public-role").value = draft.role || "";
      toast("Draft ready — review it, then save the card");
    } catch (error) {
      toast(error.message, true);
    }
  });
  // The editor stays open after a save, so a stale "Saved" must not outlive the edits it described.
  const modalEl = $("modal-root").querySelector(".modal");
  for (const event of ["input", "change"]) modalEl?.addEventListener(event, clearCharEditStatus);
  markCharEditClean();
  setModalCloseGuard(() => !charEditDirty() || window.confirm("Discard the changes to this character?"));
  if (c.id) {
    api
      .get(`/characters/${c.id}/expressions`)
      .then((r) => {
        const status = document.getElementById("ce-expr-status");
        if (status) status.textContent = `${r.labels.length} expressions`;
      })
      .catch(() => {});
  }
}

/** Report on the Save button beside it; the editor no longer closes to confirm. */
function setCharEditStatus(message, { error = false } = {}) {
  const el = $("ce-save-status");
  if (!el) return;
  el.textContent = message;
  el.classList.toggle("is-error", error);
  // Nothing is pending after a clean save, so the escape hatch stops reading as
  // a discard. The next edit clears the status and puts "Cancel" back.
  const cancel = $("ce-cancel-btn");
  if (cancel) cancel.textContent = message && !error ? "Close" : "Cancel";
  // On a phone the status takes a line under the buttons, which can land below the fold of a scrolled editor.
  if (message) el.scrollIntoView({ block: "nearest" });
}

function markCharEditClean(form = _readCharEditForm()) {
  _charEditBaseline = { form: JSON.stringify(form), avatar: _pendingAvatar };
}

function charEditDirty() {
  return (
    !!_pendingReplacement ||
    _pendingAvatar !== _charEditBaseline?.avatar ||
    JSON.stringify(_readCharEditForm()) !== _charEditBaseline?.form
  );
}

function clearCharEditStatus() {
  if ($("ce-save-status")?.textContent) setCharEditStatus("");
}

async function saveCharEdit(id, exportAfter = false) {
  const validation = _validateCharForm("ce");
  if (!validation.valid) {
    setCharEditStatus(validation.error, { error: true });
    return;
  }

  const d = _readCharEditForm();
  const saved = { ...d };
  const name = d.name;
  if (_pendingAvatar) {
    d.avatar_b64 = _pendingAvatar.b64;
    d.avatar_mime = _pendingAvatar.mime;
  }
  const avatarChanged = !!_pendingAvatar;
  try {
    const updated = _pendingReplacement
      ? await api.put(`/characters/${id}/import`, { ..._pendingReplacement, ...d })
      : await api.put(`/characters/${id}`, d);
    const replaced = !!_pendingReplacement;
    _pendingReplacement = null;
    _pendingAvatar = null;
    if (S.activeCharId === id) stashSceneCards(updated);
    else if ((S.groupCast?.members || []).some((member) => member.character_card_id === id)) {
      await refreshSceneCardFragments();
    }
    if (avatarChanged) refreshAvatarSurfaces(id);
    await loadCharacters();
    if (replaced) {
      await loadWorlds();
      if (updated.world_id) await refreshWorld(updated.world_id);
      await showCharEditModal(id);
    }
    renderWorldsSidebar(); // a changed World link moves the linked World to the top
    await loadConversations();
    renderMessages();
    const headerTags = $("ce-header-tags");
    if (headerTags) {
      headerTags.innerHTML = _charTagsHtml(updated.tags);
      headerTags.hidden = !updated.tags?.length;
    }
    markCharEditClean(replaced ? _readCharEditForm() : saved);
    setCharEditStatus("Saved");
    if (exportAfter) exportCharacter(id, name);
  } catch (e) {
    setCharEditStatus(e.message, { error: true });
  }
}

async function saveImportedChar() {
  const validation = _validateCharForm("ce");
  if (!validation.valid) {
    toast(validation.error, true);
    return;
  }

  const d = _readCharEditForm();
  if (_pendingAvatar) {
    d.avatar_b64 = _pendingAvatar.b64;
    d.avatar_mime = _pendingAvatar.mime;
  }
  if (_pendingImportId) d.id = _pendingImportId;
  if (_pendingImportSourceFormat) d.source_format = _pendingImportSourceFormat;
  if (_pendingCharacterBook && !d.world_id) d.character_book = _pendingCharacterBook;
  _pendingAvatar = null;
  _pendingImportId = null;
  _pendingImportSourceFormat = null;
  _pendingTags = null;
  _pendingCharacterBook = null;
  _pendingExtensions = null;
  try {
    const created = await api.post("/characters", d);
    await Promise.all([loadCharacters(), loadWorlds()]);
    setModalCloseGuard(null);
    closeModal();
    toast(`Imported "${created.name}"`);
  } catch (e) {
    if (e.status === 409) toast("Character already in your library", true);
    else toast(e.message, true);
  }
}

registerActions("library", {
  create: () => showCharCreateModal(),
  submitCreate: () => createCharacter(),
  import: () => triggerImport(),
  importFile: (el) => handleImportFile(el),
  updateFromFile: () => $("ce-update-file").click(),
  updateFile: (el) => handleUpdateFile(el),
  edit: (el) => showCharEditModal(el.dataset.charId),
  save: (el) => saveCharEdit(el.dataset.charId),
  saveImported: () => saveImportedChar(),
  export: (el) => saveCharEdit(el.dataset.charId, true),
  delete: (el) => deleteCharacter(el.dataset.charId),
  avatarCrop: (el) => triggerAvatarCrop(el.dataset.prefix),
  avatarFocus: (el) => editAvatarFocus(el.dataset.charId),
  addGreeting: (el) => addAltGreeting(el.dataset.prefix),
  removeRow: (el) => el.parentElement.remove(),
  focusTags: (el) => document.getElementById(`${el.dataset.prefix}-tag-text`)?.focus(),
  pickExpressionsZip: (el) => document.getElementById(`${el.dataset.prefix}-expr-zip`).click(),
  expressionsZip: (el) => handleExpressionsZip(el, el.dataset.charId),
  clearExpressions: (el) => clearExpressions(el.dataset.charId),
});
