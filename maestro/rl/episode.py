"""Run one manifest task as an episode of reconcile steps and grade it with its hidden tests."""
from __future__ import annotations

import shlex
import tempfile
import time
import xml.etree.ElementTree as ElementTree
from dataclasses import dataclass, replace
from pathlib import Path
from typing import Callable

from .. import config, dispatcher, episode, event_log, ops, replay, repos, reward, steplog, store
from .. import events as E
from .. import sessions as sessions_mod
from .. import snapshot as snap_mod
from .. import testlang
from ..config import Config
from ..idempotency import step_id
from ..statemachine import Phase
from . import tasks
from . import validate

DEFAULT_MAX_STEPS = 20
DEFAULT_TIMEOUT = 3600.0
_ACTOR = "maestro-rl"
_SKILL_GLOB = ".claude/commands/maestro-reconcile*.md"
# A candidate skill runs under its own command name, so that no skill of the operator's
# user-level commands directory can shadow it.
CANDIDATE_COMMAND = "maestro-rl-candidate"


@dataclass
class Source:
    """The repo the tasks were mined from, and how to run its tests."""

    cfg: Config
    repo: Path
    repo_name: str | None
    binding: repos.RepoBinding
    runner: validate.Runner


def source_for(cfg: Config, repo_arg: str | None) -> Source:
    """The source at *repo_arg*, else at the default repo binding's path."""
    default = repos.implicit_default(cfg)
    if not (repo_arg or default.path):
        raise store.MaestroError("no repo to run tasks against: pass --repo")
    repo = Path(repo_arg or default.path).expanduser().resolve()
    binding = repos.binding_for_path(cfg, repo) or default
    try:
        profile = testlang.resolve_strict(binding.language, repo_root=repo)
    except (testlang.UnsupportedLanguage, testlang.MismatchedLanguage) as exc:
        raise store.MaestroError(str(exc)) from exc
    name = binding.name if binding.name in cfg.repos else None
    return Source(cfg, repo, name, binding, validate.Runner.for_repo(cfg, repo, binding, profile))


def check_limits(max_steps: int, timeout: float) -> None:
    if max_steps < 1:
        raise store.MaestroError("--max-steps must be at least 1")
    if not timeout > 0:
        raise store.MaestroError("--timeout must be positive")


def run(source: Source, task: dict, out: Path, *, max_steps: int = DEFAULT_MAX_STEPS,
        timeout: float = DEFAULT_TIMEOUT, candidate: str | None = None) -> dict:
    """Run *task* (a manifest row) in a fresh home at *out* and return its record.

    ``ended_by`` is ``"handoff"`` (the ticket left implementing), ``"question"``,
    ``"timeout"``, ``"step-cap"`` or ``"rate-limit"``. *candidate* is the text of an
    implementing skill to run in place of the repo's; it is written into *out* only.
    """
    check_limits(max_steps, timeout)
    key = task["key"]
    store.validate_key(key)
    # Read before any session runs: a task whose commit is gone costs nothing.
    hidden = _hidden_tests(source, task)
    out = Path(out).expanduser().resolve()
    home_cfg = _build_home(source, task, out)
    skills = _overlay_skills(source.repo, store.worktree_path(out, key))
    if candidate is not None:
        home_cfg, installed = _install_candidate(home_cfg, out, key, candidate)
        skills.append(installed)

    initial = event_log.read(out, key)
    env_overlay = episode.session_env(source.cfg, home_cfg, out)
    sessions = sessions_mod.build_routing_sessions(home_cfg)
    started = store.now_epoch()
    t0 = time.monotonic()
    ended_by, steps, runner, model = _loop(home_cfg, out, key, sessions, env_overlay,
                                           max_steps, t0 + timeout)
    wall = time.monotonic() - t0

    appended = event_log.read(out, key)[len(initial):]
    asked = episode.first_question(appended)
    if asked is not None:
        appended = appended[:asked + 1]
    records = reward._session_records_on_disk(out, key)
    costs = [r.get("cost") for r in records]
    cost_known = round(sum(c for c in costs if c is not None), 6)
    cost = cost_known if costs and None not in costs else None
    turns = [r.get("turns") for r in records]
    scored = reward.score_window(key, initial, appended, {
        "session_id": records[-1]["session_id"] if records else None,
        "ts": store.epoch_to_iso(started), "cost": cost,
        "turns": sum(turns) if turns and None not in turns else None,
        "duration_ms": wall * 1000,
    })

    _restore_skills(skills)
    passed, total = _grade(source, out, key, hidden, env_overlay)
    return {
        "key": key, "commit": task["commit"], "parent": task["parent"],
        "split": task.get("split"), "runner": runner, "model": model,
        "ended_by": ended_by, "steps": steps,
        "tests_passed": passed, "tests_total": total,
        "hidden_test_fraction": round(passed / total, 4) if total else 0.0,
        "reward": scored["reward"], "components": scored["components"],
        "cost": cost, "cost_known": cost_known,
        "wall_seconds": round(wall, 3), "home": str(out),
    }


