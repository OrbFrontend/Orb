// Handle-based reordering with pointer and arrow-key support. Touch and pen require a stationary HOLD_MS press; mouse
// starts immediately. `touch-action: pan-y` permits scrolling until an armed drag cancels touchmove.

const AUTOSCROLL_EDGE_PX = 44; // proximity to the scrollport edge that starts a scroll
const AUTOSCROLL_STEP_PX = 10; // per-frame scroll while the pointer is held at the edge
const DRAG_SLOP_PX = 4; // travel before a press counts as a drag rather than a tap
const KEY_COMMIT_MS = 400; // quiet period before a run of arrow presses is committed
const HOLD_MS = 300; // touch/pen press held still before the row is picked up
const HOLD_SLOP_PX = 8; // travel during that hold that means scrolling, not dragging

/**
 * Index in `rects` that a pointer at `y` should insert before, or `rects.length`
 * to place last. `rects` are the other items' bounding boxes, in document order.
 */
function dropTargetIndex(rects, y) {
  for (let i = 0; i < rects.length; i++) {
    if (y < rects[i].top + rects[i].height / 2) return i;
  }
  return rects.length;
}

/**
 * Reorder by handle drag or focused ArrowUp/ArrowDown; touch and pen require a hold.
 * `onReorder(container, row, left)` fires once per commit with the list the row ended in and, if it changed lists, the one it
 * left. `itemContainer(row, root)` may restrict movement to a nested list, or return several, top to bottom, which the row may
 * move between; one of those may be empty. Returns a teardown function.
 */
