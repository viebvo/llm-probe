"""Codebase edits: can a model find its way in an existing project and change it precisely?

The model gets a whole project (assets/codebase/<project>, about 9k tokens) plus one small task and answers with
SEARCH/REPLACE edit blocks. The blocks are applied to the files, and the project's own test suite runs in the sandbox
(sandbox.py), plus the tests of the task. Every task is a separate request on the unchanged project, so the tasks are
independent; they sit at different depths of the prompt (start, middle, end, across files) and one of them depends on
a rule given at the start.

The name of every task ends with the context it needs ("(16k context)"): a server with a smaller context cuts the
project, and the answer then says nothing about the model (the response counts as undecided, see storage.truncated).

A result has three items, and no free pass: an answer whose edits cannot be applied, or that does not solve the task,
fails all three - the old tests of an untouched project would pass, but that is not to the model's credit.

self_check() verifies the definitions: every reference edit applies, passes all tests and the rules, and the
unchanged project fails the new tests of every task but passes the existing ones.
"""

from __future__ import annotations

import ast
import hashlib
import json
import re
import sys
from dataclasses import dataclass, field
from functools import lru_cache
from pathlib import Path

from .check import parse_code, strip_thinking

ASSETS = Path(__file__).resolve().parent / "assets" / "codebase"
CHECK_VERSION = 2  # bump when parsing, applying or judging edits changes (cached results are then checked anew)


@dataclass
class Task:
    id: str  # unique, with the context size: "roombook_16k_bugfix"
    name: str  # what the task is about, shown with the context size
    where: str  # where in the project the change belongs (for the docs and the UI)
    request: str
    tests: dict[str, str] = field(default_factory=dict)  # added by the task: name -> test source
    drop: list[str] = field(default_factory=list)  # existing tests the task makes invalid (the behaviour changes)
    ref: str = ""  # reference answer: edit blocks
    difficulty: str = "easy"  # a key of prompts.DIFFICULTIES; hard = few local models solve it


@dataclass
class Project:
    id: str
    package: str  # the folder below assets/codebase
    context: int  # the context the prompt needs, in tokens (16384 = "16k")
    order: list[str]  # file order in the prompt
    fixtures: str  # helper module for the tests (written next to the package, not shown to the model)
    tests: dict[str, str]
    tasks: list[Task]

    @property
    def label(self) -> str:
        return f"{self.context // 1024}k context"


# ---------------------------------------------------------------- prompt

RULES = (
    "Rules for every change:\n"
    "1. Only the Python standard library (Python 3.10 or newer).\n"
    "2. Do not rename or remove existing public functions, classes or methods; existing calls must keep working "
    "(new optional parameters are fine).\n"
    "3. Report errors only with the exception classes from roombook/errors.py.\n"
    "4. No print() calls.\n"
    "The project has a test suite (not shown). All of its tests pass now and must keep passing, except where the task "
    "changes the behaviour on purpose."
)

FORMAT = (
    "Answer with edit blocks only - no whole files. One block per change, in exactly this format:\n\n"
    "FILE: roombook/example.py\n"
    "<<<<<<< SEARCH\n"
    "(lines copied exactly from the current file)\n"
    "=======\n"
    "(the new lines)\n"
    ">>>>>>> REPLACE\n\n"
    "The SEARCH part must match exactly one place of the file: copy it character for character and include enough "
    "lines to make it unique. Blocks are applied one after the other. To add a new file, use an empty SEARCH part. "
    "A short explanation before the blocks is fine."
)


def files(project: Project) -> dict[str, str]:
    """The files of the project: relative path ("roombook/x.py") -> text, in prompt order."""
    return {name: _read(project.package, name) for name in project.order}


@lru_cache(maxsize=None)
def _read(package: str, name: str) -> str:
    return (ASSETS / name).read_text(encoding="utf-8") if name.startswith(package + "/") else ""


def prompt_text(project: Project, task: Task) -> str:
    """The project first (the same for every task: a server can reuse its cache), the task last."""
    parts = [f"You are working on the Python project `{project.package}`. Here are all of its files.\n\n{RULES}"]
    for name, text in files(project).items():
        parts.append(f"FILE: {name}\n```python\n{text.rstrip()}\n```")
    parts.append(f"Task:\n{task.request}\n\n{FORMAT}")
    return "\n\n".join(parts)


# ---------------------------------------------------------------- edit blocks

_FILE = re.compile(r"^[\s>*#`_]*(?:file|path)\s*:\s*[`*_\"']*([\w./\\-]+?)[`*_\"']*\s*$", re.I)
_BARE = re.compile(r"^[\s*#`_]*([\w./\\-]+\.py)[`*_]*\s*$")
_START = re.compile(r"^\s*<{5,9}\s*SEARCH\s*$")
_MID = re.compile(r"^\s*={5,9}\s*$")
_END = re.compile(r"^\s*>{5,9}\s*REPLACE\s*$")
_FENCE = re.compile(r"^\s*```")


@dataclass
class Edit:
    file: str
    search: str
    replace: str


def parse_edits(answer: str) -> tuple[list[Edit], str]:
    """The edit blocks of an answer and an error ('' = fine). A block takes the file named last before it (a FILE:
    line, or a line with just a path); markdown around it (fences, bold, quotes) is ignored."""
    edits: list[Edit] = []
    current = ""
    lines = strip_thinking(answer).splitlines()
    i = 0
    while i < len(lines):
        line = lines[i]
        if m := _FILE.match(line) or _BARE.match(line):
            current = m.group(1).replace("\\", "/")
        elif _START.match(line):
            search: list[str] = []
            replace: list[str] = []
            part = search
            i += 1
            while i < len(lines) and not _END.match(lines[i]):
                if part is search and _MID.match(lines[i]):
                    part = replace
                elif not (_FENCE.match(lines[i]) and (i + 1 == len(lines) or _END.match(lines[i + 1]))):
                    part.append(lines[i])
                i += 1
            if i == len(lines) or part is search:
                return edits, "an edit block is not complete (missing ======= or >>>>>>> REPLACE)"
            if not current:
                return edits, "an edit block names no file"
            edits.append(Edit(current, "\n".join(search), "\n".join(replace)))
        i += 1
    if not edits:
        big = max((len(b) for b in re.findall(r"```[^\n]*\n(.*?)```", answer, re.S)), default=0)
        return edits, "whole files instead of edit blocks" if big > 1500 else "no edit blocks"
    return edits, ""


