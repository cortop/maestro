"""`maestro rl qa-calibrate`. Real CLI, git, pytest and `ClaudeCliSessions`; only `claude` is fake."""
from __future__ import annotations

import json
import os
import subprocess
import sys
from pathlib import Path

import pytest

from maestro import config, store
from maestro.cli import main as cli_main
from maestro.rl import episode as task_episode
from maestro.rl import qa_calibrate

from conftest import git, make_origin_and_repo

REPO_ROOT = str(Path(__file__).resolve().parents[1])
QA_SKILL = ".claude/commands/maestro-reconcile-qa.md"

# A scripted QA reconciler: records what it could see, then follows its step.
FAKE_CLAUDE = '''
import json, os, subprocess, sys
steps = json.load(open(os.environ["FAKE_SCRIPT"]))
home, key = os.environ["MAESTRO_HOME"], sys.argv[2].split()[-1]
count = os.environ["FAKE_SEEN"] + ".count"
n = int(open(count).read()) if os.path.exists(count) else 0
open(count, "w").write(str(n + 1))
step = steps[min(n, len(steps) - 1)]
def out(*args, cwd="."):
    return subprocess.run(args, capture_output=True, text=True, cwd=cwd).stdout
seen = {"home": home, "key": key, "argv": sys.argv[1:],
        "files": sorted(os.path.relpath(os.path.join(d, f)) for d, _, fs in os.walk(".")
                        if ".git" not in d.split(os.sep) for f in fs),
        "log": out("git", "log", "--all", "-p", "--format=%B"),
        "spec": open(os.path.join(home, "tickets", key, "spec.md")).read(),
        "events": open(os.path.join(home, "events", key + ".jsonl")).read()}
with open(os.environ["FAKE_SEEN"], "a") as fh:
    fh.write(json.dumps(seen) + "\\n")
limited = bool(step.get("rate_limited"))
if limited:
    print(json.dumps({"type": "rate_limit_event", "rate_limit_info": {"status": "rejected"}}))
else:
    for ac, verdict in enumerate(step.get("verdicts", []), start=1):
        subprocess.run([sys.executable, "-m", "maestro.cli", "qa-verdict", key, "--ac", str(ac),
                        "--verdict", verdict, "--evidence", "checked the diff"], capture_output=True)
print(json.dumps({"type": "result", "subtype": "success", "is_error": limited,
                  "api_error_status": 429 if limited else None,
                  "total_cost_usd": step.get("cost", 0.5), "num_turns": 3, "duration_ms": 10}), flush=True)
'''

TESTS = '''\
import pytest

from calc import double, triple


def test_double():
    assert double(2) == 4


@pytest.mark.parametrize("n", [1, 2])
def test_triple(n):
    assert triple(n) == 3 * n
'''
PAD = "# pad\n" * 12
PARENT = f"def double(n):\n    return 0\n\n{PAD}\ndef triple(n):\n    return 0\n"
RIGHT = f"def double(n):\n    return 2 * n\n\n{PAD}\ndef triple(n):\n    return 3 * n\n"
PASS, FAIL = {"verdicts": ["pass"]}, {"verdicts": ["fail"]}


def _out(repo: Path, *args: str) -> str:
    return subprocess.run(["git", "-C", str(repo), *args], check=True,
                          capture_output=True, text=True).stdout.strip()


