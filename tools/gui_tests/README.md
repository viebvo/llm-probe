# GUI regression

One command drives every tab of the web UI with [Playwright](https://playwright.dev/python/) against **mock model servers**
and a **copy of `results.db.sample`** - no real endpoint, no real data, nothing of yours is touched (it works in a temporary home
folder and starts its own server on a free port).

```bash
pip install playwright && playwright install chromium     # once
.venv/bin/python tools/gui_tests/run.py                    # everything (about 3-6 minutes)
.venv/bin/python tools/gui_tests/run.py --only results,test_tab
.venv/bin/python tools/gui_tests/run.py --update-baseline  # accept new numbers of the sample runs, on purpose
```

Exit code 0 = every check passed. **Run it after every build.**

| group | what it covers |
|---|---|
| `tour` | all tabs in light and dark: no script errors, the version, a tooltip text behind every `data-tip` |
| `home` | the Home tab (TL;DR lines, buttons) |
| `results` | the runs list (header check box, sort rotation, parameter columns), run details (thinking outcome, cost with currency, gauges, "show relevant prompts", greyed empty boxes), marking and export (host names masked) |
| `compare` | three runs side by side: legends with units, cost, highlight and pin |
| `responses` | the question above the answers, the pre-selection list and its presets, the text filter, column highlight |
| `prompts` | the catalogue, sort rotation, read-only built-in prompts |
| `settings` | endpoints, the currency and its unit next to the prices, no secret in the page, Test API |
| `test_tab` | the model list (size, quantization, sort, header check box), per-model parameters and the reset button, several thinking modes / num_ctx values = a batch, num_ctx typing (Ollama), num_ctx `auto` (offered in both fields, the line under the fields, red next to numbers), read-only and greyed on vLLM, hidden without a known context, prompt presets |
| `security` | foreign Host header and foreign origin refused, security headers, no secret in the API answers |
| `numbers` | scores, single-phase statistics, answer checks and token totals of the sample runs against `baseline_sample.json` |
| `batch_thinking` | end to end on a mock model: two thinking modes ticked = two runs, each with its own mode |
| `live_output` | a fast model on a 4x throttled browser: responsive page, resize while streaming, tok/s, the stream open only while a test runs, the running dot, the text-only fade |
| `nav` | the tab bar and the Settings sub-tabs by click |
| `endpoint_form` | Settings > Endpoints by click: new, save, the default port of the type, a row click, Test SSH without a host, a refused save, delete |
| `results_actions` | Results by click: a row opens the run, the note, as A / as B, Compare marked, Show responses, Export (host names masked or kept), Export PDF, the capability answers, "show answer(s)", every column's sort, the column grips |
| `reuse` | "Reuse for test": endpoint, models and parameters of the marked runs in the Test tab; a model the endpoint lacks; runs of two endpoints |
| `import_compare` | Import by the file chooser (new, already there, broken), the red Compare warning for prompts asked differently, the run slots, sorting, the column layout, the comparison report, Delete |
| `prompt_files` | Settings > Prompts: save, mark, export, import with its conflict dialogs (rename for all, cancel), a broken file, copy of a built-in, an image, sorting, delete |
| `test_actions` | the Q button, sorting the model and prompt lists, the model list's column grip, presets and "default", the header check box asking first, the live output switch |
| `stop_resume` | Stop a running test by its button, the open details of the live run follow, Resume from there (two parts) |
| `responses_actions` | images of the question, pinning a run's column, the pre-selection check boxes, every tile's "show relevant prompts" |
| `column_filters` | the filter row under the column titles by typing: Results (contains, `*`, `>100`, `<= 50`, Esc, ×, clear filters, aligned with Scores / Test parameters, a hidden marked run stays marked, header check box on the rows shown, kept over a new fetch), run details (group headings, focus kept when drawn anew), Compare (kept when a run is added), Test > Models and Prompts (hidden but ticked = still tested), Settings > Prompts and Endpoints |

More groups test single features (command line, prefill figures, resume, clean server, loop stop, truthfulness, codebase edits,
classification ...): see `CHECKS` at the end of `run.py`.

The groups from `nav` on act **by click**, as a user does (the older groups often call the page's functions directly, which leaves
the click bindings untested), and clean up after themselves, so the sample copy stays as it was. They wait for conditions with
`until()` (polled with `evaluate`: the page's CSP forbids what `wait_for_function` needs), not with fixed pauses.

The mock servers (`mocks.py`): an Ollama look-alike with eight models (sizes, quantizations, capabilities), a vLLM look-alike
(`max_model_len` 32768) and an OpenAI-compatible model that streams fast, long answers.

**Every bug found in the GUI deserves one more check here** - write it in the group of the tab it belongs to. The suite is meant to
grow with the program; a green run says "the things we once got wrong still work".
