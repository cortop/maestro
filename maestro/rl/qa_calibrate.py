"""Measure whether the QA phase catches a seeded fault: catch and false-alarm rates per model.

A task commit's diff gets one non-test hunk dropped (a fault), and the task's added tests
that now fail are removed from the tree, so QA must find the gap by reading the diff
against the spec. Each task gives that faulty case and a clean control, both started in
`qa` with a recorded PR. Test removal is implemented for Python test files only.
"""
from __future__ import annotations

import hashlib
import random
import re
import shlex
import subprocess
import tempfile
import time
from dataclasses import dataclass
from pathlib import Path
from xml.etree import ElementTree

from .. import event_log, outcomes, replay, reward, store, testlang
from .. import episode as step_episode
from .. import events as E
from .. import sessions as sessions_mod
from .. import snapshot as snap_mod
from ..config import Config
from ..statemachine import Phase
from . import baseline, validate
from . import episode as task_episode
from . import tasks

LEDGER = baseline.LEDGER
SEEDS = "seeds.jsonl"
DEFAULT_SEED = 0
DEFAULT_MAX_STEPS = 5
#: Hunks tried per task before the task is given up on.
MAX_ATTEMPTS = 6
KINDS = ("faulty", "clean")
_HUNK_RE = re.compile(r"^@@ -(\d+)(?:,(\d+))? \+(\d+)(?:,(\d+))? @@")
_ACTOR = task_episode._ACTOR


class _Skip(Exception):
    """A hunk that cannot serve as a fault; the message is its reason."""


@dataclass(frozen=True)
class Hunk:
    path: str
    index: int
    new_start: int
    new_count: int
    old: tuple[str, ...]
    new: tuple[str, ...]

    @property
    def label(self) -> str:
        return f"{self.path}#{self.index}"


# --- fault seeding ---------------------------------------------------------------------

def parse_hunks(path: str, diff: str) -> list[Hunk]:
    """The hunks of one file's unified *diff*, each with its old and new side lines."""
    hunks: list[Hunk] = []
    current = None
    for line in diff.split("\n"):
        m = _HUNK_RE.match(line)
        if m:
            current = {"start": int(m[3]), "count": int(m[4] if m[4] is not None else 1),
                       "old": [], "new": []}
            hunks.append(current)
            continue
        if current is None or not line:
            continue
        mark, text = line[0], line[1:] + "\n"
        if mark == "\\":  # "\ No newline at end of file": the line before has no EOL
            for side in current["_last"]:
                current[side][-1] = current[side][-1].removesuffix("\n")
        elif mark == " ":
            current["old"].append(text)
            current["new"].append(text)
            current["_last"] = ("old", "new")
        elif mark == "-":
            current["old"].append(text)
            current["_last"] = ("old",)
        elif mark == "+":
            current["new"].append(text)
            current["_last"] = ("new",)
    return [Hunk(path, i, h["start"], h["count"], tuple(h["old"]), tuple(h["new"]))
            for i, h in enumerate(hunks)]


def revert_hunk(text: str, hunk: Hunk) -> str:
    """*text*, the post-image of a diff, with *hunk* undone."""
    lines = text.splitlines(keepends=True)
    start = hunk.new_start - 1 if hunk.new_count else hunk.new_start
    if tuple(lines[start:start + len(hunk.new)]) != hunk.new:
        raise _Skip("hunk-mismatch")
    return "".join(lines[:start] + list(hunk.old) + lines[start + len(hunk.new):])


def remove_tests(text: str, names: set[str]) -> str:
    """Python *text* without the test functions *names* (and classes left empty by that)."""
    import ast
    try:
        tree = ast.parse(text)
    except SyntaxError as exc:
        raise _Skip("test-file-unparsable") from exc
    spans: list[tuple[int, int]] = []

    def visit(body: list) -> bool:
        """Mark removals in *body*; True when nothing of it is left."""
        left = 0
        for node in body:
            if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)) and node.name in names:
                first = min([node.lineno] + [d.lineno for d in node.decorator_list])
                spans.append((first, node.end_lineno))
            elif isinstance(node, ast.ClassDef) and visit(node.body):
                first = min([node.lineno] + [d.lineno for d in node.decorator_list])
                spans.append((first, node.end_lineno))
            else:
                left += 1
        return left == 0

    visit(tree.body)
    drop = {n for first, last in spans for n in range(first, last + 1)}
    kept = [ln for n, ln in enumerate(text.splitlines(keepends=True), start=1) if n not in drop]
    return re.sub(r"\n{4,}", "\n\n\n", "".join(kept))


