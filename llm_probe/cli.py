"""Command line: start the web UI (default), run a test without a browser (--run), edit endpoints (--configure), and the
other measuring and data functions of the web UI (--import, --export, --test-endpoint, --query-reasoning, --model-params)."""

from __future__ import annotations

import argparse
import asyncio
import getpass
import json
import os
import re
import sys
from datetime import datetime
from pathlib import Path
from dataclasses import asdict, replace

from rich.errors import MarkupError
from rich.text import Text

from . import __version__, metrics, storage
from .bench import BatchRunner, clean_comment, result_line
from .client import api_error_hint, list_models
from .config import (DISTURBED, OTHER_MODELS, parse_num_ctx, DEFAULT_PORTS, clean_currency, MAX_BATCH_RUNS, MODEL_PARAM_KEYS, THINKING_MODES, BenchSettings, Config, Endpoint,
                     apply_model_params, batch_plan, clean_model_params, edit_config, effective_thinking, load_config,
                     parse_values, split_values, url_problem, valid_thinking)
from .privacy import mask_export
from .lock import TestLock, holder, holder_text
from .prompts import DEFAULT_SELECTION, LEGACY_NAMES, NO_LANGUAGE, PRESETS, Prompt, all_prompts, preset_selection, selection_facets

ENDPOINT_TYPES = ("ollama", "vllm", "openwebui", "openai")
FACETS = ("lang", "difficulty", "group", "kind")
# exit codes
EXIT_FAILED, EXIT_USAGE, EXIT_BUSY, EXIT_INTERRUPTED = 1, 2, 3, 130


