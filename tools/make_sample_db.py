#!/usr/bin/env python3
"""Build results.db.sample (the example database of the repository) from real runs.

    .venv/bin/python tools/make_sample_db.py OUT SOURCE.db:ID[,ID...] [OTHER.db:ID ...] [--mask WORD ...]

Takes the named runs (with their results and resource samples) from one or more databases, numbers them 1, 2, 3 ... in
the order given and makes them fit to publish:

* endpoint names become "my-server" (Ollama, Open WebUI, OpenAI-compatible) or "my-vllm" (vLLM), the base URLs
  http://my-server:<port> - so the screenshot tool and the GUI tests find the endpoint they configure;
* notes are emptied; file paths in the stored placement (a model file on a Windows server: D:\\...\\blobs\\sha256-...)
  keep only their file name;
* --price sets the price of runs that stored none (the endpoint had no price when they ran);
* every text of the runs (settings, gpu_info, responses, errors, extra) is searched for the words given with --mask
  (host names, user names, IP addresses ...) and for IPv4 addresses; one hit stops the tool (nothing is written).

At the end it prints every distinct short text of the settings, to read through before the file is committed. The
sources are opened read-only.
"""

from __future__ import annotations

import argparse
import json
import re
import sqlite3
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

IPV4 = re.compile(r"\b(?:\d{1,3}\.){3}\d{1,3}\b")
PATHLIKE = re.compile(r"^(?:[A-Za-z]:\\|/)\S*[\\/]([^\\/]+)$")
VERSIONISH = re.compile(r"^\d+(\.\d+){3}$")  # not an address: e.g. a four-part version number


def _clean(x):
    """Settings with paths cut to their file name."""
    if isinstance(x, dict):
        return {k: _clean(v) for k, v in x.items()}
    if isinstance(x, list):
        return [_clean(v) for v in x]
    if isinstance(x, str) and (m := PATHLIKE.match(x)):
        return m.group(1)
    return x


def _strings(x):
    if isinstance(x, dict):
        for v in x.values():
            yield from _strings(v)
    elif isinstance(x, list):
        for v in x:
            yield from _strings(v)
    elif isinstance(x, str):
        yield x


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    ap.add_argument("out", type=Path)
    ap.add_argument("sources", nargs="+", metavar="DB:IDS")
    ap.add_argument("--mask", action="append", default=[], help="a word that must not appear anywhere (repeatable)")
    ap.add_argument("--price", metavar="IN,OUT,CURRENCY", help="the price per 1M tokens for runs that stored none (e.g. 0.15,0.6,EUR: "
                    "the cost of the electricity of the same server)")
    args = ap.parse_args()
    if args.out.exists():
        print(f"{args.out} exists - remove it first"); return 2

    from llm_probe import storage  # the schema of the current version
    out = sqlite3.connect(args.out)
    out.executescript(storage.SCHEMA)
    run_cols = [r[1] for r in out.execute("PRAGMA table_info(runs)")]
    res_cols = [r[1] for r in out.execute("PRAGMA table_info(results)") if r[1] != "id"]
    smp_cols = [r[1] for r in out.execute("PRAGMA table_info(samples)") if r[1] != "id"]
    masks = [m.lower() for m in args.mask if m]
    problems: list[str] = []

    def check(where: str, text: str | None) -> None:
        if not text:
            return
        low = text.lower()
        problems.extend(f"{where}: contains '{m}'" for m in masks if m in low)
        problems.extend(f"{where}: IP address {ip}" for ip in IPV4.findall(text) if not VERSIONISH.match(ip) and ip != "0.0.0.0")

    new_id = 0
    for spec in args.sources:
        path, _, ids = spec.rpartition(":")
        src = sqlite3.connect(f"file:{path}?mode=ro", uri=True)
        src.row_factory = sqlite3.Row
        for old_id in (int(x) for x in ids.split(",")):
            run = src.execute("SELECT * FROM runs WHERE id = ?", (old_id,)).fetchone()
            if run is None:
                print(f"{path}: run {old_id} does not exist"); return 2
            new_id += 1
            settings = _clean(json.loads(run["settings"] or "{}"))
            settings.pop("last_seen", None)
            if args.price and not settings.get("price"):
                p_in, p_out, cur = args.price.split(",")
                settings["price"] = {"in": float(p_in), "out": float(p_out), "currency": cur}
            port = (re.search(r":(\d+)", (run["base_url"] or "").split("//")[-1]) or [None, "11434"])[1]
            vals = dict(run) | {"id": new_id, "endpoint": "my-vllm" if run["kind"] == "vllm" else "my-server",
                                "base_url": f"http://my-server:{port}", "note": "", "settings": json.dumps(settings)}
            out.execute(f"INSERT INTO runs ({','.join(run_cols)}) VALUES ({','.join('?' * len(run_cols))})",
                        [vals.get(c) for c in run_cols])
            check(f"run {new_id} settings", vals["settings"])
            check(f"run {new_id} gpu_info", run["gpu_info"])
            check(f"run {new_id} model", run["model"])
            for r in src.execute("SELECT * FROM results WHERE run_id = ? ORDER BY id", (old_id,)):
                row = dict(r) | {"run_id": new_id}
                for c in ("text", "error", "extra", "tool_calls"):
                    check(f"run {new_id} result {r['id']} {c}", row.get(c))
                out.execute(f"INSERT INTO results ({','.join(res_cols)}) VALUES ({','.join('?' * len(res_cols))})",
                            [row.get(c) for c in res_cols])
            for r in src.execute("SELECT * FROM samples WHERE run_id = ? ORDER BY t", (old_id,)):
                row = dict(r) | {"run_id": new_id}
                out.execute(f"INSERT INTO samples ({','.join(smp_cols)}) VALUES ({','.join('?' * len(smp_cols))})",
                            [row.get(c) for c in smp_cols])
            print(f"#{new_id} <- {Path(path).name}:{old_id}  {run['model']}  ({run['status']})")
        src.close()
    if problems:
        out.close(); args.out.unlink()
        print("NOT written - private words found:"); print("\n".join(problems[:40]))
        return 1
    out.commit()
    out.execute("VACUUM")
    shown = sorted({s for (st,) in out.execute("SELECT settings FROM runs") for s in _strings(json.loads(st))
                    if 2 < len(s) < 160 and not re.fullmatch(r"[0-9a-f]{16,}|sha256-[0-9a-f]+|[\w.:-]+_(en|de|pl)", s)})
    out.close()
    print(f"\nwritten {args.out} ({args.out.stat().st_size / 1e6:.1f} MB). The short texts of the settings, to read through:")
    for s in shown:
        print("  " + s)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