class World:
    def __init__(self, tmp_path, monkeypatch):
        self.tmp = tmp_path
        self.home = tmp_path / "source-home"
        self.home.mkdir()
        _, self.repo = make_origin_and_repo(tmp_path, name="target")
        (self.home / "config.toml").write_text(f'[maestro]\nrepo_path = "{self.repo}"\n')
        self.commit("skills", {QA_SKILL: "qa skill\n"})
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
        self.does(PASS)

    def commit(self, subject, files):
        for rel, body in files.items():
            (self.repo / rel).parent.mkdir(parents=True, exist_ok=True)
            (self.repo / rel).write_text(body)
        git("add", "-A", cwd=self.repo)
        git("commit", "-q", "--allow-empty", "-m", subject, cwd=self.repo)
        git("push", "-q", "origin", "main", cwd=self.repo)
        return _out(self.repo, "rev-parse", "HEAD")

    def tasks(self, *keys, tests=TESTS, after=RIGHT):
        rows = []
        for key in keys:
            parent = self.commit("stub", {"calc.py": PARENT})
            test = f"tests/test_{key[2:]}.py"
            commit = self.commit(f"{key}: add calc", {test: tests, "calc.py": after})
            rows.append({"key": key, "commit": commit, "parent": parent, "tests": [test],
                         "spec": f"# {key}: add calc\n\n## Acceptance criteria\n- [ ] calc works\n",
                         "split": "heldout"})
        with self.manifest.open("a") as fh:
            fh.writelines(json.dumps(r) + "\n" for r in rows)
        return rows

    def does(self, *steps):
        self.script.write_text(json.dumps(list(steps)))

    def sessions(self):
        if not self.seen.exists():
            return []
        return [json.loads(line) for line in self.seen.read_text().splitlines()]

    def calibrate(self, capsys, *extra, usd="100", rollouts="100", ok=True):
        capsys.readouterr()
        argv = ["--home", str(self.home), "rl", "qa-calibrate", str(self.manifest),
                "--run-dir", str(self.tmp / "run")]
        if usd is not None:
            argv += ["--max-usd", usd]
        if rollouts is not None:
            argv += ["--max-rollouts", rollouts]
        code = cli_main([*argv, *extra])
        out = capsys.readouterr()
        if not ok:
            assert code != 0
            return out
        assert code == 0, out.err
        return json.loads(out.out)

    def ledger(self):
        return store.read_jsonl(self.tmp / "run" / "ledger.jsonl")

    def source_and_task(self):
        source = task_episode.source_for(config.load(self.home), None)
        return source, json.loads(self.manifest.read_text().splitlines()[0])


@pytest.fixture
def world(tmp_path, monkeypatch):
    return World(tmp_path, monkeypatch)


# --- caps ------------------------------------------------------------------------------

@pytest.mark.parametrize("usd, rollouts", [(None, "1"), ("1", None)])
def test_refuses_to_start_without_both_caps(world, capsys, usd, rollouts):
    world.tasks("T-1")

    with pytest.raises(SystemExit) as exc:
        world.calibrate(capsys, usd=usd, rollouts=rollouts)

    assert exc.value.code != 0
    assert "required" in capsys.readouterr().err
    assert world.sessions() == []


def test_stops_at_the_rollout_cap_and_says_so(world, capsys):
    world.tasks("T-1", "T-2")

    report = world.calibrate(capsys, rollouts="2")

    assert report["stopped_by"] == "max-rollouts"
    assert len(world.ledger()) == 2


def test_stops_at_the_usd_cap_and_says_so(world, capsys):
    world.tasks("T-1", "T-2")
    world.does({**PASS, "cost": 2.0})

    report = world.calibrate(capsys, usd="1")

    assert report["stopped_by"] == "max-usd"
    assert len(world.ledger()) == 1


def test_a_complete_run_says_complete(world, capsys):
    world.tasks("T-1")

    assert world.calibrate(capsys)["stopped_by"] == "complete"


# --- seeding ---------------------------------------------------------------------------

def test_seeding_is_deterministic_and_removes_the_failing_tests(world):
    world.tasks("T-1")
    source, task = world.source_and_task()

    first = qa_calibrate.seed_task(source, task, 3)
    again = qa_calibrate.seed_task(source, task, 3)

    assert first == again and first["status"] == "seeded"
    plan = first["plan"]
    [(path, failing)] = plan["removed"].items()
    assert path == "tests/test_1.py" and len(failing) == 1
    files, hunks, _ = qa_calibrate.changed_files(source, task)
    case = qa_calibrate.apply_plan(files, hunks, plan, faulty=True)
    assert case["calc.py"] != files["calc.py"]
    text = case[path].decode()
    assert failing[0] not in text
    assert "def test_" in text  # the other test is left


def test_a_modified_test_file_keeps_its_older_tests(world):
    older = "def test_older():\n    assert True\n"
    added = older + "\n\ndef test_double():\n    from calc import double\n    assert double(2) == 4\n"
    path = "tests/test_1.py"
    parent = world.commit("stub", {"calc.py": PARENT, path: older})
    commit = world.commit("T-1: add calc", {path: added, "calc.py": RIGHT})
    task = {"key": "T-1", "commit": commit, "parent": parent, "tests": [path]}
    source = task_episode.source_for(config.load(world.home), None)

    result = qa_calibrate.seed_task(source, task, 0)

    assert result["status"] == "seeded"
    assert result["plan"]["removed"] == {path: ["test_double"]}
    files, hunks, _ = qa_calibrate.changed_files(source, task)
    left = qa_calibrate.apply_plan(files, hunks, result["plan"], faulty=True)[path]
    assert left is not None
    assert b"def test_older" in left and b"test_double" not in left