def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(
        prog="llm-probe", description="Benchmark and compare LLM endpoints. Without a mode option the web UI starts.",
        epilog="Passwords and API keys are never taken as arguments (they would show up in the process list): "
               "--set-api-key / --set-ssh-password read the environment variable LLM_PROBE_API_KEY / "
               "LLM_PROBE_SSH_PASSWORD, or ask on the terminal.")
    p.add_argument("--version", action="version", version=f"%(prog)s {__version__}")

    web = p.add_argument_group("web UI (default)")
    web.add_argument("--server", action="store_true",
                     help="start the web UI (the default; kept so old scripts still work - it no longer opens the "
                          "network, use --host 0.0.0.0 for that)")
    web.add_argument("--host", default="127.0.0.1",
                     help="address to listen on (default: 127.0.0.1 = this computer only; 0.0.0.0 = the whole "
                          "network - then set --password)")
    web.add_argument("--port", type=int, default=8080, help="port to listen on (default: 8080)")
    web.add_argument("--open-browser", action="store_true",
                     help="open the web UI in the browser as soon as the server listens (used by the double-click start scripts)")
    web.add_argument("--user", default=os.environ.get("LLM_PROBE_USER", "admin"),
                     help="basic auth user (default: admin, env LLM_PROBE_USER)")
    web.add_argument("--allow-host", action="append", default=[], metavar="NAME",
                     help="a host name the local web UI may be addressed by besides localhost / 127.0.0.1 (e.g. behind an SSH tunnel "
                          "or a reverse proxy); repeatable. Refusing other names protects against DNS rebinding.")
    web.add_argument("--password", default=os.environ.get("LLM_PROBE_PASSWORD", ""),
                     help="basic auth password; without one the web UI is open (env LLM_PROBE_PASSWORD)")

    mode = p.add_argument_group("batch mode (no browser)")
    modes = mode.add_mutually_exclusive_group()
    modes.add_argument("--run", nargs="+", metavar=("ENDPOINT", "MODEL"),
                       help="test one or more models of an endpoint and store each as a run; without a model the "
                            "last selection of the endpoint is used")
    modes.add_argument("--resume", metavar="ID", type=int,
                       help="continue an aborted run: only what is missing runs, with the run's own settings, and is added to it")
    modes.add_argument("--configure", metavar="ENDPOINT", help="create or change an endpoint (options below)")
    modes.add_argument("--list-endpoints", action="store_true", help="show the configured endpoints")
    modes.add_argument("--list-models", metavar="ENDPOINT", help="show the models an endpoint offers")
    modes.add_argument("--export", metavar="last|ID[,ID...]",
                       help="write stored runs as an export file the web UI can import (Results > Import); to stdout, or "
                            "to the file given by -o")
    modes.add_argument("--list-prompts", action="store_true",
                       help="show the prompts (all, or those taken by --lang/--difficulty/--group/--kind)")
    modes.add_argument("--import", dest="import_files", nargs="+", metavar="FILE",
                       help="add the runs of export files (from --export or the web UI) to the database; '-' reads "
                            "standard input; runs that are already there are skipped")
    modes.add_argument("--test-endpoint", metavar="ENDPOINT",
                       help="check that the endpoint's API answers (lists its models) and, if set, that SSH monitoring works")
    modes.add_argument("--query-reasoning", nargs="+", metavar=("ENDPOINT", "MODEL"),
                       help="the Q button of the Test tab: find out whether a model reasons and which thinking settings it "
                            "accepts (sends a few tiny requests, which loads the model); remembered for the runs")
    modes.add_argument("--fit-context", nargs="+", metavar=("ENDPOINT", "MODEL"),
                       help="Ollama: measure the largest context with which a model fits fully on the GPU (what num_ctx auto "
                            "does before a run; other loaded models are handled as --other-models says); prints it")
    modes.add_argument("--model-params", nargs="+", metavar=("ENDPOINT", "MODEL"),
                       help="a model's own settings (the 'params' of the Test tab): ENDPOINT shows all, ENDPOINT MODEL one; "
                            "add KEY=VALUE to set (keys: max_tokens, temperature, thinking, num_ctx, request_timeout; "
                            "comma separated values make a batch; an empty value removes the key; 'reset' removes all)")

    run = p.add_argument_group("options of --run (default: the settings last used in the web UI)")
    run.add_argument("--temperature", help="a value, or several comma separated ones: a batch (one run per value and model)")
    run.add_argument("--max-tokens", help="a value, or several comma separated ones: a batch (one run per value and model)")
    run.add_argument("--other-models", choices=OTHER_MODELS,
                     help="Ollama, another model loaded when a run starts: unload it and abort the run if it stays loaded "
                          "(default), abort the run, or only note it")
    run.add_argument("--disturbed", choices=DISTURBED,
                     help="Ollama, another model appears during a run: mark the run disturbed (default) or abort it")
    run.add_argument("--num-ctx-values", dest="num_ctx_values", metavar="N[,N...]|auto",
                     help="Ollama: context lengths to load the model with, one run per value (a batch); auto = before each "
                          "model the largest context that fits fully on the GPU is measured and used")
    run.add_argument("--thinking", metavar="MODE[,MODE...]",
                     help="reasoning switch sent with every request: " + ", ".join(["default"] + [m for m in THINKING_MODES if m]) +
                     " (default = nothing sent); several comma separated ones: a batch")
    run.add_argument("--escape-word", choices=["unsolvable", "random"],
                     help="the word the hard prompts offer for 'I cannot answer this': unsolvable (default) or a random "
                     "code word per run (a model cannot know it from training; stored with the run)")
    run.add_argument("--keep-loops", action="store_true",
                     help="let an answer that went into a loop run on to max_tokens or the time limit (by default the "
                     "request stops once the answer or the reasoning repeats itself; the response is graded on what came back)")
    run.add_argument("--ignore-model-params", action="store_true",
                     help="do not use the models' own settings (see --model-params); without it they apply like in the "
                          "Test tab, except for an option given here, which wins")
    run.add_argument("--reps", type=int, help="repetitions of every prompt")
    run.add_argument("--timeout", help="time limit of one request in seconds; several comma separated values: a batch (one run per value and model)")
    run.add_argument("--concurrency", metavar="LEVELS", help="load phase with these levels, e.g. 1,2,4,8")
    run.add_argument("--requests-per-level", type=int)
    run.add_argument("--no-single", action="store_true", help="skip the single-request phase")
    run.add_argument("--no-concurrency", action="store_true", help="skip the load phase")
    run.add_argument("--capabilities", action="store_true", help="(implied) the capability check always runs now")
    run.add_argument("--capabilities-only", action="store_true", help="run only the capability check, no prompts")
    run.add_argument("--comment", help="your words for the run(s); stored as the start of the run's note (e.g. a build or commit id)")
    run.add_argument("--require-full-gpu", action="store_true", help="stop a run before the measurement if the model is partly in "
                     "system RAM (otherwise a warning and a note on the run)")
    run.add_argument("--cache-bust", action="store_true", help="put a short unique prefix before every request, so no repetition "
                     "is answered from the server's prompt cache (cold time to first token)")
    run.add_argument("--force", action="store_true", help="start even if another LLM Probe runs a test")

    out = p.add_argument_group("export (--export, and --export-to with --run)")
    out.add_argument("-o", "--output", metavar="FILE", help="--export: the file to write (default: standard output)")
    out.add_argument("--export-to", metavar="PATH", help="--run: after the run(s) write one export file with all of them; PATH is a "
                     "file, or a directory (name: <YYYYmmdd-HHMM>_<endpoint>_<model>.json)")
    out.add_argument("--include-hosts", action="store_true",
                     help="keep the server addresses in the export (default: replaced by <host>, like the web UI's export)")

    sel = p.add_argument_group("prompt selection (--run, --list-prompts); comma separated, 'none' = prompts "
                               "without a language")
    sel.add_argument("--lang", help=f"default: {','.join(x or 'none' for x in DEFAULT_SELECTION['lang'])}")
    sel.add_argument("--difficulty", help=f"default: {','.join(DEFAULT_SELECTION['difficulty'])}")
    sel.add_argument("--group", help=f"default: {','.join(DEFAULT_SELECTION['group'])}")
    sel.add_argument("--kind", help=f"default: {','.join(DEFAULT_SELECTION['kind'])}; also: safety, deviation")
    sel.add_argument("--preset", choices=list(PRESETS), help="start from a preset of the Test tab instead of the default ("
                     + "; ".join(f"{n} = {label}" for n, (label, _r, _l) in PRESETS.items()) + "); --lang, --difficulty, "
                     "--group and --kind narrow it further. quick-hard also skips the load phase (unless --concurrency is given)")
    sel.add_argument("--prompts", metavar="IDS", help="exactly these prompt ids (see --list-prompts)")

    conf = p.add_argument_group("options of --configure (only the given ones change; a new endpoint needs --url)")
    conf.add_argument("--type", choices=ENDPOINT_TYPES, help="default for a new endpoint: guessed from the port")
    conf.add_argument("--url", help="base URL, e.g. http://host:11434")
    conf.add_argument("--model", help="model to test by default")
    conf.add_argument("--set-api-key", action="store_true", help="set the API key (see below how it is read)")
    conf.add_argument("--set-ssh-password", action="store_true", help="set the SSH password (see below)")
    conf.add_argument("--clear-secrets", action="store_true", help="remove the API key and the SSH password")
    conf.add_argument("--ssh-host")
    conf.add_argument("--ssh-port", type=int)
    conf.add_argument("--ssh-user")
    conf.add_argument("--ssh-key-file")
    conf.add_argument("--ssh-known-hosts", metavar="off|auto|FILE", help="check the SSH server's host key: auto = ~/.ssh/known_hosts, or "
                      "a known_hosts file (default off: lab servers whose keys change when rebuilt)")
    conf.add_argument("--extra-metrics", metavar="JSON", help="figures of the server's own backend read before and after every request, "
                      "e.g. '[{\"name\": \"hits\", \"url\": \"/status\", \"json_path\": \"stats.hits\", \"mode\": \"delta\"}]' "
                      "(also \"prometheus\": metric name; mode delta or gauge); '[]' removes them")
    conf.add_argument("--num-ctx", type=int, help="Ollama: context length to load the model with (0 = server default)")
    conf.add_argument("--price-in", type=float, help="price per 1 million input tokens")
    conf.add_argument("--price-out", type=float, help="price per 1 million output tokens")
    conf.add_argument("--currency", help="unit of the prices, e.g. EUR (shown next to the prices and the costs)")
    conf.add_argument("--delete", action="store_true", help="remove the endpoint")
    p.set_defaults(_configure_only=[a.dest for a in conf._group_actions])
    return p


