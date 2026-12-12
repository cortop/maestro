"""`maestro rl tasks build`: a manifest of verifiable tasks from merged ticket commits."""
from __future__ import annotations

import json
from pathlib import Path

import maestro
from maestro import cli, event_log, store
from maestro.config import load
from maestro.ops import observe_spec
from maestro.rl import tasks

from conftest import git, make_origin_and_repo


def _commit(repo: Path, subject: str, files: dict[str, str]) -> str:
    for rel, body in files.items():
        path = repo / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(body)
    git("add", "-A", cwd=repo)
    git("commit", "-q", "-m", subject, cwd=repo)
    git("push", "-q", "origin", "main", cwd=repo)
    return _out(repo, "rev-parse", "HEAD")


def _out(repo: Path, *args: str) -> str:
    import subprocess
    return subprocess.run(["git", "-C", str(repo), *args], check=True,
                          capture_output=True, text=True).stdout.strip()


def _spec(home: Path, key: str, text: str | None = None) -> None:
    store.atomic_write(store.spec_path(home, key), text or f"# {key}: current\n")


def _test_file(module: str, expected: int) -> str:
    return f"from {module} import value\n\n\ndef test_value():\n    assert value() == {expected}\n"


def _src(value: int) -> str:
    return f"def value():\n    return {value}\n"


def _build(home: Path, repo: Path, out: Path, capsys, *extra: str) -> tuple[list[dict], dict]:
    capsys.readouterr()
    assert cli.main(["--home", str(home), "rl", "tasks", "build", "--repo", str(repo),
                     "--out", str(out), *extra]) == 0
    summary = json.loads(capsys.readouterr().out)
    return [json.loads(line) for line in out.read_text().splitlines()], summary


def test_one_row_per_ticket_commit_that_adds_a_test_file(home, tmp_path, capsys):
    _, repo = make_origin_and_repo(tmp_path)
    for n in range(1, 5):
        _spec(home, f"T-{n}")
    first = _commit(repo, "T-1: add a", {"a.py": _src(1), "tests/test_a.py": _test_file("a", 1),
                                        "tests/conftest.py": "X = 1\n"})
    _commit(repo, "T-2: source only", {"b.py": _src(2)})
    _commit(repo, "T-3: helper only", {"tests/helpers.py": "Y = 1\n"})
    _commit(repo, "T-4: edits an existing test", {"tests/test_a.py": _test_file("a", 1) + "\n# more\n"})
    _commit(repo, "open-pr: not a ticket", {"tests/test_c.py": _test_file("a", 1)})

    rows, summary = _build(home, repo, tmp_path / "m.jsonl", capsys)

    assert [r["key"] for r in rows] == ["T-1"]
    assert rows[0]["commit"] == first
    assert rows[0]["parent"] == _out(repo, "rev-parse", f"{first}^")
    assert rows[0]["tests"] == ["tests/test_a.py"]
    assert rows[0]["spec"] == "# T-1: current\n"
    assert rows[0]["spec_source"] == "spec.md"
    assert summary["tasks"] == 1


def test_language_of_the_repo_binding_decides_test_files(home, tmp_path, capsys):
    _, repo = make_origin_and_repo(tmp_path)
    (home / "config.toml").write_text(f'[repos.gorepo]\npath = "{repo}"\nlanguage = "go"\n')
    _spec(home, "T-1")
    _commit(repo, "T-1: go", {"pkg/w_test.go": "func TestW(t *testing.T) {}\n",
                              "tests/test_a.py": "def test_a():\n    pass\n"})

    rows, _ = _build(home, repo, tmp_path / "m.jsonl", capsys)

    assert rows[0]["tests"] == ["pkg/w_test.go"]


def test_recorded_spec_text_preferred_else_flagged_else_skipped(home, tmp_path, capsys):
    _, repo = make_origin_and_repo(tmp_path)
    for n in (1, 2, 3, 4):
        _commit(repo, f"T-{n}: x", {f"tests/test_{n}.py": "def test_x():\n    pass\n"})
    cfg = load(str(home))
    _spec(home, "T-1", "# T-1: first\n")
    observe_spec(cfg, "T-1")
    _spec(home, "T-1", "# T-1: final\n")
    observe_spec(cfg, "T-1")
    _spec(home, "T-1", "# T-1: edited after the work\n")
    _spec(home, "T-2", "# T-2: only the file\n")
    # T-4 is archived: its log and spec live in the `_archive` locations.
    _spec(home, "T-4", "# T-4: archived\n")
    observe_spec(cfg, "T-4")
    for src, dst in ((store.events_path(home, "T-4"), store.archived_events_path(home, "T-4")),
                     (store.spec_path(home, "T-4"), store.archived_spec_path(home, "T-4"))):
        dst.parent.mkdir(parents=True, exist_ok=True)
        src.replace(dst)
    assert event_log.read(home, "T-4") == []

    rows, summary = _build(home, repo, tmp_path / "m.jsonl", capsys)

    got = {r["key"]: (r["spec"], r["spec_source"], r["spec_flagged"]) for r in rows}
    assert got == {
        "T-1": ("# T-1: final\n", "recorded", False),
        "T-2": ("# T-2: only the file\n", "spec.md", True),
        "T-4": ("# T-4: archived\n", "recorded", False),
    }
    assert summary["skipped_no_spec"] == 1
    assert summary["flagged_spec"] == 1


