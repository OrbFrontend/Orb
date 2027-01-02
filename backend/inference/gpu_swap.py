"""Keep a local LLM server and ComfyUI from holding VRAM at the same time."""

from __future__ import annotations

import asyncio
import contextlib
import hashlib
import json
import logging
import re
import time
from collections.abc import AsyncIterator, Awaitable, Callable, Mapping
from dataclasses import dataclass, field
from typing import Any, Literal
from urllib.parse import quote

import httpx

logger = logging.getLogger(__name__)

_ServerKind = Literal[
    "llama_router", "llama_single", "llama_swap", "ollama", "tabby", "ooba", "koboldcpp", "needs_admin", "other"
]
UNLOADABLE: frozenset[_ServerKind] = frozenset({"llama_router", "llama_swap", "ollama", "tabby", "ooba"})
SLOTTED: frozenset[_ServerKind] = frozenset({"llama_router", "llama_swap"})
RELOADED: frozenset[_ServerKind] = frozenset({"tabby", "ooba"})
Owner = Literal["llm", "comfy"]
Notify = Callable[[str], Awaitable[None] | None]
Stop = Callable[[], Awaitable[object]]

_PROBE_TIMEOUT = 3.0
POLL_INTERVAL = 0.1
UNLOAD_CAP = 30.0
SWAP_UNLOAD_TIMEOUT = 120.0
SETTLE_CAP = 5.0
SETTLE_RISE = 256 * 1024 * 1024
SETTLE_AGREE = 64 * 1024 * 1024
SLOT_TIMEOUT = 120.0
_LOAD_TIMEOUT = 600.0
KIND_TTL = 30.0
_ROUTER_RESIDENT = frozenset({"loaded", "loading"})
_SWAP_LOADED = frozenset({"starting", "ready"})
_TABBY_LOAD_FIELDS = {
    "max_seq_len": "max_seq_len",
    "cache_size": "cache_size",
    "cache_mode": "cache_mode",
    "rope_scale": "rope_scale",
    "rope_alpha": "rope_alpha",
    "chunk_size": "chunk_size",
    "prompt_template": "prompt_template",
    "use_vision": "vision",
}


class GpuSwapError(RuntimeError):
    """A swap step that could not finish; the call it guarded does not run."""


@dataclass(frozen=True)
class LlmTarget:
    root: str
    model: str
    kind: _ServerKind
    headers: Mapping[str, str] = field(default_factory=dict)
    proxy: str | None = None


@dataclass(frozen=True)
class SwapPlan:
    enabled: bool
    llm_targets: tuple[LlmTarget, ...] = ()
    comfy_url: str = ""
    comfy_key: str = ""
    wait_cap: float = 180.0
    slot_restore: bool = False
    comfy_host: str = ""  # llama-swap root that runs ComfyUI; "" when ComfyUI is separate
    comfy_model: str = ""  # its model ID there

    def hosts_comfy(self, root: str) -> bool:
        return bool(self.comfy_host) and root == self.comfy_host

    def target_for(self, root: str) -> LlmTarget | None:
        root = root.rstrip("/")
        return next((t for t in self.llm_targets if t.root == root), None)

    def identity(self) -> tuple:
        return (tuple((t.root, t.model, t.kind) for t in self.llm_targets), self.comfy_url, self.comfy_host, self.comfy_model)


DISABLED = SwapPlan(enabled=False)


def _client(headers: Mapping[str, str] | None, proxy: str | None, timeout: float = _PROBE_TIMEOUT) -> httpx.AsyncClient:
    return httpx.AsyncClient(timeout=timeout, proxy=proxy or None, headers=dict(headers or {}))


def _json(resp: httpx.Response) -> Any:
    try:
        return resp.json()
    except ValueError:
        return None


_kinds: dict[str, tuple[float, _ServerKind]] = {}


def _forget(root: str) -> None:
    _kinds.pop(root.rstrip("/"), None)


async def _get(client: httpx.AsyncClient, url: str) -> httpx.Response | None:
    try:
        return await client.get(url)
    except httpx.HTTPError:
        return None


def _ok_json(resp: httpx.Response | None) -> Any:
    return _json(resp) if resp is not None and resp.status_code < 400 else None


