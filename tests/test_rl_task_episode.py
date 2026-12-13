"""`maestro rl tasks run` / `baseline`. Real CLI, git, pytest and `ClaudeCliSessions`; only `claude` is fake."""
from __future__ import annotations

import json
import os
import subprocess
import sys
from pathlib import Path

import pytest

from maestro import events as E, outcomes, reward, store
from maestro.cli import main as cli_main

from conftest import git, make_origin_and_repo

REPO_ROOT = str(Path(__file__).resolve().parents[1])
SKILL = ".claude/commands/maestro-reconcile-implementing.md"

# A scripted reconciler. Session n of an episode home runs step n of the script (the last
# step repeats), records what it could see, then reports its cost.
FAKE_CLAUDE = '''
import json, os, subprocess, sys, time
steps = json.load(open(os.environ["FAKE_SCRIPT"]))
home, key = os.environ["MAESTRO_HOME"], sys.argv[2].split()[-1]
skill = ".claude/commands/maestro-reconcile-implementing.md"
count = os.path.join(home, "fake-count")
n = int(open(count).read()) if os.path.exists(count) else 0
open(count, "w").write(str(n + 1))
step = steps[min(n, len(steps) - 1)]
def git(*args, cwd="."):
    return subprocess.run(["git", "-C", cwd, *args], capture_output=True, text=True).stdout.split()
seen = {"home": home, "key": key, "pid": os.getpid(),
        "files": sorted(os.path.relpath(os.path.join(d, f)) for d, _, fs in os.walk(".") for f in fs),
        "skill": open(skill).read() if os.path.exists(skill) else None,
        "status": git("status", "--porcelain"),
        "objects": {r: git("cat-file", "--batch-check=%(objectname) %(objecttype)", "--batch-all-objects",
                           cwd=os.path.join(home, r)) for r in ("repo", "origin.git")},
        "results": []}
for cmd in step.get("run", []):
    if cmd[0] == "maestro":
        cmd = [sys.executable, "-m", "maestro.cli", *[key if a == "KEY" else a for a in cmd[1:]]]
    p = subprocess.run(cmd, capture_output=True, text=True)
    seen["results"].append([p.returncode, p.stdout, p.stderr])
with open(os.environ["FAKE_SEEN"], "a") as fh:
    fh.write(json.dumps(seen) + "\\n")
time.sleep(step.get("sleep", 0))
limited = bool(step.get("rate_limited"))
if limited:
    print(json.dumps({"type": "rate_limit_event", "rate_limit_info": {"status": "rejected"}}))
print(json.dumps({"type": "result", "subtype": "success", "is_error": limited,
                  "api_error_status": 429 if limited else None,
                  "total_cost_usd": step.get("cost", 0.5), "num_turns": 3, "duration_ms": 10}), flush=True)
'''

HIDDEN = '''\
import pytest

from calc import double, triple


def test_double():
    assert double(2) == 4


@pytest.mark.parametrize("n", [1, 2])
def test_triple(n):
    assert triple(n) == 3 * n
'''
RIGHT = "def double(n):\n    return 2 * n\n\n\ndef triple(n):\n    return 3 * n\n"
HAND_OFF = ["maestro", "set-phase", "KEY", "qa", "--reason", "done"]


def _writes(source: str) -> dict:
    """A step that writes `calc.py` and hands off."""
    write = [sys.executable, "-c", f"open('calc.py', 'w').write({source!r})"]
    return {"run": [write, HAND_OFF]}


SOLVE = _writes(RIGHT)
HALF = _writes(RIGHT.replace("3 * n", "3"))


def _out(repo: Path, *args: str) -> str:
    return subprocess.run(["git", "-C", str(repo), *args], check=True,
                          capture_output=True, text=True).stdout.strip()


