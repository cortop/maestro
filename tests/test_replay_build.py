"""T-307: `maestro replay` rebuilds a ticket at a seq in a fresh home. Real CLI, real git."""
from __future__ import annotations

import subprocess
import tomllib
from pathlib import Path

import pytest

from maestro import config, event_log, events as E, ops, snapshot as snap_mod, store
from maestro.cli import main as cli_main
from maestro.statemachine import Phase

from conftest import git, make_origin_and_repo, seed_ticket

KEY = "T-1"


def _rev(ref, cwd):
    return subprocess.run(["git", "-C", str(cwd), "rev-parse", ref], capture_output=True,
                          text=True, check=True).stdout.strip()


def _commit(repo, name):
    (repo / name).write_text(name)
    git("add", "-A", cwd=repo)
    git("commit", "-q", "-m", name, cwd=repo)
    return _rev("HEAD", repo)


def _tree(root: Path) -> dict:
    return {str(p.relative_to(root)): p.read_bytes() if p.is_file() else None
            for p in sorted(root.rglob("*"))}


def _observe(home):
    assert cli_main(["--home", str(home), "observe-spec", KEY]) == 0


class World:
    """A source home whose ticket has a base commit, a head, and a later merged solution."""

    def __init__(self, tmp_path):
        self.home = tmp_path / "source-home"
        self.out = tmp_path / "replay"
        _, self.repo = make_origin_and_repo(tmp_path, name="target")
        self.home.mkdir()
        (self.home / "config.toml").write_text(f"""
[maestro]
repo_path = "{self.repo}"
slack_channel = "C1"
slack_user_id = "U1"
post_qa_skill = "/ping-channel"
backup_dir = "{tmp_path / 'backups'}"
reconcile_allowed_tools = ["Bash(gh pr view:*)", "Bash(make:*)"]

[notify]
notify_command = "page-the-human"
webhook_urls = ["https://example.invalid/hook"]

[providers]
tracker = "linear"
vcs = "github_cli"

[tracker.linear]
team = "X"

[vcs.github_cli]
repos = ["acme/real"]

[repos.app]
path = "{self.repo}"
slug = "acme/real"
gh_account = "someone"
token_env = "REAL_TOKEN"
test_command = "true"
default = true

[repos.other]
path = "{self.repo}"
slug = "acme/other"
""", encoding="utf-8")
        self.base = _rev("HEAD", self.repo)
        git("checkout", "-q", "-b", "maestro/T-1", cwd=self.repo)
        self.head = _commit(self.repo, "work.txt")
        self.solution = _commit(self.repo, "solution.txt")
        git("push", "-q", "origin", "maestro/T-1", cwd=self.repo)
        git("checkout", "-q", "main", cwd=self.repo)
        git("merge", "-q", "--no-ff", "-m", "merge", "maestro/T-1", cwd=self.repo)
        git("push", "-q", "origin", "main", cwd=self.repo)

        seed_ticket(self.home, KEY, "a ticket")
        self.before_spec = self.seq()
        _observe(self.home)
        self.spec_v1 = store.spec_path(self.home, KEY).read_text(encoding="utf-8")
        self.before_base = self.seq()
        self.append(E.WORKTREE_BASE_RECORDED,
                    {"base_sha": self.base, "base_ref": "origin/main", "branch": "maestro/T-1"})
        self.append(E.PHASE_CHANGED, {"phase": Phase.IMPLEMENTING.value})
        self.at_base = self.seq()
        self.append(E.AC_QA_VERDICT, {"ac_hash": "h", "ac_index": 1, "ac_text": "ok",
                                      "verdict": "pass", "evidence": "e", "head_sha": self.head})
        self.at_unpushed_head = self.seq()
        self.append(E.PR_OPENED, {"number": 7, "url": "https://github.com/acme/real/pull/7",
                                  "draft": True})
        self.append(E.CI_OBSERVED, {"state": "passing", "failing_checks": [],
                                    "head_sha": self.head})
        self.at_head = self.seq()
        self.append(E.AC_QA_VERDICT, {"ac_hash": "h", "ac_index": 1, "ac_text": "ok",
                                      "verdict": "pass", "evidence": "e",
                                      "head_sha": self.solution})
        store.spec_path(self.home, KEY).write_text(self.spec_v1 + "\nedited é later\n",
                                                   encoding="utf-8")
        _observe(self.home)

    def append(self, type_, payload):
        event_log.append(self.home, KEY, type_, payload, actor="t")

    def seq(self):
        return event_log.last_seq(self.home, KEY)

    def replay(self, seq, out=None, key=KEY):
        return cli_main(["--home", str(self.home), "replay", key, "--at-seq", str(seq),
                         "--out", str(out or self.out)])

    def log_lines(self, seq):
        lines = store.events_path(self.home, KEY).read_bytes().splitlines(keepends=True)
        return b"".join(lines[:seq])

    @property
    def worktree(self):
        return store.worktree_path(self.out, KEY)