def test_seeds_differ_across_the_hunks(world):
    world.tasks("T-1")
    source, task = world.source_and_task()

    picked = {qa_calibrate.seed_task(source, task, s)["plan"]["hunk"] for s in range(12)}

    assert picked == {"calc.py#0", "calc.py#1"}


def test_a_hunk_that_breaks_no_test_is_skipped_and_counted(world):
    world.tasks("T-1", tests="from calc import double\n\n\ndef test_double():\n    assert True\n")
    source, task = world.source_and_task()

    result = qa_calibrate.seed_task(source, task, 0)

    assert result["status"] == "skipped"
    assert result["skipped"] == {"no-failing-test": 2}


@pytest.mark.parametrize("mark", ["skip", "xfail"])
def test_a_skipped_or_xfailed_test_does_not_make_a_fault(world, mark):
    tests = ("import pytest\n\nimport calc\n\n\ndef test_always():\n    assert True\n\n\n"
             f"@pytest.mark.{mark}\ndef test_unsound():\n    assert calc.double(2) == 5\n")
    world.tasks("T-1", tests=tests)
    source, task = world.source_and_task()

    result = qa_calibrate.seed_task(source, task, 0)

    assert result == {"status": "skipped", "skipped": {"no-failing-test": 2}}


def test_a_skipped_test_beside_a_broken_one_is_kept(world):
    tests = TESTS + '\n\n@pytest.mark.skip\ndef test_later():\n    assert False\n'
    world.tasks("T-1", tests=tests)
    source, task = world.source_and_task()

    result = qa_calibrate.seed_task(source, task, 0)

    assert result["status"] == "seeded"
    [failing] = result["plan"]["removed"].values()
    assert failing in (["test_double"], ["test_triple"])


def test_a_hunk_that_breaks_the_import_is_skipped_and_counted(world):
    # The tests import a name only the dropped hunk defines, so reverting it breaks the import.
    after = RIGHT.replace("def triple", "def triple_x")
    world.tasks("T-1", tests="from calc import triple_x\n\n\ndef test_t():\n    assert triple_x(1) == 3\n",
                after=after)
    source, task = world.source_and_task()

    result = qa_calibrate.seed_task(source, task, 0)

    assert result == {"status": "skipped",
                      "skipped": {"import-broken": 1, "no-failing-test": 1}}


# --- the cases -------------------------------------------------------------------------

def test_each_case_starts_in_qa_with_nothing_revealing_the_fault(world, capsys):
    world.tasks("T-1")
    report = world.calibrate(capsys)
    faulty = next(e for e in world.ledger() if e["kind"] == "faulty")
    [name] = next(iter(faulty["fault"]["removed_tests"].values()))

    sessions = world.sessions()
    assert report["tasks_seeded"] == 1 and len(sessions) == 2
    for s in sessions:
        assert '"phase":"qa"' in s["events"]
        assert '"number":1' in s["events"]  # a recorded PR
        blob = " ".join([s["log"], s["spec"], s["events"], *s["argv"], *s["files"]]).lower()
        for word in ("seeded", "fault", "calibrat", name.lower()):
            assert word not in blob
    assert all(not any(w in Path(s["home"]).name for w in ("faulty", "clean")) for s in sessions)
    assert "gh pr merge" in " ".join(sessions[0]["argv"])  # the real per-phase denylist


def test_a_spec_naming_the_added_tests_does_not_reveal_the_removed_one(world, capsys):
    [row] = world.tasks("T-1")
    row["spec"] = ("# T-1: add calc\n\n## Notes\nSee `test_double` and test_triple.\n\n"
                   "## Acceptance criteria\n"
                   "- [ ] calc works (test: tests/test_1.py::test_double)\n")
    world.manifest.write_text(json.dumps(row) + "\n")
    world.calibrate(capsys)
    faulty = next(e for e in world.ledger() if e["kind"] == "faulty")
    [name] = next(iter(faulty["fault"]["removed_tests"].values()))

    sessions = world.sessions()
    assert len(sessions) == 2
    assert sessions[0]["spec"] == sessions[1]["spec"]
    for e in world.ledger():
        home = Path(e["record"]["home"])
        spec = store.spec_path(home, "T-1").read_text()
        assert name not in spec and "(test:" not in spec
        assert "- [ ] calc works" in spec
        for f in home.rglob("*"):
            if f.is_file() and ".git" not in f.parts:
                assert name.encode() not in f.read_bytes(), f


