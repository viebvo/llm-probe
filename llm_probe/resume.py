"""Resume an aborted run: run what is missing and add it to the same run.

A long test is sometimes stopped (by hand, a server restart, a power cut). Resuming continues THAT run instead of starting
over: the run's own stored settings are used (so nothing can be set differently by mistake), and only what is missing
runs - every (prompt, repetition) of the single requests without a stored result, the load levels without results, the
rest of the context sweep, the steps of a long session after the last stored one, and the capability probe if it never
finished. Nothing stored is deleted or repeated: a failed request counts as done (repeating it would count it twice).

Before anything runs, what can be checked without loading the model is checked here (plan()): the run can be resumed,
the endpoint still points at the same server, the prompts still have the same wording. After the warmup the runner checks
what only a loaded model shows (bench.BenchmarkRunner._resume_check): the same weights (digest; quantization and size for
runs that did not store a digest), the same context, the same placement (GPU / CPU). A refused or failed attempt leaves
the run exactly as it was.

Every part of a resumed run is kept in settings["segments"] (start, end, status, what the part saw), so the runtime is the
sum of the parts, and the interface says that a run was resumed: performance figures then come from several sessions.
"""

from __future__ import annotations

import json
import sqlite3
from dataclasses import fields, replace

from .config import BenchSettings, Config, Endpoint
from .deviation import TASKS
from .prompts import Prompt, all_prompts, prompt_hash, sweep_sizes

RESUMABLE = ("aborted", "interrupted", "failed")


class ResumeRefused(RuntimeError):
    """The run cannot be resumed as it is (another model, context or placement): it stays as it was."""


def bench_settings(stored: dict) -> BenchSettings:
    """The scalar settings a run was made with (unknown keys of older or newer versions ignored)."""
    names = {f.name for f in fields(BenchSettings)}
    s = BenchSettings(**{k: v for k, v in stored.items() if k in names})
    # a resumed run is ONE run: the batch lists were already turned into these scalars when it started
    s = replace(s, max_tokens_values=[], temperature_values=[], thinking_values=[], num_ctx_values=[], request_timeout_values=[],
                num_ctx_auto=False)  # (auto: the run goes on with the num_ctx found then, see endpoint_for)
    if stored.get("thinking_note"):  # the model has no reasoning: it was tested without the setting
        s = replace(s, thinking="")
    return s


def _sweep_history(rows: list[sqlite3.Row], p: Prompt, word: str) -> dict[int, dict[int, float | None]]:
    """{size: {rep: score, or None if the response is not testable}} of the stored sweep responses (as _sweep counts them)."""
    from .storage import row_extra
    out: dict[int, dict[int, float | None]] = {}
    for r in rows:
        ex = row_extra(r)
        size = ex.get("size")
        if not isinstance(size, int):
            continue
        score = None
        if r["ok"] and r["cut"] not in ("tokens", "time") and ex.get("expected"):
            c = p.evaluate(r["text"] or "", None, ex["expected"], ex.get("escape", "") or word)
            score = c.score if c else None
        out.setdefault(size, {})[r["rep"]] = score
    return out


def _sweep_done(history: dict[int, dict[int, float | None]], sizes: list[int], reps: int) -> bool:
    """The stored sweep is complete: every size has all repetitions, or it had stopped after failed sizes (the same rule as
    bench._sweep: a size fails below SWEEP_PASS, not testable sizes neither pass nor fail)."""
    from .prompts import SWEEP_PASS, SWEEP_STOP_AFTER
    failed = 0
    for i, size in enumerate(sizes):
        got = history.get(size, {})
        if len(got) < reps:
            return False
        scores = [x for x in got.values() if x is not None]
        if not scores:
            continue
        failed = 0 if sum(scores) / len(scores) >= SWEEP_PASS - 1e-9 else failed + 1
        if failed >= SWEEP_STOP_AFTER and i + 1 < len(sizes):
            return True
    return True


