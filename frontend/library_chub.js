// Chub answers its API to browsers and blocks server-side clients, so search and card detail run here.

const API = "https://api.chub.ai";
const AVATARS = "https://avatars.charhub.io/avatars";
const PAGE_SIZE = 24;
// The search API serves at most 100k results and returns empty pages past them, whatever the sort or query.
const MAX_RESULTS = 100_000;
const PAGE_COUNT_TTL_MS = 5 * 60_000;
const PAGE_COUNT_LIMIT = 256;
const pageCounts = new Map();

const BLOCKED =
  "Chub blocked this connection. It refuses some regions, VPNs and automated-looking traffic; open chub.ai to see its message.";

async function chubJson(url, what) {
  let r;
  try {
    r = await fetch(url, { headers: { Accept: "application/json" } });
  } catch {
    throw new Error(`${what}: couldn't reach Chub`);
  }
  if (r.status === 403) throw new Error(BLOCKED);
  if (!r.ok) throw new Error(`${what}: Chub answered ${r.status}`);
  const payload = await r.json().catch(() => null);
  if (!payload || typeof payload !== "object") throw new Error(`${what}: Chub sent an unexpected response`);
  return payload;
}

const count = (v) => (typeof v === "number" && Number.isFinite(v) ? Math.trunc(v) : null);
const maxPage = (total) => Math.max(1, Math.floor(Math.min(total, MAX_RESULTS) / PAGE_SIZE));

function rememberPages(q, pages) {
  pageCounts.delete(q);
  pageCounts.set(q, { pages, expires: Date.now() + PAGE_COUNT_TTL_MS });
  while (pageCounts.size > PAGE_COUNT_LIMIT) pageCounts.delete(pageCounts.keys().next().value);
}

function knownPages(q) {
  const hit = pageCounts.get(q);
  if (!hit) return null;
  if (hit.expires <= Date.now()) {
    pageCounts.delete(q);
    return null;
  }
  return hit.pages;
}

function result(n) {
  const fullPath = n.fullPath || n.full_path || "";
  const topics = Array.isArray(n.topics) ? n.topics : Array.isArray(n.tags) ? n.tags : [];
  const rated = count(n.ratingCount);
  const rating = !n.ratings_disabled && rated && typeof n.rating === "number" ? n.rating : null;
  const creator = fullPath.includes("/") ? fullPath.split("/", 1)[0].trim() || null : null;
  return {
    name: n.name || "",
    tagline: n.tagline || (n.description || "").slice(0, 140),
    avatar_url: n.avatar_url || n.max_res_url || (fullPath ? `${AVATARS}/${fullPath}/avatar.webp` : null),
    full_path: fullPath,
    topics,
    date_updated: n.lastActivityAt || n.last_activity_at || n.createdAt || n.created_at || "",
    creator,
    rating,
    rating_count: rating != null ? rated : null,
    // `starCount` is Chub's download count: it is what sort=download_count orders by.
    downloads: count(n.starCount),
    favorites: count(n.n_favorites),
    chats: count(n.nChats),
    tokens: count(n.nTokens),
  };
}

async function searchPage(q, page) {
  const params = new URLSearchParams({
    search: q,
    page: String(Math.max(1, page)),
    sort: "download_count",
    first: String(PAGE_SIZE),
    nsfw: "true",
    nsfl: "true",
    asc: "false",
    venus: "true",
  });
  const payload = await chubJson(`${API}/search?${params}`, "Chub search failed");
  const body = Array.isArray(payload.nodes) ? payload : payload.data || {};
  const nodes = Array.isArray(body.nodes) ? body.nodes : [];
  const total = count(body.count) ?? 0;
  if ("count" in body) rememberPages(q, maxPage(total));
  return { results: nodes.map(result), has_more: nodes.length >= PAGE_SIZE, total };
}

export async function chubBrowse(q, page) {
  const { results, has_more } = await searchPage(q, page);
  return { results, has_more };
}

/** A random page; a filtered query that overshoots retries within the count its response reports. */
export async function chubRandomize(q) {
  const pick = (pages) => 1 + Math.floor(Math.random() * pages);
  let data = await searchPage(q, pick(knownPages(q) || maxPage(MAX_RESULTS)));
  if (!data.results.length && data.total) data = await searchPage(q, pick(maxPage(data.total)));
  // Randomized results are one batch; "Load More" would switch back to ranked order.
  return { results: data.results, has_more: false };
}

/** The card's detail node, which carries its expression pack and the definition Chub serves when it hosts no PNG. */
export async function chubDetail(fullPath) {
  const path = fullPath.split("/").map(encodeURIComponent).join("/");
  const payload = await chubJson(`${API}/api/characters/${path}?full=true`, "Chub card lookup failed");
  return payload.node && typeof payload.node === "object" ? payload.node : null;
}
