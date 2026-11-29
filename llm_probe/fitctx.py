"""A clean server and num_ctx "auto" (Ollama).

Clean server: another model on the same server shares the GPU memory and the compute, so it distorts the measurement,
whether it computes or only sits in memory. Before a run the loaded models are read (/api/ps); others are unloaded
(keep_alive 0), the run stops, or it is only noted (BenchSettings.other_models). Ollama unloads a model only once its
requests are done, so a model that keeps computing for someone else is never interrupted: if it is still loaded after
UNLOAD_WAIT seconds, the run gives way (ServerNotClean) and is stored as aborted. During the run Watch reads /api/ps
every WATCH_INTERVAL seconds and records every other model that appears (the run is marked "disturbed", or stopped).

num_ctx "auto": the model is loaded with growing context lengths (doubling from FIT_START, so no load asks for much
more than twice what fits), then the step between the last fit and the first miss is halved down to STEP. A load fits
when /api/ps reports the whole model in VRAM (Ollama reserves the KV cache when it loads the model). The largest fit is
rounded down with a margin (MARGIN, to whole STEPs) unless it is the model's maximum: the first long prompt may need a
little more memory than the empty load.
"""
from __future__ import annotations

import asyncio
import time
from datetime import datetime
from typing import Callable

import httpx

from .client import _get_json, _headers, find_loaded, openwebui_ollama_model, unload_model
from .config import Endpoint

UNLOAD_WAIT = 60.0  # seconds a model gets to leave the GPU after keep_alive 0
POLL = 2.0
WATCH_INTERVAL = 30.0
FIT_START, FIT_MIN, STEP, MARGIN = 8192, 2048, 1024, 0.98
FIT_CAP = 262144  # upper end when the model does not declare its maximum
LOAD_TIMEOUT = 600.0  # one load of a big model from a slow disk


class ServerNotClean(RuntimeError):
    """Another model is (still) loaded on the server: the run gives way and is stored as aborted."""


Log = Callable[[str], None]


async def _ps(client: httpx.AsyncClient, ep: Endpoint) -> dict | None:
    """/api/ps of the server, None if it cannot be seen (Open WebUI without an admin key)."""
    try:
        return await _get_json(client, ep, f"{ep.native_base}/api/ps")
    except httpx.HTTPStatusError as e:
        if e.response.status_code in (401, 403, 404):
            return None
        raise


async def _digest(client: httpx.AsyncClient, ep: Endpoint, model: str) -> str:
    """Open WebUI names models its own way: the loaded one is found by digest."""
    return (await openwebui_ollama_model(client, ep, model)).get("digest", "") if ep.kind == "openwebui" else ""


def _others(ps: dict, model: str, digest: str = "") -> list[str]:
    mine = find_loaded(ps, model, digest) if model else None
    return [m.get("name") or m.get("model") or "?" for m in ps.get("models", []) if m is not mine]


async def wait_gone(ep: Endpoint, names: list[str], timeout: float = UNLOAD_WAIT) -> list[str]:
    """Wait until none of `names` is loaded any more; returns those still loaded after `timeout` seconds."""
    left = list(names)
    end = time.monotonic() + timeout
    async with httpx.AsyncClient(timeout=10.0) as client:
        while left:
            ps = await _ps(client, ep)
            if ps is None:
                return []  # cannot be seen: nothing to wait for
            loaded = {m.get("name") for m in ps.get("models", [])} | {m.get("model") for m in ps.get("models", [])}
            left = [n for n in left if n in loaded]
            if not left or time.monotonic() >= end:
                break
            await asyncio.sleep(POLL)
    return left


async def unload(ep: Endpoint, names: list[str]) -> None:
    """keep_alive 0 for each model; a model that is busy answers late, so the request is not waited for long."""
    for name in names:
        try:
            await unload_model(ep, name, timeout=10.0)
        except httpx.HTTPError:
            pass  # (wait_gone tells whether it left)


async def clean_start(ep: Endpoint, model: str, mode: str, log: Log) -> dict:
    """The check before a run. Returns what is stored with the run ({"checked", "others", "action", "seconds"});
    raises ServerNotClean when the run has to give way."""
    async with httpx.AsyncClient(timeout=10.0) as client:
        ps = await _ps(client, ep)
        if ps is None:
            log("[yellow]Clean server: the loaded models are not visible (Open WebUI needs an admin API key) - not checked.[/]")
            return {"checked": False}
        others = _others(ps, model, await _digest(client, ep, model))
    if not others:
        log(f"[green]Clean server: no other model loaded on {ep.name}.[/]")
        return {"checked": True, "others": []}
    names = ", ".join(others)
    if mode == "note":
        log(f"[yellow]Clean server: also loaded on {ep.name}: {names} - noted (they share the GPU and may slow this test down).[/]")
        return {"checked": True, "others": others, "action": "noted"}
    if mode == "stop":
        raise ServerNotClean(f"also loaded on {ep.name}: {names} (setting: abort when another model is loaded)")
    log(f"Clean server: loaded on {ep.name}: {names} - unloading ...")
    t = time.monotonic()
    await unload(ep, others)
    left = await wait_gone(ep, others)
    if left:
        raise ServerNotClean(f"{', '.join(left)} still loaded after {UNLOAD_WAIT:.0f} s (it is probably computing a request "
                             "for someone else) - not unloaded")
    secs = round(time.monotonic() - t)
    log(f"[green]Clean server: {names} unloaded after {secs} s.[/]")
    return {"checked": True, "others": others, "action": "unloaded", "seconds": secs}