def test_validate_marks_fail_to_pass_rows_and_explains_invalid_ones(home, tmp_path, capsys):
    _, repo = make_origin_and_repo(tmp_path)
    for n in (1, 2, 3):
        _spec(home, f"T-{n}")
    _commit(repo, "T-1: good", {"a.py": _src(1), "tests/test_a.py": _test_file("a", 1)})
    _commit(repo, "T-2: tests already pass", {"tests/test_again.py": _test_file("a", 1)})
    _commit(repo, "T-3: tests fail", {"c.py": _src(3), "tests/test_c.py": _test_file("c", 99)})

    rows, summary = _build(home, repo, tmp_path / "m.jsonl", capsys, "--validate")

    by_key = {r["key"]: r for r in rows}
    assert by_key["T-1"]["valid"] is True
    assert "invalid_reason" not in by_key["T-1"]
    assert by_key["T-2"]["valid"] is False
    assert "already pass at the parent" in by_key["T-2"]["invalid_reason"]
    assert by_key["T-3"]["valid"] is False
    assert "fail at the commit" in by_key["T-3"]["invalid_reason"]
    assert (summary["valid"], summary["invalid"]) == (1, 2)


def test_validation_runs_the_worktree_code_not_the_editable_install(home, tmp_path, capsys):
    """A package shadowing maestro itself, which is installed editable from a checkout."""
    _, repo = make_origin_and_repo(tmp_path)
    _spec(home, "T-1")
    test = ("from pathlib import Path\n\nimport maestro\n\n\n"
            "def test_own_code():\n"
            "    assert Path(maestro.__file__).parents[1] == Path.cwd()\n"
            "    assert maestro.MARK == 'commit'\n")
    _commit(repo, "T-1: mark", {"maestro/__init__.py": "MARK = 'commit'\n", "tests/test_mark.py": test})
    # The checked-out tree differs from the commit, so only that commit's source passes.
    _commit(repo, "later", {"maestro/__init__.py": "MARK = 'later'\n"})
    assert not hasattr(maestro, "MARK")

    rows, _ = _build(home, repo, tmp_path / "m.jsonl", capsys, "--validate")

    assert rows[0]["valid"] is True, rows[0].get("invalid_reason")


def test_split_depends_on_the_key_alone(home, tmp_path, capsys):
    _, repo = make_origin_and_repo(tmp_path)
    keys = [f"T-{n}" for n in range(1, 13)]
    for n, key in enumerate(keys):
        _spec(home, key)
    for key in keys[:6]:
        _commit(repo, f"{key}: x", {f"tests/test_{key[2:]}.py": "def test_x():\n    pass\n"})
    before, _ = _build(home, repo, tmp_path / "a.jsonl", capsys)
    for key in keys[6:]:
        _commit(repo, f"{key}: x", {f"tests/test_{key[2:]}.py": "def test_x():\n    pass\n"})
    after, _ = _build(home, repo, tmp_path / "b.jsonl", capsys)

    assert after[:len(before)] == before
    assert {r["key"]: r["split"] for r in after} == {k: tasks.split_for(k) for k in keys}
    share = sum(tasks.split_for(f"T-{n}") == "heldout" for n in range(1000)) / 1000
    assert 0.15 < share < 0.25


def test_runs_are_byte_identical_and_leave_the_repo_alone(home, tmp_path, capsys):
    _, repo = make_origin_and_repo(tmp_path)
    _spec(home, "T-1")
    _spec(home, "T-2")
    _commit(repo, "T-1: good", {"a.py": _src(1), "tests/test_a.py": _test_file("a", 1)})
    _commit(repo, "T-2: bad", {"tests/test_b.py": _test_file("missing", 1)})
    (repo / "dirty.txt").write_text("uncommitted\n")

    def state():
        return (_out(repo, "for-each-ref"), _out(repo, "rev-parse", "HEAD"),
                _out(repo, "worktree", "list", "--porcelain"),
                _out(repo, "status", "--porcelain", "--untracked-files=all", "--ignored"))

    before = state()
    _build(home, repo, tmp_path / "a.jsonl", capsys, "--validate")
    _build(home, repo, tmp_path / "b.jsonl", capsys, "--validate")

    assert (tmp_path / "a.jsonl").read_bytes() == (tmp_path / "b.jsonl").read_bytes()
    assert state() == before