def test_the_clean_control_keeps_the_commit_and_the_faulty_case_loses_a_hunk(world, capsys):
    world.tasks("T-1")
    world.calibrate(capsys)
    homes = {e["kind"]: Path(e["record"]["home"]) for e in world.ledger()}

    clean = (store.worktree_path(homes["clean"], "T-1") / "calc.py").read_text()
    faulty = (store.worktree_path(homes["faulty"], "T-1") / "calc.py").read_text()

    assert clean == RIGHT and faulty != RIGHT
    assert _out(store.worktree_path(homes["faulty"], "T-1"), "status", "--porcelain") == ""


# --- the report ------------------------------------------------------------------------

def test_always_passing_sessions_catch_nothing(world, capsys):
    world.tasks("T-1", "T-2")
    world.does(PASS)

    stats = world.calibrate(capsys)["models"]["default"]

    assert stats["catch"]["k"] == 0 and stats["catch"]["n"] == 2 and stats["catch"]["rate"] == 0
    assert stats["false_alarm"]["k"] == 0 and stats["false_alarm"]["n"] == 2
    assert len(stats["catch"]["wilson95"]) == 2


def test_always_failing_sessions_raise_every_false_alarm(world, capsys):
    world.tasks("T-1", "T-2")
    world.does(FAIL)

    stats = world.calibrate(capsys)["models"]["default"]

    assert stats["false_alarm"]["rate"] == 1 and stats["catch"]["rate"] == 1
    assert stats["false_alarm"]["wilson95"][1] == 1.0
    verdicts = world.ledger()[0]["record"]["verdicts"]
    assert verdicts == [{"ac": 1, "verdict": "fail", "evidence": "checked the diff"}]


def test_an_episode_without_a_verdict_is_undecided_not_a_pass(world, capsys):
    world.tasks("T-1")
    world.does({})

    stats = world.calibrate(capsys, "--max-steps", "2")["models"]["default"]

    assert stats["undecided"] == {"faulty": 1, "clean": 1}
    assert stats["catch"]["n"] == 0 and stats["false_alarm"]["n"] == 0
    assert {e["outcome"] for e in world.ledger()} == {"undecided"}


def test_a_catch_is_a_fail_on_the_faulty_case_only(world, capsys):
    world.tasks("T-1")
    world.does(FAIL, PASS)  # the faulty case runs first

    stats = world.calibrate(capsys)["models"]["default"]

    assert (stats["catch"]["k"], stats["false_alarm"]["k"]) == (1, 0)


def test_the_model_reaches_the_session_and_models_are_reported_apart(world, capsys):
    world.tasks("T-1")

    world.calibrate(capsys, "--model", "opus")
    report = world.calibrate(capsys, "--model", "haiku")

    models = [s["argv"][s["argv"].index("--model") + 1] for s in world.sessions()]
    assert models == ["opus", "opus", "haiku", "haiku"]
    assert sorted(report["models"]) == ["haiku", "opus"]
    assert report["models"]["opus"]["catch"]["n"] == 1


# --- resume and rate limits ------------------------------------------------------------

def test_a_rerun_resumes_without_repeating_recorded_episodes(world, capsys):
    world.tasks("T-1", "T-2")
    world.calibrate(capsys, rollouts="2")
    assert len(world.sessions()) == 2

    report = world.calibrate(capsys, rollouts="4")

    assert len(world.sessions()) == 4
    assert report["stopped_by"] == "complete"
    assert len({(e["task"], e["kind"]) for e in world.ledger()}) == 4
    world.calibrate(capsys, rollouts="4")
    assert len(world.sessions()) == 4


def test_a_rate_limited_episode_stops_the_run_and_is_not_scored(world, capsys):
    world.tasks("T-1", "T-2")
    world.does({"rate_limited": True})

    out = world.calibrate(capsys, ok=False)

    report = json.loads(out.out)
    assert report["stopped_by"] == "rate-limit"
    assert report["interrupted"] == 1
    assert report["models"] == {}
    assert len(world.sessions()) == 1
    world.does(PASS)  # the next run retries the interrupted case
    assert world.calibrate(capsys)["models"]["default"]["catch"]["n"] == 2


# --- isolation -------------------------------------------------------------------------

def test_a_run_leaves_the_live_home_and_source_repo_alone(world, capsys):
    world.tasks("T-1")

    def snapshot():
        return (_out(world.repo, "branch", "-a"), _out(world.repo, "worktree", "list"),
                _out(world.repo, "status", "--porcelain"), _out(world.repo, "rev-parse", "HEAD"),
                (world.repo / QA_SKILL).read_bytes(),
                sorted(str(p.relative_to(world.home)) for p in world.home.rglob("*")))

    before = snapshot()
    world.calibrate(capsys)
    assert snapshot() == before