async def _model_max(client: httpx.AsyncClient, ep: Endpoint, model: str) -> int | None:
    try:
        show = await _get_json(client, ep, f"{ep.native_base}/api/show", {"model": model})
    except (httpx.HTTPError, ValueError):
        return None
    return next((v for k, v in (show.get("model_info") or {}).items() if k.endswith(".context_length") and isinstance(v, int)), None)


async def _probe(client: httpx.AsyncClient, ep: Endpoint, model: str, n: int) -> dict:
    """Load the model with num_ctx n and read where it went: {"n", "context" (what the server loaded), "gpu" (share in
    VRAM, 0..1), "fits"} or {"n", "fits": False, "error"}."""
    try:
        r = await client.post(f"{ep.native_base}/api/generate", headers=_headers(ep), timeout=LOAD_TIMEOUT,
                              json={"model": model, "keep_alive": "10m", "options": {"num_ctx": n}})
        if r.status_code >= 400:
            return {"n": n, "fits": False, "error": f"HTTP {r.status_code}: {r.text[:120]}"}
        ps = await _ps(client, ep) or {}
    except httpx.HTTPError as e:
        return {"n": n, "fits": False, "error": f"{type(e).__name__}: {e}"[:160]}
    m = find_loaded(ps, model)
    if not m or not m.get("size"):
        return {"n": n, "fits": False, "error": "not loaded"}
    share = min(1.0, (m.get("size_vram") or 0) / m["size"])
    ctx = m.get("context_length") or n
    return {"n": n, "context": ctx, "gpu": round(share, 3), "fits": share >= 0.999}


def _step_text(p: dict) -> str:
    if p.get("error"):
        return f"{p['n']} failed"
    loaded = f" (loaded {p['context']})" if p.get("context") and p["context"] != p["n"] else ""
    return f"{p['n']}{loaded} GPU {p['gpu'] * 100:.0f} %"


async def fit_context(ep: Endpoint, model: str, log: Log) -> dict:
    """num_ctx "auto": the largest context with which the model is fully in VRAM. Returns {"value" (None = none fits),
    "largest", "model_max", "steps": [probe, ...], "seconds", "note"}. The model stays loaded (with the last probe)."""
    t = time.monotonic()
    steps: list[dict] = []
    async with httpx.AsyncClient() as client:
        top = await _model_max(client, ep, model)
        cap = top or FIT_CAP

        async def fits(n: int) -> tuple[bool, int]:
            p = await _probe(client, ep, model, n)
            steps.append(p)
            log(f"num_ctx auto: {_step_text(p)}")
            return p["fits"], min(p.get("context") or n, n)

        lo = hi = None
        n = min(FIT_START, cap)
        ok, got = await fits(n)
        if ok:
            lo = got
        elif n > FIT_MIN:
            hi = n
            ok, got = await fits(FIT_MIN)
            lo = got if ok else None
        result = {"model_max": top, "steps": steps}
        if lo is None:
            return result | {"value": None, "largest": None, "seconds": round(time.monotonic() - t),
                             "note": f"the model is not fully on the GPU even with num_ctx {FIT_MIN}"}
        while hi is None:  # grow: double until a load does not fit (or the model's maximum is reached)
            nxt = min(lo * 2, cap)
            if nxt <= lo:
                break
            ok, got = await fits(nxt)
            if ok and got > lo:
                lo = got
            elif ok:  # the server loaded less than asked (its own cap): that is the end
                break
            else:
                hi = nxt
        while hi is not None and hi - lo > STEP:  # halve the step between the last fit and the first miss
            mid = (lo + hi) // 2 // STEP * STEP
            if mid <= lo:
                break
            ok, got = await fits(mid)
            if ok:
                lo = max(lo, got)
            else:
                hi = mid
    at_max = hi is None
    value = lo if at_max else max(FIT_MIN, int(lo * MARGIN) // STEP * STEP)
    note = ("the model's maximum fits" if at_max and top and lo >= top else
            "largest fully on the GPU" + ("" if at_max else f": {lo}; rounded down with a margin"))
    return result | {"value": value, "largest": lo, "seconds": round(time.monotonic() - t), "note": note}


class Watch:
    """During a run: every other model that appears on the server, with the time it was first and last seen."""

    def __init__(self, ep: Endpoint, model: str, log: Log, interval: float = WATCH_INTERVAL) -> None:
        self.ep, self.model, self.log, self.interval = ep, model, log, interval
        self.seen: dict[str, list[str]] = {}  # model -> [first seen, last seen] (HH:MM:SS)
        self.blind = False

    async def run(self) -> None:
        async with httpx.AsyncClient(timeout=10.0) as client:
            digest = await _digest(client, self.ep, self.model)
            while True:
                await asyncio.sleep(self.interval)
                try:
                    ps = await _ps(client, self.ep)
                except (httpx.HTTPError, ValueError):
                    continue  # a short hiccup of the server: the next look counts
                if ps is None:
                    self.blind = True
                    return
                now = datetime.now().strftime("%H:%M:%S")
                for name in _others(ps, self.model, digest):
                    if name not in self.seen:
                        self.seen[name] = [now, now]
                        self.log(f"[yellow]Clean server: {name} appeared on {self.ep.name} at {now[:5]} (someone else's request).[/]")
                    else:
                        self.seen[name][1] = now

    def intervals(self) -> list[dict]:
        return [{"model": m, "from": a, "to": b} for m, (a, b) in self.seen.items()]


def disturbed_text(items: list[dict]) -> str:
    """'qwen3-vl:8b 02:14-02:19, ...' of a run's settings["disturbances"]."""
    return ", ".join(f"{d['model']} {d['from'][:5]}" + (f"-{d['to'][:5]}" if d["to"][:5] != d["from"][:5] else "") for d in items)