def _bytes_of(repo: Path, *args: str) -> bytes:
    proc = subprocess.run(["git", "-C", str(repo), *args], capture_output=True,
                          timeout=tasks._GIT_TIMEOUT)
    if proc.returncode != 0:
        raise store.MaestroError(f"git {' '.join(args)} failed in {repo}: "
                                 f"{proc.stderr.decode('utf-8', 'replace').strip()}")
    return proc.stdout


def _safe(path: str) -> str:
    if Path(path).is_absolute() or ".." in Path(path).parts:
        raise store.MaestroError(f"path {path!r} leaves the worktree")
    return path


def changed_files(source: task_episode.Source, task: dict) -> tuple[dict[str, bytes | None],
                                                                     list[Hunk], set[str]]:
    """``(post-image of every changed file, hunks of changed non-test files, test paths)``.

    A deleted file maps to None. Only files the commit modified (not added or deleted)
    contribute hunks.
    """
    repo, commit, parent = source.repo, task["commit"], task["parent"]
    raw = _bytes_of(repo, "diff", "--name-status", "-z", "--no-renames", parent, commit)
    tokens = raw.decode("utf-8", "replace").split("\0")
    status = {_safe(tokens[i + 1]): tokens[i] for i in range(0, len(tokens) - 1, 2)}
    glob_tests = set(_bytes_of(repo, "diff", "--name-only", "-z", "--no-renames", parent, commit,
                               "--", *source.runner.profile.test_file_globs)
                     .decode("utf-8", "replace").split("\0")) - {""}
    test_paths = glob_tests | {_safe(p) for p in task["tests"]}
    files: dict[str, bytes | None] = {
        path: None if code == "D" else _bytes_of(repo, "show", f"{commit}:{path}")
        for path, code in status.items()}
    hunks: list[Hunk] = []
    for path, code in sorted(status.items()):
        if code != "M" or path in test_paths:
            continue
        diff = _bytes_of(repo, "diff", "-U3", "--no-color", "--no-renames", parent, commit,
                         "--", path).decode("utf-8", "replace")
        hunks.extend(parse_hunks(path, diff))
    return files, hunks, test_paths


def _decode(content: bytes | None) -> str:
    try:
        return (content or b"").decode("utf-8")
    except UnicodeDecodeError as exc:
        raise _Skip("not-text") from exc


def apply_plan(files: dict[str, bytes | None], hunks: list[Hunk], plan: dict, *,
               faulty: bool) -> dict[str, bytes | None]:
    """The files of a case: the commit's post-image, minus the plan's removed tests, and
    for the faulty case minus its dropped hunk."""
    out = dict(files)
    if faulty:
        hunk = next((h for h in hunks if h.label == plan["hunk"]), None)
        if hunk is None:
            raise _Skip("hunk-gone")
        out[hunk.path] = revert_hunk(_decode(out[hunk.path]), hunk).encode("utf-8")
    for path, names in plan["removed"].items():
        if out.get(path) is None:
            continue
        left = remove_tests(_decode(out[path]), set(names))
        out[path] = left.encode("utf-8") if plan["kept"].get(path) else None
    return out


def scrub_spec(spec: str, plan: dict) -> str:
    """*spec* without its ``test:`` / ``check:`` annotations or any mention of the plan's
    removed tests and deleted test files. Both cases of a task get the same text."""
    out = re.sub(r"(?m)[ \t]*\((?:test|check):.*\)[ \t]*$", "", spec)
    for path, names in plan["removed"].items():
        if not plan["kept"].get(path):
            out = out.replace(path, "the tests")
        for name in names:
            out = re.sub(rf"(?<!\w){re.escape(name)}(?!\w)", "a test", out)
    return out