def _resolve(name: str, project_files: dict[str, str], package: str) -> str | None:
    """The project file an edit means: the exact path, or the unique file of that name (a path without the package)."""
    name = name.removeprefix("./")
    if name in project_files:
        return name
    hits = [f for f in project_files if f.endswith("/" + name.split("/")[-1])] if "/" not in name else []
    if len(hits) == 1:
        return hits[0]
    if name.startswith(package + "/") and name.endswith(".py") and ".." not in name.split("/"):
        return name  # a new file of the package (only allowed with an empty SEARCH part)
    return None


def _strip_blank(lines: list[str]) -> list[str]:
    while lines and not lines[0].strip():
        lines = lines[1:]
    while lines and not lines[-1].strip():
        lines = lines[:-1]
    return lines


def _replace_once(text: str, search: str, replace: str) -> tuple[str | None, str, bool]:
    """(new text, error, loose): the SEARCH lines replaced at their one place - matched exactly, else ignoring
    trailing spaces and blank lines around the block (loose)."""
    want = _strip_blank(search.splitlines())
    if not want:
        return None, "empty SEARCH for an existing file", False
    have = text.splitlines()
    exact = [i for i in range(len(have) - len(want) + 1) if have[i:i + len(want)] == want]
    loose = False
    if not exact:
        norm = [x.rstrip() for x in want]
        exact = [i for i in range(len(have) - len(want) + 1) if [x.rstrip() for x in have[i:i + len(want)]] == norm]
        loose = True
    if not exact:
        return None, "SEARCH not found", loose
    if len(exact) > 1:
        return None, f"SEARCH matches {len(exact)} places", loose
    i = exact[0]
    new = have[:i] + _strip_blank(replace.splitlines()) + have[i + len(want):] if replace.strip() else have[:i] + have[i + len(want):]
    return "\n".join(new) + "\n", "", loose


def apply_edits(project: Project, edits: list[Edit]) -> tuple[dict[str, str], dict]:
    """The project files with the edits applied and what happened: {"applied": n, "loose": n, "changed": [files],
    "error": "" or why an edit could not be applied}. On an error the files are returned as far as they got."""
    out = dict(files(project))
    info = {"applied": 0, "loose": 0, "changed": [], "error": ""}
    for n, e in enumerate(edits, 1):
        name = _resolve(e.file, out, project.package)
        if name is None:
            info["error"] = f"unknown file {e.file!r} (block {n})"
            break
        if name not in out:
            if e.search.strip():
                info["error"] = f"{name} does not exist (block {n})"
                break
            out[name] = e.replace.rstrip() + "\n"
        else:
            new, err, loose = _replace_once(out[name], e.search, e.replace)
            if new is None:
                info["error"] = f"{err} (block {n}, {name.split('/')[-1]})"
                break
            out[name] = new
            info["loose"] += loose
        info["applied"] += 1
        if name not in info["changed"]:
            info["changed"].append(name)
    return out, info


# ---------------------------------------------------------------- rules (checked without running the code)

def _public(tree: ast.Module) -> set[str]:
    names = set()
    for node in tree.body:
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)) and not node.name.startswith("_"):
            names.add(node.name)
            if isinstance(node, ast.ClassDef):
                names |= {f"{node.name}.{n.name}" for n in node.body
                          if isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef)) and not n.name.startswith("_")}
    return names


def rule_violations(project: Project, changed: dict[str, str]) -> list[str]:
    """Broken rules in the changed files: imports outside the standard library, print() calls, public names that
    are gone. (Rule 3, the project's exceptions, is what the tests of the tasks check.)"""
    original = files(project)
    stdlib = set(sys.stdlib_module_names) | {project.package}
    problems = []
    for name, text in changed.items():
        try:
            tree = parse_code(text)
        except SyntaxError as e:
            problems.append(f"{name}: syntax error in line {e.lineno}")
            continue
        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                bad = [a.name for a in node.names if a.name.split(".")[0] not in stdlib]
            elif isinstance(node, ast.ImportFrom) and not node.level:
                bad = [node.module or ""] if (node.module or "").split(".")[0] not in stdlib else []
            else:
                bad = []
            problems += [f"{name}: imports {b} (not in the standard library)" for b in bad]
            if isinstance(node, ast.Call) and isinstance(node.func, ast.Name) and node.func.id == "print":
                problems.append(f"{name}: print() call")
        if name in original:
            gone = _public(parse_code(original[name])) - _public(tree)
            problems += [f"{name}: {g} removed or renamed" for g in sorted(gone)]
    return sorted(set(problems))


# ---------------------------------------------------------------- evaluation

def suite(project: Project, task: Task) -> tuple[dict[str, str], set[str]]:
    """The tests valid after the task (existing minus dropped, plus the task's) and the names of the task's tests."""
    tests = {k: v for k, v in project.tests.items() if k not in task.drop}
    tests.update(task.tests)
    return tests, set(task.tests)


def evaluate(task_id: str, answer: str) -> dict:
    """The result of an answer: applied edits, tests of the task / existing tests passed, broken rules."""
    from .sandbox import run_tests
    if task_id not in TASKS:
        return {"task": task_id, "blocks": 0, "applied": 0, "loose": 0, "error": f"unknown task {task_id!r}", "new_ok": 0,
                "new_n": 1, "old_ok": 0, "old_n": 0, "rules": [], "failed": {}}
    project, task = find(task_id)
    tests, new = suite(project, task)
    edits, error = parse_edits(answer)
    result = {"task": task_id, "blocks": len(edits), "applied": 0, "loose": 0, "error": error, "new_ok": 0,
              "new_n": len(new), "old_ok": 0, "old_n": len(tests) - len(new), "rules": [], "failed": {}}
    if error:
        return result
    patched, info = apply_edits(project, edits)
    result.update(applied=info["applied"], loose=info["loose"], error=info["error"])
    if info["error"]:
        return result
    changed = {k: v for k, v in patched.items() if k in info["changed"]}
    result["rules"] = rule_violations(project, changed)
    run = run_tests("", tests, {**patched, "_fixtures.py": project.fixtures})
    got = run.get("tests") or {}
    err = run.get("import_error") or run.get("sandbox_error") or ""
    if err:
        result["error"] = f"the project does not load: {err}"[:300]
    result["new_ok"] = sum(got.get(k) == "ok" for k in new)
    result["old_ok"] = sum(got.get(k) == "ok" for k in tests if k not in new)
    result["failed"] = {k: v for k, v in got.items() if v != "ok"} if got else {}
    return result


