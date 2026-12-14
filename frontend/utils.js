import { CHEVRON_RIGHT_ICON } from "./icons.js";
import { replacePlaceholders } from "./identity_macros.js";
import { createScrollFollow } from "./scroll_follow.js";
import { charactersView, notify, S } from "./state.js";
import { endsWithSentenceTerminator, sentenceStream } from "./text_segmentation.js";
import { localPx } from "./ui_sizing.js";

export function $(id) {
  return document.getElementById(id);
}

/** Show *text* as the open chat's title, in the header and in the portrait's title row. */
export function setChatTitle(text) {
  for (const id of ["chat-header-title", "chat-title-text"]) {
    const el = $(id);
    if (el) el.textContent = text;
  }
}

export function esc(s) {
  const div = document.createElement("div");
  div.textContent = s == null ? "" : s;
  return div.innerHTML;
}

// The backend's chars-per-token heuristic (core/utils.py): every token count Orb shows is this estimate.
const CHARS_PER_TOKEN = 4;

/** Estimated tokens in *chars* characters of text. */
export function estimateTokens(chars) {
  return chars > 0 ? Math.max(1, Math.round(chars / CHARS_PER_TOKEN)) : 0;
}

/** "1 message", "3 messages": a count with its noun, never "message(s)". */
export function plural(n, noun, many = `${noun}s`) {
  return `${n} ${n === 1 ? noun : many}`;
}