async def _detect(client: httpx.AsyncClient, root: str) -> tuple[bool, _ServerKind]:
    """``(answered, kind)``; tabbyAPI and text-generation-webui keep load and unload behind an admin key."""
    answered = False
    resp = await _get(client, f"{root}/props")
    if resp is not None:
        answered = True
        data = _ok_json(resp)
        if isinstance(data, dict) and data.get("role") == "router":
            return True, "llama_router"
        if "llama.cpp" in resp.headers.get("server", ""):
            return True, "llama_single"
    resp = await _get(client, f"{root}/running")
    answered = answered or resp is not None
    data = _ok_json(resp)
    if isinstance(data, dict) and isinstance(data.get("running"), list):
        return True, "llama_swap"
    if resp is not None and resp.status_code in (401, 403):  # llama-swap's apiKeys gate every route
        data = _json(resp)
        if isinstance(data, dict) and data.get("src") == "llama-swap":
            return True, "needs_admin"
    resp = await _get(client, f"{root}/api/version")
    answered = answered or resp is not None
    data = _ok_json(resp)
    if isinstance(data, dict) and "version" in data:
        # KoboldCpp answers Ollama's version route with the same body, and its Ollama unload is a real generation.
        resp = await _get(client, f"{root}/")
        if resp is not None and resp.status_code < 400 and resp.text.startswith("Ollama is running"):
            return True, "ollama"
        data = _ok_json(await _get(client, f"{root}/api/extra/version"))
        if isinstance(data, dict) and data.get("result") == "KoboldCpp":
            return True, "koboldcpp"
    resp = await _get(client, f"{root}/.well-known/serviceinfo")
    answered = answered or resp is not None
    data = _ok_json(resp)
    software = data.get("software") if isinstance(data, dict) else None
    if isinstance(software, dict) and software.get("name") == "TabbyAPI":
        data = _ok_json(await _get(client, f"{root}/v1/auth/permission"))
        return True, "tabby" if isinstance(data, dict) and data.get("permission") == "admin" else "needs_admin"
    resp = await _get(client, f"{root}/v1/internal/model/info")
    answered = answered or resp is not None
    data = _ok_json(resp)
    if isinstance(data, dict) and {"model_name", "loader"} <= data.keys():
        resp = await _get(client, f"{root}/v1/internal/model/list")
        return True, "ooba" if resp is not None and resp.status_code < 400 else "needs_admin"
    return answered, "other"


async def probe(
    root: str, headers: Mapping[str, str] | None = None, proxy: str | None = None, *, fresh: bool = False
) -> _ServerKind:
    """What kind of server answers at *root* (the base URL without ``/v1``); never loads a model.

    A kind is cached per root for :data:`KIND_TTL` seconds once a server answered, so a server restarted in another mode is
    noticed; a failed residency read forgets it sooner. A root nothing answers at is ``other`` and stays uncached.
    """
    root = root.rstrip("/")
    cached = _kinds.get(root)
    if not fresh and cached is not None and time.monotonic() - cached[0] < KIND_TTL:
        return cached[1]
    async with _client(headers, proxy) as client:
        answered, kind = await _detect(client, root)
    if answered:
        _kinds[root] = (time.monotonic(), kind)
    return kind


def _ollama_name(model: str) -> str:
    return model if ":" in model else f"{model}:latest"


async def _router_entries(client: httpx.AsyncClient, root: str) -> list[tuple[set[str], str, str]]:
    """``(names, id, status)`` per router listing entry, matched by id or alias, never by position."""
    resp = await client.get(f"{root}/models")
    resp.raise_for_status()
    data = _json(resp)
    entries: list[tuple[set[str], str, str]] = []
    for item in data.get("data", []) if isinstance(data, dict) else []:
        if not isinstance(item, dict) or not isinstance(item.get("id"), str):
            continue
        aliases = item.get("aliases")
        names = {item["id"], *(a for a in aliases if isinstance(a, str))} if isinstance(aliases, list) else {item["id"]}
        status = item.get("status")
        value = status.get("value") if isinstance(status, dict) else status
        entries.append((names, item["id"], value if isinstance(value, str) else ""))
    return entries


async def _ollama_resident(client: httpx.AsyncClient, root: str) -> set[str]:
    resp = await client.get(f"{root}/api/ps")
    resp.raise_for_status()
    data = _json(resp)
    names: set[str] = set()
    for item in data.get("models", []) if isinstance(data, dict) else []:
        if isinstance(item, dict):
            names.update(v for v in (item.get("name"), item.get("model")) if isinstance(v, str))
    return names