def plain(markup: str) -> str:
    try:
        return Text.from_markup(markup).plain
    except MarkupError:  # e.g. brackets in an error message
        return markup


def fail(msg: str, code: int = EXIT_USAGE) -> int:
    print(f"llm-probe: {msg}", file=sys.stderr)
    return code


def find_endpoint(cfg: Config, name: str) -> Endpoint | None:
    ep = cfg.endpoint(name)
    if ep is None:
        known = ", ".join(e.name for e in cfg.endpoints) or "none configured"
        fail(f"unknown endpoint '{name}' (known: {known}). Create it with --configure.")
    return ep


# ------------------------------------------------------------------ selection

def _csv(value: str | None) -> list[str]:
    return [v.strip() for v in (value or "").split(",") if v.strip()]


def facet_selection(args: argparse.Namespace, prompts: list[Prompt]) -> dict[str, list[str]] | str:
    """The facet selection given on the command line on top of the preset (--preset) or DEFAULT_SELECTION, or an error message."""
    allowed = {f: [v for v, _ in vals] for f, vals in selection_facets(prompts).items()}
    sel = preset_selection(args.preset, prompts) if getattr(args, "preset", None) else {f: list(v) for f, v in DEFAULT_SELECTION.items()}
    for f in FACETS:
        given = _csv(getattr(args, f))
        if not given:
            continue
        values = [NO_LANGUAGE if v == "none" and f == "lang" else LEGACY_NAMES.get(v, v) if f == "group" else v for v in given]
        bad = [v for v in values if v not in allowed[f]]
        if bad:
            return f"--{f}: unknown value {', '.join(map(repr, bad))} (allowed: {', '.join(x or 'none' for x in allowed[f])})"
        sel[f] = values
    return sel


def select_prompts(args: argparse.Namespace) -> list[Prompt] | str:
    prompts = all_prompts()
    if args.prompts and getattr(args, "preset", None):
        return "--prompts and --preset exclude each other (--prompts names the prompts exactly)"
    if args.prompts:
        ids = _csv(args.prompts)
        known = {p.id for p in prompts}
        if unknown := [i for i in ids if i not in known]:
            return f"--prompts: unknown id {', '.join(map(repr, unknown))} (see --list-prompts)"
        return [p for p in prompts if p.id in ids]
    sel = facet_selection(args, prompts)
    if isinstance(sel, str):
        return sel
    return [p for p in prompts if p.matches(sel)]


# ------------------------------------------------------------------ list modes

def list_endpoints() -> int:
    cfg = load_config()
    if not cfg.endpoints:
        print("No endpoints configured. Create one with: llm-probe --configure NAME --url http://host:port")
    for e in cfg.endpoints:
        ssh = f", monitoring via ssh {e.ssh_user + '@' if e.ssh_user else ''}{e.ssh_host}" if e.ssh_host else ""
        last = f", last models: {', '.join(e.selected_models)}" if e.selected_models else ""
        print(f"{e.name}  [{e.kind}]  {e.base_url}{ssh}{last}")
    return 0


def list_endpoint_models(name: str) -> int:
    ep = find_endpoint(load_config(), name)
    if ep is None:
        return EXIT_USAGE
    try:
        models = asyncio.run(list_models(ep))
    except Exception as ex:
        return fail(f"API not reachable: {type(ex).__name__}: {ex}\n{api_error_hint(ex)}", EXIT_FAILED)
    print("\n".join(models) or "(the endpoint lists no models)")
    return 0


