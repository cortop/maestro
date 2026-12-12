"""T-308: `maestro replay --run`. Real CLI, git and `ClaudeCliSessions`; only `claude` and `gh` are fake."""
from __future__ import annotations

import json
import os
import sys
from pathlib import Path

import pytest

from maestro import episode, events as E, idempotency, reward
from maestro.cli import main as cli_main

from test_replay_build import KEY, World, _rev, _tree

REPO_ROOT = str(Path(__file__).resolve().parents[1])

# A scripted reconciler: it runs the commands the test lists, then reports its cost.
FAKE_CLAUDE = '''
import json, os, shutil, subprocess, sys, time
script = json.load(open(os.environ["FAKE_SCRIPT"]))
seen = {"argv": sys.argv[1:], "cwd": os.getcwd(), "pid": os.getpid(), "gh": shutil.which("gh"),
        "env": dict(os.environ), "results": []}
for cmd in script.get("run", []):
    if cmd[0] == "maestro":
        cmd = [sys.executable, "-m", "maestro.cli", *cmd[1:]]
    p = subprocess.run(cmd, capture_output=True, text=True)
    seen["results"].append([p.returncode, p.stdout, p.stderr])
with open(os.environ["FAKE_SEEN"], "a") as fh:
    fh.write(json.dumps(seen) + "\\n")
time.sleep(script.get("sleep", 0))
print(json.dumps({"type": "result", "subtype": "success", "total_cost_usd": 0.5,
                  "num_turns": 3, "duration_ms": 10}), flush=True)
'''