async def _swap_running(client: httpx.AsyncClient, root: str) -> dict[str, str]:
    """Real model ID -> state for each local process llama-swap has not stopped (``starting``, ``ready``, ``stopping``)."""
    resp = await client.get(f"{root}/running")
    resp.raise_for_status()
    data = _json(resp)
    running: dict[str, str] = {}
    for item in data.get("running", []) if isinstance(data, dict) else []:
        if isinstance(item, dict) and isinstance(item.get("model"), str):
            state = item.get("state")
            running[item["model"]] = state if isinstance(state, str) else ""
    return running


async def _swap_ids(client: httpx.AsyncClient, root: str) -> dict[str, str]:
    """Each listed llama-swap model ID and alias -> the real ID it runs as."""
    resp = await client.get(f"{root}/v1/models")
    resp.raise_for_status()
    data = _json(resp)
    ids: dict[str, str] = {}
    for item in data.get("data", []) if isinstance(data, dict) else []:
        if not isinstance(item, dict) or not isinstance(item.get("id"), str):
            continue
        meta = item.get("meta")
        swap = meta.get("llamaswap") if isinstance(meta, dict) else None
        swap = swap if isinstance(swap, dict) else {}
        real = swap.get("modelID")  # set on alias records when llama-swap lists aliases as models
        real = real if isinstance(real, str) else item["id"]
        ids[item["id"]] = real
        aliases = swap.get("aliases")
        for alias in aliases if isinstance(aliases, list) else []:
            if isinstance(alias, str):
                ids[alias] = real
    return ids


_unlisted: set[tuple[str, str]] = set()


async def _swap_state(client: httpx.AsyncClient, root: str, model: str) -> tuple[str | None, bool]:
    """``(real ID, loaded)`` for *model* by ID or alias; the ID is None for a name ``/v1/models`` doesn't list (variants,
    selectors), which reads as not loaded."""
    running = await _swap_running(client, root)
    real = model if model in running else (await _swap_ids(client, root)).get(model)
    if real is None and (root, model) not in _unlisted:
        _unlisted.add((root, model))
        logger.info("gpu swap: llama-swap at %s does not list %s; it reads as unloaded and keeps no chat cache", root, model)
    return real, real is not None and running.get(real) in _SWAP_LOADED


async def _held(client: httpx.AsyncClient, target: LlmTarget) -> dict[str, Any]:
    """The one model a tabbyAPI or text-generation-webui server holds: its card or info, empty when none is loaded."""
    path = "/v1/model" if target.kind == "tabby" else "/v1/internal/model/info"
    resp = await client.get(f"{target.root}{path}")
    if target.kind == "tabby" and resp.status_code == 503:
        return {}
    resp.raise_for_status()
    data = _json(resp)
    name = data.get("id" if target.kind == "tabby" else "model_name") if isinstance(data, dict) else None
    return data if isinstance(data, dict) and isinstance(name, str) and name not in ("", "None") else {}


async def _resident(client: httpx.AsyncClient, target: LlmTarget) -> set[str]:
    if target.kind == "llama_router":
        return {mid for _, mid, status in await _router_entries(client, target.root) if status in _ROUTER_RESIDENT}
    if target.kind == "ollama":
        return await _ollama_resident(client, target.root)
    if target.kind == "llama_swap":  # ``stopping`` still holds VRAM
        return set(await _swap_running(client, target.root))
    if target.kind in RELOADED:
        held = await _held(client, target)
        return {held["id" if target.kind == "tabby" else "model_name"]} if held else set()
    raise GpuSwapError(f"{target.root} cannot unload models")


async def _loaded_models(target: LlmTarget) -> set[str]:
    """Models the server holds in memory (``loading`` counts; a router's ``sleeping`` does not)."""
    async with _client(target.headers, target.proxy) as client:
        try:
            return await _resident(client, target)
        except httpx.HTTPError:
            _forget(target.root)
            raise


async def _model_loaded(target: LlmTarget, model: str) -> bool:
    """Whether *model* is resident on *target*'s server; a one-model server answers with whatever it holds."""
    async with _client(target.headers, target.proxy) as client:
        try:
            if target.kind in RELOADED:
                return bool(await _held(client, target))
            if target.kind == "llama_router":
                entries = await _router_entries(client, target.root)
                return any(model in names and status in _ROUTER_RESIDENT for names, _, status in entries)
            if target.kind == "llama_swap":
                return (await _swap_state(client, target.root, model))[1]
            return _ollama_name(model) in await _resident(client, target)
        except httpx.HTTPError:
            _forget(target.root)
            raise