@pytest.fixture
def world(tmp_path):
    return World(tmp_path)


def test_log_prefix_and_spec_in_force(world):
    assert world.replay(world.at_head) == 0

    assert store.events_path(world.out, KEY).read_bytes() == world.log_lines(world.at_head)
    assert store.spec_path(world.out, KEY).read_text(encoding="utf-8") == world.spec_v1


def test_log_prefix_spans_the_archive_and_archived_tickets(world, tmp_path):
    expected = world.log_lines(world.at_head)
    cfg = config.load(str(world.home))
    snap_mod.rebuild(world.home, KEY)
    ops.compact(cfg, KEY)
    world.append(E.NOTE, {"text": "after compaction"})
    assert world.replay(world.at_head) == 0
    assert store.events_path(world.out, KEY).read_bytes() == expected

    world.append(E.PHASE_CHANGED, {"phase": Phase.DONE.value})
    snap_mod.rebuild(world.home, KEY)
    assert ops.archive_done(cfg) == [KEY]
    assert world.replay(world.at_head, out=tmp_path / "replay-done") == 0
    assert store.events_path(tmp_path / "replay-done", KEY).read_bytes() == expected


@pytest.mark.parametrize("point", ["at_base", "at_head"])
def test_fold_matches_the_source_prefix(world, point):
    seq = getattr(world, point)
    prefix = [e for e in event_log.read(world.home, KEY) if e["seq"] <= seq]

    assert world.replay(seq) == 0

    expected = snap_mod.fold(KEY, prefix).to_dict()
    assert snap_mod.fold(KEY, event_log.read(world.out, KEY)).to_dict() == expected
    assert store.read_json(store.snapshot_path(world.out, KEY)) == expected


def test_checkout_is_the_latest_head_else_the_base(world, tmp_path):
    assert world.replay(world.at_head) == 0
    assert _rev("HEAD", world.worktree) == world.head
    assert _rev("maestro/T-1", world.worktree) == world.head

    assert world.replay(world.at_base, out=tmp_path / "b") == 0
    assert _rev("HEAD", store.worktree_path(tmp_path / "b", KEY)) == world.base


def test_unresolvable_head_falls_back_to_the_base(world):
    world.append(E.CI_OBSERVED, {"state": "passing", "failing_checks": [], "head_sha": "a" * 40})

    assert world.replay(world.seq()) == 0

    assert _rev("HEAD", world.worktree) == world.base


@pytest.mark.parametrize("point", ["at_base", "at_unpushed_head", "at_head"])
def test_repo_holds_only_ancestors_of_the_checkout(world, point):
    assert world.replay(getattr(world, point)) == 0

    checkout = _rev("HEAD", world.worktree)
    ancestors = set(subprocess.run(["git", "-C", str(world.repo), "rev-list", checkout],
                                   capture_output=True, text=True, check=True).stdout.split())
    origin = Path(subprocess.run(["git", "-C", str(world.worktree), "remote", "get-url", "origin"],
                                 capture_output=True, text=True, check=True).stdout.strip())
    assert world.out.resolve() in origin.resolve().parents
    for repo in (origin, world.out / "repo"):
        objects = subprocess.run(
            ["git", "-C", str(repo), "cat-file", "--batch-all-objects",
             "--batch-check=%(objecttype) %(objectname)"],
            capture_output=True, text=True, check=True).stdout.split("\n")
        commits = {line.split()[1] for line in objects if line.startswith("commit ")}
        assert commits == ancestors
        assert world.solution not in commits
    assert _rev("origin/main", world.worktree) == world.base