export function escAttr(s) {
  return esc(s).replace(/"/g, "&quot;").replace(/'/g, "&#39;");
}

export function boolFlag(value) {
  return value === true || value === 1;
}

// Escape untrusted MIME and payload as attribute values; esc alone does not escape quotes.
const ATTACHMENT_MIME_RE = /^[a-z0-9][a-z0-9!#$&^_.+-]*\/[a-z0-9][a-z0-9!#$&^_.+-]*$/i;
const BASE64_RE = /^[A-Za-z0-9+/]+={0,2}$/;

/** A `data:` URL for an attachment, or "" when the metadata is not usable. */
function attachmentDataUrl(mime, b64) {
  const type = typeof mime === "string" ? mime.trim() : "";
  const data = typeof b64 === "string" ? b64.replace(/\s+/g, "") : "";
  if (!ATTACHMENT_MIME_RE.test(type) || !BASE64_RE.test(data)) return "";
  return `data:${type};base64,${data}`;
}

/** The attachment's declared MIME type, or "" when it is not a well-formed one. */
export function attachmentMime(mime) {
  const type = typeof mime === "string" ? mime.trim() : "";
  return ATTACHMENT_MIME_RE.test(type) ? type.toLowerCase() : "";
}

// The message listing carries attachments without their bytes; each one's bytes load from its content route, which the
// browser caches and revalidates. The id is the only thing interpolated, and only once it is a positive integer.
function attachmentContentUrl(kind, att) {
  const id = Number(att?.id);
  return Number.isInteger(id) && id > 0 ? `/api/${kind}/${id}/content` : "";
}

/** Where a stored workflow attachment's bytes load from, or "" without an id. */
export function workflowAttachmentUrl(att) {
  return attachmentContentUrl("workflow-attachments", att);
}

/** A user upload's image source: its content route once saved, its `data:` URL while still unsent. */
export function userAttachmentSrc(att) {
  return attachmentContentUrl("user-attachments", att) || attachmentDataUrl(att?.mime || att?.mime_type, att?.b64);
}

export { notifyError, toast } from "./notify.js";

let _chatFollow = null;

export function initChatScrollFollow(el, { onScroll } = {}) {
  _chatFollow = createScrollFollow(el, { threshold: 20, onScroll });
}

export function isChatFollowing() {
  return _chatFollow?.isFollowing() ?? true;
}

export function setChatFollowing(enabled) {
  _chatFollow?.setFollowing(enabled);
}

export function markChatProgrammaticScroll(ms) {
  _chatFollow?.markProgrammatic(ms);
}

function scrollChatTarget(el, align) {
  const ct = $("chat-messages");
  if (!ct || !el) return;
  const topWithinScroller = localPx(ct, el.getBoundingClientRect().top - ct.getBoundingClientRect().top) + ct.scrollTop;
  let targetTop = topWithinScroller;
  if (align === "center") {
    targetTop -= Math.max(0, (ct.clientHeight - el.offsetHeight) / 2);
  }
  targetTop = Math.min(Math.max(0, targetTop), Math.max(0, ct.scrollHeight - ct.clientHeight));
  markChatProgrammaticScroll();
  ct.scrollTo({ top: targetTop, behavior: "instant" });
}

// Follow the chat's newest content. A caller already painting inside a frame
// passes `now`, so the growth and the scroll share that frame.
export function scrollToBottom(smooth = false, { now = false } = {}) {
  const ct = $("chat-messages");
  const pinnedTarget = ct?.querySelector(".stream-scroll-target");
  if (ct && pinnedTarget && _chatFollow?.isFollowing()) {
    markChatProgrammaticScroll();
    const follow = () => {
      const topWithinScroller =
        localPx(ct, pinnedTarget.getBoundingClientRect().top - ct.getBoundingClientRect().top) + ct.scrollTop;
      const desiredTop = Math.max(topWithinScroller, topWithinScroller + pinnedTarget.offsetHeight - ct.clientHeight);
      const targetTop = Math.min(Math.max(0, desiredTop), Math.max(0, ct.scrollHeight - ct.clientHeight));
      ct.scrollTo({ top: targetTop, behavior: smooth ? "smooth" : "instant" });
    };
    if (now) follow();
    else requestAnimationFrame(follow);
    return;
  }
  _chatFollow?.toBottom({ smooth, now });
}

export function scrollToMessage(msgId) {
  const ct = $("chat-messages");
  const el = ct?.querySelector(`.message[data-msg-id="${msgId}"]`);
  if (el) scrollChatTarget(el, "center");
}

// Shared message-body selector for prose rewrites, segmentation, effects and slop marks.
export function messageBody(msgId) {
  return $("chat-messages")?.querySelector(`.message[data-msg-id="${msgId}"] .msg-body`) ?? null;
}

/**
 * Test whether el is inside model-authored message markup. App dispatchers
 * reject these targets as a second boundary alongside data-* renaming.
 */
export function fromMessageBody(el) {
  return !!el?.closest?.(".msg-body");
}

export function pinStreamingMessage(el) {
  el.classList.add("stream-scroll-target");
  if (el.isConnected) scrollChatTarget(el, "start");
}

const avatarVersions = new Map();
let thumbsVersion = 0;

/** Make every later URL for this card's avatar fetch afresh, once its avatar or focus has changed. */
export function bumpAvatar(charId) {
  avatarVersions.set(charId, Date.now());
}

/** Make every thumbnail fetch afresh once the head detector turns on or off, and repaint the avatar surfaces. */
export function bumpThumbnails() {
  thumbsVersion = Date.now();
  notify("avatars");
}

let listedThumbs = { cards: null, byId: new Map() };

/** The thumbnail version the card list named, which the server caches as immutable at that URL. */
function listedThumb(charId) {
  const cards = S.allCharacters;
  if (listedThumbs.cards !== cards) listedThumbs = { cards, byId: new Map(cards.map((c) => [c.id, c.avatar_thumb])) };
  return listedThumbs.byId.get(charId);
}

/** A character's avatar as a small square thumbnail for list and header surfaces, or with `full` the original image.
 *  A bump in this page outranks the listed version, since the list may predate the change. */
export function avatarUrl(charId, { full = false } = {}) {
  const own = avatarVersions.get(charId) || 0;
  const version = full ? own : Math.max(own, thumbsVersion) || listedThumb(charId);
  const path = `/api/characters/${encodeURIComponent(charId)}/avatar${full ? "" : "/thumb"}`;
  return version ? `${path}?v=${version}` : path;
}

function personaAvatarUrl(personaId) {
  return `/api/user-personas/${personaId}/avatar`;
}

/** Return a versioned persona portrait URL, or "" when absent. */
export function personaAvatarSrc(persona) {
  return persona?.has_avatar ? `${personaAvatarUrl(persona.id)}?v=${S.personaAvatarVersion}` : "";
}

const HEX_COLOUR = /^#(?:[0-9a-f]{3}|[0-9a-f]{6})$/i;

/** Return a safe literal hex colour, or "". */
export function safePersonaColour(colour) {
  return typeof colour === "string" && HEX_COLOUR.test(colour) ? colour : "";
}

/** Return readable ink for a validated hex colour. */
export function readableInk(hex) {
  const h =
    hex.length === 4
      ? hex
          .slice(1)
          .split("")
          .map((c) => c + c)
          .join("")
      : hex.slice(1);
  const [r, g, b] = [0, 2, 4].map((i) => parseInt(h.slice(i, i + 2), 16) / 255);
  const lin = (c) => (c <= 0.04045 ? c / 12.92 : ((c + 0.055) / 1.055) ** 2.4);
  return 0.2126 * lin(r) + 0.7152 * lin(g) + 0.0722 * lin(b) > 0.36 ? "#14201c" : "#f2f5f4";
}

export function convActivity(c) {
  return [c.last_accessed_at, c.updated_at, c.created_at].reduce((a, b) => (b && b > a ? b : a), "");
}

export const NO_AVATAR_ICON = "👤"; // character lists
export const CHAT_AVATAR_ICON = "📜"; // active conversation header
export const HOME_AVATAR_HTML = '<img src="/static/favicon.svg" alt="">'; // header with no chat open

// *icon* is plain text: shown when there is no image, or when it fails to load.
/** An avatar <img>, or its fallback icon without *src*. A *deferred* image holds its URL in data-src until its owner loads
 *  it. */
export function avatarCell(src, { icon = NO_AVATAR_ICON, attrs = "", deferred = false } = {}) {
  if (!src) return esc(icon);
  return `<img ${deferred ? "data-src" : "src"}="${src}"${attrs ? ` ${attrs}` : ""} data-fallback="${escAttr(icon)}">`;
}

// An <img data-fallback> that fails to load is replaced by its fallback text.
// Error events do not bubble, so this listens in the capture phase.
export function initImageFallbacks() {
  document.addEventListener(
    "error",
    (e) => {
      const img = e.target;
      if (img instanceof HTMLImageElement && img.dataset.fallback !== undefined && img.parentElement)
        img.parentElement.textContent = img.dataset.fallback;
    },
    true,
  );
}

export function convUrl(...parts) {
  return `/conversations/${parts.join("/")}`;
}

export function formatRelativeDate(iso) {
  if (!iso) return "";
  const date = new Date(iso);
  const now = new Date();
  const diffMs = now - date;
  const diffMins = Math.round(diffMs / 60000);
  const diffHours = Math.round(diffMs / 3600000);
  const diffDays = Math.round(diffMs / 86400000);
  if (diffMins < 1) return "just now";
  if (diffMins < 60) return `${diffMins}m ago`;
  if (diffHours < 24) return `${diffHours}h ago`;
  if (diffDays < 7) return `${diffDays}d ago`;
  return date.toLocaleDateString();
}

function _sentenceDiffTokens(text) {
  const units = sentenceStream(text).map((unit) => unit.text);
  return units.length ? units : [text];
}

// What Format Consistency adds or strips: single emphasis markers (it leaves **bold** and __bold__ alone) and quote
// marks. A curly apostrophe inside a word ("it’s") is a letter, not a quote.
const DIFF_EMPHASIS_RE = /(?<![*_])[*_](?![*_])/g;
const DIFF_QUOTE_RE = /["＂″“”‘«»‹›「」『』„‚‟❝❞〝〞]|(?<![\p{L}\p{N}])’|’(?![\p{L}\p{N}])/gu;
// Removing a clause's emphasis closes it with a period: "*She waits* He sighs." -> "She waits. He sighs."
const DIFF_CLOSING_PERIOD_RE = /(?<=[\p{L}\p{N}])\.(?=[ \t]|$)/gmu;

/** Compare text by its words, so a markup-only change diffs as unchanged. Line breaks still count. */
function _markupBlindKey(text) {
  const key = text
    .replace(DIFF_EMPHASIS_RE, "")
    .replace(DIFF_QUOTE_RE, "")
    .replace(DIFF_CLOSING_PERIOD_RE, "")
    .replace(/[^\S\r\n]+/g, " ")
    .replace(/^ | $/gm, "");
  // A unit that is nothing but markup keeps its text: "" must not match every other markup-only unit.
  return key || text;
}

const _exactKey = (text) => text;

function _lcs(a, b, keyOf) {
  const m = a.length,
    n = b.length;
  const ka = a.map(keyOf),
    kb = b.map(keyOf);
  const band = Math.max(2, Math.ceil(Math.max(m, n) * 0.4));
  const dp = Array.from({ length: m + 1 }, () => new Int32Array(n + 1));
  for (let i = 1; i <= m; i++) {
    for (let j = 1; j <= n; j++) {
      dp[i][j] =
        ka[i - 1] === kb[j - 1] && Math.abs(i - j) <= band
          ? dp[i - 1][j - 1] + 1
          : Math.max(dp[i - 1][j], dp[i][j - 1]);
    }
  }
  const ops = [];
  let i = m,
    j = n;
  while (i > 0 || j > 0) {
    if (i > 0 && j > 0 && ka[i - 1] === kb[j - 1] && Math.abs(i - j) <= band) {
      // The new text, so an unchanged sentence shows its current markup.
      ops.push({ type: "equal", text: b[j - 1] });
      i--;
      j--;
    } else if (j > 0 && (i === 0 || dp[i][j - 1] >= dp[i - 1][j])) {
      ops.push({ type: "insert", text: b[j - 1] });
      j--;
    } else {
      ops.push({ type: "delete", text: a[i - 1] });
      i--;
    }
  }
  return ops.reverse();
}

/** Mark a replaced run as unchanged when only its markup differs; markup can move sentence boundaries. */
function _equateMarkupOnlyRuns(ops) {
  const out = [];
  for (let i = 0; i < ops.length; i++) {
    const op = ops[i],
      next = ops[i + 1];
    const paired = next && op.type !== "equal" && next.type !== "equal" && op.type !== next.type;
    if (paired && _markupBlindKey(op.text) === _markupBlindKey(next.text)) {
      out.push({ type: "equal", text: op.type === "insert" ? op.text : next.text });
      i++;
    } else {
      out.push(op);
    }
  }
  return out;
}

function _mergeOps(ops) {
  const result = [];
  for (const op of ops) {
    const last = result[result.length - 1];
    if (last && last.type === op.type) last.text += op.text;
    else result.push({ ...op });
  }
  return result;
}

export function sentenceTail(text, n = 3, dropFragment = false) {
  if (!Number.isFinite(n) || n <= 0) return "";
  const units = sentenceStream(text);
  const sentenceIndices = units.flatMap((unit, index) => (unit.kind === "sentence" ? [index] : []));
  let end = units.length;
  const lastSentence = sentenceIndices.at(-1);
  if (dropFragment && lastSentence != null) {
    const closedByLineBreak = units.slice(lastSentence + 1).some((unit) => unit.kind === "linebreak");
    if (!closedByLineBreak && !endsWithSentenceTerminator(units[lastSentence].text)) {
      sentenceIndices.pop();
      end = lastSentence;
    }
  }
  const start = sentenceIndices.slice(-Math.floor(n))[0];
  if (start == null) return "";
  return units
    .slice(start, end)
    .map((unit) => unit.text)
    .join("")
    .trim();
}

/**
 * Diff two texts sentence by sentence. *ignoreMarkup* treats a sentence whose emphasis or quote marks alone changed as
 * unchanged, shown with its new markup: the Editor diff wants that, a card comparison does not.
 */
export function sentenceDiff(oldText, newText, { ignoreMarkup = false } = {}) {
  if (!oldText || !newText) return [{ type: "equal", text: newText || "" }];
  const keyOf = ignoreMarkup ? _markupBlindKey : _exactKey;
  const ops = _mergeOps(_lcs(_sentenceDiffTokens(oldText), _sentenceDiffTokens(newText), keyOf));
  return ignoreMarkup ? _mergeOps(_equateMarkupOnlyRuns(ops)) : ops;
}

// A quote stays on its line, so one stray mark cannot flip the pairing of every quote after it, and a straight quote
// right after a digit is an inch mark (5'4"), not an opener.
const INLINE_QUOTE_RE =
  /(?<!\d)"[^"\n]+"|“[^”\n]+”|‘[^’\n]+’|«[^»\n]+»|‹[^›\n]+›|「[^」\n]+」|『[^』\n]+』|„[^“\n]+“|‚[^‘\n]+‘/g;

// Protect tags from the inline formatting passes; their attributes are not prose.
const TAG_SLOT_OPEN = "\uFFFC";
const TAG_SLOT_CLOSE = "\uFFFD";
const TAG_SLOT_RE = /\uFFFC(\d+)\uFFFD/g;
const CODE_SLOT_OPEN = "\uFFF9";
const CODE_SLOT_CLOSE = "\uFFFB";
const CODE_SLOT_RE = /\uFFF9(\d+)\uFFFB/g;
const SLOT_CHARS_RE = /[\uFFF9\uFFFB\uFFFC\uFFFD]/g;

/** Remove marker characters supplied by model text. */
function _stripSlots(text) {
  return text.replace(SLOT_CHARS_RE, "");
}

function _protectTags(text) {
  const tags = [];
  const body = text.replace(/<[^>]*>/g, (tag) => `${TAG_SLOT_OPEN}${tags.push(tag) - 1}${TAG_SLOT_CLOSE}`);
  return { body, tags };
}

function _restoreTags(html, tags) {
  return tags.length ? html.replace(TAG_SLOT_RE, (slot, i) => tags[i] ?? slot) : html;
}

/** Protect and escape inline code before applying prose formatting. */
function _protectInlineCode(text) {
  const codes = [];
  const body = text.replace(
    /`([^`]+)`/g,
    (_, code) =>
      `${CODE_SLOT_OPEN}${codes.push(`<code class="inline-code">${esc(code)}</code>`) - 1}${CODE_SLOT_CLOSE}`,
  );
  return { body, codes };
}

function _restoreInlineCode(html, codes) {
  return codes.length ? html.replace(CODE_SLOT_RE, (slot, i) => codes[i] ?? slot) : html;
}

// Showdown's inline link, as SillyTavern renders it: `[text](url "title")`, with `<url>` also accepted. Tags match
// first so a link spelled inside an attribute stays put. Cards hide model-only notes as `[](#'note')`, which is an
// anchor with no text, so the reader never sees it.
const INLINE_LINK_RE =
  /(<[^>]*>)|(?<![!\\])\[((?:\[[^\]]*]|[^[\]])*)][ \t]*\([ \t]?(?:<([^>]*)>|<?(\S+?(?:\(\S*?\)\S*?)?)>?)(?:[ \t]*(["'])([^"]*?)\5)?[ \t]?\)/g;
const EMPTY_LINK_URL_RE = /\(<?\s*>? ?(['"].*['"])?\)$/m;

function _formatLinks(text) {
  return text.replace(INLINE_LINK_RE, (match, tag, label, bracketUrl, url, _quote, title) => {
    if (tag) return tag;
    // Showdown reads `('note')` as an empty url, not as the url `'note'`.
    const href = EMPTY_LINK_URL_RE.test(match) ? "" : (bracketUrl ?? url);
    const titleAttr = title ? ` title="${escAttr(title)}"` : "";
    return `<a href="${escAttr(href)}"${titleAttr}>${label}</a>`;
  });
}

// A run of three or more asterisks closed by a run of the same length (`***x***`, `****x****`). Pairing them first keeps
// the `**` and `*` passes from splitting the runs into tags that cross each other.
const LONG_EMPHASIS_RE = /(?<!\*)(\*{3,})(?!\*)(.+?)(?<!\*)\1(?!\*)/g;

function _longEmphasis(_, run, content) {
  const inner = run.length % 2 ? `<em>${content}</em>` : content;
  return `<strong>${inner}</strong>`;
}

function _applyInlineFormatting(protectedText) {
  let out = protectedText.replace(LONG_EMPHASIS_RE, _longEmphasis);
  out = out.replace(/\*\*(.+?)\*\*/g, "<strong>$1</strong>");
  out = out.replace(/\*([^*]+?)\*/g, "<em>$1</em>");
  return out.replace(INLINE_QUOTE_RE, '<span class="quoted">$&</span>');
}

/** Emphasis and quotes only -- the pass the diff renderer shares with prose. */
function _formatSpan(text) {
  const { body, tags } = _protectTags(_stripSlots(text));
  return _restoreTags(_applyInlineFormatting(body), tags);
}

/** Apply inline code, links, emphasis, quotes and ATX headings. */
function _formatInline(text) {
  const { body: prose, codes } = _protectInlineCode(_stripSlots(text));
  const { body, tags } = _protectTags(_formatLinks(prose));
  let out = _applyInlineFormatting(body);
  out = out.replace(
    /^(#{1,6}) (.+)$/gm,
    (_, hashes, content) => `<strong class="md-h${hashes.length}">${content}</strong>`,
  );
  return _restoreInlineCode(_restoreTags(out, tags), codes);
}

/** Format an editor diff; the result still requires the message HTML pipeline. */
export function formatProseWithDiff(ops) {
  let html = "";
  for (let i = 0; i < ops.length; i++) {
    const op = ops[i];
    if (op.type === "equal") {
      html += _formatSpan(op.text);
    } else if (op.type === "delete") {
      const next = ops[i + 1];
      if (next?.type === "insert") {
        html += `<span class="diff-deleted">${_formatSpan(op.text)}</span>`;
        html += `<span class="diff-change">${_formatSpan(next.text)}</span>`;
        i++; // consume the paired insert
      } else {
        html += `<span class="diff-deleted">${_formatSpan(op.text)}</span>`;
      }
    } else if (op.type === "insert") {
      html += `<span class="diff-change">${_formatSpan(op.text)}</span>`;
    }
  }
  return html;
}

const IMG_LINK_RE = /^!\[([^\]]*)\]\((https?:\/\/[^\s)]+)\)$/i;

function renderImageEmbed(url, alt) {
  const safeUrl = escAttr(url);
  const safeAlt = escAttr(alt || "");
  return (
    `<details class="msg-image-embed">` +
    `<summary><span class="reasoning-summary-arrow">${CHEVRON_RIGHT_ICON}</span>` +
    `<span class="msg-image-label">🖼️ Image</span></summary>` +
    `<a class="msg-image-link" href="${safeUrl}" target="_blank" rel="noopener">` +
    `<img class="msg-image" src="${safeUrl}" alt="${safeAlt}" loading="lazy">` +
    `</a>` +
    `</details>`
  );
}

// Split out fenced code, style and textarea blocks and image embeds before formatting prose. An open fence runs to the
// end so its contents remain escaped code; a textarea's body is raw text the browser shows verbatim, so markdown in it
// would surface as literal tags.
const PROSE_PART_RE =
  /(```[\w]*\n?[\s\S]*?```|```[\w]*\n?[\s\S]*$|<style\b[^>]*>[\s\S]*?<\/style\s*>|<textarea\b[^>]*>[\s\S]*?<\/textarea\s*>|!\[[^\]]*\]\(https?:\/\/[^\s)]+\))/gi;
const STYLE_BLOCK_RE = /^<style\b[^>]*>([\s\S]*?)<\/style\s*>$/i;
const TEXTAREA_BLOCK_RE = /^<textarea\b[^>]*>[\s\S]*?<\/textarea\s*>$/i;
const CLOSED_FENCE_RE = /^```(\w*)(\n)?([\s\S]*?)```$/;
const OPEN_FENCE_RE = /^```(\w*)(\n)?([\s\S]*)$/;

/** Format message text for the browser-side sanitise/layout pipeline. */
export function formatProse(text) {
  if (!text) return "";
  const parts = text.split(PROSE_PART_RE);
  return parts
    .map((part, i) => {
      const imgMatch = part.match(IMG_LINK_RE);
      if (imgMatch) {
        return renderImageEmbed(imgMatch[2], imgMatch[1]);
      }
      const styleMatch = part.match(STYLE_BLOCK_RE);
      if (styleMatch) {
        // Preserve CSS as encoded text until message_html.js can scope it.
        return `<custom-style>${encodeURIComponent(styleMatch[1])}</custom-style>`;
      }
      if (TEXTAREA_BLOCK_RE.test(part)) return part; // DOMPurify still sanitises it
      const codeMatch = part.match(CLOSED_FENCE_RE) || part.match(OPEN_FENCE_RE);
      if (codeMatch) {
        const hasNewline = !!codeMatch[2];
        const lang = hasNewline ? codeMatch[1] : "";
        const code = esc(hasNewline ? codeMatch[3] : codeMatch[1] + codeMatch[3]);
        const langAttr = lang ? ` class="language-${escAttr(lang)}"` : "";
        // The sanitiser strips data attributes; message_html.js rebuilds the bar.
        return `<div class="code-block"><pre><code${langAttr}>${code}</code></pre></div>`;
      }
      let prose = part;
      if (i > 0) prose = prose.replace(/^\n/, ""); // after a code block
      if (i < parts.length - 1) prose = prose.replace(/\n$/, ""); // before a code block
      return _formatInline(prose);
    })
    .join("");
}

export function placeholderNames() {
  let userName = S.settings?.user_name || "User";
  const personaId = effectivePersonaId();
  if (personaId) {
    const persona = S.personas.find((p) => p.id === personaId);
    if (persona?.name) {
      userName = persona.name;
    }
  }
  const conv = S.conversations?.find((c) => c.id === S.activeConvId);
  const charName = conv?.kind === "group" ? conv.title || "" : conv?.character_name || "";
  const cast = S.groupCast?.members?.map((member) => member.display_name).join(", ") || "";
  return [userName, charName, cast];
}

export function resolvePlaceholders(text) {
  return replacePlaceholders(text, ...placeholderNames());
}

export function effectivePersonaId() {
  const conv = S.conversations?.find((c) => c.id === S.activeConvId);
  if (conv?.persona_lock_id) return conv.persona_lock_id;
  if (conv?.kind === "group") return S.activePersonaId || null;
  const card = conv?.character_card_id ? charactersView().find((c) => c.id === conv.character_card_id) : null;
  return card?.persona_lock_id || S.activePersonaId || null;
}

export function formatBytes(bytes) {
  if (bytes === 0) return "0 B";
  const k = 1024;
  const sizes = ["B", "KB", "MB", "GB"];
  const i = Math.floor(Math.log(bytes) / Math.log(k));
  return `${parseFloat((bytes / k ** i).toFixed(1))} ${sizes[i]}`;
}

export function downloadBlob(filename, source) {
  const isBlob = source instanceof Blob;
  const href = isBlob ? URL.createObjectURL(source) : source;
  const a = document.createElement("a");
  a.href = href;
  a.download = filename;
  document.body.appendChild(a);
  a.click();
  document.body.removeChild(a);
  if (isBlob) setTimeout(() => URL.revokeObjectURL(href), 0);
}