async def unload(target: LlmTarget, model: str) -> None:
    """Unload *model* and return once the server no longer lists it as resident."""
    # llama-swap answers once the process has stopped: up to its unloadTimeout, which Docker setups raise to 30 s.
    timeout = SWAP_UNLOAD_TIMEOUT if target.kind == "llama_swap" else _PROBE_TIMEOUT
    async with _client(target.headers, target.proxy, timeout) as client:
        if target.kind == "llama_router":
            resp = await client.post(f"{target.root}/models/unload", json={"model": model})
        elif target.kind == "llama_swap":
            resp = await client.post(f"{target.root}/api/models/unload/{quote(model, safe='')}")
            if resp.status_code == 404:
                raise GpuSwapError(f"llama-swap at {target.root} could not unload {model}; upgrade llama-swap")
        elif target.kind == "ollama":
            resp = await client.post(f"{target.root}/api/generate", json={"model": model, "keep_alive": 0})
        elif target.kind in RELOADED:
            path = "/v1/model/unload" if target.kind == "tabby" else "/v1/internal/model/unload"
            (await client.post(f"{target.root}{path}")).raise_for_status()
            return
        else:
            raise GpuSwapError(f"{target.root} cannot unload models")
        resp.raise_for_status()
        deadline = time.monotonic() + UNLOAD_CAP
        while model in await _resident(client, target):
            if time.monotonic() >= deadline:
                raise GpuSwapError(f"{model} was still loaded on {target.root} after {UNLOAD_CAP:.0f}s")
            await asyncio.sleep(POLL_INTERVAL)


def _slot_filename(model: str, slot: int) -> str:
    """One fixed file per model and slot, so the files on the server's tmpfs never outgrow slots x models."""
    safe = re.sub(r"[^A-Za-z0-9._-]+", "_", model).strip("._")[:48]
    return f"orb-{safe}-{hashlib.sha256(model.encode()).hexdigest()[:8]}-{slot}.bin"


def _slot_base(target: LlmTarget, model: str) -> str:
    """Where *model*'s slot routes live: the router itself, or the one llama-server llama-swap runs it in."""
    return f"{target.root}/upstream/{quote(model, safe='')}" if target.kind == "llama_swap" else target.root


async def _save_slots(target: LlmTarget, model: str) -> tuple[int, ...]:
    """Save every slot of a loaded model to the server's ``--slot-save-path``; the slots that saved.

    The bodies name the model for a router; the single llama-server behind llama-swap ignores it.
    """
    saved: list[int] = []
    async with _client(target.headers, target.proxy, SLOT_TIMEOUT) as client:
        if target.kind == "llama_swap" and (await _swap_running(client, target.root)).get(model) != "ready":
            return ()  # any /upstream request starts a stopped model
        base = _slot_base(target, model)
        resp = await client.get(f"{base}/slots", params={"model": model, "autoload": "false"})
        resp.raise_for_status()
        data = _json(resp)
        ids = (
            [item["id"] for item in data if isinstance(item, dict) and isinstance(item.get("id"), int)]
            if isinstance(data, list)
            else []
        )
        for slot in ids:
            resp = await client.post(
                f"{base}/slots/{slot}",
                params={"action": "save"},
                json={"model": model, "filename": _slot_filename(model, slot)},
            )
            if resp.status_code >= 400:
                logger.info(
                    "gpu swap: slot %d of %s did not save (HTTP %d): %s", slot, model, resp.status_code, resp.text[:200]
                )
                continue
            saved.append(slot)
    return tuple(saved)


async def _restore_slots(target: LlmTarget, model: str, slots: tuple[int, ...]) -> None:
    """Restore saved slots; the first restore loads the model. A slot that fails just prefills on its next call."""
    # Under llama-swap the first restore cold-starts the process, as long as llama-swap's own health timeout allows.
    timeout = _LOAD_TIMEOUT if target.kind == "llama_swap" else SLOT_TIMEOUT
    async with _client(target.headers, target.proxy, timeout) as client:
        base = _slot_base(target, model)
        for slot in slots:
            resp = await client.post(
                f"{base}/slots/{slot}",
                params={"action": "restore"},
                json={"model": model, "filename": _slot_filename(model, slot)},
            )
            if resp.status_code >= 400:
                logger.info(
                    "gpu swap: slot %d of %s did not restore (HTTP %d): %s", slot, model, resp.status_code, resp.text[:200]
                )