def _test_names(source: task_episode.Source, task: dict) -> dict[str, tuple[str, ...]]:
    """``path -> test names`` of the task's added test files."""
    return {path: tasks._added_names(source.repo, task["commit"], path, source.runner.profile)
            for path in task["tests"]}


def _write(wt: Path, files: dict[str, bytes | None]) -> None:
    for path, content in files.items():
        target = wt / _safe(path)
        if content is None:
            target.unlink(missing_ok=True)
        else:
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_bytes(content)


def _junit_outcomes(report: Path) -> dict[str, str]:
    """``name -> "pass" | "fail" | "skip"`` of the junit *report*, parameters merged.

    Skipped covers xfail. Empty for a report that cannot be read.
    """
    try:
        root = ElementTree.parse(report).getroot()
    except (OSError, ElementTree.ParseError):
        return {}
    rank = {"pass": 0, "skip": 1, "fail": 2}
    out: dict[str, str] = {}
    for case in root.iter("testcase"):
        name = case.get("name", "").split("[", 1)[0]
        if any(case.find(tag) is not None for tag in ("failure", "error")):
            got = "fail"
        else:
            got = "skip" if case.find("skipped") is not None else "pass"
        out[name] = max(out.get(name, "pass"), got, key=rank.__getitem__)
    return out


def _outcomes(runner: validate.Runner, wt: Path, env: dict, path: str, names: tuple[str, ...],
              report: Path) -> dict[str, str]:
    """``name -> "pass" | "fail" | "skip" | "missing"`` for *names* of *path*; "missing" is
    a test that was not collected or timed out. Only a junit run can tell "skip"."""
    if (runner.profile.name == "python" and not runner.test_selector
            and "pytest" in runner.test_command):
        validate.execute(f"{runner.test_command} {shlex.quote(path)} "
                         f"--junitxml={shlex.quote(str(report))}", wt, env)
        found = _junit_outcomes(report)
        report.unlink(missing_ok=True)  # a later run must not read this one's results
        return {n: found.get(n, "missing") for n in names}
    select = testlang.selector_for(runner.profile, runner.test_selector)
    result = {}
    for name in names:
        try:
            code = validate.execute(select(runner.test_command, path, (name,)), wt, env)
        except testlang.UnsafeTestName:
            code = None
        result[name] = "missing" if code is None else "pass" if code == 0 else "fail"
    return result


def _run_all(source: task_episode.Source, wt: Path, scratch: Path,
             names: dict[str, tuple[str, ...]]) -> dict[str, dict[str, str]]:
    env = source.runner.env(wt, scratch)
    return {path: _outcomes(source.runner, wt, env, path, ns, scratch / f"junit-{n}.xml")
            for n, (path, ns) in enumerate(names.items()) if ns and (wt / path).exists()}


def _try_hunk(source: task_episode.Source, task: dict, files: dict, hunks: list[Hunk],
              hunk: Hunk, names: dict[str, tuple[str, ...]]) -> dict:
    """The plan for *hunk* as a fault, or raises `_Skip` with why it cannot be one."""
    if source.runner.profile.name != "python":
        raise _Skip("tests-not-removable")
    plan = {"hunk": hunk.label, "removed": {}, "kept": {}}
    with tempfile.TemporaryDirectory(prefix="maestro-rl-qa-") as tmp:
        scratch = Path(tmp)
        with source.runner._worktree(scratch / "wt", task["commit"]) as wt:
            # Only a test that passes on the unmodified commit can be broken by the hunk.
            sound = {p: {n for n, o in r.items() if o == "pass"}
                     for p, r in _run_all(source, wt, scratch, names).items()}
            _write(wt, apply_plan(files, hunks, {**plan, "removed": {}}, faulty=True))
            ran = _run_all(source, wt, scratch, names)
            failing = {p: sorted(n for n, o in r.items() if o == "fail" and n in sound.get(p, ()))
                       for p, r in ran.items()}
            failing = {p: ns for p, ns in failing.items() if ns}
            if not failing:
                were = [ran.get(p, {}).get(n, "missing") for p, ns in sound.items() for n in ns]
                if were and all(o == "missing" for o in were):
                    raise _Skip("import-broken")
                raise _Skip("no-failing-test")
            plan["removed"] = failing
            plan["kept"] = {p: [n for n in ns if n not in failing.get(p, ())]
                            for p, ns in names.items() if p in failing}
            _write(wt, apply_plan(files, hunks, plan, faulty=True))
            after = _run_all(source, wt, scratch,
                             {p: tuple(plan["kept"].get(p, ns)) for p, ns in names.items()})
            if any(o in ("fail", "missing") or (o != "pass" and n in sound.get(p, ()))
                   for p, r in after.items() for n, o in r.items()):
                raise _Skip("remaining-red")
    return plan


