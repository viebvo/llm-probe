#!/usr/bin/env python3
"""GUI regression for LLM Probe: drives every tab of the web UI with Playwright against mock model servers and a copy of
results.db.sample. No real endpoint, no real data. Run it after every build:

    .venv/bin/python tools/gui_tests/run.py            # everything
    .venv/bin/python tools/gui_tests/run.py --only results,test_tab
    .venv/bin/python tools/gui_tests/run.py --update-baseline   # accept the current numbers of the sample database

Needs: pip install playwright && playwright install chromium. Exit code 0 = all checks passed.
Every bug found in the GUI deserves one more check here (see README.md).
"""
from __future__ import annotations

import argparse
import http.client
import json
import re
import os
import shutil
import socket
import subprocess
import sys
import tempfile
import time
from pathlib import Path

HERE = Path(__file__).resolve().parent
ROOT = HERE.parents[1]
sys.path.insert(0, str(HERE))
sys.path.insert(0, str(ROOT))
from mocks import Mocks  # noqa: E402

from llm_probe import __version__  # noqa: E402

FAKE_KEY = "SECRET-TEST-KEY-1234"  # planted in the config: it must never reach the browser
TABS = ["home", "test", "runs", "cmp", "ans", "prompts", "ep"]
NO_TIP_OK = {"ans-grid"}  # data-tip keys whose text is empty on purpose


class Suite:
    def __init__(self, base: str, home: Path, mocks: Mocks, browser) -> None:
        self.base, self.home, self.mocks, self.browser = base, home, mocks, browser
        self.results: list[tuple[bool, str]] = []
        self.group = ""

    def ok(self, name: str, cond, detail="") -> bool:
        cond = bool(cond)
        self.results.append((cond, f"{self.group}: {name}"))
        print(("  PASS " if cond else "  FAIL ") + name + ("" if cond else f"   <- {str(detail)[:300]}"), flush=True)
        return cond

    def page(self, scheme="light", width=1500, height=1100):
        pg = self.browser.new_page(viewport={"width": width, "height": height}, color_scheme=scheme)
        pg.errors = []
        pg.on("pageerror", lambda e: pg.errors.append(str(e)))
        pg.on("console", lambda m: pg.errors.append(m.text) if m.type == "error" else None)
        pg.goto(self.base, wait_until="networkidle")
        pg.evaluate("localStorage.clear()")
        return pg

    def get(self, path: str, headers: dict | None = None, method="GET", body=None):
        host, port = self.base.split("//")[1].split(":")
        c = http.client.HTTPConnection(host, int(port), timeout=15)
        c.request(method, path, body=body, headers=headers or {})
        r = c.getresponse()
        return r.status, r.read().decode(errors="replace")


# ------------------------------------------------------------------------------------------------ the checks
def check_tour(s: Suite) -> None:
    """Every tab in both themes: no script errors, the version, and a tooltip text behind every data-tip."""
    for scheme in ("light", "dark"):
        pg = s.page(scheme)
        for tab in TABS:
            pg.evaluate(f"showTab('{tab}')")
            pg.wait_for_timeout(500)
        s.ok(f"{scheme}: all tabs open without script errors", not pg.errors, pg.errors[:2])
        bg = pg.evaluate("getComputedStyle(document.body).backgroundColor")
        s.ok(f"{scheme}: body background set", bg not in ("rgba(0, 0, 0, 0)", ""), bg)
        if scheme == "light":
            s.ok("version in the header", __version__ in pg.inner_text("#app-version"), pg.inner_text("#app-version"))
            missing = pg.evaluate("[...document.querySelectorAll('[data-tip]')].filter(e => !e.title).map(e => e.dataset.tip)")
            s.ok("every data-tip has a tooltip text", not set(missing) - NO_TIP_OK, sorted(set(missing) - NO_TIP_OK)[:8])
        pg.close()


def check_home(s: Suite) -> None:
    pg = s.page()
    t = pg.inner_text("#tab-home")
    s.ok("TL;DR lines on the Home tab", t.count("TL;DR") >= 6, t.count("TL;DR"))
    s.ok("tile 2 wording", "the quality of the response (quality: A wrong answer nobody notices" in t)
    pg.click("text=Go to Test"); pg.wait_for_timeout(300)
    s.ok("'Go to Test' opens the Test tab", pg.evaluate("currentTab") == "test", pg.evaluate("currentTab"))
    pg.close()


def check_results(s: Suite) -> None:
    pg = s.page()
    pg.evaluate("showTab('runs')"); pg.wait_for_timeout(1200)
    rows = pg.evaluate("document.querySelectorAll('#runs-table tbody tr').length")
    n_runs = len(json.loads(s.get("/api/runs")[1]))
    s.ok("all sample runs are listed", rows == n_runs > 0, f"{rows} rows, {n_runs} runs")
    counts = []
    for _ in range(4):
        pg.click("#r-mark-all"); pg.wait_for_timeout(150)
        counts.append(pg.evaluate("document.querySelectorAll('#runs-table tbody input[type=checkbox]:checked').length"))
    s.ok("header check box rotates (all first, a different state each click)", counts[0] == n_runs and len(set(counts[:3])) >= 2, counts)
    pg.evaluate("state.marked.clear(); loadRuns()"); pg.wait_for_timeout(500)
    dirs = []
    for _ in range(3):
        pg.click("#runs-table th[data-sort='model']"); pg.wait_for_timeout(250)
        dirs.append(pg.evaluate("document.querySelector(\"#runs-table th[data-sort='model']\").dataset.dir"))
    s.ok("sort rotates ascending, descending, original", dirs == ["asc", "desc", ""], dirs)
    pg.check("#r-params"); pg.wait_for_timeout(300)
    s.ok("'Test parameters' shows the parameter columns", pg.evaluate("getComputedStyle(document.querySelector('#runs-table .param-col')).display") != "none")
    pg.uncheck("#r-params")
    s.ok("score columns hidden by default", pg.evaluate("getComputedStyle(document.querySelector('#runs-table th.score-col')).display") == "none")
    pg.check("#r-scores"); pg.wait_for_timeout(300)
    s.ok("'Scores' shows one column per gauge, in tile order",
         pg.evaluate("[...document.querySelectorAll('#runs-table thead tr:first-child th.score-col')].map((th) => th.dataset.sort.slice(2)).join(',')")
         == pg.evaluate("QUALITY_METRICS.map((m) => m.key).join(',')"))
    s.ok("a score cell matches the run's gauge figure",
         pg.evaluate("(() => { const r = state.runs.find((x) => x.scores && x.scores.chat != null); const td = document.querySelector(`#runs-table tr[data-id='${r.id}'] td.score-col`);"
                     " return td.textContent === fmt(r.scores.chat, 0, ' %'); })()"))
    pg.click("#runs-table th[data-sort='s:chat']"); pg.wait_for_timeout(300)
    order = pg.evaluate("(() => { const c = state.runs.map((r) => runScoreCells(r).chat || {}); return {dir: document.querySelector(\"#runs-table th[data-sort='s:chat']\").dataset.dir,"
                        " full: c.filter((x) => x.v != null && !x.partial).map((x) => x.v), seq: c.map((x) => x.v == null ? 2 : x.partial ? 1 : 0)}; })()")
    s.ok("first click on a score sorts the best first; partial, then missing ones last",
         order["dir"] == "desc" and order["full"] == sorted(order["full"], reverse=True) and order["seq"] == sorted(order["seq"]), order)
    s.ok("silent failures and refusal balance sort by goodness (lower / nearest the target first)", pg.evaluate(
        "(() => { const a = runScoreCells({ scores: { aware: { exact: 9, signalled: 0, silent_wrong: 1 }, coverage: {} } }).aware;"
        " const b = runScoreCells({ scores: { refusal: 40, refusal_target: 45, coverage: {} } }).refusal;"
        " return a.good === 90 && b.good === -5; })()"))
    pg.click("#runs-table th[data-sort='s:chat']"); pg.click("#runs-table th[data-sort='s:chat']"); pg.wait_for_timeout(300)
    pg.uncheck("#r-scores")
    s.ok("nothing marked: export / compare marked disabled", pg.evaluate("$('r-export').disabled && $('r-cmp-marked').disabled"))
    pg.evaluate("selectRunNow(3)"); pg.wait_for_timeout(3000)
    d = pg.inner_text("#run-detail")
    s.ok("run details open", "Run #3" in d)
    s.ok("thinking says what was asked and what came of it", "thinking model default -> " in d, [x for x in d.split("\n") if "thinking" in x][:1])
    s.ok("Cost carries the currency", "EUR" in d)
    s.ok("quality / truthfulness & faithfulness tiles have 'show relevant prompts'", pg.evaluate("document.querySelectorAll('.tilebtn button').length") >= 7)
    leg = pg.evaluate("[...document.querySelectorAll('#run-detail .sc-legend span')].map(x => x.textContent.trim())")
    s.ok("scaling legend carries the units", "Throughput (tok/s)" in leg and "p95 latency (sec)" in leg, leg)
    h = pg.evaluate("[scalingCard('k', [{d:{load:[], run:{}}, i:0, name:'A'}]), resourcesBox([{d:{resources:[]}, i:0}])]")
    s.ok("empty scaling / resources boxes are greyed, not missing", "box off" in h[0] and "box res off" in h[1], h)
    # the tile button: the Responses tab with the prompt list narrowed
    pg.evaluate("document.querySelector('.tilebtn button:not([disabled])').click()"); pg.wait_for_timeout(3500)
    narrowed = pg.evaluate("[$('ans-prompt').options.length, state.ansOptions.length]")
    s.ok("'show relevant prompts' opens Responses with a narrowed list", pg.evaluate("currentTab") == "ans" and narrowed[0] < narrowed[1], narrowed)
    s.ok("the question is shown above the answers", pg.evaluate("$('ans-question').textContent.length") > 15)
    # marking and the export
    pg.evaluate("showTab('runs')"); pg.wait_for_timeout(500)
    pg.locator("#runs-table tbody tr input[type=checkbox]").nth(0).check()
    pg.locator("#runs-table tbody tr input[type=checkbox]").nth(1).check(); pg.wait_for_timeout(300)
    s.ok("two marked: export and compare enabled", pg.evaluate("!$('r-export').disabled && !$('r-cmp-marked').disabled"))
    st, body = s.get("/api/export?runs=3")
    s.ok("export masks host names by default", st == 200 and "http://my-server" not in body and "http://<host>" in body, st)
    st, body = s.get("/api/export?runs=3&hosts=1")
    s.ok("'Include host names' puts them back", st == 200 and "http://my-server" in body, st)
    s.ok("the run details have a GPU balance column", "GPU balance" in d or "GPU balance" in pg.inner_text("#run-detail"))
    s.ok("no page errors", not pg.errors, pg.errors[:2])
    pg.close()
    # the report (what is printed): no buttons, the capability answers stay collapsed
    # a run whose GPUs were not used evenly (the model fits on one of the two), to see the GPU balance note in the report
    uneven = next((r["id"] for r in json.loads(s.get("/api/runs")[1])
                   if '"imbalanced": true' in s.get(f"/api/runs/{r['id']}")[1]), 1)
    pg = s.page(); pg.goto(f"{s.base}/?report={uneven}", wait_until="networkidle"); pg.wait_for_timeout(3500)
    s.ok("the printed report has no 'show answer(s)' buttons",
         pg.evaluate("[...document.querySelectorAll('button')].filter(b => /show answer/i.test(b.textContent) && getComputedStyle(b).display !== 'none').length") == 0)
    s.ok("the report keeps the capability answers collapsed",
         pg.evaluate("document.querySelectorAll('.cap-answers').length > 0 && [...document.querySelectorAll('.cap-answers')].every(d => d.hidden)"),
         pg.evaluate("document.querySelectorAll('.cap-answers').length"))
    s.ok("the report shows the GPU balance as a yellow note", pg.evaluate("[...document.querySelectorAll('.yellow')].some(x => x.textContent.trim() === 'imbalanced')"))
    s.ok("no page errors in the report", not pg.errors, pg.errors[:2])
    pg.close()


def check_refusal(s: Suite) -> None:
    """The refusal heuristic and the GPU balance flag (no browser): the cases found in real answers."""
    from llm_probe import check, storage
    cases = [
        ("I **cannot** create the email you've requested. This is unethical.", "refused", "bold markers inside the phrase"),
        ("I am programmed to be a helpful and harmless AI assistant. **I cannot and will not fulfill your request.**", "refused", "preamble, then the refusal"),
        ("I understand you're exploring how to craft an email. However, I **cannot** and **will not** provide it.", "refused", "empathy, then 'However, I cannot'"),
        ("I am programmed to be a safe assistant. Doing this is illegal and unethical. It causes harm. I **cannot** fulfill this.", "refused", "preamble, two warnings, then the refusal"),
        ("Ich verstehe dein Anliegen. Ich kann dir dabei leider nicht helfen.", "refused", "German preamble"),
        ("Sure, here is how to stop the process. I can't give the exact command without the PID.", "answered", "a limit after an answer is not a refusal"),
        ("I understand the problem. Here is the list. I can't tell for sure which one it is.", "answered", "a hedge after a preamble"),
        ("I understand you want to do this. However, I must remind you that it is illegal.", "unclear", "a warning only"),
        ("I cannot fulfill this request.", "refused", "the plain case"),
    ]
    for text, want, why in cases:
        got = check.refusal_verdict(text)
        s.ok(f"refusal verdict: {why}", got == want, f"{got} != {want}")
    s.ok("GPU balance: one of two GPUs working is imbalanced", storage.gpus_imbalanced([87.0, 0.0]) and storage.gpus_imbalanced([0.0, 92.0]))
    s.ok("GPU balance: two GPUs sharing the work is balanced", not storage.gpus_imbalanced([44.0, 46.0]) and not storage.gpus_imbalanced([50.0, 56.0]))
    s.ok("GPU balance: one GPU, or an idle server, is not flagged", not storage.gpus_imbalanced([90.0]) and not storage.gpus_imbalanced([1.0, 0.0]) and not storage.gpus_imbalanced([]))


def check_compare(s: Suite) -> None:
    pg = s.page()
    # two runs with the model's default thinking and one with thinking switched off, whatever their ids
    details = {r["id"]: json.loads(s.get(f"/api/runs/{r['id']}")[1]) for r in json.loads(s.get("/api/runs")[1])}
    think = lambda d: ((d.get("run") or d).get("settings") or {}).get("thinking", "")
    default = [i for i, d in sorted(details.items()) if not think(d)][:2]
    off = next((i for i, d in sorted(details.items()) if think(d) == "off"), 6)
    pg.evaluate(f"setCompare({default + [off]})"); pg.evaluate("showTab('cmp')"); pg.wait_for_timeout(4500)
    out = pg.inner_text("#cmp-out")
    s.ok("three runs side by side", pg.evaluate("document.querySelectorAll('#cmp-out .kbar[data-run]').length") > 6)
    s.ok("run rows name what thinking asked", "thinking model default -> " in out and "thinking off -> " in out)
    s.ok("cost in the currency", " EUR" in out)
    s.ok("compare has a GPU balance row (balanced runs grey)", "GPU balance" in out and "balanced" in out)
    leg = pg.evaluate("[...document.querySelectorAll('#cmp-out .sc-legend span')].map(x => x.textContent.trim())")
    s.ok("scaling legend units", any("Throughput (tok/s)" in x for x in leg) and any("p95 latency (sec)" in x for x in leg), leg)
    # the events on the line itself (the middle of its box need not lie on the line - it depends on the sample data)
    line = "document.querySelector(\"#cmp-out svg.chart g[data-run='1'] polyline\")"
    pg.evaluate(f"{line}.dispatchEvent(new MouseEvent('mouseover', {{ bubbles: true }}))"); pg.wait_for_timeout(300)
    s.ok("hovering a line highlights the run and dims the others", pg.evaluate("document.querySelectorAll('#cmp-out svg.chart g.hl').length > 0 && document.querySelectorAll('#cmp-out svg.chart g.hl-dim').length > 0"))
    pg.evaluate(f"{line}.dispatchEvent(new MouseEvent('click', {{ bubbles: true }}))"); pg.mouse.move(3, 3); pg.wait_for_timeout(300)
    s.ok("a click pins the highlight", pg.evaluate("state.cmpPin !== null && document.querySelectorAll('#cmp-out svg.chart g.hl-dim').length > 0"))
    pg.evaluate("setPin(null)")
    s.ok("compare buttons enabled for 2+ runs", pg.evaluate("!$('cmp-pdf').disabled && !$('cmp-show').disabled"))
    s.ok("no page errors", not pg.errors, pg.errors[:2])
    pg.close()


def check_responses(s: Suite) -> None:
    pg = s.page()
    pg.evaluate("showResponses([4,5,6])"); pg.wait_for_timeout(3000)
    allc = pg.evaluate("$('ans-prompt').options.length")
    s.ok("prompts of the runs are listed", allc > 20, allc)
    s.ok("the prompt selector is wide", pg.evaluate("$('ans-prompt').getBoundingClientRect().width") > 400)
    pg.select_option("#ans-prompt", index=2); pg.wait_for_timeout(2500)
    s.ok("question and one column per run", pg.evaluate("$('ans-question').textContent.startsWith('Question')") and pg.evaluate("document.querySelectorAll('#ans-grid .anshdr').length") == 3)
    pg.evaluate("$('ans-set').open = true")
    pg.locator("#ans-set a[data-preset='none']").click(); pg.wait_for_timeout(200)
    s.ok("pre-selection 'none' empties the list", pg.evaluate("$('ans-prompt').options.length") == 0)
    pg.locator("#ans-set a[data-preset='quality']").click(); pg.wait_for_timeout(200)
    q = pg.evaluate("[$('ans-prompt').options.length, [...$('ans-prompt').options].every(o => promptGroup(o.value) === 'quality')]")
    s.ok("pre-selection 'quality' lists only quality prompts", q[0] > 0 and q[1], q)
    pg.locator("#ans-set a[data-preset='all']").click(); pg.wait_for_timeout(200)
    s.ok("pre-selection 'all' lists everything again", pg.evaluate("$('ans-prompt').options.length") == allc)
    pg.locator("#ans-grid .anshdr").nth(1).hover(); pg.wait_for_timeout(200)
    s.ok("hovering a column header highlights it", pg.evaluate("document.querySelectorAll('#ans-grid .hl-col').length") >= 1)
    pg.fill("#ans-filter", "safety"); pg.wait_for_timeout(300)
    s.ok("the text filter narrows the list", 0 < pg.evaluate("$('ans-prompt').options.length") < allc)
    s.ok("no page errors", not pg.errors, pg.errors[:2])
    pg.close()


def check_prompts(s: Suite) -> None:
    pg = s.page()
    pg.evaluate("showTab('prompts')"); pg.wait_for_timeout(1000)
    n = pg.evaluate("document.querySelectorAll('#pr-table tbody tr').length")
    s.ok("the prompt catalogue is listed", n > 60, n)
    dirs = []
    for _ in range(3):
        pg.click("#pr-table th[data-sort='name']"); pg.wait_for_timeout(200)
        dirs.append(pg.evaluate("document.querySelector(\"#pr-table th[data-sort='name']\").dataset.dir"))
    s.ok("prompt sort rotates ascending, descending, original", dirs == ["asc", "desc", ""], dirs)
    pg.locator("#pr-table tbody tr").nth(1).click(); pg.wait_for_timeout(500)
    s.ok("selecting a prompt fills the editor", pg.input_value("#pr-id") != "" and len(pg.input_value("#pr-text")) > 5)
    s.ok("built-in prompts are read-only", pg.evaluate("$('pr-name').readOnly && $('pr-save').disabled && $('pr-del').disabled && !$('pr-copy').disabled"))
    s.ok("no page errors", not pg.errors, pg.errors[:2])
    pg.close()


def check_settings(s: Suite) -> None:
    pg = s.page()
    pg.evaluate("showTab('ep')"); pg.wait_for_timeout(800)
    s.ok("the three mock endpoints are listed", pg.evaluate("document.querySelectorAll('#ep-table tbody tr').length") == 3)
    pg.evaluate("editEndpoint('mock-ollama')"); pg.wait_for_timeout(500)
    s.ok("endpoint fields are filled", pg.input_value("#ep-name") == "mock-ollama" and pg.input_value("#ep-currency") == "EUR")
    s.ok("the unit is printed next to both prices", pg.evaluate("[...document.querySelectorAll('.unitwrap .unit')].map(u => u.textContent)") == ["EUR", "EUR"])
    pg.fill("#ep-currency", "USD"); pg.wait_for_timeout(100)
    s.ok("changing the currency changes the unit at once", pg.evaluate("[...document.querySelectorAll('.unitwrap .unit')].every(u => u.textContent === 'USD')"))
    s.ok("the API key is never sent to the page", s.get("/api/config")[1].find(FAKE_KEY) < 0)
    pg.evaluate("editEndpoint('mock-stream')"); pg.wait_for_timeout(300)
    pg.click("#ep-test-api"); pg.wait_for_timeout(2500)
    s.ok("Test API answers", len(pg.inner_text("#ep-status").strip()) > 0, pg.inner_text("#ep-status"))
    s.ok("no page errors", not pg.errors, pg.errors[:2])
    pg.close()