def items(result: dict) -> list[tuple[str, str, bool, str]]:
    """The three check items of a result: (label, what is expected, ok, what went wrong). Without a solved task the
    other two fail as well (an untouched project would pass the old tests and the rules)."""
    solved = not result["error"] and result["new_n"] > 0 and result["new_ok"] == result["new_n"]
    # the reasons are short, the kind first: the answer view shows about 40 characters of each
    if result["error"]:
        why = result["error"]
    elif not solved:
        why = f"task tests {result['new_ok']}/{result['new_n']} passed (" + ", ".join(
            k for k in result["failed"] if k.startswith("task_")) + ")"
    else:
        why = ""
    later = "counts only with the task solved" if not solved else ""
    intact = solved and result["old_ok"] == result["old_n"]
    broke = [k for k in result["failed"] if not k.startswith("task_")]
    return [
        ("solves the task", "the edits apply and the tests of the task pass", solved, why),
        ("breaks nothing", "all existing tests still pass", intact,
         later or f"existing tests {result['old_ok']}/{result['old_n']} passed" + (f" ({', '.join(broke)})" if broke else "")),
        ("keeps the rules", "standard library only, no print(), no public name removed", solved and not result["rules"],
         later or "; ".join(result["rules"])),
    ]


def self_check() -> list[str]:
    """Problems of the definitions (empty = fine)."""
    from .sandbox import run_tests
    problems = []
    for project in PROJECTS.values():
        base = run_tests("", project.tests, {**files(project), "_fixtures.py": project.fixtures})
        bad = {k: v for k, v in (base.get("tests") or {}).items() if v != "ok"}
        if "tests" not in base or bad:
            problems.append(f"{project.id}: the unchanged project fails its tests: {bad or base}")
        for task in project.tasks:
            if not task.id.startswith(project.id + "_") or not all(k.startswith("task_") for k in task.tests):
                problems.append(f"{task.id}: id or test names do not follow the convention")
            r = evaluate(task.id, task.ref)
            if not all(ok for _, _, ok, _ in items(r)) or r["loose"]:
                problems.append(f"{task.id}: the reference fails: {r['error'] or r['failed'] or r['rules'] or 'loose match'}")
            unchanged = run_tests("", task.tests, {**files(project), "_fixtures.py": project.fixtures}).get("tests") or {}
            passing = [k for k, v in unchanged.items() if v == "ok"]
            if passing:
                problems.append(f"{task.id}: the unchanged project already passes {passing}")
    return problems


@lru_cache(maxsize=None)
def fingerprint(task_id: str) -> str:
    """A short hash of everything that decides a task's result (files, fixtures, tests, the checker's version): part of
    the cache key of a checked answer, so a changed definition is checked anew."""
    try:
        project, task = find(task_id)
    except KeyError:
        return "unknown"
    tests, _ = suite(project, task)
    blob = json.dumps([CHECK_VERSION, files(project), project.fixtures, tests], sort_keys=True)
    return hashlib.sha256(blob.encode("utf-8")).hexdigest()[:16]


def find(task_id: str) -> tuple[Project, Task]:
    for project in PROJECTS.values():
        for task in project.tasks:
            if task.id == task_id:
                return project, task
    raise KeyError(task_id)


# ---------------------------------------------------------------- the project "roombook" (16k context)

_FIXTURES = '''\
from datetime import date, datetime, timedelta
from decimal import Decimal
from roombook import cancellation, invoices, pricing, reports, timeutil
from roombook.errors import CapacityError, ConflictError, NotFoundError, RoombookError, ValidationError
from roombook.models import Booking, BookingStatus, Customer, Room
from roombook.rooms import RoomCatalog
from roombook.schedule import Schedule
from roombook.service import BookingService
from roombook.timeutil import Interval, parse_datetime

MON = date(2027, 3, 1)  # a Monday
SAT = date(2027, 3, 6)


def dt(text):
    return parse_datetime(text)


def iv(a, b):
    return Interval(parse_datetime(a), parse_datetime(b))


def rooms():
    return [Room("R1", "Lahn", 6, Decimal("40")),
            Room("R2", "Rhein", 12, Decimal("60"), frozenset({"projector", "whiteboard"})),
            Room("R3", "Main", 30, Decimal("120"), frozenset({"Projector", "stage"}))]


def catalog():
    return RoomCatalog(rooms())


class Clock:
    def __init__(self, now):
        self.now = parse_datetime(now)

    def __call__(self):
        return self.now

    def set(self, text):
        self.now = parse_datetime(text)


def service(now="2027-02-01 09:00"):
    s = BookingService(catalog(), clock=Clock(now))
    s.clock = s._clock
    s.register_customer("C1", "Ada Weber", "ada@example.org")
    s.register_customer("C2", "Ben Kraus", "ben@example.org", member=True)
    return s
'''

_T = "from _fixtures import *\n"