def missing(db: sqlite3.Connection, run: sqlite3.Row) -> dict:
    """What the run still lacks, from its stored settings and results:

    single: {prompt id: [missing reps]} · load: [concurrency levels without results] · sweep: {prompt id: history} of the
    sweeps that are not complete · sessions: {prompt id: [stored steps]} of the sessions to continue · probe: the
    capability probe has no report · prompts: the prompts to load (still the same wording) · changed: prompt ids whose
    wording changed or that no longer exist (they cannot be completed) · requests: an upper bound of the requests."""
    settings = json.loads(run["settings"] or "{}")
    ids = [x for x in settings.get("prompts") or [] if isinstance(x, str)]
    hashes = settings.get("prompt_hashes") or {}
    catalog = {p.id: p for p in all_prompts()}
    skipped = set((settings.get("capabilities") or {}).get("skipped") or {})  # the model could not do them: not missing
    changed = [pid for pid in ids if pid not in catalog or (pid in hashes and prompt_hash(catalog[pid]) != hashes[pid])]
    prompts = [catalog[pid] for pid in ids if pid not in changed and pid not in skipped]
    reps = int(settings.get("repetitions") or 1)
    word = settings.get("code_word") or ""
    rid = run["id"]
    have: dict[str, set[int]] = {}
    for r in db.execute("SELECT prompt_id, rep FROM results WHERE run_id = ? AND phase = 'single'", (rid,)):
        have.setdefault(r["prompt_id"], set()).add(r["rep"])
    adaptive = settings.get("adaptive") or {}
    single: dict[str, list[int]] = {}
    if settings.get("run_single", True):
        for p in prompts:
            if p.session or p.adaptive == "sweep":
                continue
            want = range(int((adaptive.get(p.id) or {}).get("reps", reps)))
            if gap := [n for n in want if n not in have.get(p.id, set())]:
                single[p.id] = gap
    load: list[int] = []
    if settings.get("run_concurrency", True) and any(not p.session and not p.adaptive for p in prompts):
        levels = {r[0] for r in db.execute("SELECT DISTINCT concurrency FROM results WHERE run_id = ? AND phase = 'load'", (rid,))}
        load = [c for c in settings.get("concurrency_levels") or [] if c not in levels]
    sweep: dict[str, dict] = {}
    eff = ((settings.get("context") or {}).get("effective") or {}).get("tokens")
    if settings.get("run_single", True):
        for p in (p for p in prompts if p.adaptive == "sweep"):
            rows = db.execute("SELECT rep, ok, cut, text, extra FROM results WHERE run_id = ? AND phase = 'sweep' AND prompt_id = ?",
                              (rid, p.id)).fetchall()
            hist = _sweep_history(rows, p, word)
            if not rows or not _sweep_done(hist, sweep_sizes(eff), reps):
                sweep[p.id] = hist
    sessions: dict[str, list] = {}
    for p in (p for p in prompts if p.session):
        rows = db.execute("SELECT rep, ok, text FROM results WHERE run_id = ? AND phase = 'session' AND prompt_id = ? ORDER BY rep",
                          (rid, p.id)).fetchall()
        steps = len(TASKS[p.session["task"]].steps)
        # a session goes on after its last stored step if that one was answered; one that stopped on an error is finished
        if not rows or (rows[-1]["ok"] and rows[-1]["rep"] < steps and [r["rep"] for r in rows] == list(range(1, len(rows) + 1))):
            sessions[p.id] = [(r["rep"], r["text"]) for r in rows]
    probe = not settings.get("report")
    requests = (sum(len(v) for v in single.values()) + sum(c * int(settings.get("requests_per_level") or 1) for c in load)
                + sum(len(TASKS[catalog[pid].session["task"]].steps) - len(st) for pid, st in sessions.items()))
    return {"single": single, "load": load, "sweep": sweep, "sessions": sessions, "probe": probe, "changed": changed,
            "prompts": prompts, "requests": requests, "settings": settings}


def endpoint_for(cfg: Config, run: sqlite3.Row, settings: dict) -> tuple[Endpoint | None, str]:
    """The endpoint to resume on (num_ctx as the run had it) and why not ('' = fine)."""
    ep = cfg.endpoint(run["endpoint"])
    if ep is None:
        return None, f"the endpoint '{run['endpoint']}' no longer exists"
    if ep.base_url.rstrip("/") != (run["base_url"] or "").rstrip("/"):
        return None, f"the endpoint '{run['endpoint']}' now points to another server ({ep.base_url}, the run used {run['base_url']})"
    num_ctx = (settings.get("context") or {}).get("num_ctx")
    return replace(ep, num_ctx=num_ctx if isinstance(num_ctx, int) and num_ctx > 0 else None), ""


