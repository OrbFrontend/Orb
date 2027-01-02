// The Inspector's Agentic fragments section, in the panel and under each reply: what the turn's agentic fragments handed over,
// and why others did not run.
import { CHEVRON_RIGHT_ICON } from "./icons.js";
import { sectionHtml } from "./inspector_section.js";
import { S } from "./state.js";
import { esc, escAttr } from "./utils.js";

// Run status -> its pill's text and modifier.
const STATUSES = {
  found: ["handed over", " active"],
  nothing: ["nothing to add", ""],
  limit: ["gave up", " warn"],
  late: ["too late", " warn"],
  failed: ["failed", " warn"],
  skipped: ["skipped by you", ""],
  stopped: ["stopped", ""],
};

const SKIP_REASONS = {
  invalid: "This version cannot run it",
  not_allowed: "It needs your permission to run",
  resting: "Resting on cooldown",
  condition: "Its condition did not hold",
  no_message: "There was no message of yours to work on",
  no_search_server: "It only has web tools, and no search server is set in the Assistant's options",
  // Only in the logs of replies written before the tools could be picked.
  nothing_to_look_up: "The whole chat was in view already",
  failed: "It could not be prepared",
};

const _count = (n, word) => `${n.toLocaleString()} ${word}${n === 1 ? "" : "s"}`;
const _time = (ms) => (ms < 1000 ? `${ms} ms` : `${(ms / 1000).toFixed(1)} s`);

function _metaText(run) {
  const trace = run.trace || {};
  const bits = [_time(run.elapsed_ms || 0)];
  if (trace.model_calls) bits.push(_count(trace.model_calls, "model call"));
  if (trace.prompt_tokens || trace.completion_tokens) {
    bits.push(
      `${(trace.prompt_tokens || 0).toLocaleString()} tokens in, ${(trace.completion_tokens || 0).toLocaleString()} out`,
    );
  }
  // The time and tokens are those of the run that found it, not of this reply.
  if (run.reused) bits.push("reused");
  return bits.join(" · ");
}

function _sourceHtml(source) {
  if (source.kind === "page") {
    const title = esc(source.title || source.url);
    return /^https?:\/\//i.test(source.url)
      ? `<a href="${escAttr(source.url)}" target="_blank" rel="noopener noreferrer" title="${escAttr(source.url)}">${title}</a>`
      : title;
  }
  const where = source.chat === undefined ? "in this chat" : `in “${source.chat || "Untitled"}”`;
  const about = [source.with && `with ${source.with}`, source.date].filter(Boolean).join(", ");
  return `<button type="button" class="lookup-source" data-wf-action="conversations:openMessage" data-conv-id="${escAttr(source.conversation_id)}" data-msg-id="${escAttr(source.message_id)}">#${esc(source.number)} ${esc(where)}</button>${about ? ` <span class="decision-meta">${esc(about)}</span>` : ""}`;
}

/** The messages and pages behind what a run handed over, or only what it read when it named none of them. */
function _sourcesHtml(sources) {
  const shown = (sources || []).filter((source) => ["message", "page"].includes(source.kind));
  if (!shown.length) return "";
  const head = shown.every((source) => source.cited === false) ? "It named no sources. It read:" : "Sources:";
  return `<div class="decision-meta lookup-sources-head">${head}</div><ul class="lookup-sources">${shown.map((source) => `<li>${_sourceHtml(source)}</li>`).join("")}</ul>`;
}

function _reachText(run) {
  if (!run.chats) return "";
  const left = run.chats_left_out ? `, ${run.chats_left_out.toLocaleString()} left out, played as another persona` : "";
  return `${_count(run.chats, "chat")} in reach${left}`;
}

