"""T-315: base-branch CI watch. Every flow drives a real `dispatch(...)` sweep over a temp
home; only the external GitHub boundary (`FakeVCS`, and `_run` for the `gh` adapter) is faked."""
import io
import json
from contextlib import redirect_stdout

import pytest

from maestro import base_ci, cli, dispatcher as disp, event_log, implementing_brief
from maestro import providers, snapshot as snap_mod, store
from maestro.providers import cli as gh_cli
from maestro.sessions import DryRunSessions
from maestro.statemachine import Phase
from conftest import seed_phase

BASE_LOG = ("test\tpytest\t2026-12-01T00:00:00Z FAILED tests/test_a.py::test_one - boom\n"
            "test\tpytest\t2026-12-01T00:00:00Z FAILED tests/test_b.py::test_two - boom\n"
            "test\tpytest\t2026-12-01T00:00:01Z ==== 2 failed, 90 passed in 3.1s ====\n")
LINT_LOG = "lint\truff\t2026-12-01T00:00:00Z E501 line too long\n"


def pytest_log(*ids):
    lines = [f"test\tpytest\t2026-12-01T00:00:00Z FAILED {i} - boom" for i in ids]
    lines.append(f"test\tpytest\t2026-12-01T00:00:01Z ==== {len(ids)} failed, 9 passed in 1s ====")
    return "\n".join(lines) + "\n"


class FakeVCS:
    def __init__(self):
        self.base = {"state": "unknown", "head_sha": None, "run_id": None, "url": None}
        self.base_calls = 0
        self.base_error = None
        self.pr = {"state": "OPEN", "mergeable": "MERGEABLE", "head_sha": "pr1",
                   "ci_state": "failing", "failing_checks": ["pytest (3.11)"],
                   "failing_run_ids": ["pr-run"], "draft": True}
        self.logs = {}
        self.rerun_ok = False

    def set_base(self, state, sha, run_id=None):
        self.base = {"state": state, "head_sha": sha, "run_id": run_id or f"run-{sha}",
                     "url": f"https://github.com/x/y/actions/runs/{run_id or 'run-' + sha}"}

    def branch_ci(self, branch, repo=None, env=None):
        self.base_calls += 1
        if self.base_error:
            raise self.base_error
        return dict(self.base)

    def pr_for_branch(self, branch, repo=None, env=None):
        return None

    def pr_status(self, pr_number, repo=None, env=None):
        return dict(self.pr)

    def review_feedback(self, pr_number, repo=None, env=None):
        return []

    def pr_ready(self, pr_number, repo=None, env=None):
        return {"ok": False, "error": "unknown"}

    def failed_log_tail(self, run_id, max_bytes=2048, repo=None, env=None):
        return self.logs.get(run_id, "")

    def rerun_failed(self, pr_number, head_sha, repo=None, env=None):
        return {"ok": True, "run_ids": ["pr-run"]} if self.rerun_ok else {"ok": False}


def _setup(cfg, monkeypatch, fake, *, watch=True, **knobs):
    cfg.providers["vcs"] = "github_cli"
    cfg.provider_config = {"vcs": {"github_cli": {"sync_interval": 0, "repos": ["x/y"]}}}
    cfg.base_ci_watch = watch
    for k, v in knobs.items():
        setattr(cfg, k, v)
    monkeypatch.setattr(providers, "get_vcs", lambda c: fake)


def _seed_pr(cfg, key="T-1", phase=Phase.AWAITING_CI):
    store.atomic_write(store.spec_path(cfg.home, key),
                       f"# {key}\n\n## Acceptance criteria\n- [ ] ok\n")
    event_log.append(cfg.home, key, "TicketCreated",
                     {"title": key, "spec_hash": disp.spec_hash_on_disk(cfg.home, key)}, actor="d")
    event_log.append(cfg.home, key, "PrOpened",
                     {"number": 7, "url": "https://github.com/x/y/pull/7", "draft": True}, actor="r")
    event_log.append(cfg.home, key, "PhaseChanged", {"phase": phase.value}, actor="r")
    return snap_mod.rebuild(cfg.home, key)


def _phase(cfg, key="T-1"):
    return snap_mod.load(cfg.home, key).phase


def _fix_tickets(cfg):
    return [k for k in disp.list_keys(cfg.home)
            if "Fix red CI" in store.spec_path(cfg.home, k).read_text()]