def list_prompt_table(args: argparse.Namespace) -> int:
    filtered = bool(args.prompts) or bool(args.preset) or any(getattr(args, f) for f in FACETS)
    prompts = select_prompts(args) if filtered else all_prompts()
    if isinstance(prompts, str):
        return fail(prompts)
    for p in prompts:
        print(f"{p.id:32} {p.lang or '-':3} {p.difficulty:5} {p.kind:9} {p.group:11} {p.name}")
    print(f"{len(prompts)} prompts", file=sys.stderr)
    return 0


# ------------------------------------------------------------------ run

def settings_from_args(args: argparse.Namespace, base: BenchSettings) -> BenchSettings | str:
    s = replace(base)
    # a setting with several comma separated values is a batch (config.batch_plan); the lists replace the saved ones
    s.max_tokens_values = s.temperature_values = s.thinking_values = s.num_ctx_values = s.request_timeout_values = []
    s.num_ctx_auto = False  # (like the lists: only what is given here)
    try:
        if args.temperature is not None:
            vals = parse_values(args.temperature, float, "--temperature", 0)
            if vals:
                s.temperature, s.temperature_values = vals[0], vals if len(vals) > 1 else []
        if args.max_tokens is not None:
            vals = parse_values(args.max_tokens, int, "--max-tokens", 1)
            if vals:
                s.max_tokens, s.max_tokens_values = vals[0], vals if len(vals) > 1 else []
        if getattr(args, "num_ctx_values", None):
            vals, s.num_ctx_auto = parse_num_ctx(args.num_ctx_values, "--num-ctx-values")
            s.num_ctx_values = vals
            if len(vals) == 1:
                return "--num-ctx-values needs several values (or auto); for one use --configure ENDPOINT --num-ctx N"
    except ValueError as e:
        return str(e)
    if args.thinking:
        modes = ["" if m == "default" else m for m in split_values(args.thinking)]
        bad = [m for m in modes if not valid_thinking(m)]
        if bad:
            return (f"--thinking: {bad[0]!r} is not a valid mode (letters, digits, - and _; the usual ones: "
                    f"{', '.join(['default'] + [m for m in THINKING_MODES if m])}; the Q button of the Test tab finds a model's own)")
        s.thinking, s.thinking_values = modes[0], modes if len(modes) > 1 else []
    if args.escape_word:
        s.escape_word = "random" if args.escape_word == "random" else ""
    if args.keep_loops:
        s.stop_loops = False
    if args.other_models:
        s.other_models = args.other_models
    if args.disturbed:
        s.disturbed = args.disturbed
    if args.reps is not None:
        s.repetitions = max(1, args.reps)
    if args.timeout is not None:
        try:
            vals = parse_values(args.timeout, float, "--timeout", 1)
        except ValueError as e:
            return str(e)
        if vals:
            s.request_timeout, s.request_timeout_values = vals[0], vals if len(vals) > 1 else []
    if args.requests_per_level is not None:
        s.requests_per_level = max(1, args.requests_per_level)
    if args.concurrency:
        levels = sorted({int(x) for x in _csv(args.concurrency) if x.isdigit() and int(x) > 0})
        if not levels:
            return "--concurrency needs positive whole numbers, e.g. 1,2,4,8"
        s.concurrency_levels, s.run_concurrency = levels, True
    if args.no_single:
        s.run_single = False
    if args.no_concurrency or (args.preset and PRESETS[args.preset][2] is False and not args.concurrency):
        s.run_concurrency = False
    return s


# the options of --run that a model's own setting of the same name gives way to
OPTION_OF_PARAM = {"max_tokens": "max_tokens", "temperature": "temperature", "thinking": "thinking",
                   "num_ctx": "num_ctx_values", "request_timeout": "timeout"}


def model_settings(args: argparse.Namespace, cfg: Config, ep: Endpoint, models: list[str],
                   settings: BenchSettings) -> tuple[dict[str, BenchSettings] | str, list[str]]:
    """The settings of the models that differ from `settings`, as the Test tab starts them: a model's own settings
    (--model-params) take the place of the whole-test ones unless the same option is given on the command line, and the
    thinking settings are narrowed to what a model is known to accept. Returns ({model: settings}, notes to print) or an
    error message."""
    given = {k for k, opt in OPTION_OF_PARAM.items() if getattr(args, opt, None) not in (None, "")}
    own = {} if args.ignore_model_params else clean_model_params(cfg.model_params.get(ep.name) or {})
    known = storage.stored_hints(cfg, ep.name, models)["reasoning"]
    per_model, notes = {}, []
    for m in models:
        mine = own.get(m) or {}
        try:
            s = apply_model_params(settings, mine, given)
        except ValueError as e:
            return f"{m}: its own setting {e} (change it with --model-params {ep.name} {m} KEY=VALUE)", []
        used = {k: v for k, v in mine.items() if k not in given}
        if used:
            notes.append(f"{m}: own settings from the Test tab: " + ", ".join(f"{k} {param_text(v)}" for k, v in used.items())
                         + " (--ignore-model-params to leave them out)")
        if over := sorted(set(mine) & given):
            notes.append(f"{m}: its own {', '.join(over)} {'is' if len(over) == 1 else 'are'} replaced by the option given here")
        want = s.thinking_values or [s.thinking]
        think = effective_thinking(want, known.get(m))
        if think != want:
            s.thinking, s.thinking_values = think[0], think if len(think) > 1 else []
            notes.append(f"{m}: thinking {param_text(want)} -> {param_text(think)} (what the model accepts; "
                         f"--query-reasoning {ep.name} {m} asks again)")
        if s != settings:
            per_model[m] = s
    return per_model, notes