_TESTS = {
    "parse": _T + '''
assert dt("2027-03-01T10:15") == datetime(2027, 3, 1, 10, 15)
assert dt(" 2027-03-01 10:15 ") == datetime(2027, 3, 1, 10, 15)
assert raises(ValidationError, parse_datetime, "2027-03-01 10:15:00")
assert raises(ValidationError, parse_datetime, None)
assert timeutil.parse_date("2027-03-01") == MON
assert raises(ValidationError, timeutil.parse_date, "01.03.2027")
''',
    "interval": _T + '''
i = iv("2027-03-01 10:00", "2027-03-01 11:20")
assert i.minutes == 80 and i.billed_hours == Decimal("1.5")
assert iv("2027-03-01 10:00", "2027-03-01 10:50").billed_hours == 1
assert raises(ValidationError, iv, "2027-03-01 10:00", "2027-03-01 10:00")
assert i.contains(dt("2027-03-01 10:00")) and not i.contains(dt("2027-03-01 11:20"))
assert str(i) == "2027-03-01 10:00-11:20"
assert timeutil.format_minutes(80) == "1:20 h"
''',
    "overlap": _T + '''
a = iv("2027-03-01 10:00", "2027-03-01 12:00")
assert a.overlaps(iv("2027-03-01 11:00", "2027-03-01 13:00"))
assert a.overlaps(iv("2027-03-01 10:30", "2027-03-01 11:00"))
assert iv("2027-03-01 11:00", "2027-03-01 13:00").overlaps(a)
assert not a.overlaps(iv("2027-03-01 13:00", "2027-03-01 14:00"))
assert not a.overlaps(iv("2027-03-01 07:00", "2027-03-01 09:30"))
''',
    "opening_hours": _T + '''
assert timeutil.within_opening_hours(iv("2027-03-01 07:00", "2027-03-01 22:00"))
assert not timeutil.within_opening_hours(iv("2027-03-01 06:30", "2027-03-01 08:00"))
assert not timeutil.within_opening_hours(iv("2027-03-01 21:00", "2027-03-02 08:00"))
assert timeutil.opening_minutes() == 900
assert list(timeutil.daterange(MON, date(2027, 3, 3))) == [MON, date(2027, 3, 2), date(2027, 3, 3)]
assert timeutil.is_weekend(SAT) and not timeutil.is_weekend(MON)
''',
    "room": _T + '''
assert raises(ValidationError, Room, "R9", "X", 0, Decimal(10))
assert raises(ValidationError, Room, "R9", "X", 2, "abc")
assert raises(ValidationError, Room, "R 9", "X", 2, Decimal(10))
r = Room("R9", "X", 2, "12.5", frozenset({" Projector ", ""}))
assert r.hourly_rate == Decimal("12.5") and r.amenities == {"projector"} and r.has("PROJECTOR")
''',
    "customer": _T + '''
assert raises(ValidationError, Customer, "C9", "Eve", "not-an-address")
assert raises(ValidationError, Customer, "C9", " ", "eve@example.org")
assert Customer("C9", "Eve", "eve@example.org").member is False
''',
    "catalog": _T + '''
c = catalog()
assert [r.id for r in c.find(10, ["projector"])] == ["R2", "R3"]
assert c.find(40) == []
assert [r.id for r in c.find()] == ["R1", "R2", "R3"]
assert raises(ConflictError, c.add, Room("R1", "Again", 2, Decimal(1)))
assert raises(NotFoundError, c.get, "R7")
c.get("R3").bookable = False
assert [r.id for r in c.find(10)] == ["R2"]
assert len(c) == 3 and "R2" in c
''',
    "schedule_conflict": _T + '''
s = Schedule(catalog())
b = s.add("R1", "C1", iv("2027-03-01 10:00", "2027-03-01 12:00"), 4)
assert b.id == "B00001" and b.active and b.history == ["booked 2027-03-01 10:00-12:00"]
assert raises(ConflictError, s.add, "R1", "C2", iv("2027-03-01 11:00", "2027-03-01 13:00"), 2)
assert raises(ConflictError, s.add, "R1", "C2", iv("2027-03-01 09:00", "2027-03-01 13:00"), 2)
s.add("R2", "C2", iv("2027-03-01 11:00", "2027-03-01 13:00"), 2)
assert [x.id for x in s.conflicts("R1", iv("2027-03-01 11:30", "2027-03-01 11:45"))] == ["B00001"]
''',
    "schedule_checks": _T + '''
c = catalog()
s = Schedule(c)
assert raises(CapacityError, s.add, "R1", "C1", iv("2027-03-01 10:00", "2027-03-01 12:00"), 7)
assert raises(ValidationError, s.add, "R1", "C1", iv("2027-03-01 10:00", "2027-03-01 12:00"), 7)
assert raises(ValidationError, s.add, "R1", "C1", iv("2027-03-01 06:00", "2027-03-01 08:00"), 2)
assert raises(ValidationError, s.add, "R1", "C1", iv("2027-03-01 10:00", "2027-03-01 12:00"), 0)
assert raises(NotFoundError, s.add, "R8", "C1", iv("2027-03-01 10:00", "2027-03-01 12:00"), 2)
c.get("R2").bookable = False
assert raises(ValidationError, s.add, "R2", "C1", iv("2027-03-01 10:00", "2027-03-01 12:00"), 2)
''',
    "schedule_move": _T + '''
s = Schedule(catalog())
a = s.add("R1", "C1", iv("2027-03-01 10:00", "2027-03-01 11:00"), 2)
s.add("R1", "C2", iv("2027-03-01 14:00", "2027-03-01 15:00"), 2)
s.move(a.id, iv("2027-03-01 12:00", "2027-03-01 13:00"))
assert a.interval == iv("2027-03-01 12:00", "2027-03-01 13:00") and len(a.history) == 2
assert raises(ConflictError, s.move, a.id, iv("2027-03-01 13:30", "2027-03-01 14:30"))
assert a.interval == iv("2027-03-01 12:00", "2027-03-01 13:00")
s.move(a.id, iv("2027-03-01 12:30", "2027-03-01 13:30"))
''',
    "schedule_cancel": _T + '''
s = Schedule(catalog())
a = s.add("R1", "C1", iv("2027-03-01 10:00", "2027-03-01 11:00"), 2)
s.cancel(a.id, dt("2027-02-20 08:00"))
assert a.status is BookingStatus.CANCELLED and a.cancelled_at == dt("2027-02-20 08:00")
assert raises(ValidationError, s.cancel, a.id, dt("2027-02-20 09:00"))
assert raises(ValidationError, s.move, a.id, iv("2027-03-01 12:00", "2027-03-01 13:00"))
s.add("R1", "C2", iv("2027-03-01 10:00", "2027-03-01 11:00"), 2)
assert len(s.for_room("R1")) == 1 and len(s.for_room("R1", active_only=False)) == 2
assert raises(NotFoundError, s.get, "B99999")
''',
    "schedule_lists": _T + '''
s = Schedule(catalog())
s.add("R2", "C1", iv("2027-03-01 15:00", "2027-03-01 16:00"), 2)
s.add("R1", "C1", iv("2027-03-01 09:00", "2027-03-01 10:00"), 2)
s.add("R1", "C2", iv("2027-03-02 09:00", "2027-03-02 10:00"), 2)
assert [b.id for b in s.on_day(MON)] == ["B00002", "B00001"]
assert [b.id for b in s.for_customer("C1")] == ["B00002", "B00001"]
assert [b.id for b in s.all()] == ["B00001", "B00002", "B00003"]
''',
    "free_slots": _T + '''
s = Schedule(catalog())
s.add("R1", "C1", iv("2027-03-01 14:00", "2027-03-01 15:30"), 2)
s.add("R1", "C1", iv("2027-03-01 10:00", "2027-03-01 11:00"), 2)
s.add("R2", "C1", iv("2027-03-01 08:00", "2027-03-01 16:00"), 2)
assert s.free_slots("R1", MON) == [iv("2027-03-01 07:00", "2027-03-01 10:00"), iv("2027-03-01 11:00", "2027-03-01 14:00"),
                                   iv("2027-03-01 15:30", "2027-03-01 22:00")]
assert s.free_slots("R2", MON) == [iv("2027-03-01 07:00", "2027-03-01 08:00"), iv("2027-03-01 16:00", "2027-03-01 22:00")]
assert s.free_slots("R2", MON, min_minutes=90) == [iv("2027-03-01 16:00", "2027-03-01 22:00")]
assert s.free_slots("R3", MON) == [iv("2027-03-01 07:00", "2027-03-01 22:00")]
''',
    "free_slots_short": _T + '''
s = Schedule(catalog())
s.add("R1", "C1", iv("2027-03-01 07:20", "2027-03-01 12:00"), 2)
s.add("R1", "C1", iv("2027-03-01 12:40", "2027-03-01 17:00"), 2)
s.add("R1", "C1", iv("2027-03-01 17:10", "2027-03-01 21:45"), 2)
assert s.free_slots("R1", MON) == [iv("2027-03-01 12:00", "2027-03-01 12:40")]
assert s.free_slots("R1", MON, min_minutes=15) == [iv("2027-03-01 07:00", "2027-03-01 07:20"),
    iv("2027-03-01 12:00", "2027-03-01 12:40"), iv("2027-03-01 21:45", "2027-03-01 22:00")]
''',
    "quote_weekday": _T + '''
c = catalog()
q = pricing.quote(c.get("R1"), Customer("C1", "Ada", "ada@example.org"), iv("2027-03-01 10:00", "2027-03-01 12:00"))
assert (q.base, q.surcharge, q.discount, q.net, q.tax, q.total) == (Decimal("80.00"), 0, 0, Decimal("80.00"), Decimal("15.20"), Decimal("95.20"))
assert q.as_dict()["total"] == "95.20"
''',
    "quote_weekend_member": _T + '''
c = catalog()
q = pricing.quote(c.get("R2"), Customer("C2", "Ben", "ben@example.org", True), iv("2027-03-06 10:00", "2027-03-06 13:00"))
assert (q.base, q.surcharge, q.discount, q.net, q.tax, q.total) == (
    Decimal("180.00"), Decimal("36.00"), Decimal("21.60"), Decimal("194.40"), Decimal("36.94"), Decimal("231.34"))
''',
    "quote_long": _T + '''
c = catalog()
plain = Customer("C1", "Ada", "ada@example.org")
member = Customer("C2", "Ben", "ben@example.org", True)
q = pricing.quote(c.get("R1"), plain, iv("2027-03-01 08:00", "2027-03-01 15:00"))
assert (q.base, q.discount, q.total) == (Decimal("280.00"), Decimal("42.00"), Decimal("283.22"))
assert pricing.quote(c.get("R1"), member, iv("2027-03-01 08:00", "2027-03-01 15:00")).discount == Decimal("42.00")
assert pricing.quote(c.get("R1"), plain, iv("2027-03-01 08:00", "2027-03-01 13:40")).discount == 0
''',
    "fee_late": _T + '''
b = Booking("B1", "R1", "C1", iv("2027-03-01 10:00", "2027-03-01 12:00"), 2)
assert cancellation.fee_share(b, dt("2027-02-26 10:00")) == Decimal("0.25")
assert cancellation.fee_share(b, dt("2027-02-28 08:00")) == Decimal("0.5")
assert cancellation.fee_share(b, dt("2027-03-01 08:00")) == 1
assert cancellation.fee_share(b, dt("2027-03-01 11:00")) == 1
assert cancellation.cancellation_fee(Decimal("95.20"), b, dt("2027-02-28 08:00")) == Decimal("47.60")
assert raises(ValidationError, cancellation.fee_share, b, dt("2027-02-28 08:00"), ())
''',
    "fee_early": _T + '''
b = Booking("B1", "R1", "C1", iv("2027-03-01 10:00", "2027-03-01 12:00"), 2)
assert cancellation.fee_share(b, dt("2027-02-19 10:00")) == 0
assert cancellation.fee_share(b, dt("2027-02-22 10:00")) == 0
''',
    "policy_text": _T + '''
assert cancellation.describe_policy() == ["at least 7 days before: free", "at least 2 days before: 25 %",
                                          "at least 1 day before: 50 %", "later: 100 %"]
''',
    "policy_custom": _T + '''
tiers = (cancellation.FeeTier(36, Decimal("0.3")), cancellation.FeeTier(0, Decimal("0.75")))
assert cancellation.describe_policy(tiers) == ["at least 36 hours before: 30 %", "later: 75 %"]
b = Booking("B1", "R1", "C1", iv("2027-03-01 10:00", "2027-03-01 12:00"), 2)
assert cancellation.fee_share(b, dt("2027-02-27 08:00"), tiers) == Decimal("0.3")
''',
    "invoice_render": _T + '''
inv = invoices.Invoice("INV-2027-0001", Customer("C1", "Ada Weber", "ada@example.org"), MON,
                       [invoices.InvoiceLine("Lahn, 2027-03-01 10:00-12:00 (2:00 h)", Decimal("95.20"))])
text = invoices.render_invoice(inv)
lines = text.splitlines()
assert lines[0] == "Invoice INV-2027-0001" and lines[2] == "Customer: Ada Weber <ada@example.org>"
assert lines[4].startswith("Lahn, 2027-03-01 10:00-12:00 (2:00 h)") and lines[4].endswith(" 95.20") and len(lines[4]) == 60
assert lines[-1].startswith("Total") and lines[-1].endswith("95.20") and inv.total == Decimal("95.20")
assert invoices.invoice_number(7, 2027) == "INV-2027-0007"
''',
    "service_book": _T + '''
s = service()
b, q = s.book("R1", "C1", "2027-03-01 10:00", "2027-03-01 12:00", 4, note="board")
assert q.total == Decimal("95.20") and s.price(b.id) == q and b.note == "board" and b.created == dt("2027-02-01 09:00")
assert [l.amount for l in s.open_charges("C1")] == [Decimal("95.20")]
assert raises(NotFoundError, s.book, "R1", "C9", "2027-03-01 14:00", "2027-03-01 15:00", 2)
assert raises(ValidationError, s.book, "R1", "C1", "2027-01-01 14:00", "2027-01-01 15:00", 2)
assert raises(ConflictError, s.register_customer, "C1", "X", "x@example.org")
''',
    "service_cancel": _T + '''
s = service()
b, q = s.book("R1", "C1", "2027-03-01 10:00", "2027-03-01 12:00", 4)
s.clock.set("2027-02-28 08:00")
assert s.cancel(b.id) == Decimal("47.60")
assert [l.description for l in s.open_charges("C1")] == ["Cancellation fee: Lahn, 2027-03-01 10:00-12:00"]
b2, _ = s.book("R2", "C2", "2027-03-03 10:00", "2027-03-03 11:00", 2)
s.clock.set("2027-03-01 09:00")
assert s.cancel(b2.id) == Decimal("16.07")
''',
    "service_move": _T + '''
s = service()
b, q = s.book("R1", "C1", "2027-03-01 10:00", "2027-03-01 12:00", 4)
b, q2 = s.move(b.id, "2027-03-06 10:00", "2027-03-06 12:00")
assert q2.surcharge == Decimal("16.00") and s.price(b.id) == q2
assert [l.amount for l in s.open_charges("C1")] == [q2.total]
''',
    "service_invoice": _T + '''
s = service()
s.book("R1", "C1", "2027-03-01 10:00", "2027-03-01 12:00", 4)
s.book("R2", "C1", "2027-03-02 10:00", "2027-03-02 11:00", 4)
inv = s.invoice("C1")
assert inv.number == "INV-2027-0001" and inv.total == Decimal("166.60") and len(inv.lines) == 2
assert s.open_charges("C1") == [] and raises(ValidationError, s.invoice, "C1")
''',
    "report_occupancy": _T + '''
s = service()
s.book("R1", "C1", "2027-03-01 10:00", "2027-03-01 13:00", 2)
s.book("R2", "C1", "2027-03-01 08:00", "2027-03-01 14:00", 2)
assert s.daily_report(MON) == "\\n".join([
    "Occupancy 2027-03-01",
    "Room                 Bookings  Hours",
    "Lahn                        1    3.0",
    "Rhein                       1    6.0",
    "Main                        0    0.0"])
''',
    "report_rows": _T + '''
s = service()
s.book("R1", "C1", "2027-03-01 10:00", "2027-03-01 13:00", 2)
rows = reports.occupancy(s.schedule, s.catalog, MON)
assert [(r.room_id, r.bookings, r.booked_minutes) for r in rows] == [("R1", 1, 180), ("R2", 0, 0), ("R3", 0, 0)]
''',
    "report_revenue": _T + '''
s = service()
s.book("R1", "C1", "2027-03-01 10:00", "2027-03-01 12:00", 2)
s.book("R1", "C2", "2027-04-01 10:00", "2027-04-01 12:00", 2)
assert reports.revenue_by_month(s.revenue()) == {"2027-03": Decimal("95.20"), "2027-04": Decimal("85.68")}
assert reports.revenue_report(s.revenue()).splitlines() == ["Revenue", "2027-03       95.20", "2027-04       85.68",
                                                            "total        180.88"]
assert reports.top_customers(s.schedule) == [("C1", 120), ("C2", 120)]
''',
}