# --- AC1: alarm -------------------------------------------------------------

def test_red_base_alarms_once_per_episode_within_cooldown(cfg, monkeypatch, tmp_path):
    log = tmp_path / "alarm.log"
    fake = FakeVCS()
    fake.set_base("failing", "deadbeef")
    fake.logs["run-deadbeef"] = BASE_LOG
    _setup(cfg, monkeypatch, fake,
           notify_command=f'printf "%s|%s|%s\\n" "$KEY" "$PHASE" "$QUESTION" >> {log}')

    disp.dispatch(cfg, DryRunSessions(), now=1_000_000)
    lines = [l for l in log.read_text().splitlines() if "alarm:base-ci" in l]
    assert len(lines) == 1 and "default" in lines[0] and "deadbeef" in lines[0]

    disp.dispatch(cfg, DryRunSessions(), now=1_000_100)  # same episode, inside the cooldown
    assert len([l for l in log.read_text().splitlines() if "alarm:base-ci" in l]) == 1

    fake.set_base("passing", "cafe0001")
    disp.dispatch(cfg, DryRunSessions(), now=1_000_200)  # green clears the episode
    fake.set_base("failing", "badc0ffee", "run-2")
    disp.dispatch(cfg, DryRunSessions(), now=1_000_300)  # a new episode fires again
    assert len([l for l in log.read_text().splitlines() if "alarm:base-ci" in l]) == 2


# --- AC2: one ticket per episode ---------------------------------------------

def test_one_episode_mints_one_fix_ticket(cfg, monkeypatch):
    fake = FakeVCS()
    fake.set_base("failing", "aaa111")
    fake.logs["run-aaa111"] = BASE_LOG
    _setup(cfg, monkeypatch, fake)

    disp.dispatch(cfg, DryRunSessions(), now=1000)
    disp.dispatch(cfg, DryRunSessions(), now=1100)  # drains the inbox
    tickets = _fix_tickets(cfg)
    assert len(tickets) == 1
    spec = store.spec_path(cfg.home, tickets[0]).read_text()
    assert "tests/test_a.py::test_one" in spec and "tests/test_b.py::test_two" in spec
    assert "aaa111" in spec and "https://github.com/x/y/actions/runs/run-aaa111" in spec
    acs = spec.split("## Acceptance criteria")[1]
    assert acs.count("- [ ]") >= 1

    fake.set_base("failing", "bbb222")  # a new failing commit while still red
    fake.logs["run-bbb222"] = BASE_LOG
    disp.dispatch(cfg, DryRunSessions(), now=1200)
    disp.dispatch(cfg, DryRunSessions(), now=1300)
    assert _fix_tickets(cfg) == tickets

    fake.set_base("passing", "ccc333")
    disp.dispatch(cfg, DryRunSessions(), now=1400)
    fake.set_base("failing", "ddd444")
    fake.logs["run-ddd444"] = BASE_LOG
    disp.dispatch(cfg, DryRunSessions(), now=1500)
    disp.dispatch(cfg, DryRunSessions(), now=1600)
    assert len(_fix_tickets(cfg)) == 2


# --- AC3 / AC4: the excuse ---------------------------------------------------

@pytest.mark.parametrize("auto_rerun", [False, True])
def test_pr_failing_only_base_failing_tests_stays_in_awaiting_ci(
        cfg, monkeypatch, auto_rerun, capsys):
    fake = FakeVCS()
    fake.set_base("failing", "aaa111")
    fake.logs["run-aaa111"] = BASE_LOG
    fake.logs["pr-run"] = pytest_log("tests/test_a.py::test_one")
    fake.rerun_ok = auto_rerun
    _setup(cfg, monkeypatch, fake, ci_auto_rerun=auto_rerun, ci_rerun_grace=10)
    _seed_pr(cfg)

    disp.dispatch(cfg, DryRunSessions(), now=1000)
    if auto_rerun:  # the one rerun is requested first; the verdict comes after the grace window
        assert _phase(cfg) == "awaiting-ci"
        disp.dispatch(cfg, DryRunSessions(), now=2000)
    assert _phase(cfg) == "awaiting-ci"
    assert not [e for e in event_log.read(cfg.home, "T-1")
                if e["type"] == "PhaseChanged" and e["payload"]["phase"] == "implementing"]

    disp.dispatch(cfg, DryRunSessions(), now=2100)
    capsys.readouterr()
    assert cli.main(["--home", str(cfg.home), "why", "T-1"]) == 0
    why = capsys.readouterr().out
    assert "excused" in why and "tests/test_a.py::test_one" in why