def param_text(v) -> str:
    vals = v if isinstance(v, list) else split_values(v)
    return ",".join(x or "default" for x in vals) if vals else "default"


def describe(s: BenchSettings) -> str:
    phases = [n for n, on in (("single", s.run_single), ("load " + ",".join(map(str, s.concurrency_levels)),
                                                         s.run_concurrency)) if on]
    return (f"max_tokens {','.join(map(str, s.max_tokens_values)) or s.max_tokens} · "
            f"temperature {','.join(f'{t:g}' for t in s.temperature_values) or s.temperature} · "
            f"thinking {','.join(m or 'default' for m in s.thinking_values) or s.thinking or 'default'}"
            f"{' · num_ctx ' + ','.join(map(str, s.num_ctx_values)) if s.num_ctx_values else ' · num_ctx auto' if s.num_ctx_auto else ''}"
            f"{' · random escape word' if s.escape_word == 'random' else ''}{' · loops kept' if not s.stop_loops else ''} · "
            f"{s.repetitions} reps · timeout {','.join(f'{t:g}' for t in s.request_timeout_values) or f'{s.request_timeout:g}'} s · phases: {', '.join(phases) or 'none'}")


def run_batch(args: argparse.Namespace) -> int:
    cfg = load_config()
    name, *models = args.run
    ep = find_endpoint(cfg, name)
    if ep is None:
        return EXIT_USAGE
    models = models or ep.selected_models
    if not models:
        return fail(f"no model given and none remembered for '{name}': llm-probe --run {name} MODEL")
    only_caps = args.capabilities_only
    prompts = [] if only_caps else select_prompts(args)
    if isinstance(prompts, str):
        return fail(prompts)
    settings = settings_from_args(args, cfg.bench)
    if isinstance(settings, str):
        return fail(settings)
    per_model, notes = model_settings(args, cfg, ep, models, settings)
    if isinstance(per_model, str):
        return fail(per_model)
    if not ep.ollama_like and any(s.num_ctx_auto for s in [settings, *per_model.values()]):
        return fail("num_ctx auto works with Ollama only: other servers set the context when they start")
    n_runs = sum(len(batch_plan(ep, per_model.get(m, settings))) for m in models)
    if n_runs > MAX_BATCH_RUNS:
        return fail(f"{n_runs} runs (models x values) is more than the {MAX_BATCH_RUNS} a batch may have - use fewer values")
    caps = True  # the capability check is mandatory on every test (the baseline for fair, capability-gated scoring);
    # --capabilities-only still runs it without any prompts, --capabilities is now implied
    if not prompts and not only_caps:
        return fail("the selection contains no prompt (see --list-prompts)")
    if prompts and not settings.run_single and not settings.run_concurrency and not any(p.session for p in prompts):
        return fail("no phase left to run (--no-single and --no-concurrency)")

    lock = TestLock()
    if not lock.acquire("command line", ep.name, models, "test"):
        if not args.force:
            return fail(f"{holder_text(holder() or {})} Use --force to start anyway.", EXIT_BUSY)
        lock = TestLock()  # runs without the lock

    print(f"LLM Probe {__version__} · {ep.name} ({ep.kind}) · {', '.join(models)} · "
          f"{len(prompts)} prompts{' + capability check' if caps else ''}")
    print(describe(settings) + (f" · {n_runs} runs" if n_runs > 1 else ""), flush=True)
    for line in notes:
        print(line, flush=True)
    if few := [p for p in prompts if p.min_reps > settings.repetitions and settings.run_single]:
        print(f"Note: {', '.join(p.name for p in few)} {'are' if len(few) > 1 else 'is'} hard - local models rarely solve "
              f"{'them' if len(few) > 1 else 'it'}, so one attempt is close to a coin toss. Use --reps {max(p.min_reps for p in few)} "
              f"or more for a meaningful result (now: {settings.repetitions}).", flush=True)
    statuses: list[str] = []

    def emit(kind: str, **d) -> None:
        if kind == "log":
            print(plain(d["msg"]), flush=True)
        elif kind == "result":
            print(plain(result_line(d["prompt"], d["rep"], d["result"], d.get("word", ""))), flush=True)
        elif kind == "finished":
            statuses.append(d["status"])
            print(f"Run #{d['run_id']} finished: {d['status']}", flush=True)

    try:
        run_ids = asyncio.run(BatchRunner(ep, models, prompts, settings, emit, caps, per_model, comment=clean_comment(args.comment),
                                     cache_bust=args.cache_bust, require_full_gpu=args.require_full_gpu).run())
    except KeyboardInterrupt:
        print("Interrupted.", file=sys.stderr)
        return EXIT_INTERRUPTED
    finally:
        lock.release()
    code = 0 if statuses and all(s == "done" for s in statuses) else EXIT_FAILED
    if args.export_to and run_ids:  # the measurement stays in the database even when the export fails
        try:
            target = write_export(run_ids, Path(args.export_to), args.include_hosts, f"{ep.name}_{models[0] if len(models) == 1 else 'batch'}")
        except OSError as ex:
            print(f"Export failed: {ex}", file=sys.stderr)
            return EXIT_FAILED
        print(f"Exported run(s) {', '.join(f'#{r}' for r in run_ids)} to {target}", flush=True)
    return code


# ------------------------------------------------------------------ export