async def reload_spec(target: LlmTarget) -> dict[str, Any]:
    """The load request that brings back what a tabbyAPI or text-generation-webui server holds now; empty when it holds none.

    tabbyAPI reports the settings it loaded with. text-generation-webui reports only the model, loader and LoRAs, so the
    reload takes the rest from the model's saved settings on that server.
    """
    async with _client(target.headers, target.proxy) as client:
        held = await _held(client, target)
    if not held:
        return {}
    if target.kind == "ooba":
        spec: dict[str, Any] = {"model_name": held["model_name"]}
        if isinstance(held.get("loader"), str):
            spec["args"] = {"loader": held["loader"]}
        loras = held.get("lora_names")
        if isinstance(loras, list) and loras:
            spec["lora_names"] = [name for name in loras if isinstance(name, str)]
        return spec
    params = held.get("parameters")
    if not isinstance(params, dict):
        params = {}
    spec = {
        "model_name": held["id"],
        **{dst: params[src] for src, dst in _TABBY_LOAD_FIELDS.items() if params.get(src) is not None},
    }
    draft = params.get("draft")
    if isinstance(draft, dict) and isinstance(draft.get("id"), str):
        spec["draft_model"] = {"draft_model_name": draft["id"]}
    return spec


async def reload(target: LlmTarget, spec: Mapping[str, Any]) -> None:
    """Load *spec* back on *target* and return once the server holds a model."""
    async with _client(target.headers, target.proxy, _LOAD_TIMEOUT) as client:
        if target.kind == "tabby":
            async with client.stream("POST", f"{target.root}/v1/model/load", json=dict(spec)) as resp:
                if resp.status_code >= 400:
                    await resp.aread()
                    resp.raise_for_status()
                async for line in resp.aiter_lines():
                    event = _sse_json(line)
                    error = event.get("error") if isinstance(event, dict) else None
                    if isinstance(error, dict):
                        raise GpuSwapError(str(error.get("message") or error))
        else:
            body = {key: value for key, value in spec.items() if key != "lora_names"}
            (await client.post(f"{target.root}/v1/internal/model/load", json=body)).raise_for_status()
            if spec.get("lora_names"):
                resp = await client.post(f"{target.root}/v1/internal/lora/load", json={"lora_names": spec["lora_names"]})
                resp.raise_for_status()
        if not await _held(client, target):
            raise GpuSwapError(f"{spec['model_name']} did not load on {target.root}")


def _sse_json(line: str) -> Any:
    if not line.startswith("data:"):
        return None
    try:
        return json.loads(line[5:])
    except ValueError:
        return None


async def _vram_free(client: httpx.AsyncClient, url: str) -> int | None:
    resp = await client.get(f"{url}/system_stats")
    resp.raise_for_status()
    data = _json(resp)
    devices = data.get("devices") if isinstance(data, dict) else None
    first = devices[0] if isinstance(devices, list) and devices and isinstance(devices[0], dict) else {}
    value = first.get("vram_free")
    return value if isinstance(value, int) and not isinstance(value, bool) else None


async def _comfy_free(url: str, api_key: str = "", *, queue_cap: float = 180.0) -> None:
    """Ask ComfyUI to drop its models and wait until the VRAM is back.

    ``/free`` has no acknowledgement, so the wait reads ``vram_free``: it must rise past the pre-``/free`` baseline and then hold
    still. The rise bound is capped; a ComfyUI that already held nothing logs and moves on.
    """
    url = url.rstrip("/")
    headers = {"Authorization": f"Bearer {api_key}"} if api_key else {}
    async with _client(headers, None) as client:
        try:
            baseline = await _vram_free(client, url)
            resp = await client.post(f"{url}/free", json={"unload_models": True, "free_memory": True})
            resp.raise_for_status()
        except httpx.ConnectError:
            logger.info("gpu swap: ComfyUI at %s is not running; nothing to free", url)
            return
        deadline = time.monotonic() + queue_cap
        while True:
            resp = await client.get(f"{url}/queue")
            resp.raise_for_status()
            queue = _json(resp)
            if not (isinstance(queue, dict) and queue.get("queue_running")):
                break
            if time.monotonic() >= deadline:
                raise GpuSwapError(f"ComfyUI was still rendering after {queue_cap:.0f}s; the LLM was not reloaded")
            await asyncio.sleep(POLL_INTERVAL)
        if baseline is None:
            return
        deadline = time.monotonic() + SETTLE_CAP
        previous: int | None = None
        while time.monotonic() < deadline:
            await asyncio.sleep(POLL_INTERVAL)
            current = await _vram_free(client, url)
            if current is None:
                return
            if current - baseline >= SETTLE_RISE and previous is not None and abs(current - previous) <= SETTLE_AGREE:
                return
            previous = current
        logger.info("gpu swap: ComfyUI VRAM did not settle within %.0fs of /free; continuing", SETTLE_CAP)