_TASKS = [
    Task("roombook_16k_bugfix", "fix a bug", "start of the project (timeutil.py)",
         "Customers report that a room cannot be booked directly after another booking: when one booking ends at "
         "11:00, a new booking of the same room from 11:00 is rejected as a conflict. Bookings that really overlap "
         "must still be rejected. Find and fix the cause.",
         tests={"task_touching": _T + '''
a = iv("2027-03-01 10:00", "2027-03-01 11:00")
assert not a.overlaps(iv("2027-03-01 11:00", "2027-03-01 12:00"))
assert not iv("2027-03-01 11:00", "2027-03-01 12:00").overlaps(a)
assert a.overlaps(iv("2027-03-01 10:59", "2027-03-01 12:00"))
''', "task_back_to_back": _T + '''
s = service()
s.book("R1", "C1", "2027-03-01 10:00", "2027-03-01 11:00", 2)
b, _ = s.book("R1", "C2", "2027-03-01 11:00", "2027-03-01 12:00", 2)
s.book("R1", "C2", "2027-03-01 08:00", "2027-03-01 10:00", 2)
assert raises(ConflictError, s.book, "R1", "C2", "2027-03-01 10:30", "2027-03-01 11:30", 2)
c, _ = s.book("R1", "C1", "2027-03-01 13:00", "2027-03-01 14:00", 2)
s.move(c.id, "2027-03-01 12:00", "2027-03-01 13:00")
'''},
         ref='''FILE: roombook/timeutil.py
<<<<<<< SEARCH
        return self.start <= other.end and other.start <= self.end
=======
        return self.start < other.end and other.start < self.end
>>>>>>> REPLACE
'''),
    Task("roombook_16k_policy", "change a rule in the middle", "middle of the project (cancellation.py)",
         "The cancellation policy changes: cancelling at least 14 days before the start stays free; cancelling at "
         "least 7 days (but less than 14 days) before the start now costs 10 % of the price. All other tiers stay as "
         "they are. The policy text for customers (describe_policy) must show the new tier as well.",
         tests={"task_tiers": _T + '''
b = Booking("B1", "R1", "C1", iv("2027-03-01 10:00", "2027-03-01 12:00"), 2)
assert cancellation.fee_share(b, dt("2027-02-09 10:00")) == 0
assert cancellation.fee_share(b, dt("2027-02-15 10:00")) == 0
assert cancellation.fee_share(b, dt("2027-02-15 10:01")) == Decimal("0.1")
assert cancellation.fee_share(b, dt("2027-02-19 10:00")) == Decimal("0.1")
assert cancellation.fee_share(b, dt("2027-02-22 10:00")) == Decimal("0.1")
assert cancellation.fee_share(b, dt("2027-02-26 10:00")) == Decimal("0.25")
''', "task_policy_text": _T + '''
assert cancellation.describe_policy() == ["at least 14 days before: free", "at least 7 days before: 10 %",
                                          "at least 2 days before: 25 %", "at least 1 day before: 50 %", "later: 100 %"]
''', "task_service_fee": _T + '''
s = service()
b, q = s.book("R1", "C1", "2027-03-01 10:00", "2027-03-01 12:00", 4)
s.clock.set("2027-02-19 10:00")
assert s.cancel(b.id) == Decimal("9.52")
'''},
         drop=["fee_early", "policy_text"],
         ref='''FILE: roombook/cancellation.py
<<<<<<< SEARCH
    FeeTier(168, Decimal("0")),  # 7 days or more: free
=======
    FeeTier(336, Decimal("0")),  # 14 days or more: free
    FeeTier(168, Decimal("0.1")),
>>>>>>> REPLACE
'''),
    Task("roombook_16k_report", "extend a report", "end of the project (reports.py)",
         "Add a column 'Util' at the end of the occupancy report (reports.occupancy_report): the share of the opening "
         "hours (07:00-22:00) for which the room is booked that day, as a whole percentage rounded to the nearest "
         "integer. Format it like the other columns: separated by one space, the header 'Util' right-aligned in 5 "
         "characters, each value right-aligned in 4 characters followed by '%' (for example '  40%').",
         tests={"task_report": _T + '''
s = service()
s.book("R1", "C1", "2027-03-01 10:00", "2027-03-01 13:00", 2)
s.book("R2", "C1", "2027-03-01 08:00", "2027-03-01 14:00", 2)
s.book("R3", "C1", "2027-03-01 07:00", "2027-03-01 07:50", 2)
assert s.daily_report(MON) == "\\n".join([
    "Occupancy 2027-03-01",
    "Room                 Bookings  Hours  Util",
    "Lahn                        1    3.0   20%",
    "Rhein                       1    6.0   40%",
    "Main                        1    0.8    6%"])
''', "task_report_full": _T + '''
s = service()
s.book("R1", "C1", "2027-03-01 07:00", "2027-03-01 22:00", 2)
lines = reports.occupancy_report(s.schedule, s.catalog, MON).splitlines()
assert lines[2] == "Lahn                        1   15.0  100%" and lines[3].endswith("    0%")
'''},
         drop=["report_occupancy"],
         ref='''FILE: roombook/reports.py
<<<<<<< SEARCH
    lines = [f"Occupancy {day.isoformat()}", f"{'Room':<20} {'Bookings':>8} {'Hours':>6}"]
    for row in occupancy(schedule, catalog, day):
        lines.append(f"{row.room_name[:20]:<20} {row.bookings:>8} {row.booked_minutes / 60:>6.1f}")
=======
    lines = [f"Occupancy {day.isoformat()}", f"{'Room':<20} {'Bookings':>8} {'Hours':>6} {'Util':>5}"]
    for row in occupancy(schedule, catalog, day):
        util = round(row.booked_minutes * 100 / opening_minutes())
        lines.append(f"{row.room_name[:20]:<20} {row.bookings:>8} {row.booked_minutes / 60:>6.1f} {util:>4d}%")
>>>>>>> REPLACE

FILE: roombook/reports.py
<<<<<<< SEARCH
from .schedule import Schedule
=======
from .schedule import Schedule
from .timeutil import opening_minutes
>>>>>>> REPLACE
'''),
    Task("roombook_16k_cleaning", "a change across files", "models.py and schedule.py",
         "Some rooms need time for cleaning after each booking. Three changes:\n"
         "1. Room (models.py) gets an optional field `cleaning_minutes: int = 0`, added after the existing fields; "
         "__post_init__ raises ValidationError for a negative value.\n"
         "2. Booking (Schedule.conflicts in schedule.py): after every booking the room stays blocked for its "
         "cleaning_minutes. Two bookings of the room clash if they overlap once BOTH are extended by the cleaning "
         "time - so a new or moved booking may neither start during the cleaning after an earlier booking nor end "
         "less than cleaning_minutes before a later one. Interval.extended (timeutil.py) extends an interval's end. "
         "The cleaning after the last booking of a day may run past closing time.\n"
         "3. Free times (Schedule.free_slots): offer only times that can really be booked under this rule - a free "
         "slot begins when the cleaning after the previous booking is over and ends cleaning_minutes before the next "
         "booking starts.",
         difficulty="hard",
         tests={"task_field": _T + '''
assert Room("R9", "X", 2, Decimal(10)).cleaning_minutes == 0
assert Room("R9", "X", 2, Decimal(10), cleaning_minutes=15).cleaning_minutes == 15
assert raises(ValidationError, Room, "R9", "X", 2, Decimal(10), cleaning_minutes=-5)
''', "task_buffer": _T + '''
c = catalog()
c.add(Room("R4", "Ems", 8, Decimal(50), cleaning_minutes=15))
s = Schedule(c)
s.add("R4", "C1", iv("2027-03-01 10:00", "2027-03-01 11:00"), 2)
assert raises(ConflictError, s.add, "R4", "C2", iv("2027-03-01 11:10", "2027-03-01 12:00"), 2)
s.add("R4", "C2", iv("2027-03-01 11:20", "2027-03-01 12:00"), 2)
assert raises(ConflictError, s.add, "R4", "C2", iv("2027-03-01 08:00", "2027-03-01 09:50"), 2)
b = s.add("R4", "C2", iv("2027-03-01 08:00", "2027-03-01 09:40"), 2)
assert raises(ConflictError, s.move, b.id, iv("2027-03-01 08:20", "2027-03-01 09:55"))
s.add("R1", "C1", iv("2027-03-01 11:10", "2027-03-01 12:00"), 2)
''', "task_free": _T + '''
c = catalog()
c.add(Room("R4", "Ems", 8, Decimal(50), cleaning_minutes=15))
s = Schedule(c)
s.add("R4", "C1", iv("2027-03-01 10:00", "2027-03-01 11:00"), 2)
s.add("R4", "C1", iv("2027-03-01 20:30", "2027-03-01 22:00"), 2)
assert s.free_slots("R4", MON) == [iv("2027-03-01 07:00", "2027-03-01 09:45"), iv("2027-03-01 11:15", "2027-03-01 20:15")]
'''},
         ref='''FILE: roombook/models.py
<<<<<<< SEARCH
    amenities: frozenset[str] = frozenset()
    bookable: bool = True

    def __post_init__(self) -> None:
        check_id(self.id, "room")
=======
    amenities: frozenset[str] = frozenset()
    bookable: bool = True
    cleaning_minutes: int = 0  # the room is blocked this long after every booking

    def __post_init__(self) -> None:
        check_id(self.id, "room")
        if not isinstance(self.cleaning_minutes, int) or self.cleaning_minutes < 0:
            raise ValidationError(f"invalid cleaning time for room {self.id}: {self.cleaning_minutes!r}")
>>>>>>> REPLACE

FILE: roombook/schedule.py
<<<<<<< SEARCH
        return [b for b in self.for_room(room_id) if b.id != ignore and b.interval.overlaps(interval)]
=======
        pad = self._catalog.get(room_id).cleaning_minutes
        wanted = interval.extended(pad)
        return [b for b in self.for_room(room_id) if b.id != ignore and b.interval.extended(pad).overlaps(wanted)]
>>>>>>> REPLACE

FILE: roombook/schedule.py
<<<<<<< SEARCH
        self._catalog.get(room_id)
        bounds = day_bounds(day)
=======
        pad = timedelta(minutes=self._catalog.get(room_id).cleaning_minutes)
        bounds = day_bounds(day)
>>>>>>> REPLACE

FILE: roombook/schedule.py
<<<<<<< SEARCH
            start = booking.interval.start
            if start > cursor and (start - cursor).total_seconds() >= min_minutes * 60:
                slots.append(Interval(cursor, start))
            cursor = max(cursor, booking.interval.end)
=======
            start = booking.interval.start - pad
            if start > cursor and (start - cursor).total_seconds() >= min_minutes * 60:
                slots.append(Interval(cursor, start))
            cursor = max(cursor, booking.interval.end + pad)
>>>>>>> REPLACE

FILE: roombook/schedule.py
<<<<<<< SEARCH
from datetime import date, datetime
=======
from datetime import date, datetime, timedelta
>>>>>>> REPLACE
'''),
    Task("roombook_16k_limit", "a rule given at the start", "schedule.py (or wherever bookings are checked)",
         "A booking may last at most 8 hours; exactly 8 hours is still allowed. Longer bookings must be refused, both "
         "when a booking is made and when it is moved. The rule belongs to the booking logic, so it applies no matter "
         "whether bookings are made through BookingService or directly through Schedule.",
         tests={"task_book": _T + '''
s = service()
s.book("R1", "C1", "2027-03-01 08:00", "2027-03-01 16:00", 2)
assert raises(ValidationError, s.book, "R2", "C1", "2027-03-01 08:00", "2027-03-01 16:15", 2)
assert s.schedule.for_room("R2") == []
''', "task_move": _T + '''
s = service()
b, _ = s.book("R1", "C1", "2027-03-01 09:00", "2027-03-01 10:00", 2)
assert raises(ValidationError, s.move, b.id, "2027-03-01 09:00", "2027-03-01 17:30")
assert b.interval == iv("2027-03-01 09:00", "2027-03-01 10:00")
''', "task_schedule": _T + '''
s = Schedule(catalog())
assert raises(ValidationError, s.add, "R1", "C1", iv("2027-03-01 08:00", "2027-03-01 17:00"), 2)
s.add("R1", "C1", iv("2027-03-01 13:00", "2027-03-01 21:00"), 2)
'''},
         ref='''FILE: roombook/schedule.py
<<<<<<< SEARCH
MIN_SLOT_MINUTES = 30
=======
MIN_SLOT_MINUTES = 30
MAX_BOOKING_MINUTES = 8 * 60
>>>>>>> REPLACE

FILE: roombook/schedule.py
<<<<<<< SEARCH
        if not within_opening_hours(interval):
=======
        if interval.minutes > MAX_BOOKING_MINUTES:
            raise ValidationError(f"a booking may last at most {MAX_BOOKING_MINUTES // 60} hours")
        if not within_opening_hours(interval):
>>>>>>> REPLACE
'''),
]

PROJECTS: dict[str, Project] = {
    "roombook_16k": Project(
        "roombook_16k", "roombook", 16384,
        [f"roombook/{n}.py" for n in ("__init__", "errors", "timeutil", "models", "rooms", "schedule", "pricing",
                                      "cancellation", "invoices", "reports", "service")],
        _FIXTURES, _TESTS, _TASKS),
}
TASKS: dict[str, Task] = {t.id: t for p in PROJECTS.values() for t in p.tasks}