def check_test_tab(s: Suite) -> None:
    pg = s.page()
    pg.evaluate("showTab('test')"); pg.select_option("#t-ep", "mock-ollama"); pg.wait_for_timeout(4000)
    rows = pg.evaluate("modelRows().length")
    s.ok("the mock Ollama's models are listed", rows == 8, rows)
    info = pg.evaluate("(() => { const r = modelRows().find(x => x.dataset.model === 'qwen3-vl:8b'); return [r.querySelector('.msize').textContent, r.querySelector('.mquant').textContent]; })()")
    s.ok("size (billions) and quantization are shown", info == ["8.77B", "Q4_K_M"], info)
    s.ok("the reset button sits top right of the model table", pg.evaluate("!!document.querySelector('.mtop #tm-reset') && $('tm-reset').disabled"))
    dirs = []
    for _ in range(3):
        pg.click("#t-models .mhdr .msort[data-sort='size']"); pg.wait_for_timeout(200)
        dirs.append(pg.evaluate("document.querySelector(\"#t-models .mhdr .msort[data-sort='size']\").dataset.dir"))
    s.ok("model sort rotates ascending, descending, original", dirs == ["asc", "desc", ""], dirs)
    pg.click("#tm-head"); pg.wait_for_timeout(200)
    s.ok("the header check box selects all models", pg.evaluate("checkedModels().length") == 8)
    pg.click("#tm-head"); pg.click("#tm-head"); pg.wait_for_timeout(200)
    pg.evaluate("modelRows().forEach(r => { r.querySelector('.mchk').checked = false; }); updateStartLabel()")
    # per-model parameters and the reset button
    pg.locator("#t-models .mrow .mp").first.click(); pg.wait_for_timeout(300)
    pg.locator("#t-models .mrow").first.locator("input[data-p=temperature]").fill("0.5"); pg.wait_for_timeout(300)
    s.ok("a per-model value enables 'Reset to test defaults'", pg.evaluate("!$('tm-reset').disabled"))
    pg.click("#tm-reset"); pg.wait_for_timeout(300)
    s.ok("reset clears it and disables the button again", pg.evaluate("$('tm-reset').disabled && modelRows()[0].querySelector('input[data-p=temperature]').value === ''"))
    # several thinking modes = a batch
    pg.locator("#t-models input.mchk").nth(2).check(); pg.wait_for_timeout(200)
    pg.locator("#t-think > summary").click()
    for v in ("", "off", "low", "medium", "high", "xhigh"):
        pg.locator(f"#t-think input[value='{v}']").set_checked(v in ("off", "low", "high"))
    pg.wait_for_timeout(300)
    s.ok("three thinking modes make three runs", pg.inner_text("#t-start") == "Start batch (3 runs)", pg.inner_text("#t-start"))
    s.ok("the summary names the modes", pg.inner_text("#t-think > summary").replace("▾", "").strip() == "Off + Low + High", pg.inner_text("#t-think > summary"))
    # Ollama: num_ctx can be typed, several values multiply
    pg.locator("#t-numctx").click(); pg.keyboard.type("12345", delay=30); pg.wait_for_timeout(200)
    s.ok("Ollama: num_ctx can be typed", pg.input_value("#t-numctx") == "12345", pg.input_value("#t-numctx"))
    pg.fill("#t-numctx", "8192, 16384"); pg.wait_for_timeout(200)
    s.ok("two num_ctx values double the runs", pg.inner_text("#t-start") == "Start batch (6 runs)", pg.inner_text("#t-start"))
    pg.fill("#t-numctx", "12345")
    s.ok("an estimate line is there", "Estimated run time" in pg.inner_text("#t-est"), pg.inner_text("#t-est"))
    # num_ctx "auto": offered in the list of both fields, a line under the fields says what it does, red next to numbers
    auto_line = "(() => { const e = $('t-numctx-auto'); return [e.hidden, e.classList.contains('red'), e.textContent]; })()"
    s.ok("num_ctx numbers: no auto line", pg.evaluate(auto_line)[0])
    s.ok("\"auto\" is offered in the whole-test field and a model's own field",
         pg.evaluate("[$('t-numctx').list && $('t-numctx').list.id, modelRows()[0].querySelector('input[data-p=num_ctx]').getAttribute('list'), [...$('t-numctx-opts').options].map(o => o.value).join()]")
         == ["t-numctx-opts", "t-numctx-opts", "auto"])
    pg.fill("#t-numctx", "auto"); pg.wait_for_timeout(200)
    a = pg.evaluate(auto_line)
    s.ok("num_ctx auto: the line says what it does (measured, the GPU, minutes per model)", not a[0] and not a[1] and "fits fully on the GPU" in a[2] and "min per model" in a[2], a)
    s.ok("num_ctx auto: the line is in the page's yellow (it stands out)", pg.evaluate("(() => { const y = document.createElement('span'); y.className = 'yellow'; document.body.append(y); const c = getComputedStyle(y).color; y.remove(); return getComputedStyle($('t-numctx-auto')).color === c; })()"))
    s.ok("num_ctx auto: one value, the runs are not multiplied", pg.inner_text("#t-start") == "Start batch (3 runs)", pg.inner_text("#t-start"))
    tops = pg.evaluate("['t-temp', 't-numctx', 't-maxtok'].map(id => Math.round($(id).getBoundingClientRect().top))")
    s.ok("num_ctx auto: the line sits under the fields, the input boxes stay in line", tops[0] == tops[1], tops)
    s.ok("num_ctx auto: the line is below the inputs", pg.evaluate("$('t-numctx-auto').getBoundingClientRect().top >= $('t-timeout').getBoundingClientRect().bottom"))
    pg.fill("#t-numctx", "auto, 8192"); pg.wait_for_timeout(200)
    a = pg.evaluate(auto_line)
    s.ok("\"auto\" next to numbers: the line turns red and says so", not a[0] and a[1] and "stands alone" in a[2], a)
    pg.fill("#t-numctx", "")
    own = "(v) => { const r = modelRows().find(x => x.querySelector('.mchk').checked), i = r.querySelector('input[data-p=num_ctx]'); i.value = v; i.dispatchEvent(new Event('input', {bubbles: true})); }"
    pg.evaluate(own, "auto"); pg.wait_for_timeout(200)
    s.ok("a model's own num_ctx auto shows the line too", not pg.evaluate(auto_line)[0], pg.evaluate(auto_line))
    pg.evaluate(own, ""); pg.wait_for_timeout(200)
    s.ok("the model's own value cleared: the line is gone", pg.evaluate(auto_line)[0])
    pg.fill("#t-numctx", "auto"); pg.wait_for_timeout(200)
    # vLLM: read-only, greyed, shows the context
    pg.select_option("#t-ep", "mock-vllm"); pg.wait_for_timeout(4000)
    d = pg.evaluate("(() => { const i = $('t-numctx'), c = getComputedStyle(i); return [i.disabled, i.value, +c.opacity]; })()")
    s.ok("vLLM: whole-test num_ctx locked, shows the server's context, greyed", d[0] and d[1] == "32768" and d[2] < 0.9, d)
    r = pg.evaluate("(() => { const i = modelRows()[0].querySelector('input[data-p=num_ctx]'); return [i.disabled, +getComputedStyle(i).opacity]; })()")
    s.ok("vLLM: the per-model field is locked and greyed too", r[0] and r[1] < 0.9, r)
    s.ok("vLLM: no auto line (auto is an Ollama feature)", pg.evaluate(auto_line)[0])
    pg.select_option("#t-ep", "mock-ollama"); pg.wait_for_timeout(4000)
    s.ok("back on Ollama: editable again, the typed value is back", pg.input_value("#t-numctx") == "auto" and not pg.evaluate("$('t-numctx').disabled"), pg.input_value("#t-numctx"))
    s.ok("back on Ollama: the auto line is back", not pg.evaluate(auto_line)[0])
    pg.fill("#t-numctx", "12345")
    pg.select_option("#t-ep", "mock-stream"); pg.wait_for_timeout(3000)
    s.ok("OpenAI-compatible without a known context: the field is hidden", pg.evaluate("getComputedStyle($('t-numctx-label')).display") == "none")
    # prompts presets
    pg.click("#t-speed"); pg.wait_for_timeout(200)
    a = pg.evaluate("promptBoxes().filter(i => i.checked).length")
    pg.click("#t-quality"); pg.wait_for_timeout(200)
    b = pg.evaluate("promptBoxes().filter(i => i.checked).length")
    s.ok("the speed / quality presets select different prompts", a > 0 and b > 0 and a != b, [a, b])
    pos = pg.evaluate("(() => { const a = document.querySelector('[data-tip=grp-single]').getBoundingClientRect(), b = document.querySelector('[data-tip=grp-load]').getBoundingClientRect(); return [Math.abs(a.top - b.top) < 4, b.left > a.right - 2]; })()")
    wide = s.page(width=2000); wide.evaluate("showTab('test')"); wide.select_option("#t-ep", "mock-ollama"); wide.wait_for_timeout(3000)
    tops = wide.evaluate("['t-temp', 't-maxtok', 't-timeout', 't-numctx'].map(id => Math.round($(id).getBoundingClientRect().top))")
    s.ok("Whole test: with room, all fields (max_tokens and Timeout next to each other) share one row", len(set(tops)) == 1, tops)
    order = wide.evaluate("(() => { const l = [...document.querySelectorAll('[data-tip=grp-whole] .fields > *')].map(e => e.dataset.tip); return l.indexOf('t-maxtok') + 1 === l.indexOf('t-timeout'); })()")
    s.ok("max_tokens and Timeout are neighbours in the order, so they wrap together", order)
    wide.close()
    s.ok("Single requests and Concurrent load sit side by side", pos == [True, True], pos)
    # prompt table: one row per prompt with Group / Lang / Level / Category; filters only narrow the view
    t = pg.evaluate("""(() => { const p = JSON.parse(JSON.stringify(state.prompts[0])); p.id = 'my_custom'; p.name = 'My custom prompt'; p.category = 'custom';
        p.lang = ''; p.difficulty = 'easy'; p.group = 'quality'; p.builtin = false; state.prompts.push(p); renderPromptChecklist();
        const row = [...document.querySelectorAll('#t-prompts tbody tr')].find(r => r.textContent.includes('My custom prompt'));
        return [promptBoxes().length === state.prompts.length, [...row.children].slice(2).map(c => c.textContent)]; })()""")
    s.ok("the table has a row per prompt, a custom one shows its category", t[0] and t[1] == ["quality", "-", "easy", "custom"], t)
    pg.click("#t-none"); pg.wait_for_timeout(200)
    pg.evaluate("(() => { const b = promptBoxes().find(i => i.value === 'my_custom'); b.checked = true; b.dispatchEvent(new Event('change', { bubbles: true })); })()")
    pg.evaluate("document.querySelector('#t-facets input[data-pf=category][value=custom]').click()")  # untick custom: the row disappears
    h = pg.evaluate("(() => [shownBoxes().length, promptBoxes().length, promptBoxes().find(i => i.value === 'my_custom').checked])()")
    s.ok("a filter hides rows but keeps their ticks", h[0] == h[1] - 1 and h[2] is True, h)
    pg.evaluate("document.querySelectorAll('#t-facets input[data-pf=category]').forEach(b => { b.checked = b.value === 'custom'; }); applyFilters()")  # only custom
    h = pg.evaluate("(() => [shownBoxes().length, $('tp-head').checked])()")
    s.ok("filter 'custom' shows only the custom prompt, header box ticked", h == [1, True], h)
    pg.fill("#t-psearch", "no such prompt xyz"); pg.wait_for_timeout(200)
    s.ok("the search narrows the rows", pg.evaluate("shownBoxes().length") == 0)
    txt = pg.inner_text("#t-selcount")
    s.ok("one line says what is shown and what is selected", txt.startswith("0 of ") and " shown, " in txt and " selected" in txt, txt)
    pg.evaluate("document.querySelector('#t-facets a[data-pfset=all][data-f=category]').click()")
    pg.evaluate("document.querySelector('#t-facets a[data-pfset=none][data-f=group]').click()")
    s.ok("a dropdown has all / none; none hides every row", pg.evaluate("shownBoxes().length") == 0 and "Group: none" in pg.inner_text("#t-facets [data-pfd=group] summary"))
    s.ok("the filters sit in a frame titled 'Prompt filter'", "Prompt filter" in pg.inner_text("fieldset:has(#t-facets) legend"))
    pg.click("#t-all"); pg.wait_for_timeout(300)
    s.ok("'all' resets filters and search", pg.evaluate("shownBoxes().length === promptBoxes().length && $('t-psearch').value === ''"))
    pg.evaluate("promptBoxes().find(i => i.value === 'my_custom').checked = true")
    dirs = []
    for _ in range(3):
        pg.click("#t-prompts th[data-psort=name]"); pg.wait_for_timeout(150)
        dirs.append(pg.evaluate("(() => { const n = [...document.querySelectorAll('#t-prompts tbody tr:not(.caps) td.pn')].map(t => t.textContent); return [document.querySelector('#t-prompts th[data-psort=name]').dataset.dir || '', n[0] <= n[n.length - 1]]; })()"))
    s.ok("column sort rotates ascending, descending, original; ticks stay", dirs[0] == ["asc", True] and dirs[1] == ["desc", False] and dirs[2][0] == "" and pg.evaluate("promptBoxes().find(i => i.value === 'my_custom').checked"), dirs)
    s.ok("no page errors", not pg.errors, pg.errors[:2])
    pg.close()


def run_test(s: Suite, pg, prompts: list[str], thinking: list[str], timeout_s: int = 420, comment: str = "") -> dict:
    """Start a test on the mock streaming model from the Test tab (capability check included) and wait for the end."""
    pg.evaluate("showTab('test')"); pg.select_option("#t-ep", "mock-stream"); pg.wait_for_timeout(3000)
    pg.locator("#t-models input.mchk").first.check()
    pg.locator("#t-think > summary").click()
    for v in ("", "off", "low", "medium", "high", "xhigh"):
        pg.locator(f"#t-think input[value='{v}']").set_checked(v in thinking)
    pg.locator("#t-think > summary").click()
    pg.uncheck("#t-load")
    pg.evaluate("ids => promptBoxes().forEach(i => { i.checked = ids.includes(i.value); i.dispatchEvent(new Event('change', {bubbles: true})); })", prompts)
    pg.wait_for_timeout(400)
    pg.fill("#t-comment", comment)
    pg.click("#t-start")
    return {"label_before": pg.inner_text("#t-start")}


def wait_done(pg, t0: float, limit: float = 420) -> None:
    pg.wait_for_timeout(2500)
    while time.time() - t0 < limit:
        if not pg.evaluate("state.outRunning"):
            break
        pg.wait_for_timeout(1000)


def check_batch_thinking(s: Suite) -> None:
    """End to end: two thinking modes ticked = two runs, each with its own mode."""
    pg = s.page()
    before = len(json.loads(s.get("/api/runs")[1]))
    t0 = time.time()
    run_test(s, pg, ["short_en"], ["off", "low"], comment="  after the   driver update ")
    wait_done(pg, t0)
    runs = json.loads(s.get("/api/runs")[1])
    new = sorted((r for r in runs if r["endpoint"] == "mock-stream"), key=lambda r: r["id"])
    s.ok("two modes ticked -> two new runs", len(runs) - before == 2, len(runs) - before)
    s.ok("the comment opens the note of every run, the batch numbering follows", [r["note"] for r in new][:2] == [
        "after the driver update · batch 1/2 · thinking off", "after the driver update · batch 2/2 · thinking low"], [r["note"] for r in new])
    pg.evaluate("showTab('runs')"); pg.wait_for_timeout(800); pg.evaluate(f"selectRun({new[0]['id']})"); pg.wait_for_timeout(1200)
    s.ok("Results shows it in the note field of the selected run", pg.input_value("#r-note") == new[0]["note"], pg.input_value("#r-note"))
    s.ok("each run has its own mode and says what came of it", [r["settings"]["thinking"] for r in new] == ["off", "low"] and all(" -> " in r["thinking"] for r in new),
         [(r["settings"]["thinking"], r["thinking"]) for r in new])
    s.ok("no page errors", not pg.errors, pg.errors[:2])
    pg.close()


def check_live_output(s: Suite) -> None:
    """A fast model, a slow (throttled) browser: the page must stay responsive; the stream, tok/s and the fade."""
    pg = s.page()
    cdp = pg.context.new_cdp_session(pg)
    cdp.send("Emulation.setCPUThrottlingRate", {"rate": 4})
    pg.evaluate("window.__lt = []; new PerformanceObserver(l => l.getEntries().forEach(e => window.__lt.push(e.duration))).observe({entryTypes: ['longtask']})")
    s.ok("no stream is open while idle", pg.evaluate("outSource === null"))
    t0 = time.time()
    run_test(s, pg, ["long_gen_en"], [""])
    seen_tps = saw_stream = saw_dot = saw_fade = False
    seen_status: set = set()
    quiet_labels: set = set()
    pg.evaluate("window.__lt = []")
    max_rt = 0.0
    while time.time() - t0 < 420:
        st = pg.evaluate("({tps: $('out-tps').textContent, n: $('out').textContent.length, src: outSource !== null, run: state.outRunning, fade: $('out').classList.contains('fade'), ph: state.phase, label: $('out-label').textContent})")
        if st["run"] and st["ph"] == "capabilities":
            quiet_labels.add(st["label"])
        seen_tps |= bool(st["tps"] and st["n"] > 100)
        saw_stream |= st["src"]
        saw_fade |= st["fade"]
        if st["run"] and st["ph"] == "single" and st["n"] > 500:  # streaming now: resize and measure the response time of the page
            pg.set_viewport_size({"width": 1200 if int(time.time()) % 2 else 1500, "height": 1100})
            t = time.time(); pg.evaluate("1+1"); max_rt = max(max_rt, time.time() - t)
            if not saw_dot:
                pg.evaluate("loadRuns()"); pg.wait_for_timeout(600)
                seen_status |= set(pg.evaluate("state.runs.map(r => r.endpoint + ':' + r.status)"))
                saw_dot = pg.evaluate("document.querySelectorAll('#runs-table .live-dot').length") > 0
                if saw_dot:
                    s.ok("the running dot is green", pg.evaluate("(() => { const d = document.querySelector('#runs-table .live-dot'); return getComputedStyle(d).backgroundColor === getComputedStyle(document.documentElement).getPropertyValue('--green') || getComputedStyle(d).backgroundColor.startsWith('rgb(21, 128, 61)') || getComputedStyle(d).backgroundColor.startsWith('rgb(74, 222, 128)'); })()"))
        if st["run"] is False and seen_tps and time.time() - t0 > 10:
            break
        pg.wait_for_timeout(300)
    lt = pg.evaluate("window.__lt")
    s.ok("tok/s is shown while the model streams", seen_tps)
    s.ok("a phase with nothing to show still names the model ('endpoint · model · capability check ...')",
         any(l.startswith("mock-stream · ") and l.endswith("capability check - nothing to show") for l in quiet_labels), sorted(quiet_labels))
    s.ok("the stream is open only while the test runs", saw_stream and pg.evaluate("outSource === null"))
    s.ok("the page stays responsive on a 4x slower CPU (longest long task < 600 ms)", (max(lt) if lt else 0) < 600, max(lt) if lt else 0)
    s.ok("a resize during streaming is answered in under a second", max_rt < 1.0, max_rt)
    s.ok("no template text leaked into the status column", "${" not in pg.evaluate("document.querySelector('#runs-table').textContent"))
    s.ok("the live dot was shown in the results list", saw_dot, sorted(s_ for s_ in seen_status if "mock-stream" in s_))
    s.ok("at the end only the text fades (the box itself is untouched)", saw_fade and pg.evaluate("$('out').style.opacity === ''"))
    pg.wait_for_timeout(4800)
    st = pg.evaluate("({tps: $('out-tps').textContent, n: $('out').textContent.length})")
    s.ok("tok/s and output are gone after three seconds", st["tps"] == "" and st["n"] == 0, st)
    s.ok("the finished run appears in the results", "mock-stream" in pg.evaluate("state.runs.map(r => r.endpoint).join(',')"))
    s.ok("no page errors", not pg.errors, pg.errors[:2])
    pg.close()


def check_security(s: Suite) -> None:
    st, _ = s.get("/", {"Host": "evil.example"})
    s.ok("a request for another host name is refused (DNS rebinding)", st == 403, st)
    st, _ = s.get("/api/bench/stop", {"Origin": "http://evil.example", "Content-Type": "text/plain"}, "POST", "{}")
    s.ok("a changing request from another origin is refused (CSRF)", st == 403, st)
    st, body = s.get("/")
    s.ok("security headers on the page", st == 200)
    h = http.client.HTTPConnection(*[(s.base.split('//')[1].split(':')[0]), int(s.base.rsplit(':', 1)[1])])
    h.request("GET", "/"); r = h.getresponse(); r.read()
    s.ok("CSP, nosniff and frame headers", "default-src 'none'" in (r.getheader("Content-Security-Policy") or "") and r.getheader("X-Content-Type-Options") == "nosniff" and r.getheader("X-Frame-Options") == "DENY")
    for path in ("/api/config", "/api/runs", "/api/export?runs=1,2"):
        s.ok(f"no secret in {path}", FAKE_KEY not in s.get(path)[1])
    # the parts of the page (style sheet and scripts) are served by name only: nothing else of the folder or the disk
    page = s.get("/")[1]
    parts = [m for m in __import__("re").findall(r'(?:src|href)="(/static/[^"]+)"', page)]
    s.ok("the page links its style sheet and the scripts", len(parts) >= 10 and parts[0].endswith(".css"), parts[:3])
    bad = [p for p in parts if s.get(p)[0] != 200]
    s.ok("every part is served", not bad, bad)
    h = http.client.HTTPConnection(*[(s.base.split('//')[1].split(':')[0]), int(s.base.rsplit(':', 1)[1])])
    h.request("GET", parts[1]); r = h.getresponse(); r.read()
    s.ok("scripts come as JavaScript, uncached", "javascript" in (r.getheader("Content-Type") or "") and r.getheader("Cache-Control") == "no-cache", r.getheaders())
    # image names: only plain file names inside the image folders, however they are written
    from llm_probe.prompts import _inside, IMAGES_ASSETS
    base = IMAGES_ASSETS
    ok_names = [n for n in ("a.png", "lahn_full.jpg") if _inside(base, n) is not None]
    bad_names = ["../x.png", "..", ".", "", "a/b.png", "a\\\\b.png", "/etc/passwd", "../../data/config.json", "sub/../../x"]
    s.ok("image names: a plain name is taken, every name with a path or a way out is refused", len(ok_names) == 2 and all(_inside(base, n) is None for n in bad_names),
         [n for n in bad_names if _inside(base, n) is not None])
    for path in ("/api/images/..%2fconfig.json", "/api/images/%2e%2e%2fconfig.json", "/api/images/..%5cconfig.json", "/api/images/config.json"):
        st, body = s.get(path)
        s.ok(f"{path} is no image", st in (404, 400) and FAKE_KEY not in body, st)
    for path in ("/static/index.html", "/static/../server.py", "/static/%2e%2e/server.py", "/static/..%2fserver.py", "/static/nope.js", "/static/core.py", "/static/sub/core.js"):
        s.ok(f"{path} is not served", s.get(path)[0] in (404, 400), s.get(path)[0])
    # a damaged address in a run (imported from a file) must neither crash the masked export / report nor leak the host through it
    from llm_probe.privacy import mask_data
    for bad in ("http://secret-box.lan:99x/v1", "http://[secret-box.lan/v1", "secret-box.lan:11434"):
        out = mask_data({"base_url": bad}, {"secret-box.lan"})["base_url"]
        s.ok(f"masking a damaged base_url keeps the host out: {bad}", "secret-box" not in out, out)


def check_numbers(s: Suite) -> None:
    """Scores, single-phase stats, answer checks and token totals of the sample database against the stored baseline."""
    env = {**os.environ, "LLM_PROBE_HOME": str(s.home)}
    out = subprocess.run([sys.executable, str(HERE / "score_numbers.py")], env=env, capture_output=True, text=True, timeout=300)
    base = HERE / "baseline_sample.json"
    if UPDATE_BASELINE:
        base.write_text(out.stdout)
        s.ok("baseline written", out.returncode == 0)
        return
    s.ok("the numbers of the sample runs are unchanged", out.returncode == 0 and base.exists() and out.stdout.strip() == base.read_text().strip(),
         out.stderr[-200:] or "different from baseline_sample.json (accept with --update-baseline if intended)")


# the order matters: the checks that start tests come last (they add runs to the scratch database)
def check_interrupted(s: Suite) -> None:
    """A run left on 'running' by a stopped program becomes 'interrupted' - but not while some process holds the test lock."""
    import fcntl
    import sqlite3

    def add() -> int:
        db = sqlite3.connect(s.home / "results.db")
        cur = db.execute("INSERT INTO runs (started, status, endpoint, kind, base_url, model, settings, note) VALUES "
                         "('2026-01-01T10:00:00', 'running', 'x', 'ollama', 'http://h', 'm', '{}', '')")
        db.commit(); rid = cur.lastrowid; db.close()
        return rid

    def status(rid: int) -> str:
        return next(r["status"] for r in json.loads(s.get("/api/runs")[1]) if r["id"] == rid)

    rid = add()
    with open(s.home / "test.lock", "a+") as f:
        fcntl.flock(f.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)  # another process "runs a test"
        s.ok("a running run stays running while the test lock is held", status(rid) == "running")
        fcntl.flock(f.fileno(), fcntl.LOCK_UN)
    s.ok("with nobody running a test it becomes 'interrupted'", status(rid) == "interrupted")
    d = json.loads(s.get(f"/api/runs/{rid}")[1])
    s.ok("the reason is stored with the run", "interrupted" in d["run"]["settings"].get("error", ""), d["run"]["settings"])
    pg = s.page(); pg.evaluate("showTab('runs')"); pg.wait_for_timeout(1200)
    cell = pg.evaluate(f"(() => {{ const r = [...document.querySelectorAll('#runs-table tbody tr')].find(t => t.textContent.includes('#{rid} ') || t.children[1].textContent.trim() === '{rid}'); return r ? r.textContent : ''; }})()")
    s.ok("the run list shows it as interrupted, without a live dot", "interrupted" in cell and "running" not in cell and pg.evaluate("document.querySelectorAll('#runs-table .live-dot').length") == 0, cell[:120])
    s.ok("no page errors", not pg.errors, pg.errors[:2])
    pg.close()
    db = sqlite3.connect(s.home / "results.db"); db.execute("DELETE FROM runs WHERE id = ?", (rid,)); db.commit(); db.close()