class World:
    """A repo with merged ticket commits, their manifest, a source home and a fake `claude`."""

    def __init__(self, tmp_path, monkeypatch):
        self.tmp = tmp_path
        self.home = tmp_path / "source-home"
        self.home.mkdir()
        _, self.repo = make_origin_and_repo(tmp_path, name="target")
        (self.home / "config.toml").write_text(f'[maestro]\nrepo_path = "{self.repo}"\n')
        self.commit("skills", {SKILL: "old skill\n"})
        self.manifest = tmp_path / "manifest.jsonl"
        self.script = tmp_path / "script.json"
        self.seen = tmp_path / "seen.jsonl"
        bin_dir = tmp_path / "fake-bin"
        bin_dir.mkdir()
        (bin_dir / "claude").write_text(f"#!{sys.executable}\n{FAKE_CLAUDE}")
        (bin_dir / "claude").chmod(0o755)
        monkeypatch.setenv("PATH", f"{bin_dir}{os.pathsep}{os.environ['PATH']}")
        monkeypatch.setenv("PYTHONPATH", REPO_ROOT)
        monkeypatch.setenv("FAKE_SCRIPT", str(self.script))
        monkeypatch.setenv("FAKE_SEEN", str(self.seen))
        self.does(SOLVE)

    def commit(self, subject, files):
        for rel, body in files.items():
            (self.repo / rel).parent.mkdir(parents=True, exist_ok=True)
            (self.repo / rel).write_text(body)
        git("add", "-A", cwd=self.repo)
        git("commit", "-q", "--allow-empty", "-m", subject, cwd=self.repo)
        git("push", "-q", "origin", "main", cwd=self.repo)
        return _out(self.repo, "rev-parse", "HEAD")

    def tasks(self, *keys, split="heldout"):
        """One ticket commit per key on top of a stub `calc.py`, listed in the manifest."""
        rows = []
        for key in keys:
            parent = self.commit("stub", {"calc.py": "STUB = 1\n"})
            test = f"tests/test_{key[2:]}.py"
            commit = self.commit(f"{key}: add calc", {test: HIDDEN, "calc.py": RIGHT})
            rows.append({"key": key, "commit": commit, "parent": parent, "tests": [test],
                         "spec": f"# {key}: add calc\n\n## Acceptance criteria\n- [ ] calc works\n",
                         "split": split})
        with self.manifest.open("a") as fh:
            fh.writelines(json.dumps(r) + "\n" for r in rows)
        return rows

    def does(self, *steps):
        self.script.write_text(json.dumps(list(steps)))

    def sessions(self):
        if not self.seen.exists():
            return []
        return [json.loads(line) for line in self.seen.read_text().splitlines()]

    def cli(self, capsys, *argv, ok=True):
        capsys.readouterr()
        code = cli_main(["--home", str(self.home), "rl", "tasks", *argv])
        out = capsys.readouterr()
        if not ok:
            assert code != 0
            return out.err
        assert code == 0, out.err
        return json.loads(out.out)

    def run(self, capsys, key, *extra):
        return self.cli(capsys, "run", str(self.manifest), "--task", key,
                        "--out", str(self.tmp / "ep"), *extra)

    def baseline(self, capsys, usd="100", rollouts="100", *extra):
        return self.cli(capsys, "baseline", str(self.manifest), "--split", "held-out",
                        "--max-usd", usd, "--max-rollouts", rollouts,
                        "--run-dir", str(self.tmp / "run"), *extra)

    def ledger(self):
        return store.read_jsonl(self.tmp / "run" / "ledger.jsonl")


@pytest.fixture
def world(tmp_path, monkeypatch):
    return World(tmp_path, monkeypatch)


def test_episode_loops_steps_until_the_ticket_leaves_implementing(world, capsys):
    [task] = world.tasks("T-1")
    world.does({}, SOLVE)

    record = world.run(capsys, "T-1")

    assert (record["ended_by"], record["steps"]) == ("handoff", 2)
    home = world.tmp.resolve() / "ep"
    assert record["home"] == str(home)
    assert store.spec_path(home, "T-1").read_text() == task["spec"]
    assert [s["home"] for s in world.sessions()] == [str(home)] * 2
    events = store.read_jsonl(store.events_path(home, "T-1"))
    assert [e["payload"]["base_sha"] for e in events
            if e["type"] == E.WORKTREE_BASE_RECORDED] == [task["parent"]]
    assert _out(store.worktree_path(home, "T-1"), "rev-parse", "HEAD") == task["parent"]