export function initDragReorder(
  container,
  { itemSelector, handleSelector, itemContainer = null, onReorder = null } = {},
) {
  let item = null;
  let handleEl = null;
  let scopes = []; // the lists the row may move in
  let startContainer = null;
  let pointerId = null;
  let startIndex = -1;
  let startX = 0;
  let startY = 0;
  let pointerY = 0;
  let armed = false; // the press has become a drag; before this it may still scroll
  let heldPickup = false; // this pointer type has to hold the handle to pick up
  let holdTimer = 0;
  let dragged = false;
  let scroller = null;
  let rafId = 0;
  let keyCommitTimer = 0;
  let keyMove = null; // the uncommitted arrow-key move: { row, scope, left }

  function scopesFor(row) {
    const scoped = [itemContainer?.(row, container) ?? []].flat().filter((el) => container.contains(el));
    return scoped.some((el) => el.contains(row)) ? scoped : [container];
  }

  const scopeOf = (row, among) => among.find((el) => el.contains(row)) || container;
  const itemsIn = (scope) => [...scope.querySelectorAll(itemSelector)];

  // The list at `y`, or the nearest one: what lies between two lists takes no row.
  function scopeAt(y) {
    const away = (el) => {
      const { top, bottom, height } = el.getBoundingClientRect();
      return height ? Math.max(top - y, y - bottom, 0) : Number.POSITIVE_INFINITY;
    };
    return scopes.reduce((best, el) => (away(el) < away(best) ? el : best), scopeOf(item, scopes));
  }

  function scrollportFor(el) {
    for (let node = el.parentElement; node; node = node.parentElement) {
      const overflowY = getComputedStyle(node).overflowY;
      if ((overflowY === "auto" || overflowY === "scroll") && node.scrollHeight > node.clientHeight) return node;
    }
    return null;
  }

  function placeAt(y) {
    const scope = scopes.length > 1 ? scopeAt(y) : scopes[0];
    const others = itemsIn(scope).filter((el) => el !== item);
    if (!others.length) {
      // Only a list beside another can be empty, and it has nothing after its rows.
      if (!scope.contains(item)) scope.append(item);
      return;
    }
    const at = dropTargetIndex(
      others.map((el) => el.getBoundingClientRect()),
      y,
    );
    // Insert relative to a sibling, never by appending: these containers hold
    // trailing non-item children (an "add" button) that must stay last.
    if (at < others.length) others[at].before(item);
    else others[others.length - 1].after(item);
  }

  function autoScroll() {
    if (!armed || !scroller) {
      rafId = 0;
      return;
    }
    const box = scroller.getBoundingClientRect();
    let delta = 0;
    if (pointerY - box.top < AUTOSCROLL_EDGE_PX) delta = -AUTOSCROLL_STEP_PX;
    else if (box.bottom - pointerY < AUTOSCROLL_EDGE_PX) delta = AUTOSCROLL_STEP_PX;
    if (delta) {
      const before = scroller.scrollTop;
      scroller.scrollTop += delta;
      if (scroller.scrollTop !== before) placeAt(pointerY);
    }
    rafId = requestAnimationFrame(autoScroll);
  }

  // A drag ends over whatever row it dropped onto, so the trailing click would
  // land on an unrelated row. Swallow it, but only after a real drag.
  function swallowNextClick() {
    const swallow = (e) => {
      e.stopPropagation();
      e.preventDefault();
    };
    container.addEventListener("click", swallow, true);
    setTimeout(() => container.removeEventListener("click", swallow, true), 0);
  }

  // Cancel moves once armed; `touch-action: pan-y` allows scrolling before the hold completes.
  function blockScroll(e) {
    if (armed && e.cancelable) e.preventDefault();
  }

  function startMoving() {
    dragged = true;
    // Shows the empty lists the row may go to.
    container.classList.toggle("moving-between", scopes.length > 1);
  }

  function armDrag() {
    if (!item || armed) return;
    clearTimeout(holdTimer);
    holdTimer = 0;
    armed = true;
    item.classList.add("dragging");
    try {
      handleEl.setPointerCapture(pointerId);
    } catch {
      // Capture is an optimisation; the document listeners below still track.
    }
    if (heldPickup) {
      // Holding long enough to pick a row up is already a commitment: the
      // press must not also read as a tap on whatever the row drops onto.
      startMoving();
      document.addEventListener("touchmove", blockScroll, { passive: false });
      navigator.vibrate?.(8); // a fingertip covers the handle it just picked up
    }
    if (scroller) rafId = requestAnimationFrame(autoScroll);
  }

  function endPress() {
    if (!item) return;
    clearTimeout(holdTimer);
    holdTimer = 0;
    if (rafId) cancelAnimationFrame(rafId);
    rafId = 0;
    const row = item;
    const scope = scopeOf(row, scopes);
    const left = scope === startContainer ? null : startContainer;
    const moved = armed && (!!left || itemsIn(scope).indexOf(row) !== startIndex);
    const wasDragged = dragged;
    row.classList.remove("dragging");
    container.classList.remove("moving-between");
    try {
      handleEl.releasePointerCapture(pointerId);
    } catch {
      // Never captured (the hold never elapsed), or the capture is already gone (pointercancel, or a detached handle).
    }
    document.removeEventListener("pointermove", onPointerMove);
    document.removeEventListener("pointerup", onPointerUp);
    document.removeEventListener("pointercancel", onPointerUp);
    document.removeEventListener("touchmove", blockScroll);
    item = null;
    handleEl = null;
    scopes = [];
    startContainer = null;
    pointerId = null;
    scroller = null;
    armed = false;
    heldPickup = false;
    dragged = false;
    if (wasDragged) swallowNextClick();
    if (moved) onReorder?.(scope, row, left);
  }

  function onPointerMove(e) {
    if (!item || e.pointerId !== pointerId) return;
    pointerY = e.clientY;
    if (!armed) {
      // Travel before the hold elapses is a swipe, not a pickup: drop the
      // press so the browser keeps the gesture and scrolls with it.
      if (Math.hypot(e.clientX - startX, e.clientY - startY) > HOLD_SLOP_PX) endPress();
      return;
    }
    if (!dragged && Math.abs(pointerY - startY) > DRAG_SLOP_PX) startMoving();
    placeAt(pointerY);
  }

  function onPointerUp(e) {
    if (!item || e.pointerId !== pointerId) return;
    endPress();
  }

  function onPointerDown(e) {
    if (item || e.button > 0) return;
    const handle = e.target.closest?.(handleSelector);
    if (!handle || !container.contains(handle)) return;
    const row = handle.closest(itemSelector);
    if (!row) return;
    item = row;
    handleEl = handle;
    scopes = scopesFor(row);
    startContainer = scopeOf(row, scopes);
    pointerId = e.pointerId;
    startIndex = itemsIn(startContainer).indexOf(row);
    startX = e.clientX;
    startY = e.clientY;
    pointerY = e.clientY;
    armed = false;
    dragged = false;
    heldPickup = e.pointerType === "touch" || e.pointerType === "pen";
    scroller = scrollportFor(row);
    document.addEventListener("pointermove", onPointerMove);
    document.addEventListener("pointerup", onPointerUp);
    document.addEventListener("pointercancel", onPointerUp);
    if (heldPickup) {
      // Claim nothing yet, and no preventDefault: until the hold elapses this
      // press is still allowed to turn into a scroll.
      holdTimer = setTimeout(armDrag, HOLD_MS);
      return;
    }
    armDrag();
    e.preventDefault(); // no text selection or native image drag while dragging
  }

  function onKeydown(e) {
    if (e.key !== "ArrowUp" && e.key !== "ArrowDown") return;
    const handle = e.target.closest?.(handleSelector);
    if (!handle || !container.contains(handle)) return;
    const row = handle.closest(itemSelector);
    if (!row) return;
    const among = scopesFor(row);
    const scope = scopeOf(row, among);
    const rows = itemsIn(scope);
    const up = e.key === "ArrowUp";
    const to = rows.indexOf(row) + (up ? -1 : 1);
    // Past the end of its list, a row goes into the next one that it may move to.
    const next = rows[to] ? scope : among[among.indexOf(scope) + (up ? -1 : 1)];
    if (!next) return;
    e.preventDefault();
    if (keyMove && keyMove.row !== row) commitKeyMoves();
    if (rows[to]) rows[to][up ? "before" : "after"](row);
    else {
      const there = itemsIn(next);
      if (up || !there.length) next.append(row);
      else there[0].before(row);
    }
    handle.focus();
    const origin = keyMove?.left ?? scope;
    keyMove = { row, scope: next, left: origin === next ? null : origin };
    clearTimeout(keyCommitTimer);
    keyCommitTimer = setTimeout(commitKeyMoves, KEY_COMMIT_MS);
  }

  function commitKeyMoves() {
    if (!keyCommitTimer) return;
    clearTimeout(keyCommitTimer);
    keyCommitTimer = 0;
    const { row, scope, left } = keyMove;
    keyMove = null;
    onReorder?.(scope, row, left);
  }

  container.addEventListener("pointerdown", onPointerDown);
  container.addEventListener("keydown", onKeydown);
  return () => {
    endPress();
    commitKeyMoves();
    container.removeEventListener("pointerdown", onPointerDown);
    container.removeEventListener("keydown", onKeydown);
  };
}