@pytest.mark.parametrize("pr_log", [
    pytest_log("tests/test_a.py::test_one", "tests/test_new.py::test_mine"),  # one id not on base
    LINT_LOG,                                                                   # no test ids
    "",                                                                         # unreadable
])
def test_pr_with_a_new_failure_or_no_ids_routes_to_implementing(cfg, monkeypatch, pr_log):
    fake = FakeVCS()
    fake.set_base("failing", "aaa111")
    fake.logs["run-aaa111"] = BASE_LOG
    fake.logs["pr-run"] = pr_log
    _setup(cfg, monkeypatch, fake)
    _seed_pr(cfg)

    disp.dispatch(cfg, DryRunSessions(), now=1000)
    assert _phase(cfg) == "implementing"


def test_truncated_or_inconsistent_logs_yield_no_ids():
    assert base_ci.failing_test_ids(BASE_LOG) == {"tests/test_a.py::test_one",
                                                  "tests/test_b.py::test_two"}
    assert base_ci.failing_test_ids(BASE_LOG, max_bytes=len(BASE_LOG)) == frozenset()
    cut = BASE_LOG.replace("FAILED tests/test_b.py::test_two - boom\n", "")
    assert base_ci.failing_test_ids(cut) == frozenset()  # summary says 2 failed, one id left
    assert base_ci.failing_test_ids(LINT_LOG) == frozenset()


# --- AC5: release as a base-drift round --------------------------------------

def test_excused_pr_routes_to_base_drift_once_base_is_green_at_a_newer_commit(cfg, monkeypatch):
    fake = FakeVCS()
    fake.set_base("failing", "aaa111")
    fake.logs["run-aaa111"] = BASE_LOG
    fake.logs["pr-run"] = pytest_log("tests/test_a.py::test_one")
    _setup(cfg, monkeypatch, fake)
    _seed_pr(cfg)
    disp.dispatch(cfg, DryRunSessions(), now=1000)
    assert _phase(cfg) == "awaiting-ci"

    fake.set_base("passing", "aaa111", "rerun")  # same commit green: not newer, still held
    disp.dispatch(cfg, DryRunSessions(), now=1100)
    assert _phase(cfg) == "awaiting-ci"

    fake.set_base("passing", "bbb222")
    disp.dispatch(cfg, DryRunSessions(), now=1200)
    assert _phase(cfg) == "implementing"
    assert implementing_brief.current_round(cfg.home, "T-1")[0] == "base-drift"
    assert "T-1" not in base_ci.load(cfg.home)["excused"]


def test_in_review_pr_failing_only_base_failing_tests_is_not_excused(cfg, monkeypatch):
    fake = FakeVCS()
    fake.set_base("failing", "aaa111")
    fake.logs["run-aaa111"] = BASE_LOG
    fake.logs["pr-run"] = pytest_log("tests/test_a.py::test_one")
    _setup(cfg, monkeypatch, fake)
    _seed_pr(cfg, phase=Phase.IN_REVIEW)

    disp.dispatch(cfg, DryRunSessions(), now=1000)
    assert _phase(cfg) == "implementing"
    assert "T-1" not in base_ci.load(cfg.home)["excused"]


# --- AC6: knob off, failing gh -----------------------------------------------

def test_knob_off_makes_no_base_ci_call(cfg, monkeypatch):
    fake = FakeVCS()
    fake.set_base("failing", "aaa111")
    _setup(cfg, monkeypatch, fake, watch=False)
    _seed_pr(cfg)
    fake.logs["pr-run"] = pytest_log("tests/test_a.py::test_one")

    disp.dispatch(cfg, DryRunSessions(), now=1000)
    assert fake.base_calls == 0
    assert not base_ci.state_path(cfg.home).exists()
    assert _phase(cfg) == "implementing"  # no excuse without the knob


def test_failing_gh_is_a_hook_error_and_the_sweep_still_spawns(cfg, monkeypatch):
    fake = FakeVCS()
    fake.base_error = RuntimeError("gh exploded")
    _setup(cfg, monkeypatch, fake)
    seed_phase(cfg.home, "T-9", Phase.IMPLEMENTING)

    report = disp.dispatch(cfg, DryRunSessions(), now=1000)
    assert "gh exploded" in report.hook_errors["sync_base_ci"]
    assert report.spawned == ["T-9"]