def seed_task(source: task_episode.Source, task: dict, seed: int) -> dict:
    """The seeding of *task* under *seed*: ``{"status": "seeded", "plan": ...}`` or
    ``{"status": "skipped"}``, with ``skipped`` counting the hunks passed over by reason.

    The same task and seed always pick the same hunks, in the same order.
    """
    files, hunks, _tests = changed_files(source, task)
    names = _test_names(source, task)
    order = sorted(hunks, key=lambda h: h.label)
    random.Random(f"{seed}:{task['key']}").shuffle(order)
    skipped: dict[str, int] = {}
    for hunk in order[:MAX_ATTEMPTS]:
        try:
            plan = _try_hunk(source, task, files, hunks, hunk, names)
            return {"status": "seeded", "plan": plan, "skipped": skipped}
        except _Skip as why:
            skipped[str(why)] = skipped.get(str(why), 0) + 1
    if not order:
        skipped["no-hunk"] = 1
    return {"status": "skipped", "skipped": skipped}


# --- one case --------------------------------------------------------------------------

def case_id(key: str, kind: str, model: str | None, seed: int) -> str:
    """An opaque name for a case's home: it must not tell the kind."""
    return hashlib.sha256(f"{key}/{kind}/{model}/{seed}".encode()).hexdigest()[:10]


def _verdicts(home: Path, key: str) -> list[dict]:
    """The latest spec-axis verdict of every spec AC that has one, in spec order."""
    spec = store.spec_path(home, key).read_text(encoding="utf-8")
    verdicts = snap_mod.load(home, key).qa_verdicts
    out = []
    for n, text in enumerate(snap_mod.parse_acs(spec), start=1):
        entry = verdicts.get(snap_mod.ac_hash(text))
        if entry:
            out.append({"ac": n, "verdict": entry["verdict"], "evidence": entry["evidence"]})
    return out


def _all_verdicted(home: Path, key: str) -> bool:
    spec = store.spec_path(home, key).read_text(encoding="utf-8")
    return len(_verdicts(home, key)) == len(snap_mod.parse_acs(spec))


def _qa_loop(cfg: Config, home: Path, key: str, sessions, env_overlay: dict, max_steps: int,
             deadline: float, model: str | None) -> tuple[str, int, str | None, str | None]:
    """QA steps until the verdicts are in or something ends the episode."""
    steps, runner, ran_model = 0, None, None
    since = len(event_log.read(home, key))
    while True:
        if steps >= max_steps:
            return "step-cap", steps, runner, ran_model
        if time.monotonic() >= deadline:
            return "timeout", steps, runner, ran_model
        ended_by, runner, ran_model, _wall = step_episode.step(
            cfg, home, key, sessions, env_overlay, deadline, model_override=model)
        steps += 1
        if step_episode.first_question(event_log.read(home, key)[since:]) is not None:
            return "question", steps, runner, ran_model
        if task_episode._rate_limited(home, key):
            return "rate-limit", steps, runner, ran_model
        if _all_verdicted(home, key):
            return "verdicts", steps, runner, ran_model
        if snap_mod.load(home, key).phase != Phase.QA.value:
            return "left-qa", steps, runner, ran_model
        if ended_by == "timeout":
            return "timeout", steps, runner, ran_model