def _loop(cfg: Config, home: Path, key: str, sessions, env_overlay: dict, max_steps: int,
          deadline: float) -> tuple[str, int, str | None, str | None]:
    """Reconcile steps until something ends the episode: ``(ended_by, steps, runner, model)``."""
    steps, runner, model = 0, None, None
    since = len(event_log.read(home, key))
    while True:
        if steps >= max_steps:
            return "step-cap", steps, runner, model
        if time.monotonic() >= deadline:
            return "timeout", steps, runner, model
        ended_by, runner, model, _wall = episode.step(cfg, home, key, sessions, env_overlay,
                                                      deadline)
        steps += 1
        if episode.first_question(event_log.read(home, key)[since:]) is not None:
            return "question", steps, runner, model
        if snap_mod.load(home, key).phase != Phase.IMPLEMENTING.value:
            return "handoff", steps, runner, model
        if ended_by == "timeout":
            return "timeout", steps, runner, model
        if _rate_limited(home, key):
            return "rate-limit", steps, runner, model


def _rate_limited(home: Path, key: str) -> bool:
    """Whether the newest session of *key* was cut short by the account's rate limit."""
    logs = sessions_mod.list_sessions(home, key)
    if not logs or logs[0]["format"] != "stream-json":
        return False
    outcome = steplog.session_outcome(Path(logs[0]["path"]))
    info = outcome.get("rate_limit_info") or {}
    return outcome["outcome"] == "rate_limited" or (
        outcome["outcome"] != "success" and info.get("status") == "rejected")


def _build_home(source: Source, task: dict, out: Path, *,
                events: tuple[tuple[str, dict], ...] | None = None,
                prepare: Callable[[Config], None] | None = None) -> Config:
    """A fresh home at *out*: the task's ticket, approved and implementing, with a worktree
    at the parent commit in a repo holding only that commit's history.

    *events* replaces the events appended after the ticket is minted (default: approved,
    then implementing); *prepare* runs on the built config before the worktree is primed.
    """
    if events is None:
        events = ((E.APPROVED, {}),
                  (E.PHASE_CHANGED, {"phase": Phase.IMPLEMENTING.value,
                                     "reason": "worktree ready"}))
    key, base = task["key"], source.binding.base_branch
    branch = f"{source.binding.branch_prefix}{key}"
    replay.check_out(source.cfg.home, out)
    existed = out.exists()
    try:
        out.mkdir(parents=True, exist_ok=True)
        replay.build_repo(out, key, source.repo, task["parent"], task["parent"], [base], branch,
                          push_branch=False)
        replay.write_home_config(source.cfg, out, source.repo_name)
        cfg = replace(config.load(str(out)), capture_session_logs=True,
                      session_log_format="stream-json")
        store.atomic_write(store.spec_path(out, key), task["spec"])
        heading = task["spec"].lstrip().split("\n", 1)[0].lstrip("# ")
        dispatcher.mint_one(
            cfg, key=key, prefix=None, title=heading.removeprefix(f"{key}: ") or key,
            ticket_args={"repo": source.repo_name} if source.repo_name else {}, actor=_ACTOR)
        ops._record_worktree_base(cfg, key, store.worktree_path(out, key), branch, base,
                                  timeout=cfg.worktree_timeout, actor=_ACTOR)
        ops.observe_spec(cfg, key, actor=_ACTOR)
        for n, (type_, payload) in enumerate(events):
            ops._append(cfg, key, type_, payload, actor=_ACTOR,
                        sid=step_id(key, "rl-episode", n, type_))
        if prepare is not None:
            prepare(cfg)
        ops.worktree_ensure(cfg, key, actor=_ACTOR)  # runs the repo's `prime`
    except BaseException:
        replay.discard(out, keep_dir=existed)
        raise
    return cfg


def _overlay_skills(repo: Path, wt: Path) -> list[tuple[Path, bytes | None, bytes]]:
    """Put *repo*'s current reconcile skills into *wt*, out of git's sight.

    An episode measures the skills as they are now, not as they were at the parent commit.
    Returns ``(path, bytes before, bytes written)`` for `_restore_skills`.
    """
    written = []
    for skill in sorted(repo.glob(_SKILL_GLOB)):
        rel = skill.relative_to(repo).as_posix()
        target, new = wt / rel, skill.read_bytes()
        old = target.read_bytes() if target.exists() else None
        if old == new:
            continue
        if old is None:
            _exclude(wt, rel)
        else:
            replay._git(wt, "update-index", "--skip-worktree", rel)
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(new)
        written.append((target, old, new))
    return written


