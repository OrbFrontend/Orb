// Labels for backend step_start ids; director_start uses "director".
const STEP_LABELS = {
  director: "Directing the scene…",
  rolling_compression: "Compressing earlier messages…",
  judge: "Judging decisions…",
  agentic: "Waiting for agentic fragments…",
  lorebook: "Consulting the lorebook…",
  state: "Updating state…",
  writer: "Writing the reply…",
  output_auditor: "Auditing the draft…",
  subject_fixation: "Cutting repeated descriptions…",
  recast: "Recasting the reply…",
  rewrite: "Rewriting the reply…",
  feedback: "Preparing feedback…",
  world_changes: "Checking for world changes…",
  sheet_updates: "Reviewing character sheets…",
};

// The verb alone, for a narrow strip that also names a fragment.
const STEP_SHORT_LABELS = {
  director: "Directing",
  agentic: "Waiting",
  state: "Updating state",
  recast: "Recasting",
  rewrite: "Rewriting",
};

export const WAITING_LABEL = "Waiting for the model…";

// What Skip names, for the steps and stages a `skippable` event can announce.
const SKIP_NAMES = {
  director: "Director",
  rolling_compression: "compression",
  judge: "Judge",
  lorebook: "lorebook selection",
  state: "state update",
  writer: "Writer",
  editor: "Editor",
  output_auditor: "Output Auditor",
  subject_fixation: "subject fixation edit",
  recast: "recast",
  rewrite: "rewrite",
  feedback: "feedback",
  world_changes: "world changes",
  sheet_updates: "sheet updates",
};

const skipName = (scope) => {
  const name = SKIP_NAMES[scope?.step] || "step";
  const label = typeof scope?.label === "string" ? scope.label.trim() : "";
  // The label is either a fragment name or a count such as "2 agentic fragments".
  if (scope?.step === "agentic") return `wait for ${label || "agentic fragments"}`;
  return label ? `${name} “${label}”` : name;
};

/** The Skip button's tooltip for the open *scopes* (outermost first): what Esc or a click skips, and what Shift does. */
export function skipTitle(scopes) {
  if (!scopes?.length) return "Skip the current step (Esc) · Shift+Esc or Shift+click: skip the whole step";
  const inner = scopes[scopes.length - 1];
  const whole = scopes.length > 1 ? ` · Shift+Esc or Shift+click: skip the whole ${skipName(scopes[0])}` : "";
  return `Skip the ${skipName(inner)} (Esc)${whole}`;
}

export function generationStepLabel(step) {
  return Object.hasOwn(STEP_LABELS, step) ? STEP_LABELS[step] : "";
}

const positiveInt = (value) => Number.isInteger(value) && value > 0;

/**
 * A step_start payload's fragment detail, or null when it names none: the step's name without its ellipsis, a short name,
 * the fragment (or a count for a combined call), and the call's place ("2/5", sent only when the step makes several calls).
 */
export function generationStepDetail(data) {
  const label = generationStepLabel(data?.step);
  if (!label) return null;
  const fragment = typeof data.fragment === "string" ? data.fragment.trim() : "";
  const count = positiveInt(data.fragments) ? data.fragments : 0;
  if (!fragment && !count) return null;
  const name = label.replace(/…$/, "");
  const place = positiveInt(data.index) && positiveInt(data.total) ? `${data.index}/${data.total}` : "";
  return {
    name,
    short: STEP_SHORT_LABELS[data.step] || name,
    target: fragment || `${count} fragments`,
    place,
    retry: positiveInt(data.retry) ? `retry ${data.retry}` : "",
  };
}

const statusMarquees = new WeakMap();

// Keep short labels centered; long labels travel right to left at 36px/second.
// Observe both widths so workflow progress and panel resizing update the loop.
export function syncGenerationStatusMarquee(bar) {
  const viewport = bar.querySelector(".gen-status-content");
  const track = viewport?.querySelector(".gen-status-track");
  if (!track) return;
  let refresh = statusMarquees.get(bar);
  if (!refresh) {
    refresh = () => {
      // A hidden strip never scrolls, and measuring it would force a layout on every chat switch. Showing it runs this again.
      if (bar.classList.contains("hidden")) {
        viewport.classList.remove("is-scrolling");
        return;
      }
      const visibleWidth = viewport.clientWidth;
      const textWidth = track.offsetWidth;
      const scrolling = visibleWidth > 0 && textWidth > visibleWidth;
      if (scrolling) {
        const start = visibleWidth + 24;
        viewport.style.setProperty("--gen-scroll-start", `${start}px`);
        viewport.style.setProperty("--gen-scroll-duration", `${(start + textWidth + 24) / 36}s`);
        // Start with the beginning visible, then loop in from the right edge.
        viewport.style.setProperty("--gen-scroll-delay", `${-start / 36}s`);
      }
      viewport.classList.toggle("is-scrolling", scrolling);
    };
    statusMarquees.set(bar, refresh);
    if (typeof ResizeObserver !== "undefined") {
      const observer = new ResizeObserver(refresh);
      observer.observe(viewport);
      observer.observe(track);
    }
  }
  refresh();
}