def test_hanging_gh_is_unknown_and_the_sweep_still_spawns(cfg, monkeypatch):
    adapter = gh_cli.GitHubCliVCS({"repos": ["x/y"]})
    calls = []

    def hang(cmd, **kwargs):
        calls.append(cmd)
        raise gh_cli.subprocess.TimeoutExpired(cmd, kwargs["timeout"])

    class HangingVCS(FakeVCS):
        def branch_ci(self, branch, repo=None, env=None):
            # Patch only around the adapter call: `subprocess` is shared with the sweep.
            with monkeypatch.context() as m:
                m.setattr(gh_cli.subprocess, "run", hang)
                return adapter.branch_ci(branch, repo=repo, env=env)

    _setup(cfg, monkeypatch, HangingVCS())
    seed_phase(cfg.home, "T-9", Phase.IMPLEMENTING)

    report = disp.dispatch(cfg, DryRunSessions(), now=1000)
    assert [c[:3] for c in calls] == [["gh", "run", "list"]]
    assert "sync_base_ci" not in report.hook_errors
    assert base_ci.load(cfg.home)["repos"]["default"].get("state") is None
    assert report.spawned == ["T-9"]


def test_unknown_base_state_changes_nothing(cfg, monkeypatch):
    fake = FakeVCS()  # branch_ci reports unknown: pending, cancelled or unreadable
    _setup(cfg, monkeypatch, fake)
    _seed_pr(cfg)
    fake.logs["pr-run"] = pytest_log("tests/test_a.py::test_one")

    report = disp.dispatch(cfg, DryRunSessions(), now=1000)
    assert "sync_base_ci" not in report.hook_errors
    assert base_ci.red_reasons(cfg.home) == {}
    assert _fix_tickets(cfg) == []


# --- the `gh` adapter, over its subprocess boundary --------------------------

def _gh(monkeypatch, runs, rc=0):
    monkeypatch.setattr(gh_cli, "_run", lambda cmd, timeout=60, env=None: (rc, json.dumps(runs), ""))
    return gh_cli.GitHubCliVCS({"repos": ["x/y"]})


def _run_row(status, conclusion, sha, rid):
    return {"databaseId": rid, "headSha": sha, "status": status, "conclusion": conclusion,
            "url": f"https://github.com/x/y/actions/runs/{rid}", "event": "push"}


def test_branch_ci_reads_the_latest_completed_run(monkeypatch):
    vcs = _gh(monkeypatch, [_run_row("in_progress", "", "new", 3),
                            _run_row("completed", "failure", "old", 2),
                            _run_row("completed", "success", "older", 1)])
    assert vcs.branch_ci("main") == {"state": "failing", "head_sha": "old", "run_id": "2",
                                     "url": "https://github.com/x/y/actions/runs/2"}
    assert _gh(monkeypatch, [_run_row("completed", "success", "s", 5)]).branch_ci("main")["state"] == "passing"


@pytest.mark.parametrize("runs,rc", [
    ([_run_row("completed", "cancelled", "s", 5)], 0),
    ([_run_row("queued", "", "s", 5)], 0),
    ([], 0),
    ([_run_row("completed", "success", "s", 5)], 1),
])
def test_branch_ci_is_unknown_unless_a_run_completed_cleanly(monkeypatch, runs, rc):
    assert _gh(monkeypatch, runs, rc).branch_ci("main")["state"] == "unknown"


def test_pr_status_names_the_failing_run_ids(monkeypatch):
    rollup = {"headRefOid": "h", "state": "OPEN", "mergeable": "MERGEABLE", "isDraft": False,
              "statusCheckRollup": [{"name": "pytest", "conclusion": "FAILURE",
                                     "detailsUrl": "https://github.com/x/y/actions/runs/77/job/1"}]}
    monkeypatch.setattr(gh_cli, "_run", lambda cmd, timeout=60, env=None: (0, json.dumps(rollup), ""))
    status = gh_cli.GitHubCliVCS({"repos": ["x/y"]}).pr_status(7)
    assert status["failing_run_ids"] == ["77"] and status["ci_state"] == "failing"