class _Arbiter:
    """Who holds the GPU, and how many calls on each side are using it.

    ``owner`` is the last confirmed side, or None when residency needs reconciling. A ComfyUI handoff invalidates it before
    any I/O: unloading or starting ComfyUI can change residency even if the handoff fails or is cancelled.

    Counters change synchronously, so a lease released by a cancelled task still lands. Waiters watch ``_changed``, which is
    swapped for a fresh event on every change.
    """

    def __init__(self) -> None:
        self.owner: Owner | None = None
        self.llm_inflight = 0
        self.comfy_inflight = 0
        self.holds = 0
        self.switching = False
        # The switch to an LLM under way, referenced here until it is done, as the call that began it may be gone.
        self.claim: asyncio.Future[None] | None = None
        self.plan_identity: tuple | None = None
        self.saved: dict[tuple[str, str], tuple[int, ...]] = {}
        self.swap_ids: dict[tuple[str, str], str] = {}
        self.reloads: dict[str, Mapping[str, Any]] = {}
        self._changed: asyncio.Event | None = None

    def changed(self) -> None:
        if self._changed is not None:
            self._changed.set()
        self._changed = None

    def holds_up_llm(self) -> str:
        """What an LLM call that has to wait is waiting for."""
        return "the LLM to load" if self.claim is not None else "ComfyUI to finish with the GPU"

    async def wait_until(
        self, ready: Callable[[], bool], cap: float, awaited: Callable[[], str], stop: Stop | None = None
    ) -> bool:
        """Wait for *ready*; False when *stop* fired first, :class:`GpuSwapError` naming what is *awaited* after *cap* seconds."""
        if ready():
            return True
        deadline = time.monotonic() + cap
        stopped = asyncio.ensure_future(stop()) if stop is not None else None
        change: asyncio.Future | None = None
        try:
            while not ready():
                if stopped is not None and stopped.done():
                    return False
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    raise GpuSwapError(f"Timed out waiting for {awaited()} ({cap:.0f}s)")
                if self._changed is None:
                    self._changed = asyncio.Event()
                change = asyncio.ensure_future(self._changed.wait())
                waiting = {change} if stopped is None else {change, stopped}
                await asyncio.wait(waiting, timeout=remaining, return_when=asyncio.FIRST_COMPLETED)
                change.cancel()
            return True
        finally:
            for pending in (change, stopped):
                if pending is not None:
                    pending.cancel()

    def observe(self, plan: SwapPlan) -> None:
        """Forget the owner when the plan turns on or points somewhere new, and saved slots once restoring is off.

        Pending reloads stay: the server holds nothing until one runs.
        """
        identity = plan.identity() if plan.enabled else None
        if identity != self.plan_identity:
            self.plan_identity = identity
            self.owner = None
            self.saved.clear()
            self.swap_ids.clear()
        if not plan.slot_restore:
            self.saved.clear()

    def restoring(self, target: LlmTarget, model: str) -> bool:
        """Whether a call to *model* may have saved slots to restore first."""
        if target.kind == "llama_swap":  # saved under real IDs; until a claim resolves *model*, it may be an alias
            real = self.swap_ids.get((target.root, model))
            if real is None:
                return any(root == target.root for root, _ in self.saved)
            model = real
        return (target.root, model) in self.saved


_arbiter = _Arbiter()
_provider: Callable[[], Awaitable[SwapPlan]] | None = None


def set_plan_provider(provider: Callable[[], Awaitable[SwapPlan]] | None) -> None:
    """Install the callable that answers the current plan; it must be cheap, as every lease asks."""
    global _provider
    _provider = provider


async def current_plan() -> SwapPlan:
    if _provider is None:
        return DISABLED
    plan = await _provider()
    _arbiter.observe(plan)
    return plan