def export_document(run_ids: list[int], include_hosts: bool) -> dict:
    db = storage.connect()
    try:
        data = storage.export_runs(db, run_ids)
    finally:
        db.close()
    return data if include_hosts else mask_export(data, data["runs"], load_config())


def write_export(run_ids: list[int], path: Path, include_hosts: bool, label: str = "", directory_ok: bool = True) -> Path:
    """Write the runs as one export file; `path` is a file name (*.json) or, with directory_ok, a directory (created, named after
    time and label)."""
    data = export_document(run_ids, include_hosts)
    if directory_ok and path.suffix.lower() != ".json" and not path.is_file():
        stamp = datetime.now().strftime("%Y%m%d-%H%M")
        path = path / f"{stamp}_{re.sub(r'[^A-Za-z0-9._+-]+', '-', label).strip('-')}.json"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(data, ensure_ascii=False), encoding="utf-8")
    return path


def export_command(args: argparse.Namespace) -> int:
    db = storage.connect()
    try:
        known = {r[0] for r in db.execute("SELECT id FROM runs")}
    finally:
        db.close()
    if args.export.strip().lower() == "last":
        ids = [max(known)] if known else []
    else:
        try:
            ids = [int(x) for x in args.export.split(",") if x.strip()]
        except ValueError:
            return fail(f"--export: '{args.export}' is neither 'last' nor a list of run ids")
    if not ids:
        return fail("--export: there is no run to export")
    if unknown := [i for i in ids if i not in known]:
        return fail(f"--export: no run with id {', '.join(f'#{i}' for i in unknown)} (the web UI's Results list shows the ids)")
    if args.output:
        try:
            target = write_export(ids, Path(args.output), args.include_hosts, directory_ok=False)
        except OSError as ex:
            return fail(f"--export: {ex}", EXIT_FAILED)
        print(f"Exported {len(ids)} run(s) to {target}", file=sys.stderr)
    else:
        json.dump(export_document(ids, args.include_hosts), sys.stdout, ensure_ascii=False)
        sys.stdout.write("\n")
    return 0


def import_command(args: argparse.Namespace) -> int:
    """--import FILE...: the runs of export files as new runs (the web UI's Results > Import)."""
    code = 0
    db = storage.connect()
    try:
        for name in args.import_files:
            try:
                raw = sys.stdin.read() if name == "-" else Path(name).read_text(encoding="utf-8")
                new, skipped = storage.import_runs(db, json.loads(raw))
            except (OSError, UnicodeDecodeError) as ex:
                code = fail(f"--import {name}: {ex}", EXIT_FAILED)
                continue
            except ValueError as ex:  # also invalid JSON
                code = fail(f"--import {name}: {ex if not isinstance(ex, json.JSONDecodeError) else 'the file is not valid JSON'}", EXIT_FAILED)
                continue
            print(f"{'standard input' if name == '-' else name}: imported {len(new)} run(s)"
                  + (f" as {', '.join(f'#{i}' for i in new)}" if new else "")
                  + (f", skipped {skipped} that are already there" if skipped else ""))
    finally:
        db.close()
    return code


def test_endpoint(name: str) -> int:
    """--test-endpoint: the buttons "Test API" and "Test SSH" of the endpoint form."""
    ep = find_endpoint(load_config(), name)
    if ep is None:
        return EXIT_USAGE
    if why := url_problem(ep):
        return fail(f"{name}: {why}", EXIT_FAILED)
    code = 0
    try:
        models = asyncio.run(list_models(ep))
        print(f"API reachable. {len(models)} model(s): {', '.join(models)}")
    except Exception as ex:
        code = fail(f"API not reachable: {type(ex).__name__}: {ex}\n{api_error_hint(ex)}", EXIT_FAILED)
    if not ep.ssh_host:
        print("No SSH host set (monitoring is off).")
        return code
    from .monitor import test_ssh  # imported lazily: asyncssh is only needed here
    try:
        print("SSH ok:\n" + asyncio.run(test_ssh(ep)))
    except Exception as ex:
        code = fail(f"SSH failed: {type(ex).__name__}: {ex}", EXIT_FAILED)
    return code


def query_reasoning(args: argparse.Namespace) -> int:
    """--query-reasoning ENDPOINT [MODEL...]: the Q button of the Test tab; what it finds is remembered (config.json) and
    narrows the thinking settings of later runs, from the web UI and from here."""
    from .capcheck import probe_reasoning
    import httpx
    name, *models = args.query_reasoning
    ep = find_endpoint(load_config(), name)
    if ep is None:
        return EXIT_USAGE
    models = models or ep.selected_models
    if not models:
        return fail(f"no model given and none remembered for '{name}': llm-probe --query-reasoning {name} MODEL")
    if (h := holder()) and not args.force:
        return fail(f"{holder_text(h)} The query would load the model on the endpoint and disturb it. Use --force to ask anyway.", EXIT_BUSY)
    code = 0
    for m in models:
        try:
            result = asyncio.run(probe_reasoning(ep, m))
        except (RuntimeError, httpx.HTTPError, OSError) as ex:
            code = fail(f"{name} / {m}: the query failed ({type(ex).__name__}: {ex}). {api_error_hint(ex)}", EXIT_FAILED)
            continue
        with edit_config() as cfg:
            cfg.reasoning.setdefault(ep.name, {})[m] = result
        what = (f"reasons; accepts: {', '.join(result['efforts']) or 'no thinking setting'}" if result["reasons"]
                else "does not reason")
        print(f"{m}: {what} ({result['note']})", flush=True)
    return code