def run_case(source: task_episode.Source, task: dict, plan: dict, kind: str, out: Path, *,
             model: str | None, max_steps: int, timeout: float) -> dict:
    """Run QA on one case in a fresh home at *out* and return its record."""
    key = task["key"]
    store.validate_key(key)
    files, hunks, _tests = changed_files(source, task)
    case_files = apply_plan(files, hunks, plan, faulty=kind == "faulty")
    out = Path(out).expanduser().resolve()

    def commit(cfg: Config) -> None:
        wt = store.worktree_path(out, key)
        _write(wt, case_files)
        replay._git(wt, "add", "-A")
        replay._git(wt, "commit", "-q", "--no-verify", "-m", f"{key}: implement")

    pr = {"number": 1, "url": "https://github.invalid/replay/replay/pull/1", "draft": True}
    events = ((E.APPROVED, {}),
              (E.PHASE_CHANGED, {"phase": Phase.IMPLEMENTING.value, "reason": "worktree ready"}),
              (E.PR_OPENED, pr),
              (E.PHASE_CHANGED, {"phase": Phase.QA.value, "reason": "fresh round done"}))
    shown = {**task, "spec": scrub_spec(task["spec"], plan)}
    home_cfg = task_episode._build_home(source, shown, out, events=events, prepare=commit)
    skills = task_episode._overlay_skills(source.repo, store.worktree_path(out, key))
    env_overlay = step_episode.session_env(source.cfg, home_cfg, out)
    (out / "stubs" / "pr-created").touch()

    sessions = sessions_mod.build_routing_sessions(home_cfg)
    t0 = time.monotonic()
    ended_by, steps, runner, ran_model = _qa_loop(home_cfg, out, key, sessions, env_overlay,
                                                  max_steps, t0 + timeout, model)
    wall = time.monotonic() - t0
    task_episode._restore_skills(skills)

    records = reward._session_records_on_disk(out, key)
    costs = [r.get("cost") for r in records]
    cost_known = round(sum(c for c in costs if c is not None), 6)
    return {"ended_by": ended_by, "steps": steps, "runner": runner, "model": ran_model,
            "cost": cost_known if costs and None not in costs else None,
            "cost_known": cost_known, "wall_seconds": round(wall, 3), "home": str(out),
            "verdicts": _verdicts(out, key)}


def classify(record: dict, n_acs: int) -> str:
    """``"fail"`` if any AC failed, ``"pass"`` if every AC passed, ``"undecided"`` when an
    AC has no verdict."""
    verdicts = record["verdicts"]
    if len(verdicts) < n_acs or not verdicts:
        return "undecided"
    return "fail" if any(v["verdict"] == "fail" for v in verdicts) else "pass"


# --- the run ---------------------------------------------------------------------------