@pytest.mark.parametrize("step, flags, ended_by, steps", [
    ({"run": [["maestro", "ask", "KEY", "which?", "--qid", "q1"]]}, [], "question", 1),
    ({"sleep": 60}, ["--timeout", "4"], "timeout", 1),
    ({}, ["--max-steps", "3"], "step-cap", 3),
    ({"rate_limited": True}, [], "rate-limit", 1),
])
def test_record_names_what_ended_the_episode(world, capsys, step, flags, ended_by, steps):
    world.tasks("T-1")
    world.does(step)

    record = world.run(capsys, "T-1", *flags)

    assert (record["ended_by"], record["steps"]) == (ended_by, steps)
    assert record["hidden_test_fraction"] == 0.0
    for session in world.sessions():
        with pytest.raises(ProcessLookupError):
            os.kill(session["pid"], 0)


def test_hidden_tests_and_later_history_are_out_of_reach(world, capsys):
    [task] = world.tasks("T-1")
    world.commit("T-2: later work", {"later.py": "X = 1\n"})
    world.does({}, {})

    world.run(capsys, "T-1", "--max-steps", "2")

    ancestors = set(_out(world.repo, "rev-list", task["parent"]).split())
    assert len(world.sessions()) == 2
    for session in world.sessions():
        assert "tests/test_1.py" not in session["files"]
        for listing in session["objects"].values():
            commits = {sha for sha, kind in zip(listing[::2], listing[1::2]) if kind == "commit"}
            assert commits and commits <= ancestors
    episode_repo = world.tmp / "ep" / "repo"
    assert subprocess.run(["git", "-C", str(episode_repo), "show", task["commit"]],
                          capture_output=True).returncode != 0
    # Copied in from the task commit for grading, after the last session.
    assert (store.worktree_path(world.tmp / "ep", "T-1") / "tests" / "test_1.py").read_text() == HIDDEN


def test_sessions_use_the_current_skills_and_grading_sees_the_parents(world, capsys):
    world.tasks("T-1")
    world.commit("newer skill", {SKILL: "new skill\n"})

    world.run(capsys, "T-1")

    [session] = world.sessions()
    assert session["skill"] == "new skill\n"
    assert session["status"] == []
    assert (store.worktree_path(world.tmp / "ep", "T-1") / SKILL).read_text() == "old skill\n"


def test_record_carries_grade_reward_cost_and_time(world, capsys):
    world.tasks("T-1")
    world.does({"cost": 0.25}, {**HALF, "cost": 0.5})

    record = world.run(capsys, "T-1")

    # test_double passes; test_triple fails.
    assert (record["tests_passed"], record["tests_total"]) == (1, 2)
    assert record["hidden_test_fraction"] == 0.5
    assert record["ended_by"] == "handoff"
    assert record["cost"] == 0.75
    assert record["wall_seconds"] > 0
    assert record["components"]["advanced"] == reward.WEIGHTS["session_advanced"]
    assert record["components"]["usd"] < 0
    assert record["reward"] == pytest.approx(sum(record["components"].values()), abs=1e-3)


def test_one_failing_case_fails_a_parametrized_test(world, capsys):
    world.tasks("T-1")
    world.does(_writes(RIGHT.replace("return 3 * n", "return 3")))

    assert world.run(capsys, "T-1")["tests_passed"] == 1


def test_a_tree_that_cannot_be_collected_passes_nothing(world, capsys):
    world.tasks("T-1")
    world.does(_writes("def double(n):\n    return 2 * n\n"))

    record = world.run(capsys, "T-1")

    assert (record["tests_passed"], record["tests_total"]) == (0, 2)


def test_grading_never_writes_through_a_symlink_the_session_left(world, capsys):
    world.tasks("T-1")
    outside = world.tmp / "outside"
    outside.mkdir()
    (outside / "test_1.py").write_text("mine\n")
    link = [sys.executable, "-c", f"import os; os.symlink({str(outside)!r}, 'tests')"]
    world.does({"run": [link, *SOLVE["run"]]})

    record = world.run(capsys, "T-1")

    assert (record["tests_passed"], record["tests_total"]) == (0, 2)
    assert (outside / "test_1.py").read_text() == "mine\n"


