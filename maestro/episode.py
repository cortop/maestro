"""Run one reconciler step in a replay home, external services faked, and score it."""
from __future__ import annotations

import os
import shlex
import signal
import sys
import time
from dataclasses import replace
from pathlib import Path

from . import config, dispatcher, event_log, idempotency, replay, repos, reward, store
from . import events as E
from . import sessions as sessions_mod
from . import snapshot as snap_mod
from .config import Config

DEFAULT_TIMEOUT = 1800.0
_POLL_S = 0.2
# How long a session that has asked its question may take to exit and record its cost.
_QUESTION_GRACE_S = 30.0
_KILL_GRACE_S = 10.0
_DUMMY_TOKEN = "maestro-replay-dummy"
_WEB_TOOLS = ["WebSearch", "WebFetch"]

# The `gh` a replayed session finds first on PATH: it records the call and answers just
# enough of `pr create` / `pr view` for `maestro open-pr` to record a PR.
_GH_STUB = '''\
import json, os, subprocess, sys
CALLS, PR = {calls!r}, {pr!r}
argv = sys.argv[1:]
with open(CALLS, "a", encoding="utf-8") as fh:
    fh.write(json.dumps({{"argv": argv, "cwd": os.getcwd()}}) + "\\n")
url = "https://github.invalid/replay/replay/pull/1"
if argv[:2] == ["pr", "create"]:
    open(PR, "w").close()
    print(url)
elif argv[:2] == ["pr", "view"]:
    if not os.path.exists(PR):
        sys.exit(1)
    head = subprocess.run(["git", "rev-parse", "HEAD"], capture_output=True, text=True).stdout.strip()
    print(json.dumps({{"number": 1, "url": url, "state": "OPEN", "headRefOid": head}}))
'''


def run(cfg: Config, key: str, at_seq: int, out: str | os.PathLike, *, repeat: int = 1,
        timeout: float = DEFAULT_TIMEOUT) -> list[dict]:
    """*repeat* episodes of *key* from *at_seq*, one after another, each in its own home.

    One episode builds into *out*; several build into ``<out>/ep-<n>``. Returns their records.
    """
    if repeat < 1:
        raise store.MaestroError("--repeat must be at least 1")
    if not timeout > 0:
        raise store.MaestroError("--timeout must be positive")
    out = Path(out).expanduser().resolve()
    homes = [out]
    if repeat > 1:
        replay.check_out(cfg.home, out)
        homes = [out / f"ep-{n}" for n in range(1, repeat + 1)]
    records = []
    for home in homes:
        replay.build(cfg, key, at_seq, home)
        records.append(_episode(cfg, home, key, at_seq, timeout))
    return records


def _episode(source: Config, home: Path, key: str, at_seq: int, timeout: float) -> dict:
    """Spawn one reconciler in *home* the way a sweep would, wait for the end, score it."""
    cfg = replace(config.load(str(home)), capture_session_logs=True,
                  session_log_format="stream-json")
    snap = snap_mod.load(home, key)
    phase = snap.phase
    before = event_log.read(home, key)
    env_overlay = session_env(source, cfg, home)
    sessions = sessions_mod.build_routing_sessions(cfg)
    started = store.now_epoch()
    t0 = time.monotonic()
    ended_by, runner, model, wall = step(cfg, home, key, sessions, env_overlay, t0 + timeout)

    appended = event_log.read(home, key)[len(before):]
    asked = first_question(appended)
    if asked is not None:
        ended_by, appended = "question", appended[:asked + 1]

    logged = reward._session_records_on_disk(home, key)
    session = logged[0] if logged else {}
    scored = reward.score_window(key, before, appended, {
        "session_id": session.get("session_id"), "ts": store.epoch_to_iso(started),
        "cost": session.get("cost"), "turns": session.get("turns"), "duration_ms": wall * 1000,
    })
    return {
        "key": key, "seq": at_seq,
        "state_id": idempotency.step_id(key, phase, snap.observed_seq, "replay-episode"),
        "runner": runner, "model": model,
        "ended_by": ended_by, "events": appended, "cost": scored["cost"],
        "wall_seconds": round(wall, 3), "reward": scored["reward"],
        "components": scored["components"], "session_id": scored["session_id"],
        "home": str(home),
    }