def plan(db: sqlite3.Connection, run_id: int, cfg: Config) -> dict:
    """What resuming the run would do, and whether it may: {ok, blockers, warnings, todo (readable lines), requests}."""
    run = db.execute("SELECT * FROM runs WHERE id = ?", (run_id,)).fetchone()
    if run is None:
        return {"ok": False, "blockers": [f"run #{run_id} does not exist"], "warnings": [], "todo": [], "requests": 0}
    blockers, warnings = [], []
    if run["status"] not in RESUMABLE:
        blockers.append("only an aborted, interrupted or failed run can be resumed" if run["status"] != "running"
                        else "the run is still running")
    m = missing(db, run)
    settings = m["settings"]
    if run["status"] == "failed" and settings.get("error", "").startswith("the endpoint refused a setting"):
        blockers.append("the endpoint refused a setting of this run - resuming would fail the same way")
    if not settings.get("context"):
        blockers.append("the run stopped before the model was loaded - there is nothing to continue; start a new test")
    ep, why = endpoint_for(cfg, run, settings)
    if why:
        blockers.append(why)
    if m["changed"]:
        warnings.append(f"{len(m['changed'])} prompt(s) changed their wording since the run or no longer exist and are left out: "
                        + ", ".join(m["changed"][:8]) + (" ..." if len(m["changed"]) > 8 else ""))
    if not (settings.get("context") or {}).get("digest") and run["kind"] in ("ollama", "openwebui"):
        warnings.append("the run has no model digest (made by an older version): only quantization and size are compared, "
                        "so a model pulled again under the same name would not be noticed")
    todo = []
    if m["single"]:
        todo.append(f"single requests: {sum(len(v) for v in m['single'].values())} missing ({len(m['single'])} prompt(s))")
    if m["load"]:
        todo.append("load levels: " + ", ".join(str(c) for c in m["load"]))
    if m["sweep"]:
        todo.append("context sweep: the rest of it")
    if m["sessions"]:
        todo.append(f"long sessions: {len(m['sessions'])} to continue")
    if m["probe"] and not blockers:
        todo.append("capability check")
    if not todo and not blockers:
        blockers.append("nothing is missing - the run only lacks results that failed (they are not repeated)")
    return {"ok": not blockers, "blockers": blockers, "warnings": warnings, "todo": todo, "requests": m["requests"],
            "endpoint": run["endpoint"], "model": run["model"], "status": run["status"]}


def runner(db: sqlite3.Connection, run_id: int, cfg: Config, emit):
    """A BatchRunner with the one BenchmarkRunner that resumes the run (ValueError: it may not be resumed)."""
    from .bench import BatchRunner, BenchmarkRunner
    p = plan(db, run_id, cfg)
    if not p["ok"]:
        raise ValueError("; ".join(p["blockers"]))
    run = db.execute("SELECT * FROM runs WHERE id = ?", (run_id,)).fetchone()
    m = missing(db, run)
    ep, _ = endpoint_for(cfg, run, m["settings"])
    info = {"run_id": run_id, "settings": m["settings"], "raw_settings": run["settings"], "started": run["started"], "finished": run["finished"],
            "status": run["status"], "note": run["note"], "gpu_info": run["gpu_info"], **{k: m[k] for k in ("single", "load", "sweep", "sessions", "probe")}}
    batch = BatchRunner(ep, [], [], bench_settings(m["settings"]), emit)
    one = BenchmarkRunner(ep, run["model"], m["prompts"], bench_settings(m["settings"]), batch._emit, capabilities=m["probe"],
                          note=run["note"] or "", resume=info)
    one.cache_bust = bool(m["settings"].get("cache_bust"))
    batch.models, batch.runners, batch.total_steps = [run["model"]], [one], one.total_steps
    return batch, p
