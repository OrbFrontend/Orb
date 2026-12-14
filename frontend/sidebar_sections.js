// Left sidebar sections: each header's open state, kept in this browser. Endpoints opens instead as a
// flyout beside the sidebar, never reopened by a reload.
import { isModalOpen } from "./modal.js";
import { localPx } from "./ui_sizing.js";

const LS_SECTIONS = "orb-sidebar-sections";

function storedStates() {
  try {
    const states = JSON.parse(localStorage.getItem(LS_SECTIONS) || "{}");
    return states && typeof states === "object" ? states : {};
  } catch {
    return {};
  }
}

/** Collapse or expand the section under *header* without remembering it. */
function setSectionCollapsed(header, collapsed) {
  header.setAttribute("aria-expanded", String(!collapsed));
  header.querySelector(".arrow")?.classList.toggle("collapsed", collapsed);
  header.nextElementSibling?.classList.toggle("collapsed", collapsed);
}

/** Flip the section under *header* and remember it; returns whether it is now collapsed. */
export function toggleSection(header) {
  const collapsed = !header.nextElementSibling.classList.contains("collapsed");
  setSectionCollapsed(header, collapsed);
  const states = storedStates();
  states[header.getAttribute("aria-controls")] = !collapsed;
  try {
    localStorage.setItem(LS_SECTIONS, JSON.stringify(states));
  } catch {}
  return collapsed;
}

/** Put every section header under *root* back the way the reader left it. */
export function restoreSections(root) {
  const states = storedStates();
  for (const header of root.querySelectorAll(".sidebar-section-header[aria-controls]")) {
    if (isFlyoutHeader(header)) continue;
    const open = states[header.getAttribute("aria-controls")];
    if (typeof open === "boolean") setSectionCollapsed(header, !open);
  }
}

// -- Flyouts --

let _flyout = null; // the open flyout's panel

const isFlyoutHeader = (header) => header.nextElementSibling?.classList.contains("sidebar-flyout") ?? false;

// The chat or document area, whichever is laid out: a wide flyout covers it up to the panels docked on its right.
const MAIN_AREAS = ["main", "document-main"];
// Their top and bottom bars: the flyout fits between whichever are showing, so the title bar and the composer stay in
// view while it is open.
const MAIN_HEADERS = ["chat-header", "doc-header"];
const MAIN_FOOTERS = ["generation-status", "chat-input-area", "doc-footer"];

/** Fit the open flyout between the chat or document's top bar and its composer, or the sidebar's top and bottom where
 *  those are hidden, and start it where the chat or document starts, past any gap a theme leaves after the sidebar. */
function placeFlyout() {
  const sidebar = _flyout?.closest("#sidebar");
  if (!sidebar) return;
  const rect = sidebar.getBoundingClientRect();
  const main = MAIN_AREAS.map((id) => document.getElementById(id)).find((el) => el?.offsetWidth > 0);
  const mainRect = main?.getBoundingClientRect();
  const left = mainRect ? Math.max(rect.right, mainRect.left) : rect.right;
  const right = mainRect ? window.innerWidth - mainRect.right : 0;
  const shown = (ids) =>
    ids
      .map((id) => document.getElementById(id))
      .filter((el) => el && main?.contains(el) && el.offsetHeight > 0)
      .map((el) => el.getBoundingClientRect());
  // A theme that sets its panels apart as tiles keeps the same gutter between the flyout and the bars.
  const gutter = mainRect ? Math.max(0, mainRect.left - rect.right) : 0;
  const top = Math.max(rect.top, ...shown(MAIN_HEADERS).map((bar) => bar.bottom + gutter));
  const bottom = Math.min(rect.bottom, ...shown(MAIN_FOOTERS).map((bar) => bar.top - gutter));
  // The panel sits inside the sidebar's zoom, so its offsets are in the sidebar's own pixels.
  const px = (n) => `${localPx(sidebar, n)}px`;
  _flyout.style.setProperty("--flyout-left", px(left));
  _flyout.style.setProperty("--flyout-top", px(top));
  _flyout.style.setProperty("--flyout-bottom", px(window.innerHeight - bottom));
  _flyout.style.setProperty("--flyout-right", px(right));
}

function setFlyoutOpen(panel, open) {
  panel.hidden = !open;
  const header = panel.previousElementSibling;
  header?.setAttribute("aria-expanded", String(open));
  header?.classList.toggle("flyout-open", open);
}

/** Open the flyout with id *id*, closing any other. */
export function openFlyout(id) {
  const panel = document.getElementById(id);
  if (!panel?.classList.contains("sidebar-flyout") || panel === _flyout) return;
  closeFlyout();
  _flyout = panel;
  placeFlyout();
  setFlyoutOpen(panel, true);
}

/** Close the open flyout, if any; returns whether one was open. */
export function closeFlyout() {
  if (!_flyout) return false;
  setFlyoutOpen(_flyout, false);
  _flyout = null;
  return true;
}

/** Open the flyout under *header*, or close it if it is the one open. */
export function toggleFlyout(header) {
  const id = header.getAttribute("aria-controls");
  if (_flyout?.id === id) closeFlyout();
  else openFlyout(id);
}

/** Keep an open flyout beside the sidebar, and close it on Escape or a click in the chat or document. */
export function initFlyouts() {
  const sidebar = document.getElementById("sidebar");
  if (!sidebar) return;
  const resized = new ResizeObserver(placeFlyout);
  for (const id of [...MAIN_AREAS, ...MAIN_HEADERS, ...MAIN_FOOTERS]) {
    const el = document.getElementById(id);
    if (el) resized.observe(el);
  }
  resized.observe(sidebar);
  window.addEventListener("resize", placeFlyout);
  document.addEventListener("keydown", (e) => {
    if (e.key !== "Escape" || e.defaultPrevented || !_flyout || isModalOpen()) return;
    if (e.target.closest?.(".cb-root, select")) return; // a dropdown takes its own Escape
    if (closeFlyout()) e.preventDefault();
  });
  document.addEventListener("pointerdown", (e) => {
    if (_flyout && e.target.closest?.("#main, #document-main")) closeFlyout();
  });
}