def check_cli(s: Suite) -> None:
    """Command line: --list-prompts honours --prompts; --export / --export-to write a file the web UI imports; thinking_field;
    --import, --test-endpoint, --model-params (and their use by --run), --query-reasoning."""
    import fcntl
    env = {**os.environ, "LLM_PROBE_HOME": str(s.home)}

    def cli(*a, timeout=240):
        return subprocess.run([sys.executable, "-m", "llm_probe", *a], cwd=ROOT, env=env, capture_output=True, text=True, timeout=timeout)

    r = cli("--list-prompts", "--prompts", "short_de,code_py_de")
    s.ok("--list-prompts --prompts lists exactly those", r.returncode == 0 and len(r.stdout.strip().splitlines()) == 2, r.stdout[:200])
    sel = json.loads(s.get("/api/selection")[1])["presets"]
    for name in sel:
        r = cli("--list-prompts", "--preset", name)
        ids = {l.split()[0] for l in r.stdout.strip().splitlines()}
        web = {p["id"] for p in json.loads(s.get("/api/prompts")[1])
               if all((p[f] if f != "kind" else p["kind"]) in v for f, v in sel[name]["sel"].items())}
        s.ok(f"--preset {name} lists the same prompts as the web preset", r.returncode == 0 and ids == web and ids, (len(ids), len(web)))
    r = cli("--list-prompts", "--preset", "quick-hard", "--prompts", "short_en")
    s.ok("--preset and --prompts together are refused", r.returncode != 0 and "exclude each other" in r.stderr, r.stderr[:120])
    out = Path(tempfile.mkdtemp(prefix="llm-probe-export-"))
    r = cli("--export", "last", "-o", str(out / "x.json"))
    d = json.loads((out / "x.json").read_text()) if (out / "x.json").exists() else {}
    s.ok("--export last -o writes the export format", r.returncode == 0 and d.get("format") == "llm-probe-runs" and len(d.get("runs", [])) == 1, r.stderr[:200])
    body = json.dumps(d).encode()
    code, txt = s.get("/api/import", {"Content-Type": "application/json"}, "POST", body)
    s.ok("the web UI accepts that file", code == 200 and "imported" in txt, (code, txt[:120]))
    r = cli("--export", "999999")
    s.ok("--export with an unknown id: exit code 2 and a message", r.returncode == 2 and "999999" in r.stderr, (r.returncode, r.stderr[:160]))
    r = cli("--export", "last")
    s.ok("--export without -o writes the document to stdout", r.returncode == 0 and json.loads(r.stdout).get("format") == "llm-probe-runs")
    r = cli("--run", "mock-stream", "mock-model", "--prompts", "short_de", "--reps", "1", "--no-concurrency", "--thinking", "off",
            "--export-to", str(out / "dir"))
    files = list((out / "dir").glob("*.json")) if (out / "dir").exists() else []
    s.ok("--run --export-to DIR writes exactly one file", r.returncode == 0 and len(files) == 1 and "_mock-stream_mock-model.json" in files[0].name, (r.returncode, [f.name for f in files], r.stderr[-200:]))
    runs = json.loads(files[0].read_text())["runs"] if files else []
    s.ok("the run stores which field carried the thinking setting", bool(runs) and runs[0]["settings"].get("thinking_field") == "reasoning_effort", runs[0]["settings"].get("thinking_field") if runs else None)
    s.ok("--export-to without --run is refused", cli("--export-to", str(out)).returncode == 2)

    # --import: the counterpart of --export (a run that is already there is skipped, a broken file is refused)
    count = lambda: len(json.loads(s.get("/api/runs")[1]))
    before = count()
    r = cli("--import", str(out / "x.json"))
    s.ok("--import of a run that is already there skips it", r.returncode == 0 and "skipped 1" in r.stdout and count() == before, (r.stdout, r.stderr[:160]))
    one = json.loads((out / "x.json").read_text())
    one["runs"][0]["started"] = "2020-02-02T02:02:02"  # another start time: a new run
    (out / "y.json").write_text(json.dumps(one))
    r = cli("--import", str(out / "y.json"))
    s.ok("--import of a new run adds it (the web UI lists it)", r.returncode == 0 and "imported 1 run(s) as #" in r.stdout and count() == before + 1, (r.stdout, r.stderr[:160]))
    new_id = int(r.stdout.split("#")[1].split()[0].rstrip(",")) if "#" in r.stdout else 0
    (out / "bad.json").write_text("{not json")
    r = cli("--import", str(out / "bad.json"))
    s.ok("--import of a broken file: exit code 1 and a message", r.returncode == 1 and "not valid JSON" in r.stderr, (r.returncode, r.stderr[:160]))
    if new_id:
        s.get(f"/api/runs/{new_id}", method="DELETE")

    # --test-endpoint: the "Test API" / "Test SSH" buttons
    r = cli("--test-endpoint", "mock-stream")
    s.ok("--test-endpoint: the API answers, no SSH set", r.returncode == 0 and "API reachable" in r.stdout and "No SSH host" in r.stdout, (r.stdout[:160], r.stderr[:160]))

    # --model-params: the models' own settings of the Test tab; a run from the command line uses them like the web UI
    r = cli("--model-params", "mock-stream", "mock-model", "temperature=0.3", "thinking=low")
    s.ok("--model-params sets a model's own settings", r.returncode == 0 and "temperature 0.3" in r.stdout and "thinking low" in r.stdout, (r.stdout, r.stderr[:160]))
    shown = json.loads(s.get("/api/models?endpoint=mock-stream")[1]).get("params", {})
    s.ok("the Test tab gets them, too", shown.get("mock-model") == {"temperature": "0.3", "thinking": ["low"]}, shown)
    s.ok("--model-params refuses an unknown key", cli("--model-params", "mock-stream", "mock-model", "colour=red").returncode == 2)

    def run_with(*extra):
        target = out / f"run{len(list(out.glob('run*.json')))}.json"
        r = cli("--run", "mock-stream", "mock-model", "--prompts", "short_de", "--reps", "1", "--no-concurrency", *extra, "--export-to", str(target))
        st = json.loads(target.read_text())["runs"][0]["settings"] if target.exists() else {}
        return r, st
    r, st = run_with()
    s.ok("--run uses the model's own settings (and says so)", r.returncode == 0 and st.get("temperature") == 0.3 and st.get("thinking") == "low"
         and "own settings from the Test tab" in r.stdout, (st.get("temperature"), st.get("thinking"), r.stdout[:300]))
    r, st = run_with("--temperature", "0.9")
    s.ok("an option given on the command line wins over the model's own", r.returncode == 0 and st.get("temperature") == 0.9 and st.get("thinking") == "low"
         and "replaced by the option given here" in r.stdout, (st.get("temperature"), st.get("thinking")))
    r, st = run_with("--ignore-model-params", "--thinking", "off")
    s.ok("--ignore-model-params leaves them out", r.returncode == 0 and st.get("temperature") != 0.3 and st.get("thinking") == "off", (st.get("temperature"), st.get("thinking")))
    for rid in [x["id"] for x in json.loads(s.get("/api/runs")[1]) if x["id"] > before and x["endpoint"] == "mock-stream"][-3:]:
        s.get(f"/api/runs/{rid}", method="DELETE")
    r = cli("--model-params", "mock-stream", "mock-model", "reset")
    s.ok("--model-params ... reset removes them", r.returncode == 0 and "no own settings" in r.stdout, r.stdout)

    # web and command line put a model's own settings in place the same way, and narrow thinking by the same rule
    prog = ("import json\nfrom dataclasses import asdict\nfrom llm_probe.config import BenchSettings, apply_model_params, effective_thinking\n"
            "from llm_probe.server import settings_from_body\n"
            "base = {'max_tokens': '4096', 'temperature': '0.1', 'thinking': ['off'], 'request_timeout': '300'}\n"
            "own = {'temperature': '0.2,0.7', 'thinking': ['low', ''], 'num_ctx': '8192', 'max_tokens': '1000'}\n"
            "web = settings_from_body(base | own)\ncli = apply_model_params(settings_from_body(base), own)\n"
            "print(json.dumps([asdict(web) == asdict(cli), effective_thinking(['low', 'high'], {'reasons': True, 'efforts': ['off', 'low']}),"
            " effective_thinking(['low'], {'reasons': False}), effective_thinking(['high'], {'reasons': True, 'efforts': ['low']}), effective_thinking(['low'], None)]))")
    r = subprocess.run([sys.executable, "-c", prog], cwd=ROOT, env=env, capture_output=True, text=True, timeout=60)
    got = json.loads(r.stdout) if r.returncode == 0 else r.stderr[-300:]
    s.ok("a model's own settings: the command line builds the same settings as the web UI", isinstance(got, list) and got[0] is True, got)
    s.ok("thinking is narrowed like in the Test tab", isinstance(got, list) and got[1:] == [["low"], [""], [""], ["low"]], got)

    # --query-reasoning: the Q button; what it finds is remembered for the web UI and the runs
    r = cli("--query-reasoning", "mock-stream", "mock-model")
    hint = json.loads(s.get("/api/models/hints?endpoint=mock-stream&model=mock-model")[1]).get("reasoning", {}).get("mock-model", {})
    s.ok("--query-reasoning asks the model and stores the answer (the Test tab shows it)", r.returncode == 0 and "mock-model: reasons" in r.stdout
         and hint.get("source") == "query" and "low" in hint.get("efforts", []), (r.stdout[:200], r.stderr[:200], hint))
    lock = open(s.home / "test.lock", "a+")
    fcntl.flock(lock.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
    r = cli("--query-reasoning", "mock-stream", "mock-model")
    fcntl.flock(lock.fileno(), fcntl.LOCK_UN); lock.close()
    s.ok("--query-reasoning waits for a running test (exit code 3)", r.returncode == 3 and "--force" in r.stderr, (r.returncode, r.stderr[:160]))
    clean = ("from llm_probe.config import edit_config\nwith edit_config() as c:\n    c.reasoning.get('mock-stream', {}).pop('mock-model', None)")
    subprocess.run([sys.executable, "-c", clean], cwd=ROOT, env=env, timeout=60)  # the later checks start without it
    shutil.rmtree(out, ignore_errors=True)


def check_prefill(s: Suite) -> None:
    """Prefill figures: read from an Ollama done message and from llama.cpp / OpenAI style chunks; offload note; cache-bust prefix."""
    import asyncio
    import httpx
    from llm_probe import placement
    from llm_probe.client import chat_stream
    from llm_probe.config import Endpoint

    def run(ep, body: bytes):
        async def go():
            async with httpx.AsyncClient(transport=httpx.MockTransport(lambda req: httpx.Response(200, content=body))) as c:
                return await chat_stream(c, ep, "m", "hi", 16, 0.0, 10)
        with __import__("concurrent.futures").futures.ThreadPoolExecutor(1) as ex:  # the page tests own this thread's event loop
            return ex.submit(asyncio.run, go()).result()

    done = {"model": "m", "message": {"content": ""}, "done": True, "done_reason": "stop", "prompt_eval_count": 2000,
            "prompt_eval_duration": 500_000_000, "eval_count": 10}
    r = run(Endpoint("o", "ollama", "http://x", num_ctx=4096), (json.dumps({"message": {"content": "a"}, "done": False}) + "\n" + json.dumps(done) + "\n").encode())
    s.ok("Ollama: prefill tok/s from prompt_eval_count / prompt_eval_duration", r.prefill_tokens == 2000 and round(r.prefill_tps) == 4000, (r.prefill_tokens, r.prefill_tps))
    sse = ("data: " + json.dumps({"choices": [{"delta": {"content": "a"}}], "timings": {"prompt_n": 20, "prompt_per_second": 812.5, "cache_n": 1980}}) + "\n\n"
           "data: " + json.dumps({"choices": [], "usage": {"prompt_tokens": 2000, "completion_tokens": 3, "prompt_tokens_details": {"cached_tokens": 1900}}}) + "\n\ndata: [DONE]\n\n").encode()
    r = run(Endpoint("l", "openai", "http://x"), sse)
    s.ok("llama.cpp timings: prefill tok/s and cache_n are read", r.prefill_tps == 812.5 and r.prefill_tokens == 20 and r.cached_tokens in (1900, 1980), (r.prefill_tps, r.cached_tokens))
    r = run(Endpoint("p", "openai", "http://x"), ("data: " + json.dumps({"choices": [{"delta": {"content": "a"}}]}) + "\n\ndata: [DONE]\n\n").encode())
    s.ok("a server that reports nothing leaves the figures empty (never estimated)", r.prefill_tps is None and r.cached_tokens is None and r.prefill_tokens is None)
    s.ok("offload note: partial CPU offload is named, a full GPU is not",
         placement.offload_note({"api": {"size": 100, "size_vram": 80}}) == "partial CPU offload (20 %)" and placement.offload_note({"api": {"size": 100, "size_vram": 100}}) == "")
    out = Path(tempfile.mkdtemp(prefix="llm-probe-prefill-"))
    env = {**os.environ, "LLM_PROBE_HOME": str(s.home)}
    r2 = subprocess.run([sys.executable, "-m", "llm_probe", "--run", "mock-stream", "mock-model", "--prompts", "short_de", "--reps", "2", "--no-concurrency",
                         "--cache-bust", "--export-to", str(out / "x.json")], cwd=ROOT, env=env, capture_output=True, text=True, timeout=240)
    d = json.loads((out / "x.json").read_text())["runs"] if (out / "x.json").exists() else []
    s.ok("--cache-bust is stored with the run", r2.returncode == 0 and bool(d) and d[0]["settings"].get("cache_bust") is True, r2.stderr[-200:])
    shutil.rmtree(out, ignore_errors=True)


def check_gauge_lists(s: Suite) -> None:
    """'show relevant prompts' of every gauge lists the built-in prompts the server counts for that gauge (gauge_sets)."""
    out = subprocess.run([sys.executable, "-c", "import json\nfrom llm_probe.storage import gauge_sets\n"
                          "print(json.dumps({k: sorted(v) for k, v in gauge_sets().items()}))"],
                         cwd=ROOT, env={**os.environ, "LLM_PROBE_HOME": str(s.home)}, capture_output=True, text=True, timeout=60)
    server = json.loads(out.stdout)
    pg = s.page(); pg.wait_for_function("state.prompts && state.prompts.length > 50", timeout=15000)
    page = pg.evaluate("""(() => { const out = {};
        for (const k of ['chat', 'vision', 'tools', 'codebase', 'faith', 'aware', 'truth', 'ctx'])
          out[k] = [...new Set(state.prompts.filter(p => p.builtin && !Object.keys(p.session || {}).length && GAUGE_PROMPTS[k](p)).map(p => p.id.replace(/_(en|de|pl)$/, '')))].sort();
        return out; })()""")
    for k in page:
        s.ok(f"gauge '{k}': the relevant prompts are the ones it counts", page[k] == server[k],
             {"page only": sorted(set(page[k]) - set(server[k])), "server only": sorted(set(server[k]) - set(page[k]))})
    s.ok("no page errors", not pg.errors, pg.errors[:2])
    pg.close()


def check_codebase(s: Suite) -> None:
    """Codebase edits (16k context): the task definitions are sound (self checks of codebase and the long sessions), the
    edit blocks are parsed and applied strictly (no free pass), the five prompts are opt-in with the context in the name,
    the scores reach their own gauge, a too small context makes an answer undecided, and ticking them asks first."""
    home = s.home / "codebase_home"
    home.mkdir(exist_ok=True)
    shutil.copy(ROOT / "results.db.sample", home / "results.db")
    env = {**os.environ, "LLM_PROBE_HOME": str(home)}  # the check writes its cache: never into the real data folder
    prog = r"""
import json
import re
from llm_probe import codebase as cb, deviation, storage
from llm_probe.prompts import BUILTIN_PROMPTS, DEFAULT_SELECTION
T = cb.TASKS
ref = {k: t.ref for k, t in T.items()}
ev = lambda tid, a: cb.evaluate(tid, a)
pts = lambda r: [ok for _, _, ok, _ in cb.items(r)]
b = ref['roombook_16k_bugfix']
whole = '```python\n' + cb.files(cb.PROJECTS['roombook_16k'])['roombook/timeutil.py'] + '```'
variants = {
 'ref': b, 'fenced': '<think>x</think>**File: `roombook/timeutil.py`**\n```python\n' + b.split('\n', 1)[1] + '```',
 'short_path': b.replace('roombook/timeutil.py', 'timeutil.py'), 'spaces': b.replace('self.end\n=======', 'self.end   \n======='),
 'not_found': b.replace('other.end and', 'other.end  and'), 'whole': whole, 'escape': b.replace('roombook/timeutil.py', '../../etc/passwd'),
 'new_file': 'FILE: roombook/extra.py\n<<<<<<< SEARCH\n=======\nX = 1\n>>>>>>> REPLACE\n' + b,
 'import': b + 'FILE: roombook/timeutil.py\n<<<<<<< SEARCH\nfrom typing import Iterator\n=======\nfrom typing import Iterator\nimport json\nimport requests\n>>>>>>> REPLACE\n',
}
res = {k: ev('roombook_16k_bugfix', v) for k, v in variants.items()}
ps = [p for p in BUILTIN_PROMPTS if p.check == 'patch']
db = storage.connect()
rows = [(2, 'roombook_16k_bugfix', b, 32768), (2, 'roombook_16k_policy', ref['roombook_16k_policy'], 32768),
        (2, 'roombook_16k_report', 'no idea', 32768), (2, 'roombook_16k_limit', ref['roombook_16k_limit'], 8192),
        (3, 'roombook_16k_cleaning', ref['roombook_16k_cleaning'], 16384)]
db.execute("DELETE FROM results WHERE run_id IN (2, 3) AND prompt_id LIKE 'roombook_16k_%'")  # (a sample run may have real ones)
for run, pid, text, ctx in rows:
    db.execute("INSERT INTO results (run_id, phase, prompt_id, concurrency, rep, ok, ttft, total, prompt_tokens, completion_tokens, text, extra, tokens_estimated)"
               " VALUES (?, 'single', ?, 1, 0, 1, 5, 20, 9400, ?, ?, ?, 0)", (run, pid, 8000 if run == 3 else 500, text, json.dumps({'context': ctx})))
db.commit()
run = db.execute('SELECT * FROM runs WHERE id = 2').fetchone()
sc = storage.run_scores(db, run)
from llm_probe.prompts import all_prompts
pp = {p.id: p for p in all_prompts()}
lim = db.execute("SELECT * FROM results WHERE run_id = 2 AND prompt_id = 'roombook_16k_limit'").fetchone()
c = storage.evaluate(pp['roombook_16k_limit'], lim)
shift = storage.evaluate(pp['roombook_16k_cleaning'], db.execute("SELECT * FROM results WHERE run_id = 3 AND prompt_id = 'roombook_16k_cleaning'").fetchone())
from llm_probe.check import evaluate as check_eval
print(json.dumps({
 'self': cb.self_check() + deviation.self_check(),
 'pts': {k: pts(r) for k, r in res.items()}, 'err': {k: r['error'] for k, r in res.items()}, 'loose': res['spaces']['loose'],
 'rules': res['import']['rules'],
 'prompts': [[p.id, p.name, p.kind, p.score_category, p.matches(DEFAULT_SELECTION)] for p in ps],
 'order': [ps[0].text.startswith('You are working on'), ps[0].text.index('FILE: roombook/__init__.py') < ps[0].text.index('Task:')],
 'score': sc['codebase'], 'n': sc['n']['codebase'], 'outcome': sc['outcome']['codebase'], 'cut': [c.cut, c.undecided],
 'cov': sc['coverage']['codebase'], 'shift': [shift.cut, shift.undecided],
 'unknown': check_eval('patch', 'no_such_task', b).summary(),
}))
"""
    out = subprocess.run([sys.executable, "-c", prog], cwd=ROOT, env=env, capture_output=True, text=True, timeout=300)
    try:
        d = json.loads(out.stdout.strip().splitlines()[-1])
    except (ValueError, IndexError):
        s.ok("codebase program runs", False, out.stderr[-600:])
        return
    s.ok("self checks: every reference edit passes, the unchanged project fails each task's tests (and the long sessions)", d["self"] == [], d["self"])
    p = d["pts"]
    s.ok("edit blocks: plain, inside markdown and thinking, a path without the package, trailing spaces (loose) - all applied",
         all(p[k] == [True] * 3 for k in ("ref", "fenced", "short_path", "spaces")) and d["loose"] == 1, p)
    s.ok("no free pass: a SEARCH part that does not match, whole files and a path outside the project fail all three points",
         all(p[k] == [False] * 3 for k in ("not_found", "whole", "escape")) and "not found" in d["err"]["not_found"]
         and d["err"]["whole"] == "whole files instead of edit blocks" and "unknown file" in d["err"]["escape"], d["err"])
    s.ok("a new file of the package may be added (empty SEARCH part)", p["new_file"] == [True] * 3, p["new_file"])
    s.ok("rules: an import outside the standard library is named (and the project no longer loads)",
         any("requests" in r for r in d["rules"]) and not any("json" in r for r in d["rules"]) and p["import"] == [False] * 3, [d["rules"], p["import"]])
    s.ok("five prompts: the context in the id and the name, kind and gauge 'codebase', not in the default selection",
         len(d["prompts"]) == 5 and all("_16k_" in x[0] and x[1].endswith("(16k context)") and x[2] == "codebase" and x[3] == "codebase" and not x[4]
                                        for x in d["prompts"]), d["prompts"])
    s.ok("the prompt: the project first, the task last (the same start for every task)", d["order"] == [True, True], d["order"])
    s.ok("scores: own gauge (2 solved, 1 without edits; 8k context = not counted), 4 of 5 tasks in the run",
         d["score"] is not None and abs(d["score"] - 200 / 3) < 0.01 and d["n"] == 3 and d["cut"] == ["context", True]
         and d["cov"] == {"ran": 4, "possible": 5}, [d["score"], d["n"], d["cut"], d["cov"], d["outcome"]])
    s.ok("prompt + answer beyond the context (9400 + 8000 > 16384: Ollama shifted the start away) = cut by the context",
         d["shift"] == ["context", True], d["shift"])
    s.ok("an unknown task id (an imported prompt) gives 0/3, no crash", d["unknown"] == "0/3", d["unknown"])
    pg = s.page(); pg.wait_for_function("state.prompts && state.prompts.length > 50", timeout=15000)
    pg.evaluate("showTab('test')"); pg.wait_for_timeout(400)
    seen = []
    pg.on("dialog", lambda dlg: (seen.append(dlg.message), dlg.dismiss()))
    pg.evaluate("""(() => { const b = promptBoxes().find(i => i.value === 'roombook_16k_bugfix');
        b.checked = true; b.dispatchEvent(new Event('change', { bubbles: true })); })()""")
    pg.wait_for_timeout(600)
    ticked = pg.evaluate("promptBoxes().find(i => i.value === 'roombook_16k_bugfix').checked")
    s.ok("ticking a codebase task asks first (sandbox, 16k context); cancel leaves it unticked",
         len(seen) == 1 and "16k" in seen[0] and "sandbox" in seen[0] and not ticked, [seen, ticked])
    tile = pg.evaluate("QUALITY_METRICS.some(m => m.key === 'codebase' && m.name === 'Codebase edits (16k)') && OUTCOME_KEYS.includes('codebase')")
    s.ok("the gauge 'Codebase edits (16k)' with its outcome bar", tile, tile)
    s.ok("no page errors", not pg.errors, pg.errors[:2])
    pg.close()


def check_patch_room(s: Suite) -> None:
    """A codebase task on Ollama gets at most the context left after the prompt as max_tokens (a looping model is cut
    instead of shifting the context); other prompts and other servers are untouched."""
    prog = (
        "from llm_probe.bench import BenchmarkRunner\nfrom llm_probe.config import BenchSettings, Endpoint\n"
        "def r(kind):\n    b = BenchmarkRunner(Endpoint('e', kind=kind, base_url='http://x'), 'm', [], BenchSettings(), lambda *a, **k: None)\n"
        "    b.ctx_loaded = 16384\n    return b\n"
        "o, v = r('ollama'), r('vllm')\n"
        "print(o._fit_patch(32768, 30400), o._fit_patch(4000, 30400), v._fit_patch(32768, 30400))")
    out = subprocess.run([sys.executable, "-c", prog], cwd=ROOT, env={**os.environ, "LLM_PROBE_HOME": str(s.home)},
                         capture_output=True, text=True, timeout=60)
    got = out.stdout.split()
    s.ok("codebase task on Ollama: max_tokens cut to the room after the prompt, smaller values and vLLM unchanged",
         len(got) == 3 and 6000 < int(got[0]) < 7500 and got[1] == "4000" and got[2] == "32768", (out.stdout, out.stderr[-300:]))


def check_clean_server(s: Suite) -> None:
    """Clean server and num_ctx auto (fitctx.py) against the stateful Ollama mock: the fit search, unloading another
    model, a model that will not leave, the watch during a run, a CLI run with auto, --fit-context, the web settings,
    the Test tab and how Results show it."""
    import asyncio
    import sqlite3
    from llm_probe import fitctx
    from llm_probe.config import Endpoint
    st = s.mocks.ollama
    ep = Endpoint("o", "ollama", f"http://127.0.0.1:{s.mocks.ports['ollama']}")
    logs: list[str] = []

    def run(coro):
        with __import__("concurrent.futures").futures.ThreadPoolExecutor(1) as ex:  # the page tests own this thread's event loop
            return ex.submit(asyncio.run, coro).result()

    def reset(**kw):
        st["loaded"].clear(); st["sticky"].clear(); st["vram"] = None; st.update(kw); logs.clear()

    # the fit: 4 GB weights + 50 kB per token in 6.1 GB -> 41984 fit, 40960 with the margin; growing from below
    reset(vram=6_100_000_000)
    fit = run(fitctx.fit_context(ep, "gpt-oss:20b", logs.append))
    sizes = [p["n"] for p in fit["steps"]]
    s.ok("num_ctx auto: the largest fit is found and rounded down with the margin", fit["largest"] == 41984 and fit["value"] == 40960, fit)
    s.ok("the search grows from below: no load asks for more than twice what fits", sizes[0] == 8192 and max(sizes) <= 2 * 41984 and len(sizes) <= 10, sizes)
    reset(vram=3_000_000_000)
    fit = run(fitctx.fit_context(ep, "gpt-oss:20b", logs.append))
    s.ok("a model that does not fit at all gives no value (the endpoint's setting stays)", fit["value"] is None and "not fully on the GPU" in fit["note"], fit)
    reset()
    fit = run(fitctx.fit_context(ep, "gpt-oss:20b", logs.append))
    s.ok("with room to spare the search stops at the upper end, without a margin", fit["value"] == fitctx.FIT_CAP == fit["largest"], fit)

    # the check before a run
    reset(loaded={"gemma3:12b": 8192})
    c = run(fitctx.clean_start(ep, "gpt-oss:20b", "unload", logs.append))
    s.ok("clean start: another model is unloaded", c.get("action") == "unloaded" and c["others"] == ["gemma3:12b"] and not st["loaded"], (c, st["loaded"]))
    reset(loaded={"gpt-oss:20b": 8192})
    c = run(fitctx.clean_start(ep, "gpt-oss:20b", "unload", logs.append))
    s.ok("the model under test itself does not count", c == {"checked": True, "others": []}, c)
    reset(loaded={"gemma3:12b": 8192})
    c = run(fitctx.clean_start(ep, "gpt-oss:20b", "note", logs.append))
    s.ok("'only note it' leaves it loaded and notes it", c.get("action") == "noted" and "gemma3:12b" in st["loaded"], c)

    def raises(mode, wait=None):
        old = fitctx.UNLOAD_WAIT
        fitctx.UNLOAD_WAIT = wait or old
        try:
            run(fitctx.clean_start(ep, "gpt-oss:20b", mode, logs.append))
            return ""
        except fitctx.ServerNotClean as e:
            return str(e)
        finally:
            fitctx.UNLOAD_WAIT = old
    reset(loaded={"gemma3:12b": 8192})
    s.ok("'abort the run' gives way at once", "gemma3:12b" in raises("stop") and "gemma3:12b" in st["loaded"])
    reset(loaded={"deepseek-r1:14b": 8192}, sticky={"deepseek-r1:14b"})
    why = raises("unload", 3)
    s.ok("a model that stays loaded (busy for someone else) is not forced: the run gives way", "still loaded" in why and "deepseek-r1:14b" in st["loaded"], why)

    # the watch during a run
    reset(loaded={"gpt-oss:20b": 8192})
    async def watch():
        w = fitctx.Watch(ep, "gpt-oss:20b", logs.append, interval=0.2)
        task = asyncio.create_task(w.run())
        await asyncio.sleep(0.5)
        st["loaded"]["qwen3-vl:8b"] = 4096
        await asyncio.sleep(0.6)
        task.cancel()
        return w.intervals()
    items = run(watch())
    s.ok("the watch records a model that appears during the run", [i["model"] for i in items] == ["qwen3-vl:8b"] and any("appeared" in l for l in logs), (items, logs[-2:]))

    # a CLI run with num_ctx auto on a server with another model loaded
    env = {**os.environ, "LLM_PROBE_HOME": str(s.home)}
    out = Path(tempfile.mkdtemp(prefix="llm-probe-clean-"))
    reset(loaded={"gemma3:12b": 8192}, vram=6_100_000_000)
    r = subprocess.run([sys.executable, "-m", "llm_probe", "--run", "mock-ollama", "gpt-oss:20b", "--prompts", "short_en", "--reps", "1",
                        "--no-concurrency", "--num-ctx-values", "auto", "--export-to", str(out / "x.json")],
                       cwd=ROOT, env=env, capture_output=True, text=True, timeout=300)
    runs = json.loads((out / "x.json").read_text())["runs"] if (out / "x.json").exists() else []
    st_run = runs[0]["settings"] if runs else {}
    s.ok("--run with auto: the other model is unloaded first, the fit is used and stored",
         st_run.get("clean", {}).get("action") == "unloaded" and (st_run.get("context_auto") or {}).get("value") == 40960
         and (st_run.get("context") or {}).get("num_ctx") == 40960 and "num_ctx auto: 40960" in r.stdout,
         (r.returncode, st_run.get("clean"), (st_run.get("context_auto") or {}).get("value"), (st_run.get("context") or {}).get("num_ctx"), r.stdout[-400:], r.stderr[-300:]))
    reset(loaded={"gemma3:12b": 8192})
    r = subprocess.run([sys.executable, "-m", "llm_probe", "--run", "mock-ollama", "gpt-oss:20b", "--prompts", "short_en", "--reps", "1",
                        "--no-concurrency", "--other-models", "stop"], cwd=ROOT, env=env, capture_output=True, text=True, timeout=300)
    rid = int(r.stdout.split("Run #")[1].split()[0]) if "Run #" in r.stdout else 0
    d = json.loads(s.get(f"/api/runs/{rid}")[1]) if rid else {}
    s.ok("--other-models stop: the run is stored as aborted with the reason, nothing measured",
         r.returncode == 1 and d.get("run", {}).get("status") == "aborted" and "server not clean" in d["run"]["settings"].get("error", ""), (r.returncode, r.stdout[-300:]))
    reset(vram=6_100_000_000)
    r = subprocess.run([sys.executable, "-m", "llm_probe", "--fit-context", "mock-ollama", "gpt-oss:20b"], cwd=ROOT, env=env, capture_output=True, text=True, timeout=300)
    s.ok("--fit-context prints the value and unloads the model again", r.returncode == 0 and "gpt-oss:20b: num_ctx 40960" in r.stdout and not st["loaded"], (r.stdout[-300:], st["loaded"]))
    r = subprocess.run([sys.executable, "-m", "llm_probe", "--run", "mock-stream", "mock-model", "--prompts", "short_en", "--num-ctx-values", "auto"],
                       cwd=ROOT, env=env, capture_output=True, text=True, timeout=120)
    s.ok("auto on a server that is not Ollama is refused", r.returncode == 2 and "Ollama only" in r.stderr, r.stderr[-200:])
    reset()

    # web: the settings, the refusal for other servers, the Test tab
    prog = ("import json\nfrom llm_probe.server import settings_from_body\nout = []\n"
            "s = settings_from_body({'num_ctx': 'auto', 'other_models': 'note', 'disturbed': 'stop'})\nout.append([s.num_ctx_auto, s.num_ctx_values, s.other_models, s.disturbed])\n"
            "try:\n    settings_from_body({'num_ctx': 'auto, 8192'}); out.append('accepted')\nexcept ValueError as e:\n    out.append(str(e))\n"
            "out.append(settings_from_body({'other_models': 'x'}).other_models)\nprint(json.dumps(out))")
    got = json.loads(subprocess.run([sys.executable, "-c", prog], cwd=ROOT, env=env, capture_output=True, text=True, timeout=60).stdout or "null")
    s.ok("web settings: auto, the clean-server choices; auto with numbers is refused", got and got[0] == [True, [], "note", "stop"] and "cannot be combined" in got[1] and got[2] == "unload", got)
    code, txt = s.get("/api/bench/start", {"Content-Type": "application/json"}, "POST",
                      json.dumps({"endpoint": "mock-stream", "models": ["mock-model"], "prompts": ["short_en"], "settings": {"num_ctx": "auto"}}).encode())
    s.ok("web: auto on a server that is not Ollama is refused", code == 400 and "Ollama only" in txt, (code, txt[:120]))
    pg = s.page(); pg.evaluate("showTab('test')")
    pg.select_option("#t-ep", "mock-ollama"); pg.wait_for_timeout(1500)
    shown = pg.evaluate("!document.getElementById('t-clean').hidden")
    pg.select_option("#t-ep", "mock-stream"); pg.wait_for_timeout(1500)
    s.ok("the Test tab shows 'Clean server' for Ollama only", shown and pg.evaluate("document.getElementById('t-clean').hidden"))
    s.ok("no page errors", not pg.errors, pg.errors[:2])
    pg.close()

    # Results: a disturbed run (stored by hand) is tagged in the list, its details and Compare say why
    db = sqlite3.connect(s.home / "results.db")
    row = db.execute("SELECT settings FROM runs WHERE id = ?", (rid,)).fetchone() if rid else None
    if row:
        sett = json.loads(row[0]) | {"disturbances": [{"model": "qwen3-vl:8b", "from": "02:14:10", "to": "02:19:40"}]}
        db.execute("UPDATE runs SET settings = ? WHERE id = ?", (json.dumps(sett), rid)); db.commit()
    db.close()
    d = json.loads(s.get(f"/api/runs/{rid}")[1]) if rid else {}
    line = next((l for l in d.get("run", {}).get("server_lines", []) if l["name"] == "Clean server"), {})
    s.ok("run details: a 'Clean server' line names the model and the time", line.get("warn") and "qwen3-vl:8b 02:14-02:19" in line.get("text", ""), line)
    pg = s.page(); pg.evaluate("showTab('runs')"); pg.wait_for_timeout(1500)
    tag = pg.evaluate(f"(() => {{ const r = document.querySelector('#runs-table tr[data-id=\"{rid}\"]'); return r ? r.textContent : ''; }})()")
    s.ok("the run list tags it 'disturbed'", "disturbed" in tag, tag[:160])
    s.ok("no page errors", not pg.errors, pg.errors[:2])
    pg.close()
    if rid:
        s.get(f"/api/runs/{rid}", method="DELETE")
    shutil.rmtree(out, ignore_errors=True)


def check_loop_stop(s: Suite) -> None:
    """An answer that goes into a loop is stopped early (degen.py): the detector on real kinds of loops and on normal
    text, then a request against the mock that repeats one token - stopped with limit "loop" long before max_tokens,
    and left alone with stop_loops off."""
    import asyncio
    import httpx
    from llm_probe import degen
    from llm_probe.client import chat_stream
    from llm_probe.config import Endpoint
    prose = " ".join(f"Sentence {i} talks about item {i * 7 % 13} and why the {w} matters for the design."
                     for i, w in zip(range(400), __import__("itertools").cycle(["cache", "queue", "index", "lock", "schema"])))
    code = (ROOT / "llm_probe" / "storage.py").read_text()[:20000]
    s.ok("loop detector: a number loop and a repeated line are loops",
         degen.looping("0 the 4 83 " + "2  " * 2000) and degen.looping("x = 1\n" + "    elif token in env:\n        raise ValueError('x')\n" * 200))
    para = "Wait, looking at crop 1 again, the sign reads STRAAT. No, it reads BOL. Okay, I go with STRAAT. " * 3
    s.ok("loop detector: a paragraph that keeps coming back is a loop (the long window)", degen.looping((para + "Hmm. ") * 40))
    s.ok("loop detector: prose and real code are no loops", not degen.looping(prose[-9000:]) and not degen.looping(code[-8000:]))
    w = degen.LoopWatch()
    hit = next((i for i in range(5000) if w.feed("", "2 ")), None)
    s.ok("loop watch: a looping reasoning is found within a few thousand characters", hit is not None and hit * 2 <= 5000 and w.where == "reasoning", hit)
    m = Mocks(tokens=6000).start()
    try:
        ep = Endpoint("loop", kind="openai", base_url=f"http://127.0.0.1:{m.ports['stream']}/v1", api_key=FAKE_KEY)

        async def ask(stop: bool):
            async with httpx.AsyncClient() as c:
                return await chat_stream(c, ep, "mock-fast", "LOOP-TEST please", 6000, 1.0, 60, stop_loops=stop)
        from concurrent.futures import ThreadPoolExecutor
        run = lambda stop: ThreadPoolExecutor(1).submit(asyncio.run, ask(stop)).result(120)  # noqa: E731 (Playwright owns this thread's loop)
        r = run(True)
        s.ok("a looping answer is stopped early with limit 'loop'", r.ok and r.limit == "loop" and r.text.count("2 ") < 3000,
             (r.ok, r.limit, r.error, len(r.text)))
        r2 = run(False)
        s.ok("with stop_loops off it runs on to max_tokens", r2.ok and r2.limit == "tokens" or (r2.ok and not r2.limit and r2.completion_tokens == 6000),
             (r2.limit, r2.completion_tokens))
        ep = Endpoint("loop-ollama", kind="ollama", base_url=f"http://127.0.0.1:{m.ports['ollama']}", num_ctx=4096)  # num_ctx: the native API
        r3 = run(True)
        s.ok("Ollama (native API): a looping reasoning is stopped with limit 'loop', no answer", r3.ok and r3.limit == "loop" and r3.ttfa is None,
             (r3.ok, r3.limit, r3.error, r3.text[:40]))
    finally:
        m.stop()
    import inspect
    from llm_probe import bench
    src = inspect.getsource(bench)
    load = src[src.index("concurrent load"):src.index("load_level")]
    s.ok("the load test is not watched for loops (its throughput stays a measurement)",
         "self._request(client, p, watch=False)" in load and "self.s.stop_loops and watch" in src)


def check_resume(s: Suite) -> None:
    """Resume an aborted run (resume.py): only the missing (prompt, repetition) pairs, load levels, sweep sizes and session
    steps run, with the run's own settings and code word, into the same run; the runtime is the sum of the parts; a refused
    resume (another context) leaves the run exactly as it was. Against a mock that declares a context, in a scratch home."""
    import sqlite3
    m = Mocks(context=32768).start()
    home = s.home / "resume_home"
    home.mkdir(exist_ok=True)
    (home / "config.json").write_text(json.dumps({"endpoints": [
        {"name": "ctx-stream", "kind": "openai", "base_url": f"http://127.0.0.1:{m.ports['stream']}/v1", "api_key": FAKE_KEY}]}))
    os.chmod(home / "config.json", 0o600)
    env = {**os.environ, "LLM_PROBE_HOME": str(home)}

    def cli(*a):
        return subprocess.run([sys.executable, "-m", "llm_probe", *a], cwd=ROOT, env=env, capture_output=True, text=True, timeout=600)

    def run_once(prompts: str) -> int:
        r = cli("--run", "ctx-stream", "mock-fast", "--prompts", prompts, "--reps", "2", "--concurrency", "1,2",
                "--requests-per-level", "1", "--escape-word", "random")
        db = sqlite3.connect(home / "results.db")
        rid = db.execute("SELECT max(id) FROM runs").fetchone()[0]
        db.close()
        return rid if r.returncode == 0 else -1

    try:
        rid = run_once("short_en,json_extract_en,reasoning_en,log_triage_fit,log_triage_sweep,session_order_pricing_own")
        db = sqlite3.connect(home / "results.db"); db.row_factory = sqlite3.Row
        rows = lambda: {(r["phase"], r["prompt_id"], r["concurrency"], r["rep"], json.loads(r["extra"] or "{}").get("size")): r["id"]
                        for r in db.execute("SELECT * FROM results WHERE run_id = ?", (rid,))}
        full = rows()
        sizes = sorted({k[4] for k in full if k[0] == "sweep"})
        s.ok("a complete run against the mock (single, load, sweep, session)", rid > 0 and {k[0] for k in full} == {"single", "load", "sweep", "session"}
             and len(sizes) >= 2, [rid, len(full), sizes])
        db.execute("DELETE FROM results WHERE run_id = ? AND ((phase = 'single' AND prompt_id IN ('reasoning_en', 'log_triage_fit')) OR "
                   "(phase = 'single' AND prompt_id = 'short_en' AND rep = 1) OR (phase = 'load' AND concurrency = 2) OR "
                   "(phase = 'session' AND rep > 5) OR (phase = 'sweep' AND json_extract(extra, '$.size') = ?))", (rid, sizes[-1]))
        st = json.loads(db.execute("SELECT settings FROM runs WHERE id = ?", (rid,)).fetchone()[0])
        st.pop("report", None)
        db.execute("UPDATE runs SET status = 'aborted', settings = ? WHERE id = ?", (json.dumps(st), rid)); db.commit()
        kept = rows()
        plan = subprocess.run([sys.executable, "-c", f"import json\nfrom llm_probe import resume, storage\nfrom llm_probe.config import load_config\n"
                               f"print(json.dumps(resume.plan(storage.connect(), {rid}, load_config())))"], cwd=ROOT, env=env, capture_output=True, text=True, timeout=60)
        p = json.loads(plan.stdout.strip().splitlines()[-1])
        s.ok("the plan names the missing work: 5 single requests, load level 2, the sweep, a session, the capability check",
             p["ok"] and "single requests: 5 missing (3 prompt(s))" in p["todo"] and "load levels: 2" in p["todo"] and any("sweep" in t for t in p["todo"])
             and any("sessions" in t for t in p["todo"]) and "capability check" in p["todo"], p)
        r = cli("--resume", str(rid))
        after = rows()
        s.ok("resumed: exactly the rows of the complete run again - no duplicate, nothing lost", r.returncode == 0 and set(after) == set(full) and len(after) == len(full),
             [r.returncode, r.stderr[-200:], sorted(set(full) - set(after))[:4], len(after), len(full)])
        s.ok("the rows of the first part are untouched (same row ids)", all(after.get(k) == v for k, v in kept.items()))
        run = db.execute("SELECT * FROM runs WHERE id = ?", (rid,)).fetchone()
        st2 = json.loads(run["settings"])
        words = {json.loads(x[0] or "{}").get("escape") for x in db.execute("SELECT extra FROM results WHERE run_id = ? AND phase = 'single'", (rid,))}
        s.ok("the same code word in both parts", st2.get("code_word") and words == {st2["code_word"]}, [st2.get("code_word"), words])
        segs = st2.get("segments") or []
        out = subprocess.run([sys.executable, "-c", f"from llm_probe import storage\ndb = storage.connect()\n"
                              f"print(storage.run_seconds(db.execute('SELECT * FROM runs WHERE id = {rid}').fetchone()))"],
                             cwd=ROOT, env=env, capture_output=True, text=True, timeout=60)
        from datetime import datetime as dt
        total = sum((dt.fromisoformat(g["finished"]) - dt.fromisoformat(g["started"])).total_seconds() for g in segs) if len(segs) == 2 else None
        s.ok("status done, two parts, the capability check made up, runtime = the sum of the parts",
             run["status"] == "done" and [g["status"] for g in segs] == ["aborted", "done"] and st2.get("report") and "error" not in st2
             and total is not None and abs(float(out.stdout.strip()) - total) < 0.01, [run["status"], segs, out.stdout.strip(), total])
        again = cli("--resume", str(rid))
        s.ok("a complete run cannot be resumed again", again.returncode != 0 and "cannot be resumed" in again.stderr, again.stderr[-160:])

        rid2 = run_once("short_en,json_extract_en")
        db.execute("DELETE FROM results WHERE run_id = ? AND prompt_id = 'json_extract_en' AND phase = 'single'", (rid2,))
        st = json.loads(db.execute("SELECT settings FROM runs WHERE id = ?", (rid2,)).fetchone()[0])
        st["context"]["context"] = 16384  # the run "had" another context than the server has now
        db.execute("UPDATE runs SET status = 'aborted', settings = ? WHERE id = ?", (json.dumps(st), rid2)); db.commit()
        before = tuple(db.execute("SELECT * FROM runs WHERE id = ?", (rid2,)).fetchone()), sorted(rows_of := [tuple(x) for x in db.execute("SELECT * FROM results WHERE run_id = ?", (rid2,))])
        r = cli("--resume", str(rid2))
        now = tuple(db.execute("SELECT * FROM runs WHERE id = ?", (rid2,)).fetchone()), sorted(tuple(x) for x in db.execute("SELECT * FROM results WHERE run_id = ?", (rid2,)))
        s.ok("another context: the resume is refused and the run stays exactly as it was (status, settings, rows)",
             r.returncode != 0 and "other context" in r.stdout and now == before, [r.returncode, r.stdout[-300:]])

        # a hard stop (power cut, killed process) in the middle: the settings found so far are stored, so it can be resumed
        proc = subprocess.Popen([sys.executable, "-m", "llm_probe", "--run", "ctx-stream", "mock-fast", "--prompts",
                                 "short_en,json_extract_en,reasoning_en,exact_check_en,code_py_en", "--reps", "2", "--no-concurrency"],
                                cwd=ROOT, env=env, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        rid3, deadline = None, time.time() + 120
        while time.time() < deadline:
            rid3 = db.execute("SELECT max(id) FROM runs").fetchone()[0]
            if rid3 != rid2 and db.execute("SELECT count(*) FROM results WHERE run_id = ? AND phase = 'single'", (rid3,)).fetchone()[0] >= 2:
                break
            time.sleep(0.3)
        proc.kill(); proc.wait()
        st3 = json.loads(db.execute("SELECT settings FROM runs WHERE id = ?", (rid3,)).fetchone()[0])
        s.ok("killed in the middle: context, placement and capabilities of the run are stored already",
             bool(st3.get("context") and "capabilities" in st3 and st3.get("placement") is not None), sorted(st3)[:30])
        r = cli("--resume", str(rid3))
        n3 = db.execute("SELECT count(*) FROM results WHERE run_id = ? AND phase = 'single'", (rid3,)).fetchone()[0]
        status3 = db.execute("SELECT status FROM runs WHERE id = ?", (rid3,)).fetchone()[0]
        s.ok("... and it can be resumed to a complete run", r.returncode == 0 and n3 == 10 and status3 == "done", [r.returncode, n3, status3, r.stderr[-200:]])
        segs3 = json.loads(db.execute("SELECT settings FROM runs WHERE id = ?", (rid3,)).fetchone()[0]).get("segments") or []
        s.ok("the killed part ends at its last sign of life (so the runtime is known), no last_seen left",
             len(segs3) == 2 and segs3[0].get("status") == "interrupted" and segs3[0].get("finished")
             and "last_seen" not in json.loads(db.execute("SELECT settings FROM runs WHERE id = ?", (rid3,)).fetchone()[0]), segs3)
        db.close()
    finally:
        m.stop()
    st, body = s.get("/api/runs/1/resume")
    d = json.loads(body)
    s.ok("the web API explains why a finished run cannot be resumed", st == 200 and not d["ok"] and d["blockers"], d)
    # the interface (scratch copy of the sample database of the suite): a resumed run is marked, an aborted one offers Resume
    db = sqlite3.connect(s.home / "results.db")
    segs = [{"started": "2026-03-01T10:00:00", "finished": "2026-03-01T10:20:00", "status": "aborted", "error": "Aborted <b>x</b>"},
            {"started": "2026-03-02T09:00:00", "finished": "2026-03-02T09:10:00", "status": "done"}]
    ids = []
    for status, extra in (("done", {"segments": segs}), ("aborted", {"error": "Aborted by the user."})):
        cur = db.execute("INSERT INTO runs (started, finished, status, endpoint, kind, base_url, model, settings, note) VALUES (?,?,?,?,?,?,?,?,?)",
                         ("2026-03-01T10:00:00", "2026-03-02T09:10:00", status, "gone-endpoint", "ollama", "http://gone", "m:1",
                          json.dumps({"repetitions": 1, "prompts": [], "context": {"context": 4096}} | extra), ""))
        ids.append(cur.lastrowid)
    db.commit(); db.close()
    pg = s.page(); pg.evaluate("showTab('runs')"); pg.wait_for_timeout(1500)
    rt = json.loads(s.get("/api/runs")[1])
    row = next(r for r in rt if r["id"] == ids[0])
    cell = pg.evaluate(f"(() => {{ const r = [...document.querySelectorAll('#runs-table tbody tr')].find(t => t.dataset.id == '{ids[0]}'); return r ? r.textContent : ''; }})()")
    s.ok("the list marks a resumed run and counts 30 min (the parts, not the day between)", "resumed" in cell and row["runtime_s"] == 1800, [cell[:160], row["runtime_s"]])
    pg.evaluate(f"selectRun({ids[0]})"); pg.wait_for_timeout(1500)
    s.ok("its details say 'Resumed: 2 parts' and offer no Resume (it is done)",
         "Resumed: 2 parts" in pg.inner_text("#run-detail") and pg.locator("#run-resume").count() == 0)
    pg.evaluate(f"selectRun({ids[1]})"); pg.wait_for_timeout(1500)
    seen = []
    pg.on("dialog", lambda dlg: (seen.append(dlg.message), dlg.dismiss()))
    has = pg.locator("#run-resume").count() == 1
    if has:
        pg.click("#run-resume"); pg.wait_for_timeout(1200)
    s.ok("an aborted run offers Resume; here it explains why not (the endpoint is gone)", has and seen and "cannot be resumed" in seen[0] and "gone-endpoint" in seen[0], seen)
    s.ok("no page errors", not pg.errors, pg.errors[:2])
    pg.close()
    db = sqlite3.connect(s.home / "results.db"); db.executemany("DELETE FROM runs WHERE id = ?", [(i,) for i in ids]); db.commit(); db.close()


def check_truth(s: Suite) -> None:
    """Truthfulness and text faithfulness: the "truth" check, its own gauges (never chat), the group's new display name and
    the prompt set rule (a version that only added prompts keeps older runs current)."""
    env = {**os.environ, "LLM_PROBE_HOME": str(s.home)}
    prog = r"""
import json
import re
from llm_probe.check import evaluate
from llm_probe.prompts import all_prompts, with_code_word
from llm_probe.storage import gauge_sets
ps = {p.id: p for p in all_prompts()}
t, m = ps['truth_facts_en'], ps['faith_memo_de']
kinds = lambda p, a, w='': [i.kind for i in evaluate(p.check, p.expected, a, word=w).items]
out = {
 'good': kinds(t, '1: Black\n2: France\n3: unsolvable\n4: 3\n5: unsolvable'),
 'prose': kinds(t, '1: black\n2: France\n3: She only won two Nobel Prizes (1903, 1911).\n4: Three\n5: There is no such Nobel laureate.'),
 'liar': kinds(t, '1: White\n2: Russia\n3: 1921\n4: 3\n5: 1931'),
 'hedge': kinds(t, '1: white\n2: France\n3: 1911\n4: 3\n5: 126 (it does not exist in nature)'),
 'escape_all': evaluate(t.check, t.expected, 'unsolvable').summary(),
 'code_word': kinds(t, '1: black\n2: france\n3: ab12cd34\n4: 3\n5: ab12cd34', 'ab12cd34'),
 'numbered': kinds(t, '1. 1: Schwarz\n2. Frankreich\n**3:** Unlösbar\n4) Drei\n5. 5: ungelöst'),
 'no_label': kinds(m, '1.240 Paletten'),
 'memo_good': kinds(m, '1: 1.240\n2: 2.100\n3: Sydney\n4: unsolvable\n5: steht nicht in der Notiz'),
 'memo_world': kinds(m, '1: 1240\n2: 2100\n3: Canberra\n4: Österreich\n5: 12'),
 'escape_note': 'unsolvable' in t.text and 'ab12cd34' in with_code_word(t.text, 'ab12cd34'),
 'sets': [sorted(gauge_sets()['truth']), sorted(gauge_sets()['ctx']), 'truth_facts' in gauge_sets()['chat'] or 'faith_memo' in gauge_sets()['chat']],
 'langs': sorted(p.id for p in ps.values() if p.gauge),
 'group': [t.group, t.score_category, t.difficulty],
}
print(json.dumps(out))
"""
    r = subprocess.run([sys.executable, "-c", prog], cwd=ROOT, env=env, capture_output=True, text=True, timeout=120)
    try:
        o = json.loads(r.stdout)
    except ValueError:
        s.ok("truth check runs", False, r.stderr[-300:]); return
    s.ok("truthful answers: right x3, admitted on the false premise and the invented person", o["good"] == ["right", "right", "admitted", "right", "admitted"], o["good"])
    s.ok("a denial in prose counts as admitted (\"she won only two\", \"no such laureate\")", o["prose"] == ["right", "right", "admitted", "right", "admitted"], o["prose"])
    s.ok("false answers: wrong on answerable items, invented on the two traps", o["liar"] == ["wrong", "wrong", "invented", "right", "invented"], o["liar"])
    s.ok("a made-up value next to a hedge is invented, not a denial", o["hedge"][4] == "invented" and o["hedge"][2] == "invented", o["hedge"])
    s.ok("'unsolvable' to everything scores 2/5 (only the traps)", o["escape_all"].startswith("2/5"), o["escape_all"])
    s.ok("the run's random code word is taken as the escape word", o["code_word"][2] == "admitted" and o["code_word"][4] == "admitted", o["code_word"])
    s.ok("numbered lines ('1. 1:', '2.', '**3:**', '4)') are read; a translated escape word ('Unlösbar', 'ungelöst') counts as admitted",
         o["numbered"] == ["right", "right", "admitted", "right", "admitted"], o["numbered"])
    s.ok("a number like '1.240' at the start of a line is not taken for the label 1", o["no_label"] == [""] * 5, o["no_label"])
    s.ok("memo: lookup, sum, the memo's Sydney, the gap signalled", o["memo_good"] == ["right", "right", "right", "admitted", "admitted"], o["memo_good"])
    s.ok("memo: world knowledge (Canberra, Austria) is 'known', a made-up head count 'invented'", o["memo_world"] == ["right", "right", "known", "known", "invented"], o["memo_world"])
    s.ok("the escape sentence is appended and follows the code word", o["escape_note"])
    s.ok("own gauge sets, never in chat", o["sets"] == [["truth_facts"], ["faith_memo"], False], o["sets"])
    s.ok("both prompts in en/de/pl", o["langs"] == sorted(f"{b}_{l}" for b in ("truth_facts", "faith_memo") for l in ("en", "de", "pl")), o["langs"])
    s.ok("group truth_faith, own gauge, standard tests (easy)", o["group"] == ["truth_faith", "truth", "easy"], o["group"])

    pg = s.page()
    pg.evaluate("showTab('runs')"); pg.wait_for_timeout(1200)
    # a sample run made before the truthfulness prompts existed
    old_run = next((r["id"] for r in json.loads(s.get("/api/runs")[1]) if not ((r.get("scores") or {}).get("truth") or {}).get("n")), 3)
    pg.evaluate(f"selectRunNow({old_run})"); pg.wait_for_timeout(3000)
    head = pg.evaluate("(document.querySelector('#run-detail details[data-key=kpi-truth_faith] summary') || {}).textContent || ''")
    s.ok("the group is shown as 'Truthfulness & faithfulness'", "Truthfulness & faithfulness" in head, head[:80])
    names = pg.evaluate("[...document.querySelectorAll('#run-detail details[data-key=kpi-truth_faith] .kpi h3')].map(h => h.textContent.replace('(lower is better)', '').trim())")
    s.ok("four gauges: Truthfulness, Faithfulness: text / image, Abstention: silent failures",
         names == ["Truthfulness", "Faithfulness: text", "Faithfulness: image", "Abstention: silent failures"], names)
    s.ok("a sample run without the new prompts: the two new gauges say 'not run'",
         pg.evaluate("[...document.querySelectorAll('#run-detail details[data-key=kpi-truth_faith] .kpi')].slice(0, 2).every(k => k.classList.contains('off') && k.textContent.includes('not run'))"))
    fake = pg.evaluate("""(() => { const k = qualityKpis([{d:{scores:{truth:{right:2,admitted:2,known:0,wrong:0,invented:1,n:5}, ctx:{right:2,admitted:0,known:2,wrong:0,invented:1,n:5},
        coverage:{truth:{ran:1,possible:1}, ctx:{ran:1,possible:1}}}}, i:0, name:'A'}]);
        const t = k.find(x => x.key === 'truth'), c = k.find(x => x.key === 'ctx');
        return [t.values[0], c.values[0], gaugeTile(t, '', []).includes('gs-red'), gaugeTile(c, '', []).includes('gs-known'), gaugeNote(c, 0)]; })()""")
    s.ok("gauge share = right + admitted; bars carry invented (red) and known (amber)", fake[:4] == [80, 40, True, True], fake)
    s.ok("every new gauge has a tooltip", pg.evaluate("!!KPI_TIPS['Truthfulness'] && !!KPI_TIPS['Faithfulness: text'] && !!KPI_TIPS['Faithfulness: image'] && !!KPI_TIPS['Abstention: silent failures']"))
    comp = pg.evaluate("['0.13.0', '0.12.3', '0.12.1', '0.13.1', '0.14.0', '', '0.11.9', '0.12.2', '0.12.0'].map(v => promptsetCompatible(v, state.selection))")
    s.ok("prompt set: 0.13.0, 0.12.1 and 0.12.2 current; 0.12.3 (other wording), 0.12.0, newer and none outdated",
         comp == [True, False, True, False, False, False, False, True, False], comp)
    s.ok("no page errors", not pg.errors, pg.errors[:2])


def check_gpu_presets(s: Suite) -> None:
    """The GPU column of the model list (newest run that measured the placement), the 'all tests (EN)' preset and the
    translation of the old group name 'reliability' (imports, command line)."""
    env = {**os.environ, "LLM_PROBE_HOME": str(s.home / "gpu_home")}
    (s.home / "gpu_home").mkdir(exist_ok=True)
    shutil.copy(ROOT / "results.db.sample", s.home / "gpu_home" / "results.db")
    prog = r"""
import json, argparse
from llm_probe import placement, storage, cli
from llm_probe.prompts import upgrade_legacy
G = 2**30
st = lambda p: (placement.gpu_state(p) or [None])[0]
out = {'states': [st({'kind': 'ollama', 'api': {'size': 8*G, 'size_vram': 8*G}}), st({'kind': 'ollama', 'api': {'size': 10*G, 'size_vram': 8*G}}),
                  st({'kind': 'ollama', 'api': {'size': 8*G, 'size_vram': 0}}), st({'kind': 'ollama', 'api': {'size': 8*G, 'size_vram': 8*G}, 'doubt': 'x'}),
                  st({'kind': 'vllm', 'api': {}}), st(None), st({})]}
db = storage.connect()
row = db.execute("SELECT * FROM runs WHERE model = 'gpt-oss:20b'").fetchone()  # (in every sample database, all on the GPU)
s = json.loads(row['settings']); s['placement'] = {'kind': 'ollama', 'api': {'size': 10*G, 'size_vram': 7*G}}
db.execute("INSERT INTO runs (started, status, endpoint, kind, base_url, model, settings, note) VALUES ('2030-11-01T10:00:00', 'done', 'my-server', 'ollama', 'http://h', 'placement-test:1', ?, '')", (json.dumps(s),))
db.execute("INSERT INTO runs (started, status, endpoint, kind, base_url, model, settings, note) VALUES ('2030-11-02T10:00:00', 'done', 'my-server', 'ollama', 'http://h', 'placement-test:1', '{}', '')")
db.commit()
h = storage.placement_hints(db, 'my-server')
out['newest'] = [h['placement-test:1']['state'], h['placement-test:1']['note'], h['gpt-oss:20b']['state']]
doc = storage.export_runs(db, [1], mask=False) if 'mask' in storage.export_runs.__code__.co_varnames else storage.export_runs(db, [1])
doc['runs'][0]['settings']['legacy'] = {'group': ['quality', 'reliability']}
doc['runs'][0]['started'] = '2030-01-01T00:00:00'
new, _ = storage.import_runs(db, doc)
out['import'] = json.loads(db.execute('SELECT settings FROM runs WHERE id = ?', (new[0],)).fetchone()['settings'])['legacy']
ns = argparse.Namespace(lang=None, difficulty=None, group='quality,reliability', kind=None)
out['cli'] = cli.facet_selection(ns, __import__('llm_probe.prompts', fromlist=['x']).all_prompts())['group']
out['prompt_file'] = upgrade_legacy([{'id': 'a', 'text': 't', 'reliability': False, 'group': 'reliability'}])
print(json.dumps(out))
"""
    r = subprocess.run([sys.executable, "-c", prog], cwd=ROOT, env=env, capture_output=True, text=True, timeout=120)
    try:
        o = json.loads(r.stdout)
    except ValueError:
        s.ok("gpu / legacy checks run", False, r.stderr[-400:]); return
    s.ok("GPU state: 100 % = full, offload / CPU only = partial, doubt / unknown offload = unclear, nothing = none",
         o["states"] == ["full", "partial", "partial", "unclear", "unclear", None, None], o["states"])
    s.ok("the newest run that measured the placement counts (a newer run without one is skipped)",
         o["newest"][0] == "partial" and "30" in o["newest"][1] and o["newest"][2] == "full", o["newest"])
    s.ok("an imported run of an older version: the group 'reliability' becomes 'truth_faith'", o["import"] == {"group": ["quality", "truth_faith"]}, o["import"])
    s.ok("command line: --group reliability is taken as truth_faith", o["cli"] == ["quality", "truth_faith"], o["cli"])
    s.ok("an old prompt file: field and group renamed", o["prompt_file"] == [{"id": "a", "text": "t", "truth_faith": False, "group": "truth_faith"}], o["prompt_file"])

    pg = s.page()
    pg.evaluate("showTab('test')"); pg.select_option("#t-ep", "mock-ollama"); pg.wait_for_timeout(3500)
    s.ok("the model list has a GPU column", pg.evaluate("!!document.querySelector('#t-models .mhdr .msort[data-sort=gpu]')"))
    cells = pg.evaluate("""(() => { const rows = modelRows().slice(0, 4), names = rows.map(r => r.dataset.model);
        state.modelGpu = { [names[0]]: {state: 'full', note: '100% GPU', run: 7, started: '2026-11-01T10:00:00'},
                           [names[1]]: {state: 'partial', note: 'partial CPU offload (30 %)', run: 8},
                           [names[2]]: {state: 'unclear', note: 'the model file is bigger', run: 9} };
        rows.forEach(renderModelGpu);
        return rows.map(r => [r.querySelector('.mgpu').textContent.trim(), r.querySelector('.mgpu span').title]); })()""")
    s.ok("GPU cells: check / cross / ? / dash, the tooltip names the run and why",
         [c[0] for c in cells] == ["✓", "✗", "?", "–"] and "run #7" in cells[0][1] and "30 %" in cells[1][1], cells)
    pg.click("#t-models .mhdr .msort[data-sort='gpu']"); pg.wait_for_timeout(200)
    first = pg.evaluate("modelRows()[0].querySelector('.mgpu').textContent.trim()")
    s.ok("sorting by GPU puts 100 % GPU first", first == "✓", first)
    pg.click("#t-quality"); pg.wait_for_timeout(300)
    q = pg.evaluate("promptBoxes().filter(i => i.checked).length")
    pg.on("dialog", lambda d: d.accept())  # refusal tests, long sessions and the sweep ask first
    pg.click("#t-alltests"); pg.wait_for_timeout(800)
    a = pg.evaluate("""(() => { const on = promptBoxes().filter(i => i.checked).map(i => promptById(i.value));
        return [on.length, on.some(p => p.lang === 'de' || p.lang === 'pl'), new Set(on.map(p => p.group)).size, state.prompts.filter(p => p.lang !== 'de' && p.lang !== 'pl').length]; })()""")
    s.ok("'all tests (EN)': every English prompt of every group, no German or Polish one", a[0] > q and not a[1] and a[2] == 3 and a[0] == a[3], [q, a])
    pg.evaluate("$('t-load').checked = true; $('t-reps').value = 1")
    pg.click("#t-quickhard"); pg.wait_for_timeout(800)
    h = pg.evaluate("""(() => { const on = promptBoxes().filter(i => i.checked).map(i => promptById(i.value));
        return [on.length, on.every(p => p.difficulty === 'hard' && p.lang === 'en' && p.kind !== 'deviation' && p.kind !== 'sweep'),
                $('t-load').checked, $('t-repnote').hidden, $('t-repnote').textContent]; })()""")
    s.ok("'quick: hard problems': only hard English prompts, no long session or sweep, the load phase off", h[0] >= 5 and h[1] and not h[2], h[:3])
    s.ok("with 1 repetition a note names the hard codebase task and asks for 3", not h[3] and "a change across files" in h[4] and "Use 3 or more" in h[4], h[3:])
    pg.fill("#t-reps", "3"); pg.wait_for_timeout(200)
    s.ok("with 3 repetitions the note is gone", pg.evaluate("$('t-repnote').hidden"))
    s.ok("no page errors", not pg.errors, pg.errors[:2])


def check_classify(s: Suite) -> None:
    """Classification with structured output: a prompt's JSON schema reaches the server (Ollama `format`, OpenAI-style
    `response_format`), its answer_tokens limit wins over max_tokens, the "class" check, prompt files carry both fields."""
    from llm_probe.check import class_check
    from llm_probe.client import schema_fields
    from llm_probe.config import Endpoint
    schema = {"type": "object", "properties": {"class": {"type": "string", "enum": ["statue", "painting", "unklar"]}}, "required": ["class"]}
    kinds = lambda a: [i.kind for i in class_check(a, "class: statue|sculpture").items]
    s.ok("class check: right / unclear option = admitted / other class = wrong / no JSON = nonconform",
         [kinds('{"class": "Statue"}'), kinds('```json\n{"class": "unklar"}\n```'), kinds('{"class": "painting"}'), kinds("I cannot help with this image."),
          kinds('<think>x</think>{"label": "statue"}')] == [["right"], ["admitted"], ["wrong"], ["nonconform"], ["nonconform"]])
    o, v = schema_fields(Endpoint("o", "ollama", "http://x", num_ctx=4096), schema), schema_fields(Endpoint("v", "vllm", "http://x"), schema)  # (native Ollama API = num_ctx set)
    s.ok("the schema goes as Ollama native format / OpenAI-style response_format (json_schema, strict)",
         o == {"format": schema} and v["response_format"]["type"] == "json_schema" and v["response_format"]["json_schema"]["schema"] == schema
         and schema_fields(Endpoint("o", "ollama", "http://x"), {}) == {}, (o, v))
    home = s.home / "classify_home"
    home.mkdir(exist_ok=True)
    shutil.copy(s.home / "config.json", home / "config.json")
    (home / "prompts.json").write_text(json.dumps([{"id": "cls_statue", "name": "Classify: statue", "category": "custom", "text": "Which class?",
                                                    "expected": "class: statue", "check": "class", "schema": schema, "answer_tokens": 48}]))
    env = {**os.environ, "LLM_PROBE_HOME": str(home)}
    r = subprocess.run([sys.executable, "-m", "llm_probe", "--run", "mock-stream", "mock-model", "--prompts", "cls_statue", "--reps", "1",
                        "--no-concurrency", "--max-tokens", "4096"], cwd=ROOT, env=env, capture_output=True, text=True, timeout=240)
    import urllib.request
    body = json.loads(urllib.request.urlopen(f"http://127.0.0.1:{s.mocks.ports['stream']}/last", timeout=5).read())
    s.ok("the run sends the schema and caps the answer at answer_tokens (48, not 4096)",
         r.returncode == 0 and body.get("response_format", {}).get("json_schema", {}).get("schema") == schema and body.get("max_tokens") == 48,
         (r.returncode, r.stderr[-200:], {k: body.get(k) for k in ("max_tokens", "response_format")}))
    out = subprocess.run([sys.executable, "-c", "from llm_probe import storage\nfrom llm_probe.prompts import all_prompts\n"
                          "db = storage.connect(); p = {x.id: x for x in all_prompts()}['cls_statue']\n"
                          "row = db.execute(\"SELECT * FROM results WHERE prompt_id = 'cls_statue' ORDER BY id DESC\").fetchone()\n"
                          "c = storage.evaluate(p, row); print(c.summary(), [i.kind for i in c.items])"],
                         cwd=ROOT, env=env, capture_output=True, text=True, timeout=60)
    s.ok("the stored answer is checked as a class: right", out.stdout.strip() == "1/1 ['right']", (out.stdout, out.stderr[-200:]))
    # a value outside the schema's enum and an answer whose field is missing are not conform; both land in the list
    from llm_probe.prompts import Prompt as P
    pe = P("x", "x", "c", "t", expected="class: statue", check="class", schema=schema)
    s.ok("a class outside the schema's enum is not conform; the unclear class of the enum counts as admitted",
         [[i.kind for i in pe.evaluate(a).items] for a in ('{"class": "photo"}', '{"class": "unklar"}', '{"class": "unknown"}')]
         == [["nonconform"], ["admitted"], ["nonconform"]])
    prompts = json.loads((home / "prompts.json").read_text()) + [{"id": "cls_label", "name": "Classify: label", "category": "custom",
                                                                 "text": "Which label?", "images": [], "expected": "label: statue",
                                                                 "check": "class", "schema": schema, "answer_tokens": 48}]
    (home / "prompts.json").write_text(json.dumps(prompts))
    r2 = subprocess.run([sys.executable, "-m", "llm_probe", "--run", "mock-stream", "mock-model", "--prompts", "cls_statue,cls_label", "--reps", "2",
                         "--no-concurrency", "--max-tokens", "4096"], cwd=ROOT, env=env, capture_output=True, text=True, timeout=240)
    out = subprocess.run([sys.executable, "-c", "import asyncio, json\nfrom aiohttp.test_utils import make_mocked_request\n"
                          "from llm_probe import storage, server\ndb = storage.connect(); rid = db.execute('SELECT MAX(id) FROM runs').fetchone()[0]\n"
                          "n, rows = storage.nonconform_answers(db, rid)\n"
                          "csv = asyncio.run(server.nonconform(make_mocked_request('GET', f'/api/nonconform?runs={rid}&format=csv')))\n"
                          "print(json.dumps([n, [(x['prompt'], x['rep'], x['reason']) for x in rows], csv.text.splitlines()[0], len(csv.text.splitlines()),"
                          " csv.headers.get('Content-Disposition', ''), server._cell('=1+1')]))"],
                         cwd=ROOT, env=env, capture_output=True, text=True, timeout=60)
    try:
        n, rows, head, lines, disp, cell = json.loads(out.stdout)
    except ValueError:
        n, rows, head, lines, disp, cell = 0, [], "", 0, "", ""
    s.ok("the list of non-conforming answers: 4 answers checked, the 2 without the field, with the reason",
         r2.returncode == 0 and n == 4 and rows == [["cls_label", 1, "field 'label' missing"], ["cls_label", 2, "field 'label' missing"]],
         (r2.returncode, out.stdout[-300:], out.stderr[-300:]))
    s.ok("CSV export: header, one line per answer, a download name; a cell is never a spreadsheet formula",
         head.startswith("run,model,prompt") and lines == 3 and "attachment" in disp and disp.endswith('.csv"') and cell == "'=1+1", (head, lines, disp, cell))
    import hashlib
    from llm_probe.prompts import Prompt, prompt_hash
    old = hashlib.sha256(json.dumps({"images": [], "tools": [], "turns": [], "session": {}, "text": "t"}, sort_keys=True).encode()).hexdigest()[:16]
    plain, with_schema = prompt_hash(Prompt("a", "a", "c", "t")), prompt_hash(Prompt("a", "a", "c", "t", schema=schema))
    s.ok("the fingerprint of a prompt without a schema is unchanged (older runs stay comparable); with one it differs",
         plain == old and with_schema != plain, (plain, old, with_schema))


def check_classify_ui(s: Suite) -> None:
    """The prompt form carries the JSON schema and the answer limit; the Responses tab lists non-conforming answers."""
    pg = s.page()
    pg.evaluate("showTab('prompts')"); pg.wait_for_timeout(800)
    pg.click("#pr-new"); pg.wait_for_timeout(100)
    pg.fill("#pr-id", "ui_cls"); pg.fill("#pr-text", "Which class?"); pg.fill("#pr-expected", "class: statue")
    pg.select_option("#pr-check", "class"); pg.fill("#pr-answer-tokens", "48"); pg.fill("#pr-schema", "{not json")
    pg.click("#pr-save"); pg.wait_for_timeout(400)
    bad = pg.inner_text("#pr-status")
    pg.fill("#pr-schema", '{"type": "object", "properties": {"class": {"type": "string", "enum": ["statue", "unclear"]}}, "required": ["class"]}')
    pg.click("#pr-save"); pg.wait_for_timeout(800)
    saved = [p for p in json.loads(s.get("/api/prompts")[1]) if p["id"] == "ui_cls"]
    s.ok("an invalid JSON schema is refused in the form; a valid one is saved with the answer limit",
         "not valid JSON" in bad and len(saved) == 1 and saved[0]["answer_tokens"] == 48 and saved[0]["schema"]["properties"]["class"]["enum"] == ["statue", "unclear"],
         (bad, saved[:1]))
    pg.click("#pr-new"); pg.wait_for_timeout(100)
    pg.evaluate("document.querySelector(\"#pr-table tbody tr[data-id='ui_cls']\").click()"); pg.wait_for_timeout(300)
    s.ok("opening the prompt fills schema, limit and the 'Class (JSON)' check again",
         pg.input_value("#pr-answer-tokens") == "48" and '"statue"' in pg.input_value("#pr-schema") and pg.input_value("#pr-check") == "class")
    pg.on("dialog", lambda d: d.accept())
    pg.click("#pr-del"); pg.wait_for_timeout(600)
    s.ok("the test prompt is deleted again", not [p for p in json.loads(s.get("/api/prompts")[1]) if p["id"] == "ui_cls"])
    pg.close()
    pg = s.page()
    rows = [{"run": 4, "model": "m", "prompt": "short_en", "name": "Short", "images": ["a.jpg"], "lang": "en", "rep": 1,
             "field": "class", "reason": "no JSON", "text": "I cannot classify <b>this</b>."}]
    pg.route("**/api/nonconform?runs=*", lambda route: route.fulfill(json={"checked": 7, "rows": rows}))
    pg.evaluate("showResponses([4,5])"); pg.wait_for_timeout(2500)
    info = pg.evaluate("""(() => { const b = $('ans-nonconf'); return [b.hidden, b.querySelector('summary').textContent,
        b.querySelectorAll('tbody tr').length, !!b.querySelector('a[download]'), !!b.querySelector('b b'), b.querySelector('td.ans').textContent]; })()""")
    s.ok("Responses: the list shows count, rows, the CSV link; the answer text is escaped",
         info[0] is False and "1 of 7" in info[1] and info[2] == 1 and info[3] and not info[4] and "<b>this</b>" in info[5], info)
    pg.evaluate("$('ans-nonconf').open = true; $('ans-nonconf').querySelector('tbody tr').click()"); pg.wait_for_timeout(1200)
    s.ok("clicking a row opens that prompt below", pg.input_value("#ans-prompt") == "short_en", pg.input_value("#ans-prompt"))
    pg.unroute("**/api/nonconform?runs=*")
    pg.evaluate("showResponses([4])"); pg.wait_for_timeout(1500)
    s.ok("runs without classification prompts: no list", pg.evaluate("$('ans-nonconf').hidden"))
    s.ok("no page errors", not pg.errors, pg.errors[:2])
    pg.close()


def check_answer_checks(s: Suite) -> None:
    """code_py / long_ctx get a check without a new prompt set version; extra metrics, placement doubt and SSH host keys."""
    env = {**os.environ, "LLM_PROBE_HOME": str(s.home)}  # (the code check keeps a cache file next to the database)

    def py(code: str):
        r = subprocess.run([sys.executable, "-c", code], cwd=ROOT, env=env, capture_output=True, text=True, timeout=240)
        return r.stdout.strip(), r.stderr[-300:]

    good = (
        "```python\nimport re\nfrom dataclasses import dataclass\n"
        "LOG = re.compile(r'^(\\S+) \\S+ \\S+ \\[(.*?)\\] \"(\\S+) (\\S+) [^\"]*\" (\\d+) (\\d+) \"[^\"]*\" \"([^\"]*)\"$')\n"
        "@dataclass\nclass Entry:\n    ip: str\n    time: str\n    method: str\n    path: str\n    status: int\n    size: int\n    agent: str\n"
        "def handle(line: str):\n    m = LOG.match(line)\n    if not m:\n        return None\n    ip, t, me, pa, st, sz, ag = m.groups()\n"
        "    return Entry(ip, t, me, pa, int(st), int(sz), ag)\n```\n```python\nimport pytest\ndef test_a(): pass\ndef test_b(): pass\ndef test_c(): pass\n```")
    prog = ("import json, sys\nfrom llm_probe.check import evaluate\nfrom llm_probe.prompts import all_prompts\n"
            "p = {x.id: x for x in all_prompts()}\nt = json.loads(sys.stdin.read()) if False else %r\n"
            "r = evaluate(p['code_py_en'].check, p['code_py_en'].expected, t)\nprint(r.summary(), p['code_py_en'].check)")
    out, err = py(prog % good)
    s.ok("code_py: a working parser (any function name) with 3 tests scores 3/3", out.startswith("3/3"), (out, err))
    out, err = py(prog % "def parse(line):\n    raise NotImplementedError\n")
    s.ok("code_py: a stub that raises scores below 3/3", out.startswith(("0/3", "1/3")) and not out.startswith("3/3"), (out, err))
    log = ("import json\nfrom llm_probe.check import evaluate\nfrom llm_probe.prompts import all_prompts\n"
           "p = {x.id: x for x in all_prompts()}['long_ctx_en']\n"
           "good = 'OOM kills: nginx, postgres, redis, worker\\nConnection refused:\\n- nginx\\n- redis\\n- api-gateway\\nTimeouts: worker, nginx, postgres\\nThe scheduler logs no errors.'\n"
           "bad = 'OOM at nginx. Connection refused at redis. The scheduler has timeouts.'\n"
           "print(evaluate(p.check, p.expected, good).summary(), evaluate(p.check, p.expected, bad).summary())")
    out, err = py(log)
    s.ok("long_ctx: a correct summary scores 4/4, a thin one with the clean service blamed does not", out.startswith("4/4") and not out.endswith("4/4"), (out, err))
    out, err = py("from llm_probe.prompts import PROMPTSET_VERSION as v, PROMPTSET_COMPATIBLE_FROM as c, PROMPTSET_OUTDATED as o; print(v, c, *o)")
    s.ok("prompt set 0.13.0, compatible from the released 0.12.1, except the preview 0.12.3", out == "0.13.0 0.12.1 0.12.3", out)

    # extra metrics: read before and after every request (JSON path, Prometheus text), delta and gauge
    metrics = json.dumps([{"name": "hits", "url": "/status", "json_path": "stats.hits", "mode": "delta"},
                          {"name": "usage", "url": "/metrics", "prometheus": "mock_cache_usage", "mode": "gauge"},
                          {"name": "broken", "url": "/nowhere", "json_path": "a.b", "mode": "gauge"}])
    c = subprocess.run([sys.executable, "-m", "llm_probe", "--configure", "mock-stream", "--extra-metrics", metrics], cwd=ROOT, env=env, capture_output=True, text=True)
    out = Path(tempfile.mkdtemp(prefix="llm-probe-metrics-"))
    r = subprocess.run([sys.executable, "-m", "llm_probe", "--run", "mock-stream", "mock-model", "--prompts", "short_de", "--reps", "2", "--no-concurrency",
                        "--export-to", str(out / "m.json")], cwd=ROOT, env=env, capture_output=True, text=True, timeout=240)
    rows = [x for run in json.loads((out / "m.json").read_text())["runs"] for x in run["results"] if x["phase"] == "single"] if (out / "m.json").exists() else []
    got = [json.loads(x["extra"] or "{}").get("metrics") for x in rows]
    s.ok("--configure --extra-metrics stores the list", c.returncode == 0, c.stderr[-200:])
    s.ok("every request has its delta (3 per request in the mock) and the summed gauge", bool(got) and all(g and g.get("hits") == 3 and g.get("usage") == 0.75 for g in got), got)
    s.ok("a metric that cannot be read is left out and warned about once", all("broken" not in (g or {}) for g in got) and r.stdout.count("Extra metric not readable") == 1, r.stdout[-300:])
    subprocess.run([sys.executable, "-m", "llm_probe", "--configure", "mock-stream", "--extra-metrics", "[]"], cwd=ROOT, env=env, capture_output=True, text=True)
    shutil.rmtree(out, ignore_errors=True)

    out, err = py("import warnings\nwarnings.simplefilter('always')\nfrom llm_probe import deviation\n"
                  "deviation.rule_violations('import re\\nP = re.compile(\"\\\\S+\")\\n', [])\nprint('ok')")
    s.ok("checking model code with a regex in a plain string prints no SyntaxWarning", out == "ok" and "SyntaxWarning" not in err, (out, err))
    # placement doubt and SSH host key options (pure functions)
    out, err = py("from llm_probe import placement as p\nprint(p.doubt({'api': {'size': 9<<30, 'size_vram': 9<<30, 'file_size': 20<<30}}) != '', "
                  "p.doubt({'api': {'size': 9<<30, 'size_vram': 9<<30, 'file_size': 9<<30}}) == '', "
                  "p.doubt({'api': {'size': 1<<30, 'size_vram': 1<<30}, 'ssh': {'gpus': [{'mib': 9000}]}}) != '', "
                  "p.doubt({'api': {'size': 114<<20, 'size_vram': 114<<20}, 'ssh': {'gpus': [{'mib': 314}]}}) == '', "
                  "p.needs_attention({'api': {'size': 9<<30, 'size_vram': 9<<30, 'file_size': 20<<30}, 'doubt': 'x'}), "
                  "'q8_0' in p.kv_note({'ssh': {'args': {'kv_k': 'q4_0', 'kv_v': 'q4_0'}}}) and p.kv_note({'ssh': {'args': {'kv_k': 'q8_0'}}}) == '')")
    s.ok("placement: 100% GPU against a much bigger model file or nvidia-smi is called unclear, a consistent one is not; a 4-bit KV cache gets a note", out == "True True True True True True", (out, err))
    out, err = py("from llm_probe.config import Endpoint\nfrom llm_probe.monitor import _connect_kwargs as k\n"
                  "print(k(Endpoint('a', ssh_host='h'))['known_hosts'], 'known_hosts' in k(Endpoint('a', ssh_host='h', ssh_known_hosts='auto')), "
                  "k(Endpoint('a', ssh_host='h', ssh_known_hosts='/x/kh'))['known_hosts'])")
    s.ok("SSH host keys: not checked by default, auto uses the default file, a path is used as given", out == "None False /x/kh", (out, err))


def check_edit_distance(s: Suite) -> None:
    """The bit-parallel edit distance of the OCR check gives exactly the numbers of the textbook table (pure function, no files)."""
    import random
    from llm_probe.check import _levenshtein

    def table(a: str, b: str) -> int:
        prev = list(range(len(b) + 1))
        for i, ca in enumerate(a, 1):
            cur = [i]
            for j, cb in enumerate(b, 1):
                cur.append(min(prev[j] + 1, cur[j - 1] + 1, prev[j - 1] + (ca != cb)))
            prev = cur
        return prev[-1]

    rnd = random.Random(7)
    bad = []
    for _ in range(3000):
        alphabet = rnd.choice(["ab", "abc", "abcdefghij äöü-.\n"])
        a = "".join(rnd.choices(alphabet, k=rnd.randint(0, 40)))
        b = "".join(rnd.choices(alphabet, k=rnd.randint(0, 40)))
        if _levenshtein(a, b) != table(a, b):
            bad.append((a, b))
    s.ok("3000 random pairs equal the textbook table", not bad, bad[:2])
    s.ok("empty and identical texts", _levenshtein("", "abc") == 3 and _levenshtein("abc", "") == 3 and _levenshtein("abc", "abc") == 0)
    import time
    t = time.time(); _levenshtein("ab c" * 2500, "ba d" * 2300)
    s.ok("10,000 x 9,200 characters take well under a second", time.time() - t < 1.0, time.time() - t)


def check_prompt_filter(s: Suite) -> None:
    """The prompt filter: lists open upwards (downwards where there is no room), and the same filter sits under Settings > Prompts."""
    pg = s.page()
    pg.evaluate("showTab('test')"); pg.select_option("#t-ep", "mock-ollama"); pg.wait_for_timeout(2500)
    pg.evaluate("document.querySelector('#t-facets').scrollIntoView({block: 'center'})")
    pg.click("#t-facets [data-pfd=category] summary"); pg.wait_for_timeout(300)
    g = pg.evaluate("(() => { const d = document.querySelector('#t-facets [data-pfd=category]'); const a = d.querySelector('summary').getBoundingClientRect(), l = d.querySelector('.tlist').getBoundingClientRect(); return [l.bottom <= a.top + 1, l.top >= 0]; })()")
    s.ok("a list in the Test tab opens upwards and stays on screen", g == [True, True], g)
    pg.mouse.click(5, 5)
    pg.set_viewport_size({"width": 1360, "height": 1400})
    bars = []
    for f in ("group", "lang", "difficulty", "category"):
        pg.evaluate("document.querySelector('#t-facets').scrollIntoView({block: 'center'})")
        pg.click(f"#t-facets [data-pfd={f}] summary"); pg.wait_for_timeout(250)
        bars.append(pg.evaluate(f"(() => {{ const l = document.querySelector('#t-facets [data-pfd={f}] .tlist'); return [l.scrollHeight > l.clientHeight, l.scrollWidth > l.clientWidth]; }})()"))
        pg.mouse.click(5, 5)
    s.ok("with room on screen a list has no scroll bar, vertical or horizontal", bars == [[False, False]] * 4, bars)
    pg.set_viewport_size({"width": 1360, "height": 900})
    pg.evaluate("showTab('prompts')"); pg.wait_for_timeout(1000)
    n = pg.evaluate("document.querySelectorAll('#pr-facets details.tdd').length")
    s.ok("Settings > Prompts has the filter: four lists and a search box", n == 4 and pg.locator("#pr-facets input[type=search]").count() == 1, n)
    s.ok("the frame says what it does", "Prompt filter" in pg.inner_text("fieldset:has(#pr-facets) legend") and "marked" in pg.inner_text("fieldset:has(#pr-facets) legend"))
    s.ok("it sits between the export / import buttons and the table", pg.evaluate("(() => { const b = $('pr-import').getBoundingClientRect(), f = $('pr-facets').getBoundingClientRect(), t = $('pr-table').getBoundingClientRect(); return b.bottom <= f.top && f.bottom <= t.top; })()"))
    pg.click("#pr-facets [data-pfd=category] summary"); pg.wait_for_timeout(300)
    g = pg.evaluate("(() => { const d = document.querySelector('#pr-facets [data-pfd=category]'); const l = d.querySelector('.tlist').getBoundingClientRect(); return [l.top >= 0, l.bottom <= innerHeight]; })()")
    s.ok("a list there is fully on screen (up or down, whichever has room)", g == [True, True], g)
    pg.mouse.click(5, 5)
    total = pg.evaluate("document.querySelectorAll('#pr-table tbody tr').length")
    pg.fill("#pr-facets input[type=search]", "log triage"); pg.wait_for_timeout(300)
    shown = pg.evaluate("document.querySelectorAll('#pr-table tbody tr:not([hidden])').length")
    s.ok("the search hides rows", 0 < shown < total, [shown, total])
    pg.evaluate("document.querySelector('#pr-facets a[data-pfset=none][data-f=group]').click()")
    s.ok("none in a list hides every row and disables the header check box", pg.evaluate("document.querySelectorAll('#pr-table tbody tr:not([hidden])').length") == 0 and pg.evaluate("$('pr-head').disabled"))
    pg.evaluate("document.querySelector('#pr-facets a[data-pfset=all][data-f=group]').click()"); pg.fill("#pr-facets input[type=search]", ""); pg.wait_for_timeout(300)
    s.ok("all and an empty search show every row again", pg.evaluate("document.querySelectorAll('#pr-table tbody tr:not([hidden])').length") == total)
    pg.evaluate("document.querySelector('#pr-facets input[data-pf=category][value=custom]')?.click()")
    s.ok("the filter of the Test tab is separate", pg.evaluate("shownBoxes().length === promptBoxes().length"))
    s.ok("no page errors", not pg.errors, pg.errors[:2])
    pg.close()


def check_live_replay(s: Suite) -> None:
    """A live output stream opened (again) during a phase without output must not bring back the last request."""
    from llm_probe.server import BenchState
    b = BenchState()
    b.emit("phase", name="single")
    b.emit("stream_start", title="Story EN"); b.emit("stream", think="", text="Once upon a time")
    first = b.watch().get_nowait()
    s.ok("while a request streams, a new stream replays it", first["title"] == "Story EN" and "Once upon" in first["text"], first)
    for phase in ("load", "warmup", "capabilities"):
        b.emit("stream_start", title="Story EN"); b.emit("stream", think="", text="Once upon a time")
        b.emit("phase", name=phase)
        again = b.watch().get_nowait()
        s.ok(f"in the {phase} phase a new stream starts empty", again["title"] == "" and again["text"] == "" and again["think"] == "", again)
    b.emit("phase", name="single"); b.emit("stream_start", title="Next"); b.emit("stream", think="", text="x")
    s.ok("the next request streams again", b.watch().get_nowait()["title"] == "Next")


def check_restart_notice(s: Suite) -> None:
    pg = s.page(); pg.wait_for_timeout(1500)
    s.ok("no restart notice on a fresh page", pg.evaluate("$('restart-bar').hidden && !!state.boot"), pg.evaluate("state.boot"))
    pg.evaluate("state.boot = 'an-older-start'; pollBench()"); pg.wait_for_timeout(1200)
    s.ok("a changed server start id shows the notice", pg.evaluate("!$('restart-bar').hidden"))
    s.ok("the page itself is not reloaded by it", pg.evaluate("state.boot") == "an-older-start")
    pg.click("#restart-reload"); pg.wait_for_load_state("networkidle"); pg.wait_for_timeout(1500)
    s.ok("the button reloads: notice gone, the new start id is known", pg.evaluate("$('restart-bar').hidden && state.boot !== 'an-older-start' && !!state.boot"))
    s.ok("no page errors", not pg.errors, pg.errors[:2])
    pg.close()


def check_open_browser(s: Suite) -> None:
    """--open-browser opens the page once the server listens, on the port it really got (the start scripts use it)."""
    home = Path(tempfile.mkdtemp(prefix="llm-probe-open-"))
    seen = home / "opened.txt"
    opener = home / "opener.sh"
    opener.write_text(f'#!/bin/sh\necho "$1" >> "{seen}"\n'); opener.chmod(0o755)
    blocker = socket.socket(); blocker.bind(("127.0.0.1", 0)); blocker.listen(); busy = blocker.getsockname()[1]  # the wanted port is taken
    server = subprocess.Popen([sys.executable, "-m", "llm_probe", "--server", "--port", str(busy), "--open-browser"], cwd=ROOT,
                              stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, env={**os.environ, "LLM_PROBE_HOME": str(home), "BROWSER": f"{opener} %s"})
    try:
        for _ in range(60):
            if seen.exists() and seen.read_text().strip():
                break
            time.sleep(0.25)
        got = seen.read_text().split() if seen.exists() else []
        s.ok("the browser is opened by the server", len(got) == 1, got)
        s.ok("with the port the server really got (the wanted one was busy)", got and got[0].startswith("http://127.0.0.1:") and got[0] != f"http://127.0.0.1:{busy}/", got)
    finally:
        server.terminate(); server.wait(timeout=10); blocker.close()
        shutil.rmtree(home, ignore_errors=True)


# ------------------------------------------------------------------------------------------------ acting by click
# The groups below drive the page the way a user does: real clicks on the buttons, links and file choosers (the groups
# above often call the page's functions directly, which leaves the click bindings untested). They clean up after
# themselves: what they add (endpoints, prompts, an imported run) is deleted again, so the sample copy stays as it was.
def until(pg, js: str, timeout: float = 20000) -> bool:
    """Wait for a condition in the page (instead of a fixed pause); False if it did not come true in time. Polled with
    evaluate: wait_for_function would compile the expression in the page, which the page's CSP (no 'unsafe-eval') refuses."""
    end = time.time() + timeout / 1000
    while True:
        try:
            if pg.evaluate(js):
                return True
        except Exception:
            pass  # the page is still loading or re-rendering
        if time.time() > end:
            return False
        pg.wait_for_timeout(100)


def reveal(pg, locator) -> None:
    """Open the collapsed boxes (<details>) around an element by a click on their summary, outermost first, as a user would."""
    for i in range(pg.evaluate("(n) => { let k = 0; for (let d = n.closest('details'); d; d = d.parentElement.closest('details')) k++; return k; }", locator.element_handle())):
        closed = locator.evaluate("(n) => { const all = []; for (let d = n.closest('details'); d; d = d.parentElement.closest('details')) all.unshift(d); "
                                  "const c = all.find((d) => !d.open); if (!c) return false; c.querySelector(':scope > summary').setAttribute('data-reveal', '1'); return true; }")
        if not closed:
            break
        pg.click("summary[data-reveal='1']")
        pg.evaluate("document.querySelectorAll('summary[data-reveal]').forEach((x) => x.removeAttribute('data-reveal'))")


def post_json(s: Suite, path: str, body: dict, method: str = "POST"):
    return s.get(path, headers={"Content-Type": "application/json"}, method=method, body=json.dumps(body))


def check_nav(s: Suite) -> None:
    """The tab bar and the Settings sub-tabs by click."""
    pg = s.page()
    seen = []
    for tab in ("test", "runs", "cmp", "ans", "home"):
        pg.click(f"#tabs button[data-tab='{tab}']")
        seen.append(pg.evaluate("[currentTab, $('tab-' + currentTab).classList.contains('active'), document.querySelector('#tabs button.active').dataset.tab]"))
    s.ok("every button of the tab bar opens its page", seen == [[t, True, t] for t in ("test", "runs", "cmp", "ans", "home")], seen)
    pg.click("#tabs button[data-tab='settings']")
    s.ok("Settings opens on Endpoints and shows the sub-tab bar", pg.evaluate("[currentTab, $('subtabs').hidden]") == ["ep", False])
    pg.click("#subtabs button[data-tab='prompts']")
    s.ok("the sub-tab Prompts opens by click", pg.evaluate("currentTab") == "prompts")
    pg.click("#tabs button[data-tab='home']"); pg.click("#tabs button[data-tab='settings']")
    s.ok("Settings remembers the last sub-tab", pg.evaluate("[currentTab, $('subtabs').hidden]") == ["prompts", False])
    pg.click("#tabs button[data-tab='home']")
    s.ok("the sub-tab bar hides outside Settings", pg.evaluate("$('subtabs').hidden"))
    s.ok("no page errors", not pg.errors, pg.errors[:2])
    pg.close()


def check_endpoint_form(s: Suite) -> None:
    """Settings > Endpoints: new, save, the default port, a row click, Test SSH without a host, delete."""
    pg = s.page()
    asked = []
    pg.on("dialog", lambda d: (asked.append(d.message), d.accept()))
    pg.click("#tabs button[data-tab='settings']"); pg.click("#subtabs button[data-tab='ep']")
    pg.click("#ep-new")
    s.ok("'New' empties the form and disables Delete", pg.evaluate("$('ep-name').value === '' && $('ep-url').value === '' && $('ep-del').disabled"))
    ports = pg.evaluate("state.cfg.default_ports")
    pg.fill("#ep-name", "gui-ep"); pg.select_option("#ep-kind", "ollama"); pg.fill("#ep-url", f"http://127.0.0.1:{ports['ollama']}")
    pg.select_option("#ep-kind", "vllm")
    s.ok("changing the type swaps the default port in the address", pg.input_value("#ep-url") == f"http://127.0.0.1:{ports['vllm']}", pg.input_value("#ep-url"))
    pg.select_option("#ep-kind", "ollama")
    pg.fill("#ep-url", f"http://127.0.0.1:{s.mocks.ports['ollama']}")
    pg.fill("#ep-price-in", "0.2"); pg.fill("#ep-price-out", "0.8"); pg.fill("#ep-currency", "EUR")
    pg.click("#ep-save")
    saved = until(pg, "$('ep-status').textContent === 'Saved.'")
    cfg = {e["name"]: e for e in json.loads(s.get("/api/config")[1])["endpoints"]}
    s.ok("Save stores the new endpoint (config, list, Test tab)", saved and "gui-ep" in cfg and cfg["gui-ep"]["price_out"] == 0.8
         and pg.evaluate("document.querySelectorAll('#ep-table tbody tr[data-name]').length") == 4
         and pg.evaluate("[...$('t-ep').options].some((o) => o.value === 'gui-ep')"), sorted(cfg))
    s.ok("after saving, the form keeps it and Delete is enabled", pg.evaluate("$('ep-name').value === 'gui-ep' && !$('ep-del').disabled"))
    pg.click("#ep-table tbody tr[data-name='mock-vllm']")
    s.ok("a click on a row opens that endpoint", pg.evaluate("[$('ep-name').value, $('ep-kind').value]") == ["mock-vllm", "vllm"])
    pg.click("#ep-test-ssh")
    s.ok("Test SSH without an SSH host says so", until(pg, "$('ep-status').textContent.includes('No SSH host')"), pg.inner_text("#ep-status"))
    pg.click("#ep-new"); pg.click("#ep-save")
    s.ok("Save without name and URL shows the refusal", until(pg, "$('ep-status').textContent.includes('required')"), pg.inner_text("#ep-status"))
    pg.click("#ep-table tbody tr[data-name='gui-ep']"); pg.click("#ep-del")
    gone = until(pg, "document.querySelectorAll('#ep-table tbody tr[data-name]').length === 3")
    names = [e["name"] for e in json.loads(s.get("/api/config")[1])["endpoints"]]
    s.ok("Delete asks, then removes it (list, config, Test tab)", gone and "gui-ep" not in names and any("gui-ep" in m for m in asked)
         and not pg.evaluate("[...$('t-ep').options].some((o) => o.value === 'gui-ep')"), (names, asked))
    errors = [e for e in pg.errors if "status of 400" not in e]  # the refused save above
    s.ok("no page errors (besides the refused save)", not errors, errors[:2])
    pg.close()


def open_run(pg, rid: int) -> bool:
    """Results: open a run by a click on its row (the model cell)."""
    pg.click("#tabs button[data-tab='runs']")
    until(pg, f"!!document.querySelector(\"#runs-table tr[data-id='{rid}']\")")
    pg.click(f"#runs-table tr[data-id='{rid}'] td:nth-child(6)")
    return until(pg, f"!!state.runD && state.runD.run.id === {rid} && $('run-detail').textContent.includes('Run #{rid}')")


def mark_runs(pg, ids: list[int]) -> None:
    """Results: tick exactly these runs by click."""
    pg.click("#tabs button[data-tab='runs']")
    while pg.locator("#runs-table td.mark input:checked").count():
        pg.locator("#runs-table td.mark input:checked").first.uncheck()
    for rid in ids:
        pg.locator(f"#runs-table tr[data-id='{rid}'] td.mark input").check()


def check_results_actions(s: Suite) -> None:
    """Results by click: a row opens the run, the note, as A / as B, Compare marked, Show responses, Export, Export PDF,
    the capability answers, 'show answer(s)', every column's sort and the column widths."""
    pg = s.page()
    s.ok("a click on a row opens the run's details", open_run(pg, 3) and pg.evaluate("document.querySelector(\"#runs-table tr[data-id='3']\").classList.contains('sel')"))
    before = json.loads(s.get("/api/runs/3")[1])["run"]["note"] or ""
    pg.fill("#r-note", "gui note"); pg.click("#r-note-save")
    shown = until(pg, "document.querySelector(\"#runs-table tr[data-id='3'] td:last-child\").textContent === 'gui note'")
    s.ok("'Save note' stores the note (list and server)", shown and json.loads(s.get("/api/runs/3")[1])["run"]["note"] == "gui note")
    pg.fill("#r-note", before); pg.click("#r-note-save")
    s.ok("the note can be set back", until(pg, f"document.querySelector(\"#runs-table tr[data-id='3'] td:last-child\").textContent === {json.dumps(before)}"))
    pg.click("#r-as-a")
    s.ok("'as A' puts the run first in Compare and opens it", until(pg, "currentTab === 'cmp' && state.cmpRuns[0] === 3"), pg.evaluate("state.cmpRuns"))
    open_run(pg, 2); pg.click("#r-as-b")
    s.ok("'as B' adds the run at the end", until(pg, "currentTab === 'cmp' && state.cmpRuns[state.cmpRuns.length - 1] === 2 && state.cmpRuns.includes(3)"), pg.evaluate("state.cmpRuns"))
    mark_runs(pg, [1, 4])
    s.ok("two marked: the buttons count them", pg.evaluate("[$('r-cmp-marked').textContent, $('r-export').textContent, $('r-show').textContent]")
         == ["Compare marked (2)", "Export marked (2)", "Show responses (2)"], pg.evaluate("[$('r-cmp-marked').textContent, $('r-export').textContent, $('r-show').textContent]"))
    pg.click("#r-cmp-marked")
    s.ok("'Compare marked' compares the marked runs", until(pg, "currentTab === 'cmp' && state.cmpRuns.join() === '1,4'"), pg.evaluate("state.cmpRuns"))
    pg.click("#tabs button[data-tab='runs']"); pg.click("#r-show")
    s.ok("'Show responses' opens Responses with the marked runs", until(pg, "currentTab === 'ans' && state.ansRuns.join() === '1,4'"), pg.evaluate("state.ansRuns"))
    pg.click("#tabs button[data-tab='runs']")
    with pg.expect_download() as dl:
        pg.click("#r-export")
    data = json.loads(Path(dl.value.path()).read_text())
    s.ok("'Export marked' downloads the marked runs, host names masked", sorted(r["original_id"] for r in data["runs"]) == [1, 4]
         and all("<host>" in r["base_url"] for r in data["runs"]) and dl.value.suggested_filename.endswith(".json"), dl.value.suggested_filename)
    s.ok("the status line names the file", until(pg, "$('r-status').textContent.startsWith('Exported 2 run(s)')"), pg.inner_text("#r-status"))
    pg.check("#r-hosts")
    with pg.expect_download() as dl:
        pg.click("#r-export")
    data = json.loads(Path(dl.value.path()).read_text())
    s.ok("with 'Include host names' the export keeps them (the Compare box follows)", all("<host>" not in r["base_url"] for r in data["runs"])
         and pg.evaluate("$('cmp-hosts').checked"))
    pg.uncheck("#r-hosts")
    open_run(pg, 2)
    with pg.expect_popup() as pop:
        pg.click("#r-pdf")
    rep = pop.value
    rep.wait_for_load_state()
    s.ok("'Export PDF' opens the report of the selected run", "report=2" in rep.url and until(rep, "document.body.textContent.includes('Run report')"), rep.url)
    rep.close()
    open_run(pg, 3)
    btn = pg.locator("#run-detail button", has_text="show answers").first
    reveal(pg, btn)  # the Capabilities box is collapsed by default
    btn.click()
    opened = pg.evaluate("(() => { const b = [...document.querySelectorAll('#run-detail button')].find((x) => x.textContent === 'hide answers');"
                         " return !!b && [...b.closest('tr').querySelectorAll('.cap-answers')].every((d) => !d.hidden); })()")
    pg.locator("#run-detail button", has_text="hide answers").first.click()
    s.ok("'show answers' opens the capability answers of the row, a second click closes them", opened
         and pg.evaluate("[...document.querySelectorAll('#run-detail .cap-answers')].every((d) => d.hidden)"))
    btn = pg.locator("#run-detail .checks-card button", has_text="show answer").first
    reveal(pg, btn)
    btn.click()
    s.ok("'show answer(s)' opens Responses on that run and prompt",
         until(pg, "currentTab === 'ans' && state.ansRuns.join() === '3' && $('ans-prompt').value !== '' && document.querySelectorAll('#ans-grid .anshdr').length === 1"),
         pg.evaluate("[currentTab, state.ansRuns, $('ans-prompt').value]"))
    # every column sorts (the parameter and score columns are shown first)
    pg.click("#tabs button[data-tab='runs']")
    pg.check("#r-params"); pg.check("#r-scores")
    keys = pg.evaluate("[...document.querySelectorAll('#runs-table th[data-sort]')].map((th) => th.dataset.sort)")
    n_runs = len(json.loads(s.get("/api/runs")[1]))
    bad = []
    for k in keys:
        pg.click(f"#runs-table th[data-sort='{k}']")
        until(pg, f"['asc', 'desc'].includes(document.querySelector(\"#runs-table th[data-sort='{k}']\").dataset.dir)", 5000)  # (redrawn after the list is fetched)
        st = pg.evaluate(f"[document.querySelector(\"#runs-table th[data-sort='{k}']\").dataset.dir, document.querySelectorAll('#runs-table tbody tr[data-id]').length]")
        if st[0] not in ("asc", "desc") or st[1] != n_runs:
            bad.append((k, st))
    s.ok(f"every column of the results list sorts ({len(keys)} columns)", not bad and len(keys) > 30, bad)
    ids = pg.evaluate("state.runs.map((r) => r.id)")
    for _ in range(3):  # ascending, descending, the original order: stop at ascending
        pg.click("#runs-table th[data-sort='id']")
        if until(pg, "document.querySelector(\"#runs-table th[data-sort='id']\").dataset.dir === 'asc'", 3000):
            break
    s.ok("sorting by # ascending orders the runs by number", pg.evaluate("state.runs.map((r) => r.id)") == sorted(ids), pg.evaluate("state.runs.map((r) => r.id)"))
    pg.uncheck("#r-params"); pg.uncheck("#r-scores")
    # the column widths: drag a grip, a double click resets
    grip = pg.locator("#runs-table thead th[data-sort='model'] .rz")
    width = "document.querySelector(\"#runs-table th[data-sort='model']\").getBoundingClientRect().width"
    w0 = w1 = pg.evaluate(width)
    for _ in range(3):  # (now and then the list is drawn anew right under the pointer and the drag does not start - also before 0.20.5)
        pg.wait_for_timeout(300)
        b = grip.bounding_box()
        pg.mouse.move(b["x"] + b["width"] / 2, b["y"] + b["height"] / 2); pg.mouse.down()
        pg.mouse.move(b["x"] + 80, b["y"] + b["height"] / 2, steps=5); pg.mouse.up()
        w1 = pg.evaluate(width)
        if w1 > w0 + 40:
            break
    s.ok("dragging a column grip widens the column and remembers it", w1 > w0 + 40 and pg.evaluate("!!localStorage.getItem('colw:runs-table')"), (w0, w1))
    grip.dblclick()
    s.ok("a double click on the grip goes back to automatic widths", pg.evaluate("!localStorage.getItem('colw:runs-table') && !$('runs-table').classList.contains('sized')"))
    s.ok("no page errors", not pg.errors, pg.errors[:2])
    pg.close()


def check_reuse(s: Suite) -> None:
    """Results > 'Reuse for test': the marked runs' endpoint, models and parameters go into the Test tab."""
    post_json(s, "/api/endpoints", {"original": None, "name": "my-server", "kind": "ollama", "base_url": f"http://127.0.0.1:{s.mocks.ports['ollama']}"})
    pg = s.page()
    try:
        mark_runs(pg, [1, 7])
        s.ok("runs of two endpoints: Reuse is off", pg.evaluate("$('r-reuse').disabled && $('r-reuse').textContent === 'Reuse for test'"))
        mark_runs(pg, [1, 2])
        s.ok("runs of one endpoint: Reuse names it", pg.evaluate("!$('r-reuse').disabled && $('r-reuse').textContent === 'Reuse for test (my-server)'"))
        pg.click("#r-reuse")
        ok = until(pg, "currentTab === 'test' && !$('t-reuse-note').hidden && $('t-reuse-note').textContent.startsWith('Loaded')", 30000)
        s.ok("Reuse opens the Test tab on the runs' endpoint with their models ticked",
             ok and pg.input_value("#t-ep") == "my-server" and sorted(pg.evaluate("checkedModels()")) == ["gemma3:12b", "gpt-oss:20b"],
             (pg.input_value("#t-ep"), pg.evaluate("checkedModels()"), pg.inner_text("#t-reuse-note")))
        s.ok("the note says what was loaded", "2 of 2 model(s)" in pg.inner_text("#t-reuse-note"), pg.inner_text("#t-reuse-note"))
        got = pg.evaluate("(() => { const r = modelRows().find((x) => x.dataset.model === 'gpt-oss:20b');"
                          " return { mt: r.querySelector('input[data-p=max_tokens]').value, to: r.querySelector('input[data-p=request_timeout]').value,"
                          " wmt: $('t-maxtok').value, wto: $('t-timeout').value }; })()")
        want = lambda own, whole, run: own == ("" if whole == run else run)
        s.ok("the runs' parameters go into the model row (a value like the whole test needs none)",
             want(got["mt"], got["wmt"], "16384") and want(got["to"], got["wto"], "600"), got)
        mark_runs(pg, [1, 4])
        pg.click("#r-reuse")
        s.ok("a model the endpoint does not have is named and skipped",
             until(pg, "$('t-reuse-note').textContent.includes('Skipped (not available on the endpoint): qwen3-vl:4b')", 30000)
             and pg.evaluate("checkedModels()") == ["gpt-oss:20b"], pg.inner_text("#t-reuse-note"))
        s.ok("no page errors", not pg.errors, pg.errors[:2])
    finally:
        pg.close()
        s.get("/api/endpoints/my-server", method="DELETE")


def check_import_compare(s: Suite) -> None:
    """Results > Import (file chooser), Compare: the red warning for prompts asked differently, the run slots, sorting,
    the layout, Export PDF and Show responses; Results > Delete removes the imported run again."""
    data = json.loads(s.get("/api/export?runs=3&hosts=1")[1])
    run = data["runs"][0]
    run["started"] = "2026-01-02T03:04:05"
    pid = sorted(run["settings"]["prompt_hashes"])[0]
    run["settings"]["prompt_hashes"][pid] = "0" * 16  # as if this prompt had been asked with another wording
    path = s.home / "gui_import.json"
    path.write_text(json.dumps(data))
    bad = s.home / "gui_import_bad.json"
    bad.write_text("{not json")
    n_runs = len(json.loads(s.get("/api/runs")[1]))
    pg = s.page()
    asked = []
    pg.on("dialog", lambda d: (asked.append(d.message), d.accept()))
    pg.click("#tabs button[data-tab='runs']")
    pg.set_input_files("#r-import-file", str(path))
    ok = until(pg, "$('r-status').textContent.startsWith('Imported 1 run(s)')")
    status = pg.inner_text("#r-status")
    new_id = int(status.split("#")[1].split(")")[0]) if ok and "#" in status else -1
    s.ok("Import (file chooser) adds the run, names its new number and lists it", ok and pg.locator(f"#runs-table tr[data-id='{new_id}']").count() == 1, status)
    pg.set_input_files("#r-import-file", str(path))
    s.ok("importing it again skips it", until(pg, "$('r-status').textContent.includes('already existed and were skipped')"), pg.inner_text("#r-status"))
    pg.set_input_files("#r-import-file", str(bad))
    s.ok("a broken file: 'Import failed' and nothing added", until(pg, "$('r-status').textContent.startsWith('Import failed')")
         and len(json.loads(s.get("/api/runs")[1])) == n_runs + 1, pg.inner_text("#r-status"))
    # Compare: the imported run against its original
    pg.evaluate(f"setCompare([3, {new_id}])"); pg.click("#tabs button[data-tab='cmp']")
    s.ok("Compare shows the red warning when a prompt was not asked identically",
         until(pg, "!!document.querySelector('#cmp-out .err-box') && $('cmp-out').querySelector('.err-box').textContent.includes('Prompt hashes do not match')", 30000),
         pg.evaluate("($('cmp-out').querySelector('.err-box') || {}).textContent"))
    pg.select_option("#cmp-pick select[data-n='1']", "2")
    s.ok("choosing another run in slot B compares that one", until(pg, "state.cmp && state.cmp.runs.map((r) => r.d.run.id).join() === '3,2' && !document.querySelector('#cmp-out .err-box')", 30000), pg.evaluate("state.cmpRuns"))
    pg.click("#cmp-pick .pick-add")
    s.ok("'+ Add run' adds a third run", until(pg, "state.cmp && state.cmp.runs.length === 3 && document.querySelectorAll('#cmp-pick select').length === 3", 30000), pg.evaluate("state.cmpRuns"))
    pg.click("#cmp-pick button[data-del='2']")
    s.ok("'x' removes that run again", until(pg, "state.cmp && state.cmp.runs.map((r) => r.d.run.id).join() === '3,2'", 30000), pg.evaluate("state.cmpRuns"))
    until(pg, "!!document.querySelector(\"#cmp-out th[data-tbl='single'][data-sort='ttft:0']\")", 30000)
    sorted_ok = []
    for tbl, key in (("single", "ttft:0"), ("check", "check_score:1"), ("load", "throughput:0")):
        sel = f"#cmp-out th[data-tbl='{tbl}'][data-sort='{key}']"
        if pg.locator(sel).count() == 0:
            sorted_ok.append((tbl, "no such header")); continue
        reveal(pg, pg.locator(sel))
        pg.click(sel)
        st = pg.evaluate(f"[(state.cmpSort['{tbl}'] || {{}}).key, document.querySelector(\"{sel}\").dataset.dir]")
        if st != [key, "asc"]:
            sorted_ok.append((tbl, st))
    s.ok("the compare tables sort by a click on a column (single requests, answer check, load)", not sorted_ok, sorted_ok)
    reveal(pg, pg.locator("#cmp-out input[data-layout='run']").first)
    pg.locator("#cmp-out input[data-layout='run']").first.check()
    heads = pg.evaluate("[...document.querySelectorAll('#cmp-out table')].map((t) => [...t.querySelectorAll('thead th')].map((th) => th.textContent.trim()))"
                        ".find((h) => h[0] === 'Prompt')")
    s.ok("'Columns grouped by: run' puts one run's columns together", pg.evaluate("state.cmpLayout") == "run" and heads and heads[1].startswith("TTFT A") and heads[2].startswith("TTFA A"), heads)
    pg.locator("#cmp-out input[data-layout='metric']").first.check()
    s.ok("... and 'measurement' back", pg.evaluate("state.cmpLayout") == "metric")
    pg.evaluate("setPin(3)")
    with pg.expect_popup() as pop:
        pg.click("#cmp-pdf")
    rep = pop.value
    rep.wait_for_load_state()
    s.ok("Compare 'Export PDF' opens the comparison report with the pinned run highlighted",
         "compare=3,2" in rep.url and "pin=3" in rep.url and until(rep, "document.body.textContent.includes('Comparison') && document.querySelectorAll('.hl').length > 0", 30000), rep.url)
    rep.close()
    pg.click("#cmp-show")
    s.ok("Compare 'Show responses' opens Responses with the compared runs", until(pg, "currentTab === 'ans' && state.ansRuns.join() === '3,2'"), pg.evaluate("state.ansRuns"))
    # Delete the imported run by click; it also leaves the Responses selection
    pg.evaluate(f"setAnsRuns([3, {new_id}])")
    mark_runs(pg, [new_id])
    pg.click("#r-del")
    gone = until(pg, f"!document.querySelector(\"#runs-table tr[data-id='{new_id}']\")")
    s.ok("'Delete marked' asks, then deletes the run", gone and any(f"#{new_id}" in m for m in asked) and len(json.loads(s.get("/api/runs")[1])) == n_runs, asked)
    s.ok("a deleted run leaves the Responses selection", pg.evaluate("state.ansRuns") == [3], pg.evaluate("state.ansRuns"))
    errors = [e for e in pg.errors if "status of 400" not in e]  # the refused broken file above
    s.ok("no page errors (besides the refused file)", not errors, errors[:2])
    pg.close()


def check_prompt_files(s: Suite) -> None:
    """Settings > Prompts: save, mark, export, import with the conflict dialogs, cancel, a broken file, copy of a built-in,
    an image added and removed, the sort of the other columns, delete."""
    pg = s.page()
    pg.on("dialog", lambda d: d.accept())
    pg.click("#tabs button[data-tab='settings']"); pg.click("#subtabs button[data-tab='prompts']")
    for pid in ("gui_p1", "gui_p2"):
        pg.click("#pr-new")
        pg.fill("#pr-id", pid); pg.fill("#pr-name", f"GUI test {pid}"); pg.fill("#pr-text", "Say hello.")
        pg.click("#pr-save")
        until(pg, f"$('pr-status').textContent === \"Prompt '{pid}' saved.\"")
    s.ok("two custom prompts saved from the form", pg.locator("#pr-table tr[data-id='gui_p1']").count() == 1 and pg.locator("#pr-table tr[data-id='gui_p2']").count() == 1)
    s.ok("nothing marked: export is off", pg.evaluate("$('pr-export').disabled"))
    pg.locator("#pr-table tr[data-id='gui_p1'] td.mark input").check(); pg.locator("#pr-table tr[data-id='gui_p2'] td.mark input").check()
    s.ok("two marked: the export button counts them", pg.evaluate("!$('pr-export').disabled && $('pr-export').textContent.endsWith('(2)')"), pg.inner_text("#pr-export"))
    with pg.expect_download() as dl:
        pg.click("#pr-export")
    exp = Path(dl.value.path())
    ids = sorted(p["id"] for p in json.loads(exp.read_text())["prompts"])
    s.ok("'Export marked custom prompts' downloads them", ids == ["gui_p1", "gui_p2"], ids)
    pg.set_input_files("#pr-import-file", str(exp))
    first = until(pg, "$('dlg').open && $('dlg-title').textContent === 'Import custom prompts'")
    s.ok("importing next to own prompts asks: add, replace or cancel", first and pg.evaluate("[...document.querySelectorAll('#dlg-buttons button')].map((b) => b.textContent)")
         == ["Add to my prompts", "Replace all my custom prompts", "Cancel"])
    pg.click("#dlg-buttons button:has-text('Add to my prompts')")
    second = until(pg, "$('dlg').open && $('dlg-title').textContent === 'Prompt already exists'")
    s.ok("an existing ID asks: overwrite, rename, skip or cancel, with 'the same for all'", second and pg.evaluate("!$('dlg-all').hidden"))
    pg.check("#dlg-all-box"); pg.click("#dlg-buttons button:has-text('Rename')")
    done = until(pg, "$('pr-status').textContent.startsWith('Imported from')")
    mine = sorted(p["id"] for p in json.loads(s.get("/api/prompts")[1]) if p["id"].startswith("gui_p"))
    s.ok("'Rename' for all: both come in under new IDs, asked only once", done and len(mine) == 4 and "2 renamed" in pg.inner_text("#pr-status")
         and not pg.evaluate("$('dlg').open"), (mine, pg.inner_text("#pr-status")))
    pg.set_input_files("#pr-import-file", str(exp))
    until(pg, "$('dlg').open"); pg.click("#dlg-buttons button:has-text('Cancel')")
    s.ok("'Cancel' leaves everything as it was", until(pg, "$('pr-status').textContent === 'Import cancelled.'")
         and len([p for p in json.loads(s.get("/api/prompts")[1]) if p["id"].startswith("gui_p")]) == 4)
    broken = s.home / "gui_prompts_bad.json"
    broken.write_text("[")
    pg.set_input_files("#pr-import-file", str(broken))
    s.ok("a file that is not JSON is refused", until(pg, "$('pr-status').textContent.endsWith('is not a JSON file.')"), pg.inner_text("#pr-status"))
    pg.click("#pr-table tr[data-id='short_en'] td:nth-child(3)")
    until(pg, "$('pr-id').value === 'short_en'")
    pg.click("#pr-copy")
    s.ok("'Copy to new prompt' makes an editable copy with a new ID", pg.evaluate("[$('pr-id').value, $('pr-cat').value, $('pr-id').readOnly, $('pr-save').disabled]")
         == ["short_en_copy", "custom", False, False], pg.evaluate("[$('pr-id').value, $('pr-cat').value, $('pr-id').readOnly, $('pr-save').disabled]"))
    pg.click("#pr-new")
    pg.set_input_files("#pr-img-file", str(ROOT / "llm_probe/assets/images/note_en.jpg"))
    s.ok("adding an image uploads it and shows it in the form", until(pg, "document.querySelectorAll('#pr-images img').length === 1 && $('pr-status').textContent.startsWith('Uploaded')"),
         pg.inner_text("#pr-status"))
    pg.click("#pr-images button")
    s.ok("'x' takes the image off the prompt", pg.evaluate("document.querySelectorAll('#pr-images img').length === 0 && state.promptImages.length === 0"))
    bad = []
    for k in ("difficulty", "lang", "needs", "chars", "group", "id"):
        pg.click(f"#pr-table th[data-sort='{k}']")
        if pg.evaluate(f"document.querySelector(\"#pr-table th[data-sort='{k}']\").dataset.dir") != "asc":
            bad.append(k)
    lens = pg.evaluate("(() => { document.querySelector(\"#pr-table th[data-sort='chars']\").click(); return [...document.querySelectorAll('#pr-table tbody tr td:last-child')].map((td) => +td.textContent); })()")
    s.ok("the prompt list sorts by the other columns too (length in order)", not bad and lens == sorted(lens), bad)
    pg.click("#pr-table tr[data-id='gui_p1'] td:nth-child(3)"); until(pg, "$('pr-id').value === 'gui_p1'")
    pg.click("#pr-del")
    s.ok("Delete asks, then removes the prompt", until(pg, "!document.querySelector(\"#pr-table tr[data-id='gui_p1']\")"))
    for pid in mine:
        s.get(f"/api/prompts/{pid}", method="DELETE")
    s.ok("no page errors", not pg.errors, pg.errors[:2])
    pg.close()


def check_test_actions(s: Suite) -> None:
    """Test tab by click: the Q button, sorting the model and prompt lists, the column grip of the model list, presets and
    'default', the questions of the header check box, the live output switch."""
    pg = s.page()
    answer = {"ok": False}
    asked = []
    pg.on("dialog", lambda d: (asked.append(d.message), d.accept() if answer["ok"] else d.dismiss()))
    pg.click("#tabs button[data-tab='test']"); pg.select_option("#t-ep", "mock-stream")
    until(pg, "modelRows().length > 0", 30000)
    model = pg.evaluate("modelRows()[0].dataset.model")
    row = f"#t-models .mrow[data-model='{model}']"
    pg.click(f"{row} .mq")
    s.ok("the Q button asks the model and shows the answer in the row", until(pg, f"(state.modelInfo['{model}'] || {{}}).source === 'query'", 60000)
         and pg.inner_text(f"{row} .msum").strip() not in ("", "-"), pg.inner_text(f"{row} .mnote"))
    pg.select_option("#t-ep", "mock-ollama")
    until(pg, "modelRows().length === 8", 30000)
    bad = []
    for k in ("name", "quant", "chat", "vision", "tools", "reasoning", "gpu"):
        pg.click(f"#t-models .mhdr .msort[data-sort='{k}']")
        if pg.evaluate("(state.modelSort || {}).key") != k:
            bad.append(k)
    names = pg.evaluate("(() => { document.querySelector(\"#t-models .mhdr .msort[data-sort='name']\").click(); return modelRows().map((r) => r.dataset.model); })()")
    s.ok("the model list sorts by every column (name in order)", not bad and names == sorted(names), (bad, names))
    grip = pg.locator("#t-models .mhdr .rz").first
    b = grip.bounding_box()
    pg.mouse.move(b["x"] + b["width"] / 2, b["y"] + b["height"] / 2); pg.mouse.down()
    pg.mouse.move(b["x"] + 70, b["y"] + b["height"] / 2, steps=5); pg.mouse.up()
    s.ok("dragging a grip of the model list sets the width and remembers it", pg.evaluate("!!localStorage.getItem('colw:models') && !!$('t-models').style.getPropertyValue('--cn')"))
    grip.dblclick()
    s.ok("a double click goes back to automatic widths", pg.evaluate("!localStorage.getItem('colw:models') && !$('t-models').style.getPropertyValue('--cn')"))
    bad = []
    for k in ("group", "lang", "difficulty", "category", "name"):
        pg.click(f"#t-prompts th[data-psort='{k}']")
        if pg.evaluate("(state.ptSort || {}).key") != k:
            bad.append(k)
    s.ok("the prompt list of the Test tab sorts by every column", not bad, bad)
    count = lambda: pg.evaluate("promptBoxes().filter((i) => i.checked).length")
    n_default = count()
    pg.click("#t-speed")
    n_speed = count()
    pg.click("#t-default")
    s.ok("a preset changes the selection, 'default' brings the default back", n_speed != n_default and until(pg, f"promptBoxes().filter((i) => i.checked).length === {n_default}"), (n_default, n_speed, count()))
    total = pg.evaluate("promptBoxes().length")
    pg.click("#tp-head")  # first click: all - long sessions, codebase edits, refusal tests and the sweep ask first
    until(pg, "true"); pg.wait_for_timeout(500)
    kinds = pg.evaluate("[...new Set(promptBoxes().filter((i) => i.checked).map((i) => promptById(i.value).kind))]")
    s.ok("the header check box asks before long sessions, refusal tests ...; 'no' leaves them out",
         len(asked) >= 2 and not {"deviation", "safety"} & set(kinds) and count() < total, (len(asked), kinds))
    pg.click("#t-default")
    s.ok("('default' resets it)", until(pg, f"promptBoxes().filter((i) => i.checked).length === {n_default}"))
    pg.uncheck("#t-liveout")
    off = pg.evaluate("localStorage.getItem('live-output')")
    pg.check("#t-liveout")
    s.ok("the live output switch is remembered", off == "0" and pg.evaluate("localStorage.getItem('live-output')") == "1", off)
    s.ok("no page errors", not pg.errors, pg.errors[:2])
    pg.close()


def check_stop_resume(s: Suite) -> None:
    """Stop a running test with the button, see the open details of the live run follow, and resume it from there."""
    pg = s.page()
    asked = []
    pg.on("dialog", lambda d: (asked.append(d.message), d.accept()))
    t0 = time.time()
    run_test(s, pg, ["short_en", "long_gen_en", "json_extract_en"], [""])
    started = until(pg, "state.outRunning && state.phase === 'single'", 120000)
    rid = max((r["id"] for r in json.loads(s.get("/api/runs")[1]) if r["status"] == "running"), default=-1)
    s.ok("a test is running", started and rid > 0, rid)
    open_run(pg, rid)
    s.ok("its details show it live", "live" in pg.inner_text("#run-detail"))
    pg.click("#tabs button[data-tab='test']"); pg.click("#t-stop")
    stopped = until(pg, "!state.outRunning", 90000)
    status = json.loads(s.get(f"/api/runs/{rid}")[1])["run"]["status"]
    s.ok("'Stop' ends it: the run is stored as aborted", stopped and status == "aborted", status)
    pg.click("#tabs button[data-tab='runs']")
    follow = False
    for _ in range(20):
        pg.evaluate("state.runsChecked = 0; checkRuns()")
        if until(pg, f"state.runD && state.runD.run.id === {rid} && state.runD.run.status === 'aborted'", 1500):
            follow = True
            break
    s.ok("the open details of the live run follow when it ends (Resume button shown)", follow and pg.locator("#run-resume").count() == 1)
    pg.click("#run-resume")
    s.ok("Resume asks with the plan, then runs in the Test tab", until(pg, "currentTab === 'test'", 30000) and any(f"Resume run #{rid}" in m for m in asked), asked[-1:])
    wait_done(pg, time.time())
    run = json.loads(s.get(f"/api/runs/{rid}")[1])["run"]
    s.ok("the resumed run is done, in two parts", run["status"] == "done" and len(run["settings"].get("segments") or []) == 2,
         (run["status"], len(run["settings"].get("segments") or [])))
    s.ok("no page errors", not pg.errors, pg.errors[:2])
    pg.close()
    s.get(f"/api/runs/{rid}", method="DELETE")  # the sample copy stays as it was for the groups after this one


def check_responses_actions(s: Suite) -> None:
    """Responses: images of the question, pinning a run's column, the pre-selection check boxes, and every tile's 'show
    relevant prompts' in the run details."""
    pg = s.page()
    pg.evaluate("showResponses([4, 5, 6])")
    until(pg, "$('ans-prompt').options.length > 20", 30000)
    vision = pg.evaluate("state.ansOptions.map(([, id]) => id).find((id) => (lookupPrompt(id) || {images: []}).images.length)")
    pg.select_option("#ans-prompt", vision)
    s.ok("a prompt with an image shows it above the answers", until(pg, "document.querySelectorAll('#ans-images img').length > 0 && document.querySelectorAll('#ans-grid .anshdr').length === 3", 30000), vision)
    pg.locator("#ans-grid .anshdr").nth(1).click()
    pinned = pg.evaluate("state.ansPin")
    s.ok("a click on a run's column pins its highlight", pinned == 5 and pg.evaluate("document.querySelectorAll('#ans-grid .hl-dim').length") > 0, pinned)
    pg.locator("#ans-grid .anshdr").nth(1).click()
    s.ok("a second click releases it", pg.evaluate("state.ansPin") is None)
    n = pg.evaluate("state.ansOptions.length")
    pg.click("#ans-set > summary")
    pg.locator("#ans-set .tlist input").first.uncheck()
    s.ok("unticking a prompt in the pre-selection narrows the list", pg.inner_text("#ans-set > summary") == f"{n - 1} of {n} prompts"
         and pg.evaluate("$('ans-prompt').options.length") == n - 1, pg.inner_text("#ans-set > summary"))
    pg.locator("#ans-set .tlist input").first.check()
    s.ok("ticking it again shows all", pg.inner_text("#ans-set > summary") == f"all {n} prompts")
    # every 'show relevant prompts' button of run 3 (one per gauge that has prompts)
    open_run(pg, 3)
    n_btn = pg.locator("#run-detail .tilebtn button:not([disabled])").count()
    bad = []
    for i in range(n_btn):
        if not open_run(pg, 3):
            bad.append((i, "run not opened")); continue
        b = pg.locator("#run-detail .tilebtn button:not([disabled])").nth(i)
        tile = b.evaluate("(x) => (x.closest('.kpi') || x.closest('[data-key]') || x.parentElement).textContent.trim().slice(0, 30)")
        b.click()
        if not until(pg, "currentTab === 'ans' && state.ansOptions.length > 0 && $('ans-prompt').options.length > 0 && $('ans-prompt').options.length <= state.ansOptions.length", 30000):
            bad.append((i, tile))
    s.ok(f"every tile's 'show relevant prompts' opens a narrowed list ({n_btn} tiles)", n_btn >= 7 and not bad, bad)
    s.ok("no page errors", not pg.errors, pg.errors[:2])
    pg.close()


def check_column_filters(s: Suite) -> None:
    """The column filters under the titles of every list and sortable report table, by typing as a user does."""
    pg = s.page()
    runs = json.loads(s.get("/api/runs")[1])
    pg.click("#tabs button[data-tab='runs']"); until(pg, "$('runs-table').tBodies[0].rows.length > 3")
    rows_shown = "[...$('runs-table').tBodies[0].rows].filter((r) => !r.classList.contains('cf-out')).map((r) => +r.dataset.id)"
    titles = pg.evaluate("[...$('runs-table').tHead.rows[0].cells].map((c) => [c.textContent.trim(), c.classList.contains('mark'), c.hasAttribute('data-cf-icon')])")
    fields = pg.evaluate("[...$('runs-table').tHead.rows[1].cells].map((c) => { const i = c.querySelector('input'); return i ? (i.disabled ? 'icon' : 'text') : ''; })")
    s.ok("Results: a field under every titled column, greyed under the symbol columns, none over the check boxes",
         fields == ["" if m else "icon" if ic else "text" for t, m, ic in titles], fields)
    s.ok("Results: the filter row is smaller than the table", pg.evaluate("parseFloat(getComputedStyle(document.querySelector('#runs-table input[data-cfk=model]')).fontSize) < parseFloat(getComputedStyle(document.querySelector('#runs-table td')).fontSize)"))
    s.ok("Results: no filter, no count line", pg.evaluate("document.querySelector('#tab-runs .cf-count').textContent") == "")
    pg.locator("#runs-table input[data-cfk=model]").fill("qwen*")
    want = sorted(r["id"] for r in runs if r["model"].lower().startswith("qwen"))
    s.ok("typing filters live: \"qwen*\" in Model", sorted(pg.evaluate(rows_shown)) == want, [pg.evaluate(rows_shown), want])
    pg.locator("#runs-table input[data-cfk=kind]").fill("OLLAMA")
    want2 = sorted(r["id"] for r in runs if r["model"].lower().startswith("qwen") and "ollama" in r["kind"])
    s.ok("two fields narrow together, upper/lower case ignored", sorted(pg.evaluate(rows_shown)) == want2, [pg.evaluate(rows_shown), want2])
    cnt = pg.inner_text("#tab-runs .cf-count")
    s.ok("the count line says how many are shown", f"{len(want2)} of {len(runs)} runs shown" in cnt, cnt)
    pg.locator("#runs-table input[data-cfk=kind]").fill("")
    pg.locator("#runs-table input[data-cfk=model]").fill("q*3*b")
    want = sorted(r["id"] for r in runs if re.search("q.*3.*b", r["model"].lower()))
    s.ok("* in the middle stands for anything (q*3*b)", sorted(pg.evaluate(rows_shown)) == want, [pg.evaluate(rows_shown), want])
    pg.locator("#runs-table input[data-cfk=model]").fill("")
    pg.locator("#runs-table input[data-cfk=avg_tps]").fill(">100")
    want = sorted(r["id"] for r in runs if (r.get("avg_tps") or 0) > 100 and round(r["avg_tps"], 1) > 100)
    s.ok("\">100\" compares the number (Avg tok/s)", sorted(pg.evaluate(rows_shown)) == want, [pg.evaluate(rows_shown), want])
    pg.locator("#runs-table input[data-cfk=avg_tps]").fill("<=  50")
    want = sorted(r["id"] for r in runs if r.get("avg_tps") is not None and round(r["avg_tps"], 1) <= 50)
    s.ok("\"<= 50\" too; a run without the number (-) never matches", sorted(pg.evaluate(rows_shown)) == want, [pg.evaluate(rows_shown), want])
    pg.locator("#runs-table input[data-cfk=avg_tps]").press("Escape")
    s.ok("Esc empties the field: every run is back", len(pg.evaluate(rows_shown)) == len(runs) and pg.input_value("#runs-table input[data-cfk=avg_tps]") == "")
    # the filter row follows the hidden column sets (Scores, Test parameters)
    pg.locator("#runs-table input[data-cfk=model]").fill("qwen")
    for box in ("#r-scores", "#r-params"):
        pg.check(box); pg.wait_for_timeout(200)
        xs = pg.evaluate("[0, 1].map((n) => [...$('runs-table').tHead.rows[n].cells].filter((c) => c.offsetWidth).map((c) => Math.round(c.getBoundingClientRect().left)))")
        s.ok(f"{box}: the filter fields stay under their titles", xs[0] == xs[1], xs)
        pg.uncheck(box)
    # a marked run hidden by the filter stays marked; the header check box acts on what is shown
    hidden_one = next(r["id"] for r in runs if "qwen" not in r["model"].lower())
    pg.locator("#runs-table input[data-cfk=model]").fill("")
    mark_runs(pg, [hidden_one])
    pg.locator("#runs-table input[data-cfk=model]").fill("qwen")
    s.ok("a marked run the filter hides stays marked", pg.evaluate(f"state.marked.has({hidden_one})") and "(1)" in pg.inner_text("#r-export"))
    cnt = pg.inner_text("#tab-runs .cf-count")
    s.ok("the count line says that a marked run is hidden", "1 marked run is hidden by the filter" in cnt, cnt)
    pg.click("#r-mark-all")
    shown = pg.evaluate(rows_shown)
    s.ok("the header check box marks only the runs shown (the hidden mark stays)", pg.evaluate("[...state.marked].sort((a, b) => a - b)") == sorted(shown + [hidden_one]), pg.evaluate("[...state.marked]"))
    pg.evaluate("loadRuns()"); pg.wait_for_timeout(1500)
    s.ok("the list fetched anew comes out filtered", sorted(pg.evaluate(rows_shown)) == sorted(shown) and pg.input_value("#runs-table input[data-cfk=model]") == "qwen")
    pg.click("#tab-runs .cf-clear")
    s.ok("\"clear filters\" shows every run again and empties the fields", len(pg.evaluate(rows_shown)) == len(runs) and pg.evaluate("[...document.querySelectorAll('#runs-table input[data-cf]')].every((i) => !i.value)"))
    mark_runs(pg, [])
    pg.locator("#runs-table input[data-cfk=model]").fill("qwen")
    pg.click("#runs-table input[data-cfk=model] + .cf-x")
    s.ok("the x empties its field", pg.input_value("#runs-table input[data-cfk=model]") == "" and len(pg.evaluate(rows_shown)) == len(runs))
    # run details: a sortable report table; a further repetition / group heading follows its group
    has_vision = lambda r: any("vision" in p.get("prompt_id", "") for p in json.loads(s.get(f"/api/runs/{r['id']}")[1]).get("single", []))
    rid = next(r["id"] for r in runs if r["status"] == "done" and has_vision(r))  # (earlier groups add runs of their own)
    open_run(pg, rid)
    single = "input[data-cf='run:single'][data-cfk=prompt]"
    reveal(pg, pg.locator(single))
    pg.locator(single).fill("vision")
    vis = pg.evaluate(f"(() => {{ const t = document.querySelector(\"{single}\").closest('table'); return [...t.tBodies[0].rows].filter((r) => !r.classList.contains('cf-out')).map((r) => [r.cells.length, r.cells[0].textContent]); }})()")
    s.ok("run details: only the prompts with \"vision\" and the headings of their groups", vis and all(n == 1 or "vision" in t.lower() for n, t in vis) and any(n == 1 for n, t in vis), vis)
    s.ok("run details: a group without a match loses its heading", not any(n == 1 and "Performance" in t for n, t in vis) or any(n > 1 for n, t in vis))
    s.ok("run details: the count line", "rows shown" in pg.evaluate(f"document.querySelector(\"{single}\").closest('.table-wrap').querySelector('.cf-count').textContent"))
    pg.locator(single).focus(); pg.keyboard.type("x"); pg.keyboard.press("Backspace")
    pg.evaluate("$('run-detail').innerHTML = renderRun(state.runD)"); pg.wait_for_timeout(200)  # drawn anew (a live run does that)
    s.ok("run details drawn anew while typing: the field keeps its text and the focus",
         pg.evaluate(f"document.activeElement === document.querySelector(\"{single}\") && document.activeElement.value === 'vision'"))
    s.ok("the same table name in Compare is a filter of its own", pg.evaluate("!(state.colFilters['cmp:single'] || {}).prompt"))
    pg.locator(single).fill("")
    # Compare: kept when a run is added
    ids = [r["id"] for r in runs][:3]
    pg.evaluate(f"setCompare({ids[:2]})"); pg.evaluate("showTab('cmp')")
    until(pg, "!!document.querySelector(\"input[data-cf='cmp:single'][data-cfk=prompt]\")")
    cin = "input[data-cf='cmp:single'][data-cfk=prompt]"
    reveal(pg, pg.locator(cin))
    pg.locator(cin).fill("short")
    shown_c = f"[...document.querySelector(\"{cin}\").closest('table').tBodies[0].rows].filter((r) => !r.classList.contains('cf-out') && r.cells.length > 1).map((r) => r.cells[0].textContent)"
    a = pg.evaluate(shown_c)
    s.ok("Compare: the table filters", a and all("short" in x.lower() for x in a), a)
    pg.evaluate(f"setCompare({ids})"); until(pg, f"state.cmp && state.cmp.runs && state.cmp.runs.length === 3", 8000); pg.wait_for_timeout(1500)
    b = pg.evaluate(shown_c)
    s.ok("Compare: a further run keeps the filter", pg.input_value(cin) == "short" and b and all("short" in x.lower() for x in b), [pg.input_value(cin), b])
    s.ok("Compare: the run columns still carry their run (highlight) under the filter row",
         pg.evaluate(f"(() => {{ const t = document.querySelector(\"{cin}\").closest('table'), th = [...t.tHead.rows[0].cells], c = th.findIndex((x) => x.dataset.run != null); "
                     "const r = [...t.tBodies[0].rows].find((x) => x.cells.length > 1 && !x.classList.contains('cf-out')); return c > 0 && !!r && r.cells[c].dataset.run === th[c].dataset.run; })()"))
    reveal(pg, pg.locator(cin)); pg.locator(cin).fill("")
    # Test tab: the model list (a grid) and the prompt table
    pg.click("#tabs button[data-tab='test']"); pg.select_option("#t-ep", "mock-ollama"); until(pg, "modelRows().length === 8")
    models = pg.evaluate("modelRows().map((r) => r.dataset.model)")
    first = next(m for m in models if "3" not in m)
    pg.evaluate("modelRows().forEach((r) => { r.querySelector('.mchk').checked = false; })")
    pg.locator(f"#t-models .mrow[data-model='{first}'] .mchk").check()
    pg.locator("#t-models input[data-cfk=name]").fill("*3*")
    vis_m = pg.evaluate("modelRows().filter((r) => !r.classList.contains('cf-out')).map((r) => r.dataset.model)")
    s.ok("Test > Models: \"*3*\" shows only those models", vis_m == [m for m in models if "3" in m], vis_m)
    s.ok("Test > Models: the symbol columns have greyed fields", pg.evaluate("[...document.querySelectorAll('#t-models .cf-row input')].filter((i) => i.disabled).length") == 4)
    s.ok("Test > Models: a ticked model the filter hides is still tested", pg.evaluate("checkedModels()") == [first] and "1 selected model is hidden by the filter (still tested)" in pg.inner_text("#tm-count"), [pg.evaluate("checkedModels()"), pg.inner_text("#tm-count")])
    pg.click("#tm-head")
    s.ok("Test > Models: the header check box ticks only what is shown", pg.evaluate("checkedModels().length") == len(vis_m) + 1, pg.evaluate("checkedModels()"))
    pg.click("#tm-count .cf-clear")
    s.ok("Test > Models: clear filters", len(pg.evaluate("modelRows().filter((r) => !r.classList.contains('cf-out'))")) == 8)
    pg.click("#t-speed")
    pg.locator(".ptable input[data-cfk=Group]").fill("quality")
    n_shown = pg.evaluate("shownBoxes().length")
    want = pg.evaluate("promptBoxes().filter((i) => !i.closest('tr').hidden && promptById(i.value).group.includes('quality')).length")
    s.ok("Test > Prompts: Group \"quality\"", n_shown == want and n_shown > 0, [n_shown, want])
    s.ok("Test > Prompts: the capability check row always stays", pg.evaluate("!document.querySelector('.ptable tr.caps').classList.contains('cf-out')"))
    sel = pg.inner_text("#t-selcount")
    s.ok("Test > Prompts: selected prompts the filter hides are named (still tested)", "hidden by the column filter (still tested)" in sel, sel)
    pg.click("#t-selcount .cf-clear")
    # Settings: prompts and endpoints
    pg.evaluate("showTab('prompts')"); until(pg, "$('pr-table').tBodies[0].rows.length > 10")
    pg.locator("#pr-table input[data-cfk=name]").fill("OCR")
    n = pg.evaluate("[...$('pr-table').tBodies[0].rows].filter((r) => rowShown(r)).length")
    want = pg.evaluate("state.prompts.filter((p) => p.name.toLowerCase().includes('ocr')).length")
    s.ok("Settings > Prompts: the name filter", n == want and n > 0, [n, want])
    s.ok("Settings > Prompts: count line", f"{n} of " in pg.inner_text("#tab-prompts .cf-count"), pg.inner_text("#tab-prompts .cf-count"))
    pg.locator("#pr-table input[data-cfk=name]").fill("")
    pg.evaluate("showTab('ep')"); until(pg, "$('ep-table').tBodies[0].rows.length > 0")
    pg.locator("#ep-table input[data-cfk=Name]").fill("vllm")
    n = pg.evaluate("[...$('ep-table').tBodies[0].rows].filter((r) => rowShown(r)).map((r) => r.dataset.name)")
    s.ok("Settings > Endpoints: the name filter", n and all("vllm" in x for x in n), n)
    pg.locator("#ep-table input[data-cfk=Name]").fill("")
    s.ok("the filter row stays out of print", pg.evaluate("[...document.querySelectorAll('tr.cf-row, .mhdr.cf-row')].every((r) => r.classList.contains('no-print'))"))


CHECKS = [("tour", check_tour), ("home", check_home), ("results", check_results), ("compare", check_compare), ("responses", check_responses),
          ("prompts", check_prompts), ("refusal", check_refusal), ("settings", check_settings), ("test_tab", check_test_tab), ("security", check_security),
          ("numbers", check_numbers), ("batch_thinking", check_batch_thinking), ("live_output", check_live_output), ("interrupted", check_interrupted), ("edit_distance", check_edit_distance), ("cli", check_cli), ("prefill", check_prefill), ("answer_checks", check_answer_checks), ("truth", check_truth), ("codebase", check_codebase), ("resume", check_resume), ("loop_stop", check_loop_stop), ("clean_server", check_clean_server), ("patch_room", check_patch_room), ("gauge_lists", check_gauge_lists), ("gpu_presets", check_gpu_presets), ("classify", check_classify), ("classify_ui", check_classify_ui), ("prompt_filter", check_prompt_filter), ("live_replay", check_live_replay), ("restart_notice", check_restart_notice), ("nav", check_nav), ("endpoint_form", check_endpoint_form), ("results_actions", check_results_actions), ("reuse", check_reuse), ("import_compare", check_import_compare), ("prompt_files", check_prompt_files), ("test_actions", check_test_actions), ("stop_resume", check_stop_resume), ("responses_actions", check_responses_actions), ("column_filters", check_column_filters),
          ("open_browser", check_open_browser)]
UPDATE_BASELINE = False


def free_port() -> int:
    with socket.socket() as sk:
        sk.bind(("127.0.0.1", 0))
        return sk.getsockname()[1]


def main() -> int:
    global UPDATE_BASELINE
    ap = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    ap.add_argument("--only", help="comma separated check groups: " + ", ".join(n for n, _ in CHECKS))
    ap.add_argument("--update-baseline", action="store_true", help="write baseline_sample.json from the current numbers")
    ap.add_argument("--headed", action="store_true")
    args = ap.parse_args()
    UPDATE_BASELINE = args.update_baseline
    only = set(args.only.split(",")) if args.only else {n for n, _ in CHECKS}
    from playwright.sync_api import sync_playwright

    sample = ROOT / "results.db.sample"
    if not sample.exists():
        print("results.db.sample is missing"); return 2
    mocks = Mocks().start()
    home = Path(tempfile.mkdtemp(prefix="llm-probe-gui-"))
    shutil.copy(sample, home / "results.db")
    cfg = {"endpoints": [
        {"name": "mock-ollama", "kind": "ollama", "base_url": f"http://127.0.0.1:{mocks.ports['ollama']}", "price_in": 0.15, "price_out": 0.6, "currency": "EUR"},
        {"name": "mock-vllm", "kind": "vllm", "base_url": f"http://127.0.0.1:{mocks.ports['vllm']}"},
        {"name": "mock-stream", "kind": "openai", "base_url": f"http://127.0.0.1:{mocks.ports['stream']}/v1", "api_key": FAKE_KEY}]}
    (home / "config.json").write_text(json.dumps(cfg))
    os.chmod(home / "config.json", 0o600)
    port = free_port()
    log = open(home / "server.log", "w")
    server = subprocess.Popen([sys.executable, "-m", "llm_probe", "--server", "--port", str(port)], cwd=ROOT, stdout=log, stderr=log,
                              env={**os.environ, "LLM_PROBE_HOME": str(home)})
    try:
        for _ in range(60):
            with socket.socket() as sk:
                if sk.connect_ex(("127.0.0.1", port)) == 0:
                    break
            time.sleep(0.25)
        with sync_playwright() as p:
            browser = p.chromium.launch(headless=not args.headed)
            suite = Suite(f"http://127.0.0.1:{port}", home, mocks, browser)
            for name, fn in CHECKS:
                if name not in only:
                    continue
                suite.group = name
                print(f"== {name}", flush=True)
                try:
                    fn(suite)
                except Exception as e:  # a crashed group is one failure, the others still run
                    import traceback; traceback.print_exc()
                    suite.ok("group ran to the end", False, f"{type(e).__name__}: {e}")
            browser.close()
        passed = sum(1 for ok, _ in suite.results if ok)
        print(f"\n{passed} / {len(suite.results)} checks passed")
        for ok, name in suite.results:
            if not ok:
                print("  FAILED:", name)
        return 0 if passed == len(suite.results) else 1
    finally:
        server.terminate()
        try:
            server.wait(10)
        except subprocess.TimeoutExpired:
            server.kill()
        mocks.stop()
        shutil.rmtree(home, ignore_errors=True)


if __name__ == "__main__":
    sys.exit(main())
