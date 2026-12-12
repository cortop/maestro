"""T-304: the event log records the commit a ticket's branch was created from. Real CLI, real
git over a bare origin."""
from __future__ import annotations

import subprocess
import time

import pytest

from maestro import dispatcher as disp
from maestro import event_log, events as E, snapshot as snap_mod, store
from maestro.cli import main as cli_main
from maestro.sessions import DryRunSessions
from maestro.statemachine import Phase

from conftest import git, make_origin_and_repo, seed_phase


def _rev(ref, cwd):
    return subprocess.run(["git", "rev-parse", ref], cwd=cwd, capture_output=True, text=True,
                          check=True).stdout.strip()


@pytest.fixture
def repo(home, tmp_path):
    _, repo = make_origin_and_repo(tmp_path, name="target")
    (home / "config.toml").write_text(f'[maestro]\nrepo_path = "{repo}"\n', encoding="utf-8")
    return repo


def _ensure(home, key):
    assert cli_main(["--home", str(home), "worktree", "ensure", key]) == 0


def _base_events(home, key):
    return [e for e in event_log.read(home, key) if e["type"] == E.WORKTREE_BASE_RECORDED]


def _commit(repo, name):
    (repo / name).write_text(name)
    git("add", "-A", cwd=repo)
    git("commit", "-q", "-m", name, cwd=repo)


def test_create_records_base_once(home, repo):
    seed_phase(home, "T-1", Phase.READY)
    # The remote moves past the local checkout: the base is what was fetched, not local HEAD.
    stale = _rev("HEAD", repo)
    _commit(repo, "ahead.txt")
    git("push", "-q", "origin", "main", cwd=repo)
    git("reset", "-q", "--hard", stale, cwd=repo)

    _ensure(home, "T-1")

    (ev,) = _base_events(home, "T-1")
    assert ev["payload"] == {"base_sha": _rev("origin/main", repo), "base_ref": "origin/main",
                             "branch": "maestro/T-1"}
    assert ev["payload"]["base_sha"] != stale


def test_adopting_records_nothing_more(home, repo):
    seed_phase(home, "T-1", Phase.IMPLEMENTING)
    _ensure(home, "T-1")
    wt = store.worktree_path(home, "T-1")
    _commit(wt, "work.txt")

    _ensure(home, "T-1")  # existing worktree
    git("worktree", "remove", "--force", str(wt), cwd=repo)
    _ensure(home, "T-1")  # surviving branch, adopted into a new directory

    assert (wt / "work.txt").exists()
    assert len(_base_events(home, "T-1")) == 1


def test_recreating_from_the_same_base_is_deduped(home, repo):
    """A replayed create (branch still empty, worktree and branch gone) records once."""
    seed_phase(home, "T-1", Phase.READY)
    _ensure(home, "T-1")
    git("worktree", "remove", "--force", str(store.worktree_path(home, "T-1")), cwd=repo)
    git("branch", "-D", "maestro/T-1", cwd=repo)

    _ensure(home, "T-1")

    assert len(_base_events(home, "T-1")) == 1


def test_stacked_ticket_records_dependency_tip(home, repo):
    git("checkout", "-q", "-b", "maestro/T-1", cwd=repo)
    _commit(repo, "dep.txt")
    git("push", "-q", "-u", "origin", "maestro/T-1", cwd=repo)
    tip = _rev("HEAD", repo)
    git("checkout", "-q", "main", cwd=repo)
    seed_phase(home, "T-1", Phase.IMPLEMENTING)
    seed_phase(home, "T-2", Phase.READY)
    store.atomic_write(store.spec_path(home, "T-2"),
                       "# T-2\ndependsOn: [T-1]\n\n## Acceptance criteria\n- [ ] ok\n")
    assert cli_main(["--home", str(home), "stack", "T-2"]) == 0

    _ensure(home, "T-2")

    (ev,) = _base_events(home, "T-2")
    assert ev["payload"] == {"base_sha": tip, "base_ref": "origin/maestro/T-1",
                             "branch": "maestro/T-2"}
    assert tip != _rev("origin/main", repo)


def test_ready_fast_path_records_base_as_dispatcher(home, cfg, repo):
    cfg.repo_path = str(repo)
    cfg.ready_fast_path = "on"
    store.atomic_write(store.spec_path(home, "T-1"),
                       "# T-1\n\n## Acceptance criteria\n- [ ] ok\n")
    event_log.append(home, "T-1", E.TICKET_CREATED,
                     {"title": "T-1", "spec_hash": disp.spec_hash_on_disk(home, "T-1")},
                     actor="d")
    seed_phase(home, "T-1", Phase.READY)

    disp.dispatch(cfg, DryRunSessions(), now=time.time())

    (ev,) = _base_events(home, "T-1")
    assert ev["actor"] == "dispatcher"
    assert ev["payload"]["base_sha"] == _rev("origin/main", repo)


def test_event_is_registered_and_folds_cleanly(home, repo):
    assert E.WORKTREE_BASE_RECORDED in snap_mod._UNFOLDED
    seed_phase(home, "T-1", Phase.READY)
    _ensure(home, "T-1")

    snap = snap_mod.rebuild(home, "T-1")

    assert snap.fold_warnings == []
    assert snap.observed_seq == _base_events(home, "T-1")[0]["seq"]
