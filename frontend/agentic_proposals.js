// Changes that agentic fragments proposed: the cards under the reply, and each run's own list in the Inspector.
import { registerActions } from "./actions.js";
import { api } from "./api.js";
import { entryDiffHtml } from "./assistant_view.js";
import { closeModal, showModal } from "./modal.js";
import { S } from "./state.js";
import { $, esc, escAttr, toast } from "./utils.js";

const STATUSES = {
  pending: ["pending", " active"],
  applied: ["applied", ""],
  rejected: ["rejected", ""],
  superseded: ["replaced", ""],
};

const _titleText = (p) => (p.action === "delete" ? `Delete ${p.label}` : `${p.field_label} of ${p.label}`);

const _button = (action, label, id, cls = "btn-sm") =>
  `<button type="button" class="btn ${cls}" data-wf-action="proposals:${action}" data-proposal-id="${escAttr(id)}">${label}</button>`;

// What the diff is drawn from, kept with its proposal so that a repaint of the chat does not draw it again.
const _entries = new WeakMap();

function _bodyHtml(p) {
  if (p.action === "delete")
    return `${esc(p.before)}${p.removes ? `<div class="wc-diff"><div class="wc-before">${esc(p.removes)}</div></div>` : ""}`;
  if (!_entries.has(p)) _entries.set(p, { before: p.before, after: p.after, list: Array.isArray(p.after) });
  return entryDiffHtml(_entries.get(p));
}

function _cardHtml(p) {
  const buttons = [
    _button("apply", p.action === "delete" ? "Delete" : "Apply", p.id, "btn-sm btn-accent"),
    p.editable ? _button("edit", "Edit", p.id) : "",
    _button("reject", "Reject", p.id, "btn-sm wc-danger"),
  ];
  return `<div class="wc-card">
      <div class="wc-head">
        <span class="wc-badge">Proposed change</span>
        <span class="wc-world">${esc(p.fragment_label)}</span>
        <span class="wc-summary">${esc(_titleText(p))}</span>
      </div>
      <div class="wc-text">${_bodyHtml(p)}</div>
      <div class="wc-actions">${buttons.join("")}</div>
    </div>`;
}

/** The changes proposed about the reply *msg* that wait for the user. */
export function agenticProposalsHtml(msg) {
  return (msg?.agentic_proposals || []).map(_cardHtml).join("");
}

/** What one run proposed and what became of it. */
export function runProposalsHtml(proposals) {
  if (!proposals?.length) return "";
  const rows = proposals.map((p) => {
    const [status, modifier] = STATUSES[p.status] || [p.status, ""];
    const undo = p.status === "applied" && p.action !== "delete" ? _button("undo", "Undo", p.id, "btn-xs") : "";
    return `<li><span>${esc(_titleText(p))}</span> <span class="inspect-chip pill${modifier}">${esc(status)}</span>${undo}</li>`;
  });
  return `<div class="decision-meta lookup-sources-head">Proposed changes</div><ul class="lookup-sources lookup-proposals">${rows.join("")}</ul>`;
}

let _refresh = null;

/** *fn* reads again what a decision changed: the resources it names, the open chat and the Inspector. */
export function setProposalRefresh(fn) {
  _refresh = fn;
}

const SAID = { applied: "Change applied", undone: "Change undone", revised: "Proposal updated" };

/** Send one decision, say what came of it, unless *quiet* and it worked, and show it. Returns whether it was carried out. */
async function _decide(request, { quiet = false } = {}) {
  let verdict = null;
  try {
    verdict = await request();
    if (SAID[verdict.verdict]) {
      if (!quiet) toast(SAID[verdict.verdict]);
    } else if (verdict.message) toast(verdict.message, true);
  } catch (e) {
    toast(e.message, true);
  }
  await _refresh?.(verdict?.resources || []);
  return !!verdict && !verdict.message;
}

const _post = (id, decision) => _decide(() => api.post(`/agentic-proposals/${id}/${decision}`, {}));

const _find = (id) => S.messages.flatMap((m) => m.agentic_proposals || []).find((p) => p.id === id);

function _edit(id) {
  const proposal = _find(id);
  if (!proposal) return;
  showModal(
    `<h2>Edit proposed change</h2>
    <div class="field"><label for="proposal-text">${esc(_titleText(proposal))}</label>
      <textarea id="proposal-text" class="autosize" style="--rows:10">${esc(proposal.after)}</textarea></div>
    <div class="modal-actions">
      <button class="btn" data-wf-action="modal:close">Cancel</button>
      <button class="btn" data-wf-action="proposals:save" data-proposal-id="${escAttr(id)}">Save</button>
      <button class="btn btn-accent" data-wf-action="proposals:saveAndApply" data-proposal-id="${escAttr(id)}">Save &amp; Apply</button>
    </div>`,
    { size: "wide" },
  );
}

async function _save(id, options) {
  const text = $("proposal-text").value;
  const put = () => api.put(`/agentic-proposals/${id}`, { text });
  if (text !== _find(id)?.after && !(await _decide(put, options))) return false;
  closeModal();
  return true;
}

/** Run *act* once however often its button is pressed meanwhile. */
const _once = (act) => async (el) => {
  if (el.disabled) return;
  el.disabled = true;
  try {
    await act(el.dataset.proposalId);
  } finally {
    el.disabled = false;
  }
};

registerActions("proposals", {
  apply: _once((id) => _post(id, "apply")),
  reject: _once((id) => _post(id, "reject")),
  undo: _once((id) => _post(id, "undo")),
  edit: (el) => _edit(el.dataset.proposalId),
  save: _once((id) => _save(id)),
  saveAndApply: _once(async (id) => (await _save(id, { quiet: true })) && _post(id, "apply")),
});