def test_worktree_ensure_keeps_the_built_worktree(world):
    assert world.replay(world.at_head) == 0

    assert cli_main(["--home", str(world.out), "worktree", "ensure", KEY]) == 0

    assert _rev("HEAD", world.worktree) == world.head


def test_config_reaches_no_real_service(world):
    assert world.replay(world.at_head) == 0

    text = (world.out / "config.toml").read_text(encoding="utf-8")
    for gone in ("page-the-human", "example.invalid", "slack_", "linear", "acme/", "someone",
                 "REAL_TOKEN", "ping-channel", "Bash(gh", "backups", str(world.repo) + '"'):
        assert gone not in text
    data = tomllib.loads(text)
    clone = str(world.out.resolve() / "repo")
    assert data["maestro"]["repo_path"] == clone
    assert data["maestro"]["reconcile_allowed_tools"] == ["Bash(make:*)"]
    assert list(data["repos"]) == ["app"]
    assert data["repos"]["app"]["path"] == clone
    assert data["repos"]["app"]["test_command"] == "true"
    cfg = config.load(str(world.out))
    assert (cfg.notify_command, cfg.webhook_urls, cfg.slack_channel) == (None, [], None)
    assert cfg.providers["tracker"] == cfg.providers["vcs"] == "none"


def test_config_values_survive_rewriting(world):
    path = world.home / "config.toml"
    path.write_text(path.read_text(encoding="utf-8") + """
[runner.pi]
base_url = "http://localhost:1"
headers = { "x-a b" = "quote \\" slash \\\\ é \\u007f\\n" }
models = { "glm.1" = { context_window = 5, reasoning = true, cost = { input = 0.5 } } }
""", encoding="utf-8")

    assert world.replay(world.at_head) == 0

    built = tomllib.loads((world.out / "config.toml").read_text(encoding="utf-8"))
    assert built["runner"] == tomllib.loads(path.read_text(encoding="utf-8"))["runner"]


@pytest.mark.parametrize("point, message", [
    ("before_spec", "no spec text recorded"),
    ("before_base", "no base commit recorded"),
])
def test_refuses_a_seq_missing_a_piece(world, capsys, point, message):
    assert world.replay(getattr(world, point)) != 0

    assert message in capsys.readouterr().err
    assert not world.out.exists()


def test_refuses_a_base_that_does_not_resolve(world, capsys):
    world.append(E.WORKTREE_BASE_RECORDED, {"base_sha": "b" * 40, "base_ref": "origin/main"})

    assert world.replay(world.seq()) != 0

    assert "does not resolve" in capsys.readouterr().err
    assert not world.out.exists()


def test_refuses_an_unknown_ticket_or_seq(world, capsys):
    assert world.replay(world.at_head, key="T-404") != 0
    assert world.replay(0) != 0

    assert "no events" in capsys.readouterr().err
    assert not world.out.exists()


def test_refuses_a_non_empty_out(world, capsys):
    world.out.mkdir()
    (world.out / "keep").write_text("mine")

    assert world.replay(world.at_head) != 0

    assert "must be empty or absent" in capsys.readouterr().err
    assert _tree(world.out) == {"keep": b"mine"}


@pytest.mark.parametrize("inside", [".", "replay", "tickets/x/y"])
def test_refuses_out_inside_the_source_home(world, capsys, inside):
    before = _tree(world.home)

    assert world.replay(world.at_head, out=world.home / inside) != 0

    assert "inside the source home" in capsys.readouterr().err
    assert _tree(world.home) == before


def test_failed_build_leaves_nothing(world):
    cfg_path = world.home / "config.toml"
    cfg_path.write_text(cfg_path.read_text(encoding="utf-8").replace(
        'test_command = "true"', 'test_command = "true"\nbranch_prefix = "bad..ref/"'),
        encoding="utf-8")
    world.out.mkdir()

    assert world.replay(world.at_head) != 0

    assert _tree(world.out) == {}


def test_source_home_is_untouched(world):
    before = _tree(world.home)

    assert world.replay(world.at_head) == 0

    assert _tree(world.home) == before