async def _notify(notify: Notify | None, stage: str) -> None:
    if notify is not None:
        maybe = notify(stage)
        if maybe is not None:
            await maybe


async def _unload_all(plan: SwapPlan, notify: Notify | None) -> None:
    """Free the GPU for ComfyUI. A llama-swap that hosts ComfyUI evicts its own models as ComfyUI starts, so on that
    server Orb only saves slots, then starts ComfyUI."""
    for target in {t.root: t for t in plan.llm_targets}.values():
        hosted = plan.hosts_comfy(target.root)
        if hosted and not plan.slot_restore:
            continue
        for model in sorted(await _loaded_models(target) - {plan.comfy_model}):
            if plan.slot_restore and target.kind in SLOTTED:
                await _notify(notify, "saving")
                try:
                    slots = await _save_slots(target, model)
                except httpx.HTTPError as exc:
                    logger.info("gpu swap: could not save the slots of %s (%r); its next call prefills", model, exc)
                    slots = ()
                if slots:
                    _arbiter.saved[(target.root, model)] = slots
            if hosted:
                continue
            if target.kind in RELOADED:
                spec = await reload_spec(target)
                if spec:
                    _arbiter.reloads[target.root] = spec
            await _notify(notify, "unloading")
            logger.info("gpu swap: unloading %s from %s before a ComfyUI render", model, target.root)
            await unload(target, model)
    host = plan.target_for(plan.comfy_host) if plan.comfy_host else None
    if host is not None:
        await _start_comfy(plan, host, notify)


async def _start_comfy(plan: SwapPlan, host: LlmTarget, notify: Notify | None) -> None:
    """Have llama-swap start ComfyUI, evicting whatever its groups say to, so the render's own calls hit a warm server."""
    async with _client(host.headers, host.proxy) as client:
        if (await _swap_running(client, host.root)).get(plan.comfy_model) == "ready":
            return
    await _notify(notify, "starting")
    logger.info("gpu swap: starting ComfyUI (%s) through llama-swap at %s", plan.comfy_model, host.root)
    headers = {"Authorization": f"Bearer {plan.comfy_key}"} if plan.comfy_key else {}
    async with _client(headers, None, _LOAD_TIMEOUT) as client:
        try:
            (await client.get(f"{plan.comfy_url}/system_stats")).raise_for_status()
        except httpx.HTTPError as exc:
            raise GpuSwapError(f"ComfyUI did not start through llama-swap: {exc}") from exc


async def _free_comfy(plan: SwapPlan, target: LlmTarget, model: str) -> None:
    """Free ComfyUI's VRAM before *model* loads, without starting a ComfyUI that llama-swap has stopped."""
    if not plan.comfy_host:
        logger.info("gpu swap: freeing ComfyUI before %s reloads on %s", model, target.root)
        await _comfy_free(plan.comfy_url, plan.comfy_key, queue_cap=plan.wait_cap)
        return
    host = plan.target_for(plan.comfy_host)
    if host is not None and not plan.hosts_comfy(target.root):
        # ComfyUI's /free would start a stopped ComfyUI; llama-swap stops it without starting it.
        logger.info("gpu swap: stopping ComfyUI on %s before %s reloads on %s", host.root, model, target.root)
        await unload(host, plan.comfy_model)
    # The same llama-swap evicts ComfyUI for the model's own request.


async def _claim_state(target: LlmTarget, model: str) -> tuple[str, bool]:
    """``(the ID *model*'s slots are saved under, whether it is loaded)``: llama-swap saves an alias under its real ID."""
    if target.kind != "llama_swap":
        return model, await _model_loaded(target, model)
    async with _client(target.headers, target.proxy) as client:
        try:
            real, loaded = await _swap_state(client, target.root, model)
        except httpx.HTTPError:
            _forget(target.root)
            raise
    _arbiter.swap_ids[(target.root, model)] = real or model
    return real or model, loaded


