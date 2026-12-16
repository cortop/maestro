"""`lint_command`: `open-pr` and `handoff` refuse until it passes. git is real over a bare origin;
`gh` is the stubbed external boundary."""
from __future__ import annotations

import json
import os
import stat
import sys
from pathlib import Path

import pytest

from maestro import cli, config as config_mod, event_log, pr_flow, repos as repos_mod, snapshot as snap_mod

from conftest import git, make_origin_and_repo, seed_ticket
from test_open_pr_verb import GH_STUB, gout, _commit

KEY = "T-1"
BRANCH = f"maestro/{KEY}"
ROOT = Path(__file__).resolve().parent.parent


def _setup(home, tmp_path, monkeypatch, lint):
    origin, wt = make_origin_and_repo(home / "worktrees", name=KEY)
    seed_ticket(home, KEY, "lint", phase="implementing")
    git("checkout", "-q", "-b", BRANCH, cwd=wt)
    bindir, state = tmp_path / "bin", tmp_path / "ghstate"
    bindir.mkdir()
    state.mkdir()
    gh = bindir / "gh"
    gh.write_text(GH_STUB.format(py=sys.executable, d=state))
    gh.chmod(gh.stat().st_mode | stat.S_IXUSR)
    monkeypatch.setenv("PATH", f"{bindir}:{os.environ['PATH']}")
    body = "[maestro]\n" + (f"lint_command = {json.dumps(lint)}\n" if lint is not None else "")
    (home / "config.toml").write_text(body, encoding="utf-8")
    return origin, wt


def _types(home):
    return [e["type"] for e in event_log.read(home, KEY)]


def _remote_branches(origin):
    return gout("branch", "--list", cwd=origin)


@pytest.fixture
def failing(home, tmp_path, monkeypatch):
    return _setup(home, tmp_path, monkeypatch, "echo LINT-BOOM; exit 1")


def test_open_pr_refused_single(home, failing, capsys):
    origin, wt = failing
    assert cli.main(["--home", str(home), "open-pr", KEY, "--title", "t", "--body", "b"]) != 0
    assert "LINT-BOOM" in capsys.readouterr().err
    assert "maestro/T-1" not in _remote_branches(origin)
    assert "PrOpened" not in _types(home)


def test_open_pr_refused_stack(home, failing, capsys):
    origin, wt = failing
    c1 = _commit(wt, "a.txt")
    _commit(wt, "b.txt")
    stack = [{"title": "a", "body": "a", "sha": c1}, {"title": "b", "body": "b"}]
    assert cli.main(["--home", str(home), "open-pr", KEY, "--stack", json.dumps(stack)]) != 0
    assert "LINT-BOOM" in capsys.readouterr().err
    assert "maestro/T-1" not in _remote_branches(origin)
    assert "PrOpened" not in _types(home)


def _handoff_ready(home):
    seed_ticket(home, "T-9", "h", phase="ready", pr=7)
    event_log.append(home, "T-9", "PhaseChanged", {"phase": "implementing", "reason": "worktree ready"}, actor="r")
    snap_mod.rebuild(home, "T-9")


def test_handoff_refused_then_passes(home, tmp_path, monkeypatch, capsys):
    _setup(home, tmp_path, monkeypatch, "echo LINT-BOOM; exit 1")
    _handoff_ready(home)
    make_origin_and_repo(home / "worktrees", name="T-9")
    before = len(event_log.read(home, "T-9"))
    assert cli.main(["--home", str(home), "handoff", "T-9"]) != 0
    assert "LINT-BOOM" in capsys.readouterr().err
    assert len(event_log.read(home, "T-9")) == before
    (home / "config.toml").write_text('[maestro]\nlint_command = "true"\n', encoding="utf-8")
    assert cli.main(["--home", str(home), "handoff", "T-9"]) == 0
    assert snap_mod.load(home, "T-9").phase == "qa"


def test_passing_open_pr_works(home, tmp_path, monkeypatch, capsys):
    origin, _ = _setup(home, tmp_path, monkeypatch, "true")
    assert cli.main(["--home", str(home), "open-pr", KEY, "--title", "t", "--body", "b"]) == 0
    assert "PrOpened" in _types(home)


def test_unset_runs_no_subprocess(home, tmp_path, monkeypatch, capsys):
    _setup(home, tmp_path, monkeypatch, None)
    calls = []
    real = pr_flow.subprocess.run
    monkeypatch.setattr(pr_flow.subprocess, "run",
                        lambda *a, **k: calls.append(k.get("shell")) or real(*a, **k))
    assert cli.main(["--home", str(home), "open-pr", KEY, "--title", "t", "--body", "b"]) == 0
    assert True not in calls


def test_repo_override_and_inherit(home):
    (home / "config.toml").write_text(
        '[maestro]\nlint_command = "board"\n[repos.a]\npath = "/x"\nlint_command = "own"\n'
        '[repos.b]\npath = "/y"\n', encoding="utf-8")
    cfg = config_mod.load(home)
    assert repos_mod.binding_named(cfg, "a").lint_command == "own"
    assert repos_mod.binding_named(cfg, "b").lint_command == "board"


def test_missing_tool_names_prime(home, tmp_path, monkeypatch, capsys):
    origin, _ = _setup(home, tmp_path, monkeypatch, ".venv/bin/nonexistent-ruff check .")
    assert cli.main(["--home", str(home), "open-pr", KEY, "--title", "t", "--body", "b"]) != 0
    err = capsys.readouterr().err
    assert "missing" in err and "prime" in err and "lint_command failed" not in err
    assert "PrOpened" not in _types(home)


def test_timeout_has_own_message(home, tmp_path, monkeypatch, capsys):
    _setup(home, tmp_path, monkeypatch, "sleep 5")
    monkeypatch.setattr(pr_flow, "_LINT_TIMEOUT", 0.2)
    assert cli.main(["--home", str(home), "open-pr", KEY, "--title", "t", "--body", "b"]) != 0
    err = capsys.readouterr().err
    assert "timed out" in err and "missing" not in err


def test_brief_env_and_round_files():
    rounds = ROOT / "maestro" / "_implementing_rounds"
    pushing = [p for p in rounds.glob("*.md") if "git -C <WT> push" in p.read_text()]
    assert {p.stem for p in pushing} == {"base-drift", "ci-fix", "conflict", "qa-fix", "review-feedback"}
    for p in pushing:
        assert "lint_command" in p.read_text(), p.name


def test_brief_exposes_lint_command(home, tmp_path, monkeypatch, capsys):
    _setup(home, tmp_path, monkeypatch, "ruff check .")
    assert cli.main(["--home", str(home), "env", "--key", KEY]) == 0
    assert json.loads(capsys.readouterr().out)["lint_command"] == "ruff check ."
