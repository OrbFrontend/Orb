// Datacat answers its API only to its own pages and puts card downloads behind a Cloudflare check, so Orb embeds the site
// instead of searching it. Opened with `dc_embed=st`, a datacat page allows framing and speaks the bridge datacat built for its
// SillyTavern extension: once greeted with a nonce it adds an "Open in SillyTavern" button to each card, builds that card's PNG
// in the frame (running the check there), and posts the PNG to the parent window.
//
// Cloudflare sometimes answers a page load with its own challenge instead, and that page forbids framing, so the browser shows
// an error in the frame. Only a datacat page answers the bridge's greeting; a frame that stays silent gets a way out.

const ORIGIN = "https://datacat.run";
// The bridge answers only a parent that names itself as datacat's SillyTavern extension.
const PARENT_SOURCE = "sillytavern-datacat-browser";
const READY = "datacat:st-bridge:ready";
const INIT = "datacat:st-bridge:init";
const PREPARE = "datacat:st-character-card:prepare";
const CARD = "datacat:st-character-card";
const ACK = "datacat:st-character-card:ack";
// How long a loaded frame has to answer the greeting before Orb takes it for a blocked page.
const ANSWER_TIMEOUT_MS = 10_000;

let _detach = null;
// The list page the frame last showed, so the library reopens where the user left off after the editor closes.
let _lastUrl = null;

function makeNonce() {
  return Array.from(crypto.getRandomValues(new Uint8Array(16)), (b) => b.toString(16).padStart(2, "0")).join("");
}

function frameUrl(nonce) {
  const url = new URL(_lastUrl || `${ORIGIN}/characters`);
  url.searchParams.set("dc_embed", "st");
  url.searchParams.set("dc_bridge_nonce", nonce);
  return url.href;
}

/** The last list page, as a plain datacat address for a browser tab. */
function tabUrl() {
  const url = new URL(_lastUrl || `${ORIGIN}/characters`);
  for (const name of ["dc_embed", "dc_bridge_nonce", "dc_client", "dc_client_version", "dc_first_open"]) {
    url.searchParams.delete(name);
  }
  return url.href;
}

/** Remember a list page (`/characters?…`, `/fresh`). Cloudflare challenges a fresh load of deeper pages, such as a card's or
 *  a creator's, and its challenge cannot be framed, so reopening never lands on one. */
function keepUrl(href) {
  if (typeof href !== "string") return;
  try {
    const url = new URL(href);
    if (url.origin === ORIGIN && url.pathname.split("/").filter(Boolean).length <= 1) _lastUrl = url.href;
  } catch {
    // Not a URL: keep the last good one.
  }
}

/** The card's own id on datacat, so importing it again updates the same character though each download builds a new PNG. */
function sourceId(metadata) {
  const id = String(metadata?.datacatCharacterId || metadata?.characterId || "").trim();
  if (!id) return null;
  const variant = String(metadata?.variantId || "").trim();
  return variant ? `datacat:${id}:${variant}` : `datacat:${id}`;
}

/**
 * Embed datacat in *container*. `importCard(png, sourceId)` turns a card PNG the frame sends into an editor draft;
 * `onImported(draft)` receives it once datacat has been told the import worked.
 */
export function mountDatacat(container, options) {
  const { importCard, onImported } = options;
  _detach?.();
  const nonce = makeNonce();
  const frame = document.createElement("iframe");
  frame.className = "internet-embed-frame";
  frame.title = "Datacat";
  frame.referrerPolicy = "no-referrer";
  frame.src = frameUrl(nonce);
  const notice = document.createElement("div");
  notice.className = "internet-embed-notice";
  notice.hidden = true;

  const post = (message) => frame.contentWindow?.postMessage({ ...message, nonce }, ORIGIN);
  const greet = () => post({ type: INIT, source: PARENT_SOURCE });

  let answerTimer = 0;
  // The bridge runs before the frame's load event, so its own first hello can come before or after it: greet once more on
  // every load and wait for the reply. A page that cannot be shown never replies, since the message is only delivered to datacat.
  function awaitAnswer() {
    clearTimeout(answerTimer);
    answerTimer = setTimeout(showBlocked, ANSWER_TIMEOUT_MS);
    greet();
  }

  function showBlocked() {
    if (!frame.isConnected) return;
    const open = document.createElement("a");
    open.className = "btn btn-sm";
    open.href = tabUrl();
    open.target = "_blank";
    open.rel = "noopener";
    open.textContent = "Open in a new tab";
    const reload = document.createElement("button");
    reload.className = "btn btn-sm";
    reload.textContent = "Reload";
    reload.addEventListener("click", () => mountDatacat(container, options));
    const text = document.createElement("span");
    text.textContent =
      "Datacat did not load here: Cloudflare is probably checking the connection, and its check can't be shown inside Orb. " +
      "Reload to start again from datacat's front page, or open datacat in a new tab.";
    notice.replaceChildren(text, open, reload);
    notice.hidden = false;
    // The page that failed may fail again; Reload starts from datacat's front page.
    _lastUrl = null;
  }
  const ack = (requestId, status, extra = {}) => post({ type: ACK, requestId, status, ...extra });

  async function receiveCard({ requestId, png, metadata }) {
    if (!(png instanceof ArrayBuffer) || !png.byteLength) {
      ack(requestId, "error", { message: "Datacat sent no card image." });
      return;
    }
    ack(requestId, "processing", { phase: "Importing into Orb", message: "Reading the card…" });
    let draft;
    try {
      draft = await importCard(png, sourceId(metadata));
    } catch (e) {
      ack(requestId, "error", { message: `Orb could not import this card: ${e.message}` });
      return;
    }
    ack(requestId, "ok", { message: "Opened in Orb's character editor." });
    onImported(draft);
  }

  function onMessage(e) {
    if (!frame.isConnected) {
      detach();
      return;
    }
    if (e.source !== frame.contentWindow || e.origin !== ORIGIN) return;
    const data = e.data;
    if (!data || typeof data !== "object") return;
    if (data.type === READY) {
      // Sent on every navigation inside the frame; `needsInit` asks for the greeting after a page load.
      clearTimeout(answerTimer);
      notice.hidden = true;
      keepUrl(data.href);
      if (data.needsInit) greet();
      return;
    }
    if (data.nonce !== nonce) return;
    if (data.type === PREPARE) {
      // The bridge first asks whether a local copy exists; Orb always takes the card and lets the editor show it.
      ack(data.requestId, "need-card");
    } else if (data.type === CARD) {
      receiveCard(data);
    }
  }

  function detach() {
    clearTimeout(answerTimer);
    window.removeEventListener("message", onMessage);
    if (_detach === detach) _detach = null;
  }

  window.addEventListener("message", onMessage);
  frame.addEventListener("load", awaitAnswer);
  _detach = detach;
  container.replaceChildren(notice, frame);
  awaitAnswer();
}