def fit_context_command(args: argparse.Namespace) -> int:
    """--fit-context ENDPOINT [MODEL...]: num_ctx auto on its own - measure, print, unload again (nothing is stored)."""
    from . import fitctx
    from .client import unload_model
    import httpx
    name, *models = args.fit_context
    ep = find_endpoint(load_config(), name)
    if ep is None:
        return EXIT_USAGE
    if ep.kind != "ollama":
        return fail(f"{name}: --fit-context works with Ollama itself only (other servers set the context when they start)")
    models = models or ep.selected_models
    if not models:
        return fail(f"no model given and none remembered for '{name}': llm-probe --fit-context {name} MODEL")
    if (h := holder()) and not args.force:
        return fail(f"{holder_text(h)} Loading models now would disturb it. Use --force to measure anyway.", EXIT_BUSY)
    log = lambda msg: print(plain(msg), flush=True)  # noqa: E731
    code = 0

    async def one(m: str) -> dict:
        await fitctx.clean_start(ep, m, args.other_models or "unload", log)
        try:
            return await fitctx.fit_context(ep, m, log)
        finally:
            try:
                await unload_model(ep, m)
            except httpx.HTTPError:
                pass

    for m in models:
        try:
            fit = asyncio.run(one(m))
        except fitctx.ServerNotClean as e:
            code = fail(f"{m}: server not clean: {e}", EXIT_FAILED)
            continue
        except (httpx.HTTPError, OSError) as e:
            code = fail(f"{m}: {type(e).__name__}: {e}. {api_error_hint(e)}", EXIT_FAILED)
            continue
        if fit["value"]:
            print(f"{m}: num_ctx {fit['value']} ({fit['note']}; model maximum {fit['model_max'] or 'unknown'}; {fit['seconds']} s)")
        else:
            code = fail(f"{m}: {fit['note']}", EXIT_FAILED)
    return code


def model_params_command(args: argparse.Namespace) -> int:
    """--model-params ENDPOINT [MODEL [KEY=VALUE ... | reset]]: show or change the models' own settings (Test tab, "params")."""
    name, *rest = args.model_params
    cfg = load_config()
    ep = find_endpoint(cfg, name)
    if ep is None:
        return EXIT_USAGE
    model, changes = (rest[0], rest[1:]) if rest else ("", [])
    if changes:
        with edit_config() as cfg:
            mine = dict((cfg.model_params.get(ep.name) or {}).get(model) or {})
            for item in changes:
                if item == "reset":
                    mine = {}
                    continue
                key, eq, value = item.partition("=")
                key = key.strip().replace("-", "_")
                if not eq or key not in MODEL_PARAM_KEYS:
                    return fail(f"--model-params: '{item}' is not KEY=VALUE with a key of {', '.join(MODEL_PARAM_KEYS)} (or 'reset')")
                value = value.strip()
                if key == "thinking" and value:
                    modes = ["" if x == "default" else x for x in split_values(value)]
                    if bad := [x for x in modes if not valid_thinking(x)]:
                        return fail(f"--model-params: thinking {bad[0]!r} is not a valid mode")
                    value = modes
                try:
                    apply_model_params(BenchSettings(), {key: value} if value not in ("", []) else {})
                except ValueError as e:
                    return fail(f"--model-params: {e}")
                if value in ("", []):
                    mine.pop(key, None)
                else:
                    mine[key] = value
            all_params = dict(cfg.model_params.get(ep.name) or {})
            all_params[model] = mine
            cfg.model_params[ep.name] = clean_model_params(all_params)
    shown = clean_model_params(cfg.model_params.get(ep.name) or {})
    if model:
        shown = {model: shown.get(model, {})}
    if not any(shown.values()):
        print(f"{model or name}: no own settings - {'it runs' if model else 'all models run'} with the whole-test settings")
    for m, params in shown.items():
        if params:
            print(f"{m}: " + ", ".join(f"{k} {param_text(v)}" for k, v in params.items()))
    return 0


# ------------------------------------------------------------------ configure

def read_secret(env: str, label: str) -> str | None:
    if value := os.environ.get(env):
        return value
    if sys.stdin.isatty():
        return getpass.getpass(f"{label}: ")
    return None


def guess_type(url: str) -> str:
    for kind, port in DEFAULT_PORTS.items():
        if f":{port}" in url:
            return kind
    return "openai"