def step(cfg: Config, home: Path, key: str, sessions, env_overlay: dict[str, str],
         deadline: float, *, model_override: str | None = None
         ) -> tuple[str, str, str | None, float]:
    """Spawn one reconciler for *key* the way a sweep would and see it to its end.

    Returns ``(ended_by, runner, model, wall seconds)``, ``ended_by`` being ``"exit"``,
    ``"question"`` or ``"timeout"`` (*deadline*, on the monotonic clock). No session
    is left running. *model_override* replaces the model the spec and config resolve to.
    """
    snap = snap_mod.load(home, key)
    phase = snap.phase
    runner, runner_model = dispatcher.resolve_runner(cfg, key, phase)
    _preflight(cfg, key, runner, runner_model)
    model, effort = dispatcher._resolve_model_effort(cfg, key)
    model = model_override or model
    command = dispatcher.resolve_reconcile_command(cfg, phase, snap.kind)
    binding = repos.resolve(cfg, home, key)
    disallowed, allowed = dispatcher.spawn_tools(cfg, phase, snap.kind, binding, command)

    last_seq = event_log.last_seq(home, key)
    t0 = time.monotonic()
    pid = sessions.spawn(key, command, dispatcher._worker_cwd(cfg, key), model=model,
                         effort=effort, disallowed_tools=disallowed + _WEB_TOOLS,
                         allowed_tools=[t for t in allowed if t not in _WEB_TOOLS],
                         env_overlay=env_overlay, runner=runner, runner_model=runner_model)
    try:
        ended_by = _wait(sessions, home, key, pid, last_seq, deadline)
        wall = time.monotonic() - t0
        if ended_by == "question":
            _wait_exit(sessions, key, pid, min(deadline, time.monotonic() + _QUESTION_GRACE_S))
    finally:
        _stop(sessions, key, pid)
    return ended_by, runner, model if runner == "claude" else runner_model, wall


def first_question(events: list[dict]) -> int | None:
    """The index of the first question asked in *events*."""
    return next((i for i, ev in enumerate(events) if ev["type"] == E.QUESTION_ASKED), None)


def _preflight(cfg: Config, key: str, runner: str, runner_model: str | None) -> None:
    """Refuse a spawn the dispatcher would refuse for this runner."""
    reason = dispatcher.runner_interlock_reason(cfg, runner)
    if reason is None and runner != "claude":
        outcome, why = dispatcher._runner_preflight(
            cfg, runner, runner_model, set(), runner_probe=None, runner_verdict=None,
            state={}, home=cfg.home)
        reason = None if outcome == "ok" else why
    if reason is not None:
        raise store.MaestroError(f"{key}: cannot run an episode: {reason}")


def session_env(source: Config, cfg: Config, home: Path) -> dict[str, str]:
    """The env overlay that keeps a session away from real services.

    A recording `gh` comes first on PATH, GitHub tokens are dummies, and every variable
    the source board scrubs from its own sessions is blanked.
    """
    bin_dir = home / "stubs"
    bin_dir.mkdir(parents=True, exist_ok=True)
    script = bin_dir / "gh_stub.py"
    script.write_text(_GH_STUB.format(calls=str(home / "gh-calls.jsonl"),
                                      pr=str(bin_dir / "pr-created")), encoding="utf-8")
    gh = bin_dir / "gh"
    gh.write_text(f'#!/bin/sh\nexec {shlex.quote(sys.executable)} -I '
                  f'{shlex.quote(str(script))} "$@"\n', encoding="utf-8")
    gh.chmod(0o755)
    # A runner's Bash tool may rebuild PATH from the operator's shell profile; Claude Code
    # sources CLAUDE_ENV_FILE before each command, which puts the stub back in front.
    env_file = bin_dir / "env.sh"
    env_file.write_text(f'export PATH={shlex.quote(str(bin_dir))}:"$PATH"\n', encoding="utf-8")

    kept = config.scrubbed_env(source)
    overlay = {name: "" for name in os.environ if name not in kept}
    path = config.runner_path(cfg, os.environ.get("PATH", ""))
    overlay.update(
        PATH=os.pathsep.join([str(bin_dir), path]), CLAUDE_ENV_FILE=str(env_file),
        GH_TOKEN=_DUMMY_TOKEN, GITHUB_TOKEN=_DUMMY_TOKEN, GH_ENTERPRISE_TOKEN=_DUMMY_TOKEN,
        GH_CONFIG_DIR=str(bin_dir / "gh-config"))
    return overlay


def _running(sessions, key: str, pid: int | None) -> bool:
    """A real backend's process is watched by pid: a reconciler drops its claim before it
    exits, and its cost is only logged at exit. Otherwise ask the session manager."""
    alive = None if pid is None else sessions_mod.child_running(pid)
    return key in sessions.list_active() if alive is None else alive


def _asked(home: Path, key: str, since: int) -> bool:
    return any(ev["type"] == E.QUESTION_ASKED for ev in event_log.read(home, key, since=since))


def _wait(sessions, home: Path, key: str, pid: int | None, since: int, deadline: float) -> str:
    """Block until the episode ends; ``"exit"``, ``"question"`` or ``"timeout"``."""
    while True:
        running = _running(sessions, key, pid)
        if _asked(home, key, since):
            return "question"
        if not running:
            return "exit"
        if time.monotonic() >= deadline:
            return "timeout"
        time.sleep(_POLL_S)


def _wait_exit(sessions, key: str, pid: int | None, deadline: float) -> None:
    while _running(sessions, key, pid) and time.monotonic() < deadline:
        time.sleep(_POLL_S)


def _stop(sessions, key: str, pid: int | None) -> None:
    """Kill a session still running: SIGTERM to its process group, then SIGKILL."""
    if pid is None:
        return
    for sig in (signal.SIGTERM, signal.SIGKILL):
        if not _running(sessions, key, pid):
            return
        try:
            os.killpg(pid, sig)
        except (ProcessLookupError, PermissionError):
            return
        _wait_exit(sessions, key, pid, time.monotonic() + _KILL_GRACE_S)
