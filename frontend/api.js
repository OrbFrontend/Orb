import { responseError } from "./errors.js";

// The dataset this page loaded from; a backup restore replaces it, and a write
// carrying the old one is refused with `refresh_required`.
let _epoch = null;
let _onRefreshRequired = () => {};

export function onRefreshRequired(fn) {
  _onRefreshRequired = fn;
}

// A locked server opens its page once per sign-in; this tells it the next open is this tab reloading itself.
export async function reloadPage() {
  await fetch("/api/access/reload", { method: "POST" }).catch(() => {});
  window.location.reload();
}

export async function apiFetch(path, opts = {}) {
  const headers = { ...opts.headers, ...(_epoch && { "X-Orb-Epoch": _epoch }) };
  const response = await fetch(path, { ...opts, headers });
  _epoch ||= response.headers?.get("X-Orb-Epoch") || null;
  if (response.status === 401) _onRefreshRequired();
  if (response.status === 409 && response.clone) {
    const body = await response
      .clone()
      .json()
      .catch(() => null);
    if (body?.detail?.code === "refresh_required") _onRefreshRequired();
  }
  return response;
}

export const api = {
  async _req(path, opts = {}) {
    const r = await apiFetch(`/api${path}`, opts);
    if (!r.ok) throw await responseError(r);
    return r.json();
  },
  get(p) {
    return this._req(p);
  },
  post(p, b, { signal } = {}) {
    return this._req(p, {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify(b),
      signal,
    });
  },
  put(p, b) {
    return this._req(p, { method: "PUT", headers: { "Content-Type": "application/json" }, body: JSON.stringify(b) });
  },
  patch(p, b) {
    return this._req(p, { method: "PATCH", headers: { "Content-Type": "application/json" }, body: JSON.stringify(b) });
  },
  del(p, b) {
    const opts = { method: "DELETE" };
    if (b !== undefined) {
      opts.headers = { "Content-Type": "application/json" };
      opts.body = JSON.stringify(b);
    }
    return this._req(p, opts);
  },
  upload(p, file, fields = {}) {
    const fd = new FormData();
    fd.append("file", file);
    for (const [name, value] of Object.entries(fields)) fd.append(name, value);
    return this._req(p, { method: "POST", body: fd });
  },
};