def configure(args: argparse.Namespace) -> int:
    name = args.configure.strip()
    if not name:
        return fail("the endpoint needs a name")
    secrets: dict[str, str] = {}
    for flag, env, label, field in ((args.set_api_key, "LLM_PROBE_API_KEY", "API key", "api_key"),
                                    (args.set_ssh_password, "LLM_PROBE_SSH_PASSWORD", "SSH password", "ssh_password")):
        if flag:
            value = read_secret(env, label)
            if value is None:
                return fail(f"{label}: set {env} or run in a terminal to be asked")
            secrets[field] = value
    with edit_config() as cfg:
        ep = cfg.endpoint(name)
        if args.delete:
            if ep is None:
                return fail(f"unknown endpoint '{name}'")
            cfg.endpoints.remove(ep)
            print(f"Endpoint '{name}' removed.")
            return 0
        if ep is None:
            if not args.url:
                return fail(f"'{name}' does not exist yet - give --url to create it")
            ep = Endpoint(name=name, kind=args.type or guess_type(args.url), base_url=args.url.strip())
            cfg.endpoints.append(ep)
            print(f"Endpoint '{name}' created (type {ep.kind}).")
        for field, value in (("kind", args.type), ("base_url", args.url and args.url.strip()), ("model", args.model),
                             ("ssh_host", args.ssh_host), ("ssh_port", args.ssh_port), ("ssh_user", args.ssh_user),
                             ("ssh_key_file", args.ssh_key_file), ("ssh_known_hosts", args.ssh_known_hosts), ("num_ctx", args.num_ctx),
                             ("price_in", args.price_in), ("price_out", args.price_out),
                             ("currency", None if args.currency is None else clean_currency(args.currency))):
            if value is not None:
                setattr(ep, field, value)
        if args.extra_metrics is not None:
            try:
                raw = json.loads(args.extra_metrics)
            except ValueError:
                return fail("--extra-metrics: that is not valid JSON")
            ep.extra_metrics = metrics.clean(raw)
            if len(ep.extra_metrics) != (len(raw) if isinstance(raw, list) else -1):
                print("Warning: entries without name, url and json_path/prometheus were dropped.", file=sys.stderr)
        if args.model is not None:
            ep.models = [args.model] if args.model else []  # the web UI keeps its model selection here
        if args.clear_secrets:
            ep.api_key = ep.ssh_password = ""
        for field, value in secrets.items():
            setattr(ep, field, value)
        shown = {k: v for k, v in asdict(ep).items() if k not in ("api_key", "ssh_password")}
        shown["api_key"] = "set" if ep.api_key else ""
        shown["ssh_password"] = "set" if ep.ssh_password else ""
    for k, v in shown.items():
        print(f"  {k}: {v}")
    return 0


# ------------------------------------------------------------------ entry point

def resume_command(args: argparse.Namespace) -> int:
    """--resume ID: run what an aborted run is missing and add it to that run (see resume.py)."""
    from . import resume, storage
    cfg = load_config()
    lock = TestLock()
    db = storage.connect()
    try:
        if not lock.acquire("command line", "", [], "test"):
            if not args.force:
                return fail(f"{holder_text(holder() or {})} Use --force to start anyway.", EXIT_BUSY)
            lock = TestLock()
        else:
            storage.mark_interrupted(db)  # nobody else runs a test: a run left 'running' was interrupted
        p = resume.plan(db, args.resume, cfg)
        for w in p["warnings"]:
            print(f"Note: {w}", flush=True)
        if not p["ok"]:
            return fail(f"run #{args.resume} cannot be resumed: " + "; ".join(p["blockers"]))
        statuses: list[str] = []

        def emit(kind: str, **d) -> None:
            if kind == "log":
                print(plain(d["msg"]), flush=True)
            elif kind == "result":
                print(plain(result_line(d["prompt"], d["rep"], d["result"], d.get("word", ""))), flush=True)
            elif kind == "finished":
                statuses.append(d["status"])
                print(f"Run #{d['run_id']}: {d['status']}", flush=True)

        print(f"LLM Probe {__version__} · resuming run #{args.resume} · {p['endpoint']} · {p['model']} · " + "; ".join(p["todo"]), flush=True)
        runner, _ = resume.runner(db, args.resume, cfg, emit)
        db.close()
        db = None
        try:
            asyncio.run(runner.run())
        except KeyboardInterrupt:
            print("Interrupted.", file=sys.stderr)
            return EXIT_INTERRUPTED
        return 0 if statuses and all(s == "done" for s in statuses) else EXIT_FAILED
    finally:
        if db is not None:
            db.close()
        lock.release()


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    stray = [d for d in args._configure_only if getattr(args, d) not in (None, False)]
    if stray and not args.configure:  # e.g. --num-ctx with --run was silently ignored: the run used the server's default
        names = ", ".join("--" + d.replace("_", "-") for d in stray)
        hint = (" - it is a setting of the endpoint: --configure ENDPOINT --num-ctx N, or for a batch of context lengths "
                "--num-ctx-values N,M") if "num_ctx" in stray else ""
        return fail(f"{names} belong{'s' if len(stray) == 1 else ''} to --configure ENDPOINT{hint}")
    if args.export_to and args.run is None:
        return fail("--export-to belongs to --run (to export stored runs use --export)")
    if args.output and args.export is None:
        return fail("-o belongs to --export")
    if args.export is not None:
        return export_command(args)
    if args.run is not None:
        return run_batch(args)
    if args.resume is not None:
        return resume_command(args)
    if args.configure:
        return configure(args)
    if args.list_endpoints:
        return list_endpoints()
    if args.list_models:
        return list_endpoint_models(args.list_models)
    if args.list_prompts:
        return list_prompt_table(args)
    if args.import_files:
        return import_command(args)
    if args.test_endpoint:
        return test_endpoint(args.test_endpoint)
    if args.query_reasoning:
        return query_reasoning(args)
    if args.model_params:
        return model_params_command(args)
    if args.fit_context:
        return fit_context_command(args)
    from .server import serve  # imported lazily: the batch modes do not need the web server

    serve(args.host, args.port, args.user, args.password, tuple(args.allow_host), args.open_browser)
    return 0
