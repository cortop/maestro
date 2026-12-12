"""Mine a repo's merged ticket commits into a JSONL manifest of tasks."""
from __future__ import annotations

import hashlib
import json
import subprocess
import sys
from dataclasses import dataclass
from pathlib import Path

from .. import event_log
from .. import ops
from .. import repos
from .. import store
from .. import testlang
from ..config import Config
from . import validate as validate_mod

_GIT_TIMEOUT = 120
HELDOUT_BUCKETS = 1
SPLIT_BUCKETS = 5


@dataclass(frozen=True)
class TaskCommit:
    key: str
    commit: str
    parent: str
    test_paths: tuple[str, ...]
    #: test names per added path, in `test_paths` order.
    test_names: tuple[tuple[str, ...], ...]


def split_for(key: str) -> str:
    """``"train"`` or ``"heldout"``, a pure function of *key* (about 80 / 20)."""
    bucket = int(hashlib.sha256(key.encode("utf-8")).hexdigest(), 16) % SPLIT_BUCKETS
    return "heldout" if bucket < HELDOUT_BUCKETS else "train"


def _git(repo: Path, *args: str) -> str:
    proc = subprocess.run(["git", "-C", str(repo), *args], capture_output=True, timeout=_GIT_TIMEOUT)
    if proc.returncode != 0:
        raise store.MaestroError(
            f"git {' '.join(args)} failed in {repo}: {proc.stderr.decode('utf-8', 'replace').strip()}")
    return proc.stdout.decode("utf-8", "replace")


def _ref_exists(repo: Path, ref: str) -> bool:
    return subprocess.run(["git", "-C", str(repo), "rev-parse", "--verify", "--quiet", f"{ref}^{{commit}}"],
                          capture_output=True, timeout=_GIT_TIMEOUT).returncode == 0


def _default_ref(repo: Path, base: str | None) -> str:
    """The ref holding merged history: the remote-tracking default branch when there is one."""
    if base is None:
        head = subprocess.run(["git", "-C", str(repo), "symbolic-ref", "--quiet", "--short",
                               "refs/remotes/origin/HEAD"],
                              capture_output=True, text=True, timeout=_GIT_TIMEOUT).stdout.strip()
        base = head.removeprefix("origin/") or "main"
    for ref in (f"refs/remotes/origin/{base}", f"refs/heads/{base}"):
        if _ref_exists(repo, ref):
            return ref
    raise store.MaestroError(f"{repo}: no default branch {base!r} (neither origin/{base} nor {base})")


def _added_names(repo: Path, commit: str, path: str, profile: testlang.LanguageProfile) -> tuple[str, ...]:
    """The test names declared in *path* as of *commit*; empty for a helper or `conftest.py`."""
    names = []
    for line in _git(repo, "show", f"{commit}:{path}").splitlines():
        m = profile.added_re.match("+" + line)
        if m:
            names.append(m.group(1))
    return tuple(sorted(set(names)))


def task_commits(repo: Path, ref: str, profile: testlang.LanguageProfile) -> list[TaskCommit]:
    """Ticket commits on *ref*'s first-parent history that add a test file, oldest first."""
    log = _git(repo, "log", "--first-parent", "--reverse", "--format=%H%x1f%P%x1f%s", ref)
    found = []
    for line in log.split("\n"):
        if not line:
            continue
        commit, parents, subject = line.split("\x1f", 2)
        key = store.subject_key(subject)
        if key is None or not parents:
            continue
        parent = parents.split()[0]
        added = _git(repo, "diff-tree", "-r", "-z", "-M", "--name-only", "--diff-filter=A",
                     parent, commit, "--", *profile.test_file_globs)
        paths, names = [], []
        for path in sorted(p for p in added.split("\0") if p):
            found_names = _added_names(repo, commit, path, profile)
            if found_names:
                paths.append(path)
                names.append(found_names)
        if paths:
            found.append(TaskCommit(key, commit, parent, tuple(paths), tuple(names)))
    return found


def spec_for(home: Path, key: str) -> tuple[str, str] | None:
    """``(text, source)`` for *key*, or None when the home has no spec for it.

    ``source`` is ``"recorded"`` (the latest `SpecObserved` text) or ``"spec.md"``, the
    current file, which may have been edited after the work was done. Archived
    tickets are read from their ``_archive`` locations.
    """
    events = (store.read_jsonl(store.archived_events_archive_path(home, key))
              + store.read_jsonl(store.archived_events_path(home, key))
              + event_log.read(home, key))
    text = ops.spec_text_from(events, sys.maxsize)
    if text is not None:
        return text, "recorded"
    for path in (store.spec_path(home, key), store.archived_spec_path(home, key)):
        if path.exists():
            return path.read_bytes().decode("utf-8"), "spec.md"
    return None


def build(cfg: Config, repo_arg: str, out: str, *, validate: bool = False) -> dict:
    """Write the manifest for the repo at *repo_arg* to *out* and return a summary.

    Reads the repo only; validation works in temporary worktrees that are removed again.
    """
    repo = Path(repo_arg).expanduser().resolve()
    _git(repo, "rev-parse", "--git-dir")
    binding = repos.binding_for_path(cfg, repo)
    language = binding.language if binding else cfg.language
    try:
        profile = testlang.resolve_strict(language, repo_root=repo)
    except (testlang.UnsupportedLanguage, testlang.MismatchedLanguage) as exc:
        raise store.MaestroError(str(exc)) from exc
    ref = _default_ref(repo, binding.base_branch if binding else None)
    runner = validate_mod.Runner.for_repo(cfg, repo, binding, profile) if validate else None

    lines, skipped = [], 0
    counts = {"train": 0, "heldout": 0}
    flagged = valid = invalid = 0
    for task in task_commits(repo, ref, profile):
        spec = spec_for(cfg.home, task.key)
        if spec is None:
            skipped += 1
            continue
        text, source = spec
        row = {"key": task.key, "commit": task.commit, "parent": task.parent,
               "tests": list(task.test_paths), "spec": text, "spec_source": source,
               "spec_flagged": source != "recorded", "split": split_for(task.key)}
        if runner:
            reason = runner.check(task)
            row["valid"] = reason is None
            if reason is not None:
                row["invalid_reason"] = reason
            valid += reason is None
            invalid += reason is not None
        flagged += row["spec_flagged"]
        counts[row["split"]] += 1
        lines.append(json.dumps(row, sort_keys=True) + "\n")

    store.atomic_write(Path(out).expanduser(), "".join(lines))
    summary = {"out": out, "ref": ref, "tasks": len(lines), "skipped_no_spec": skipped,
               "flagged_spec": flagged, **counts}
    if validate:
        summary.update(valid=valid, invalid=invalid)
    return summary