def test_the_final_tree_is_what_gets_imported(world, capsys, monkeypatch):
    """A copy of the module elsewhere on the path, as an editable install is, must lose."""
    world.tasks("T-1")
    shadow = world.tmp / "installed"
    shadow.mkdir()
    (shadow / "calc.py").write_text(RIGHT)
    monkeypatch.setenv("PYTHONPATH", f"{REPO_ROOT}{os.pathsep}{shadow}")
    world.does(_writes("def double(n):\n    return 0\n\n\ndef triple(n):\n    return 0\n"))

    assert world.run(capsys, "T-1")["hidden_test_fraction"] == 0.0


@pytest.mark.parametrize("flags", [[], ["--max-usd", "1"], ["--max-rollouts", "1"]])
def test_baseline_refuses_to_start_without_both_caps(world, capsys, flags):
    world.tasks("T-1")

    with pytest.raises(SystemExit) as exc:
        cli_main(["--home", str(world.home), "rl", "tasks", "baseline", str(world.manifest),
                  "--split", "held-out", *flags])

    assert exc.value.code != 0
    assert "required" in capsys.readouterr().err
    assert world.sessions() == []


@pytest.mark.parametrize("usd, rollouts, message",
                         [("0", "1", "--max-usd"), ("1", "0", "--max-rollouts")])
def test_baseline_refuses_empty_caps(world, capsys, usd, rollouts, message):
    world.tasks("T-1")

    err = world.cli(capsys, "baseline", str(world.manifest), "--split", "held-out",
                    "--max-usd", usd, "--max-rollouts", rollouts, ok=False)

    assert message in err
    assert world.sessions() == []


def test_baseline_reports_pass_rate_over_the_split_only(world, capsys):
    world.tasks("T-1", "T-2")
    world.tasks("T-3", split="train")

    report = world.baseline(capsys)

    assert [s["key"] for s in world.sessions()] == ["T-1", "T-2"]
    assert (report["n"], report["passed"], report["pass_rate"]) == (2, 2, 1.0)
    assert report["wilson95"] == outcomes.wilson(2, 2)
    assert (report["spent_usd"], report["stopped_by"]) == (1.0, "complete")


@pytest.mark.parametrize("usd, rollouts, launched, stopped_by", [
    ("100", "2", 2, "max-rollouts"),
    ("0.5", "100", 1, "max-usd"),
    ("0.6", "100", 2, "max-usd"),
])
def test_baseline_stops_at_either_cap_across_restarts(world, capsys, usd, rollouts, launched,
                                                      stopped_by):
    world.tasks("T-1", "T-2", "T-3")
    world.does(HALF)

    report = world.baseline(capsys, usd, rollouts)
    again = world.baseline(capsys, usd, rollouts)

    assert len(world.sessions()) == launched
    assert report["stopped_by"] == again["stopped_by"] == stopped_by
    assert (report["n"], report["passed"], report["pass_rate"]) == (launched, 0, 0.0)


def test_ledger_resumes_and_repeats_round_robin(world, capsys):
    world.tasks("T-1", "T-2")

    world.baseline(capsys, "100", "1", "--repeats", "2")
    [first] = world.ledger()
    # A writer that crashed mid-line must not swallow the next entry.
    with (world.tmp / "run" / "ledger.jsonl").open("a") as fh:
        fh.write('{"task": "T-2", "rep')
    report = world.baseline(capsys, "100", "100", "--repeats", "2")
    world.baseline(capsys, "100", "100", "--repeats", "2")

    assert [(e["task"], e["repeat"]) for e in world.ledger()] == [
        ("T-1", 1), ("T-2", 1), ("T-1", 2), ("T-2", 2)]
    assert world.ledger()[0] == first
    assert len(world.sessions()) == 4
    assert report["n"] == 4


def test_rate_limited_rollout_is_recorded_uncounted_and_retried(world, capsys):
    world.tasks("T-1", "T-2")
    world.does({"rate_limited": True})

    report = world.baseline(capsys)

    assert report["stopped_by"] == "rate-limit"
    assert (report["n"], report["interrupted"], report["spent_usd"]) == (0, 1, 0.5)
    assert report["pass_rate"] is None and report["wilson95"] is None
    assert len(world.sessions()) == 1

    world.does(SOLVE)
    report = world.baseline(capsys, "100", "2")

    assert (report["n"], report["interrupted"], report["spent_usd"]) == (2, 1, 1.5)
    assert [(e["task"], e["interrupted"]) for e in world.ledger()] == [
        ("T-1", True), ("T-1", False), ("T-2", False)]