def _install_candidate(cfg: Config, home: Path, key: str,
                       text: str) -> tuple[Config, tuple[Path, None, bytes]]:
    """Write *text* as the worktree's implementing command and route the episode to it."""
    runner = dispatcher.resolve_runner(cfg, key, Phase.IMPLEMENTING.value)[0]
    if runner != "claude":
        raise store.MaestroError(f"{key}: a candidate skill needs the claude runner, not {runner}")
    wt = store.worktree_path(home, key)
    rel = f".claude/commands/{CANDIDATE_COMMAND}-{Phase.IMPLEMENTING.value}.md"
    target, content = wt / rel, text.encode("utf-8")
    _exclude(wt, rel)
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_bytes(content)
    return replace(cfg, reconcile_command=f"/{CANDIDATE_COMMAND}"), (target, None, content)


def _exclude(wt: Path, rel: str) -> None:
    path = Path(replay._git(wt, "rev-parse", "--git-path", "info/exclude").stdout.strip())
    path = path if path.is_absolute() else wt / path
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("a", encoding="utf-8") as fh:
        fh.write(f"\n/{rel}\n")


def _restore_skills(written: list[tuple[Path, bytes | None, bytes]]) -> None:
    """Undo `_overlay_skills` for every skill the sessions left as written."""
    for target, old, new in written:
        if target.is_symlink() or not target.is_file() or target.read_bytes() != new:
            continue
        if old is None:
            target.unlink()
        else:
            target.write_bytes(old)


def _hidden_tests(source: Source, task: dict) -> dict[str, tuple[bytes, tuple[str, ...]]]:
    """``path -> (content, added test names)`` of the task's added test files."""
    hidden = {}
    for path in task["tests"]:
        if Path(path).is_absolute() or ".." in Path(path).parts:
            raise store.MaestroError(f"{task['key']}: test path {path!r} leaves the worktree")
        content = tasks._git(source.repo, "show", f"{task['commit']}:{path}")
        names = tasks._added_names(source.repo, task["commit"], path, source.runner.profile)
        hidden[path] = (content.encode("utf-8"), names)
    return hidden


def _grade(source: Source, home: Path, key: str, hidden: dict,
           env_overlay: dict) -> tuple[int, int]:
    """Copy the hidden tests into the final tree, run them there: ``(passed, total)``."""
    wt = store.worktree_path(home, key)
    # A file that cannot be put in place passes nothing: never run what a session left there.
    placed = [path for path, (content, _names) in hidden.items() if _place(wt, path, content)]
    total = sum(len(names) for _content, names in hidden.values())
    passed = 0
    with tempfile.TemporaryDirectory(prefix="maestro-rl-grade-") as tmp:
        scratch = Path(tmp)
        # The tests run code the session wrote, so they get its stubbed services too.
        env = {**source.runner.env(wt, scratch), **env_overlay}
        for n, path in enumerate(placed):
            passed += _passing(source.runner, wt, env, path, hidden[path][1],
                               scratch / f"junit-{n}.xml")
    return passed, total


def _place(wt: Path, path: str, content: bytes) -> bool:
    """Write *path* into *wt*, never through a symlink a session left to somewhere else."""
    target = wt / path
    if not target.parent.resolve().is_relative_to(wt.resolve()):
        return False
    try:
        target.parent.mkdir(parents=True, exist_ok=True)
        if target.is_symlink():
            target.unlink()
        target.write_bytes(content)
    except OSError:
        return False
    return True


def _passing(runner: validate.Runner, wt: Path, env: dict, path: str,
             names: tuple[str, ...], report: Path) -> int:
    """How many of *names* in *path* pass. A file that cannot be collected passes none."""
    if (runner.profile.name == "python" and not runner.test_selector
            and "pytest" in runner.test_command):
        command = (f"{runner.test_command} {shlex.quote(path)} "
                   f"--junitxml={shlex.quote(str(report))}")
        validate.execute(command, wt, env)
        return len(set(names) & _passed_names(report))
    select = testlang.selector_for(runner.profile, runner.test_selector)
    passed = 0
    for name in names:
        try:
            command = select(runner.test_command, path, (name,))
        except testlang.UnsafeTestName:
            continue
        passed += validate.execute(command, wt, env) == 0
    return passed


def _passed_names(report: Path) -> set[str]:
    """Test names whose every case in the junit *report* passed (parameters merged)."""
    return outcome_names(report)[0]


def outcome_names(report: Path) -> tuple[set[str], set[str]]:
    """``(passed, failed)`` test names of the junit *report*, parameters merged.

    A name with any failing, erroring or skipped case is failed; both are empty for a
    report that cannot be read.
    """
    try:
        root = ElementTree.parse(report).getroot()
    except (OSError, ElementTree.ParseError):
        return set(), set()
    passed, failed = set(), set()
    for case in root.iter("testcase"):
        name = case.get("name", "").split("[", 1)[0]
        bad = any(case.find(tag) is not None for tag in ("failure", "error", "skipped"))
        (failed if bad else passed).add(name)
    return passed - failed, failed