function _stepsHtml(steps) {
  if (!steps?.length) return "";
  const rows = steps.map(
    (step) =>
      `<li class="${step.ok === false ? "lookup-step-failed" : ""}">${esc(step.summary || step.tool)}${step.ms == null ? "" : ` <span class="decision-meta">${_time(step.ms)}</span>`}</li>`,
  );
  return `<details class="decision-state"><summary><span class="reasoning-summary-arrow">${CHEVRON_RIGHT_ICON}</span>${_count(steps.length, "step")}</summary><ol class="lookup-steps">${rows.join("")}</ol></details>`;
}

function _runHtml(run) {
  const [status, modifier] = STATUSES[run.status] || [run.status, ""];
  const reason = run.trace?.reason;
  const answer = run.answer
    ? `<div class="decision-guidance">${esc(run.answer)}</div>`
    : run.status === "found"
      ? `<div class="decision-guidance decision-guidance-empty">What it handed over is not kept here.</div>`
      : "";
  const reach = _reachText(run);
  return `<details class="decision-eval"${run.status === "found" ? " open" : ""}>
    <summary>
      <span class="reasoning-summary-arrow">${CHEVRON_RIGHT_ICON}</span>
      <span class="decision-eval-name">${esc(run.label || run.fragment_id)}</span>
      <span class="inspect-chip pill${modifier}">${esc(status)}</span>
      <span class="decision-meta">${esc(_metaText(run))}</span>
    </summary>
    <div class="decision-eval-body">
      ${reason ? `<div class="decision-reason">${esc(reason)}</div>` : ""}
      ${answer}
      ${_sourcesHtml(run.sources)}
      ${reach ? `<div class="decision-meta">${esc(reach)}</div>` : ""}
      ${_stepsHtml(run.trace?.steps)}
      <button type="button" class="btn btn-xs lookup-work-on" data-wf-action="assistant:workOn" data-frag-id="${escAttr(run.fragment_id)}" title="Work with this fragment in the Assistant's panel">Work on it</button>
    </div>
  </details>`;
}

function _skippedHtml(entry) {
  const reason = SKIP_REASONS[entry.reason] || String(entry.reason || "");
  const allow =
    entry.reason === "not_allowed"
      ? ` <button type="button" class="btn btn-xs" data-wf-action="fragments:allow" data-frag-id="${escAttr(entry.fragment_id)}">Allow…</button>`
      : "";
  return `<div class="decision-skipped-row">
    <span class="decision-skipped-name">${esc(entry.label || entry.fragment_id)}</span>
    <span class="inspect-chip pill">skipped</span>${allow}
    <span class="decision-meta">${esc(reason)}${entry.detail ? `: ${esc(entry.detail)}` : ""}</span>
  </div>`;
}

/** The Agentic fragments section of *report*, an `agentic` event or a reply's log, or "" when no agentic fragment was on.
 * *msgId* is the saved reply it belongs to, which can be written again with new runs. */
export function lookupsHtml(report, msgId = null) {
  const runs = report?.runs || [];
  const skipped = report?.skipped || [];
  if (!runs.length && !skipped.length) return "";
  const again =
    msgId != null && runs.length
      ? `<button type="button" class="btn btn-xs lookup-again" data-wf-action="chat:lookUpAgain" data-msg-id="${escAttr(msgId)}" title="Write this reply again, with new runs in place of these">Run again</button>`
      : "";
  return sectionHtml({
    key: "lookups",
    open: S.lookupsOpen,
    className: "decision-block",
    title: "Agentic fragments",
    body: `${runs.map(_runHtml).join("")}
      ${skipped.length ? `<div class="decision-skipped">${skipped.map(_skippedHtml).join("")}</div>` : ""}${again}`,
  });
}

/** Keep *report* as the agentic runs of the turn running in the conversation *state*; null forgets those of the last one. */
export function setLookups(state, report) {
  state.lastLookups = report;
}

/** The section for the Inspector panel: the inspected reply's, or the running turn's. */
export function currentLookupsHtml() {
  if (S.inspectedMsgId == null) return lookupsHtml(S.lastLookups);
  return lookupsHtml(S.inspectedDirectorData?.agentic, S.inspectedMsgId);
}