def _executable(path: Path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(f"#!{sys.executable}\n{text}")
    path.chmod(0o755)


class Fake:
    def __init__(self, tmp_path, monkeypatch):
        bin_dir = tmp_path / "fake-bin"
        _executable(bin_dir / "claude", FAKE_CLAUDE)
        self.real_gh_marker = tmp_path / "real-gh-was-called"
        _executable(bin_dir / "gh", f"open({str(self.real_gh_marker)!r}, 'w').close()\n")
        self.script = tmp_path / "script.json"
        self.seen = tmp_path / "seen.jsonl"
        self.does([])
        monkeypatch.setenv("PATH", f"{bin_dir}{os.pathsep}{os.environ['PATH']}")
        monkeypatch.setenv("PYTHONPATH", REPO_ROOT)
        monkeypatch.setenv("FAKE_SCRIPT", str(self.script))
        monkeypatch.setenv("FAKE_SEEN", str(self.seen))

    def does(self, run, sleep=0):
        self.script.write_text(json.dumps({"run": run, "sleep": sleep}))

    def sessions(self):
        return [json.loads(line) for line in self.seen.read_text().splitlines()]


@pytest.fixture
def fake(tmp_path, monkeypatch):
    return Fake(tmp_path, monkeypatch)


@pytest.fixture
def world(tmp_path):
    return World(tmp_path)


def _run(world, capsys, *extra, seq=None):
    capsys.readouterr()
    code = cli_main(["--home", str(world.home), "replay", KEY, "--at-seq", str(seq or world.at_base),
                     "--out", str(world.out), "--run", *extra])
    out = capsys.readouterr()
    assert code == 0, out.err
    return json.loads(out.out)


ADVANCE = [["maestro", "set-phase", KEY, "qa", "--reason", "done"]]


def test_spawns_one_reconciler_in_the_replay_home(world, fake, capsys):
    fake.does(ADVANCE)

    record = _run(world, capsys)

    [session] = fake.sessions()
    assert session["argv"][:2] == ["-p", f"/maestro-reconcile-implementing {KEY}"]
    assert "--strict-mcp-config" in session["argv"]
    allowed = session["argv"][session["argv"].index("--allowedTools") + 1]
    assert "WebFetch" not in allowed and "Bash(gh" not in allowed
    home = str(world.out.resolve())
    assert session["env"]["MAESTRO_HOME"] == home
    assert session["cwd"] == str(world.worktree.resolve())
    assert [r[0] for r in session["results"]] == [0]
    assert record["ended_by"] == "exit"
    assert [e["type"] for e in record["events"]] == [E.PHASE_CHANGED]


def test_gh_is_a_recording_stub_and_nothing_leaves_out(world, fake, capsys, monkeypatch):
    monkeypatch.setenv("REAL_TOKEN", "secret")
    monkeypatch.setenv("GH_TOKEN", "secret")
    fake.does([
        ["gh", "api", "user"],
        ["git", "commit", "-q", "--allow-empty", "-m", "episode work"],
        ["maestro", "open-pr", KEY, "--title", "t", "--body", "b"],
    ])
    refs = lambda repo: _rev("maestro/T-1", repo)
    source_refs = refs(world.repo)

    record = _run(world, capsys)

    [session] = fake.sessions()
    assert [r[0] for r in session["results"]] == [0, 0, 0], session["results"]
    assert Path(session["gh"]).parent == world.out.resolve() / "stubs"
    assert not fake.real_gh_marker.exists()
    calls = [json.loads(line)["argv"] for line in (world.out / "gh-calls.jsonl").read_text().splitlines()]
    assert calls[0] == ["api", "user"]
    assert ["pr", "create"] in [c[:2] for c in calls]
    assert session["env"]["GH_TOKEN"] == session["env"]["GITHUB_TOKEN"] != "secret"
    assert session["env"]["REAL_TOKEN"] == ""
    assert E.PR_OPENED in [e["type"] for e in record["events"]]
    assert refs(world.out / "origin.git") == _rev("HEAD", world.worktree)
    assert refs(world.repo) == source_refs


def test_first_question_ends_the_episode(world, fake, capsys, monkeypatch):
    monkeypatch.setattr(episode, "_QUESTION_GRACE_S", 0.5)
    fake.does([["maestro", "ask", KEY, "which one?", "--qid", "q1"]], sleep=60)

    record = _run(world, capsys)

    assert record["ended_by"] == "question"
    assert record["events"][-1]["type"] == E.QUESTION_ASKED
    assert record["components"]["question"] == reward.WEIGHTS["session_question"]
    assert record["wall_seconds"] < 30
    _assert_dead(fake.sessions()[0]["pid"])


def test_timeout_ends_and_kills_the_session(world, fake, capsys):
    fake.does([], sleep=60)

    record = _run(world, capsys, "--timeout", "3")

    assert record["ended_by"] == "timeout"
    assert record["cost"] is None
    _assert_dead(fake.sessions()[0]["pid"])


def _assert_dead(pid):
    with pytest.raises(ProcessLookupError):
        os.kill(pid, 0)


def test_record_is_scored_by_the_reward_fold(world, fake, capsys):
    fake.does(ADVANCE)

    record = _run(world, capsys)

    assert (record["key"], record["seq"]) == (KEY, world.at_base)
    assert (record["runner"], record["model"]) == ("claude", "sonnet")
    assert record["state_id"] == idempotency.step_id(KEY, "implementing", world.at_base,
                                                     "replay-episode")
    assert record["cost"] == 0.5
    assert record["wall_seconds"] > 0
    assert record["events"][0]["seq"] == world.at_base + 1
    assert record["components"]["advanced"] == reward.WEIGHTS["session_advanced"]
    assert record["components"]["usd"] < 0 and record["components"]["latency"] < 0
    assert record["reward"] == pytest.approx(sum(record["components"].values()), abs=1e-3)


def test_repeat_uses_separate_homes_and_one_state_id(world, fake, capsys):
    fake.does(ADVANCE)

    records = _run(world, capsys, "--repeat", "3")

    out = world.out.resolve()
    assert [r["home"] for r in records] == [str(out / f"ep-{n}") for n in (1, 2, 3)]
    assert len({r["state_id"] for r in records}) == 1
    assert [s["env"]["MAESTRO_HOME"] for s in fake.sessions()] == [r["home"] for r in records]
    # Separate logs: each holds its own episode only.
    assert [len(r["events"]) for r in records] == [1, 1, 1]
    assert len({s["cwd"] for s in fake.sessions()}) == 3


def test_source_home_is_byte_identical(world, fake, capsys):
    fake.does(ADVANCE + [["maestro", "ask", KEY, "q?", "--qid", "q1"]])
    before = _tree(world.home)

    _run(world, capsys, "--repeat", "2")

    assert _tree(world.home) == before


@pytest.mark.parametrize("flags, message", [
    (["--repeat", "2"], "need --run"),
    (["--run", "--repeat", "0"], "at least 1"),
    (["--run", "--timeout", "0"], "must be positive"),
])
def test_refuses_bad_flags(world, capsys, flags, message):
    code = cli_main(["--home", str(world.home), "replay", KEY, "--at-seq", str(world.at_base),
                     "--out", str(world.out), *flags])

    assert code != 0
    assert message in capsys.readouterr().err
    assert not world.out.exists()