@contextlib.asynccontextmanager
async def comfy_lease(notify: Notify | None = None) -> AsyncIterator[None]:
    """Hold the GPU for one ComfyUI render, unloading the planned LLMs first.

    Waits for live turns and LLM calls to finish. *notify* hears ``waiting`` before a wait, ``saving`` and ``unloading``
    before each model's slot save (when the plan restores slots) and unload, and ``starting`` before llama-swap starts a
    ComfyUI it hosts.
    """
    plan = await current_plan()
    if not plan.enabled:
        yield
        return
    arb = _arbiter

    def ready() -> bool:
        return not arb.switching and arb.llm_inflight == 0 and arb.holds == 0

    if not ready():
        await _notify(notify, "waiting")
    await arb.wait_until(ready, plan.wait_cap, lambda: "the LLM to finish with the GPU")
    if arb.comfy_inflight == 0:
        arb.switching = True
        arb.owner = None
        try:
            await _unload_all(plan, notify)
            arb.owner = "comfy"
        except httpx.HTTPError as exc:
            raise GpuSwapError(f"Could not unload the LLM before rendering: {exc}") from exc
        finally:
            arb.switching = False
            arb.changed()
    arb.comfy_inflight += 1
    try:
        yield
    finally:
        arb.comfy_inflight -= 1
        arb.changed()


async def _claim_for_llm(plan: SwapPlan, target: LlmTarget, model: str) -> None:
    try:
        model, loaded = await _claim_state(target, model)
    except httpx.HTTPError:
        # The call itself reports an unreachable LLM server better than the swap can; freeing ComfyUI is always safe.
        loaded = False
    if not loaded and _arbiter.owner != "llm":
        await _free_comfy(plan, target, model)
    _arbiter.owner = "llm"
    slots = _arbiter.saved.pop((target.root, model), ())
    if slots and not loaded:
        logger.info("gpu swap: restoring %d slot(s) of %s on %s", len(slots), model, target.root)
        try:
            await _restore_slots(target, model, slots)
        except httpx.HTTPError as exc:
            logger.info("gpu swap: could not restore the slots of %s (%r); the call prefills", model, exc)
    spec = _arbiter.reloads.pop(target.root, None)
    if spec is not None and not loaded:
        logger.info("gpu swap: reloading %s on %s", spec["model_name"], target.root)
        try:
            await reload(target, spec)
        except (httpx.HTTPError, GpuSwapError) as exc:
            _arbiter.reloads[target.root] = spec
            raise GpuSwapError(f"Could not reload {spec['model_name']} on {target.root}: {exc}") from exc


async def _switch_to_llm(plan: SwapPlan, target: LlmTarget, model: str) -> None:
    try:
        await _claim_for_llm(plan, target, model)
    except httpx.HTTPError as exc:
        raise GpuSwapError(f"Could not free ComfyUI before the LLM reloads: {exc}") from exc
    finally:
        _arbiter.switching, _arbiter.claim = False, None
        _arbiter.changed()


def _log_abandoned(claim: asyncio.Future[None]) -> None:
    if not claim.cancelled() and (error := claim.exception()) is not None:
        logger.warning("gpu swap: the claim of a cut call failed: %s", error)


@contextlib.asynccontextmanager
async def llm_lease(root: str, model: str, *, stop: Stop | None = None) -> AsyncIterator[bool]:
    """Hold the GPU for one LLM call to *root*; yields False when *stop* fired while waiting.

    A no-op that yields True unless the plan is on and names *root*. A held lease never waits on another LLM lease, so a call
    made inside one cannot deadlock against a ComfyUI render waiting for both to end.
    """
    plan = await current_plan()
    target = plan.target_for(root) if plan.enabled else None
    if target is None:
        yield True
        return
    arb = _arbiter
    if not await arb.wait_until(lambda: not arb.switching and arb.comfy_inflight == 0, plan.wait_cap, arb.holds_up_llm, stop):
        yield False
        return
    if arb.owner != "llm" or arb.restoring(target, model) or target.root in arb.reloads:
        arb.switching = True
        # Finished even when the call that began it is cut, as a lookup out of time is: half a claim would lose the saved slots
        # and the settings to reload with. The next call waits for it.
        claim = arb.claim = asyncio.ensure_future(_switch_to_llm(plan, target, model))
        try:
            await asyncio.shield(claim)
        except asyncio.CancelledError:
            claim.add_done_callback(_log_abandoned)
            raise
    arb.llm_inflight += 1
    try:
        yield True
    finally:
        arb.llm_inflight -= 1
        arb.changed()


@contextlib.asynccontextmanager
async def turn_hold() -> AsyncIterator[None]:
    """Keep ComfyUI renders waiting for the whole turn, gaps between passes included."""
    plan = await current_plan()
    if not plan.enabled:
        yield
        return
    _arbiter.holds += 1
    try:
        yield
    finally:
        _arbiter.holds -= 1
        _arbiter.changed()