def run(cfg: Config, manifest: str, *, max_usd: float, max_rollouts: int,
        model: str | None = None, seed: int = DEFAULT_SEED, run_dir: str | None = None,
        repo: str | None = None, max_steps: int = DEFAULT_MAX_STEPS,
        timeout: float = task_episode.DEFAULT_TIMEOUT) -> dict:
    """Run QA on a faulty case and a clean control of every usable task, under hard caps.

    Both caps cover the whole run directory's ledger, so a re-run cannot spend past them
    and does not repeat a recorded episode. An episode the rate limit cut short is
    recorded, not scored, and stops the run; the next run retries it.
    """
    if not max_usd > 0:
        raise store.MaestroError("--max-usd must be positive")
    if max_rollouts < 1:
        raise store.MaestroError("--max-rollouts must be at least 1")
    task_episode.check_limits(max_steps, timeout)
    rows = baseline.load_manifest(manifest)
    by_key = {r["key"]: r for r in rows if r.get("valid") is not False}
    if not by_key:
        raise store.MaestroError(f"{manifest}: no usable task")
    default = Path(manifest).expanduser()
    out = Path(run_dir).expanduser() if run_dir else default.with_name(f"{default.name}.qa.run")
    out = baseline.check_run_dir(cfg, out)
    out.mkdir(parents=True, exist_ok=True)

    with store.file_lock(out / LEDGER):
        entries = store.read_jsonl(out / LEDGER)
        seeds = {s["task"]: s for s in store.read_jsonl(out / SEEDS) if s["seed"] == seed}
        source = None
        stopped_by = "complete"
        for key, kind in ((k, kd) for k in by_key for kd in KINDS):
            task = by_key[key]
            if any(_identity(e) == (key, kind, model, seed) and not e["interrupted"]
                   for e in entries):
                continue
            if baseline._spent(entries) >= max_usd:
                stopped_by = "max-usd"
                break
            if len(baseline._finished(entries)) >= max_rollouts:
                stopped_by = "max-rollouts"
                break
            source = source or task_episode.source_for(cfg, repo)
            if key not in seeds:
                seeds[key] = {"task": key, "seed": seed, **seed_task(source, task, seed)}
                baseline._append(out / SEEDS, seeds[key])
            seeded = seeds[key]
            if seeded["status"] != "seeded":
                continue
            home = baseline._fresh_home(out, case_id(key, kind, model, seed), 1)
            record = run_case(source, task, seeded["plan"], kind, home, model=model,
                              max_steps=max_steps, timeout=timeout)
            n_acs = len(snap_mod.parse_acs(task["spec"]))
            entry = {"task": key, "kind": kind, "model": model, "seed": seed, "repeat": 1,
                     "interrupted": record["ended_by"] == "rate-limit",
                     "outcome": classify(record, n_acs), "record": record}
            if kind == "faulty":
                entry["fault"] = {"hunk": seeded["plan"]["hunk"],
                                  "removed_tests": seeded["plan"]["removed"]}
            baseline._append(out / LEDGER, entry)
            entries.append(entry)
            if entry["interrupted"]:
                stopped_by = "rate-limit"
                break
    return _report(out, entries, list(seeds.values()), stopped_by)


def _identity(entry: dict) -> tuple:
    return entry["task"], entry["kind"], entry["model"], entry["seed"]


def _rate(k: int, n: int) -> dict:
    return {"k": k, "n": n, "rate": round(k / n, 4) if n else None,
            "wilson95": outcomes.wilson(k, n)}


def _report(run_dir: Path, entries: list[dict], seeds: list[dict], stopped_by: str) -> dict:
    done = baseline._finished(entries)
    skipped: dict[str, int] = {}
    for s in seeds:
        for reason, n in s.get("skipped", {}).items():
            skipped[reason] = skipped.get(reason, 0) + n
    models: dict[str, dict] = {}
    for model in sorted({e["model"] for e in done}, key=lambda m: (m is None, m or "")):
        mine = [e for e in done if e["model"] == model]
        faulty = [e for e in mine if e["kind"] == "faulty"]
        clean = [e for e in mine if e["kind"] == "clean"]
        decided_f = [e for e in faulty if e["outcome"] != "undecided"]
        decided_c = [e for e in clean if e["outcome"] != "undecided"]
        models[model or "default"] = {
            "catch": _rate(sum(e["outcome"] == "fail" for e in decided_f), len(decided_f)),
            "false_alarm": _rate(sum(e["outcome"] == "fail" for e in decided_c), len(decided_c)),
            "undecided": {"faulty": len(faulty) - len(decided_f),
                          "clean": len(clean) - len(decided_c)},
        }
    return {
        "run_dir": str(run_dir), "stopped_by": stopped_by, "models": models,
        "tasks_seeded": sum(s["status"] == "seeded" for s in seeds),
        "tasks_skipped": sum(s["status"] != "seeded" for s in seeds),
        "hunks_skipped": skipped,
        "spent_usd": round(baseline._spent(entries), 6),
        "rollouts_with_unknown_cost": sum(1 for e in entries if e["record"]["cost"] is None),
        "interrupted": len(entries) - len(done),
    }
