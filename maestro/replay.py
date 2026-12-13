"""Build a self-contained maestro home holding one ticket as it stood at an event seq."""
from __future__ import annotations

import json
import os
import re
import shutil
import subprocess
from datetime import date, datetime, time
from pathlib import Path

from . import events as E
from . import ops
from . import repos
from . import snapshot as snap_mod
from . import store
from .config import Config, config_path
from .dispatcher import parse_spec_overrides

_GIT_TIMEOUT = 600
_SHA_RE = re.compile(r"[0-9a-f]{7,64}")
_BARE_KEY_RE = re.compile(r"[A-Za-z0-9_-]+")
_HEAD_EVENTS = (E.AC_QA_VERDICT, E.CI_OBSERVED)

# Config tables and keys that lead from a replay to a human or a real service.
_DROPPED_TABLES = ("alarm", "notify", "scheduled", "tracker", "vcs", "fetcher", "repos")
_DROPPED_KEY_PREFIXES = ("slack_", "post_qa_skill")
_DROPPED_REPO_KEYS = ("slug", "gh_account", "token_env")


def build(cfg: Config, key: str, at_seq: int, out: str | os.PathLike) -> dict:
    """Write to *out* a home holding *key* as it stood at *at_seq*, reading *cfg*'s home only.

    Raises `store.MaestroError`, leaving *out* as it was, when the state cannot be rebuilt.
    """
    store.validate_key(key)
    out = Path(out).expanduser().resolve()
    check_out(cfg.home, out)

    lines, events = _log_prefix(cfg.home, key, at_seq)
    spec = ops.spec_text_from(events, at_seq)
    if spec is None:
        raise store.MaestroError(
            f"{key}: cannot replay seq {at_seq}: no spec text recorded (a SpecObserved event "
            "with spec_text) at or before it")
    snap = snap_mod.fold(key, events)
    name = parse_spec_overrides(spec).get("repo") or snap.repo
    binding = repos.binding_named(cfg, name)
    if binding.mode == "local" or not binding.path:
        raise store.MaestroError(f"{key}: cannot replay: repo {binding.name!r} is not a git repo")
    source = Path(binding.path).expanduser().resolve()
    checkout, base, base_branches = _commits(key, at_seq, events, source, binding.base_branch)

    existed = out.exists()
    try:
        out.mkdir(parents=True, exist_ok=True)
        branch = f"{binding.branch_prefix}{key}"
        build_repo(out, key, source, checkout, base, base_branches, branch,
                    push_branch=snap.pr_number is not None)
        _write_home(cfg, out, key, lines, spec, name)
    except BaseException:
        discard(out, keep_dir=existed)
        raise
    return {"home": str(out), "key": key, "at_seq": at_seq, "commit": checkout,
            "base_sha": base, "worktree": str(store.worktree_path(out, key)),
            "repo_path": str(out / "repo")}


def check_out(home: Path, out: Path) -> None:
    home = home.resolve()
    if out == home or home in out.parents or _same_dir_as_an_ancestor(out, home):
        raise store.MaestroError(f"--out {out} is inside the source home {home}")
    if out.exists() and (not out.is_dir() or any(out.iterdir())):
        raise store.MaestroError(f"--out {out} must be empty or absent")


def _same_dir_as_an_ancestor(path: Path, home: Path) -> bool:
    """Catches a differently-cased spelling of *home* on a case-insensitive filesystem."""
    return any(p.exists() and home.exists() and os.path.samefile(p, home)
               for p in (path, *path.parents))


def _log_prefix(home: Path, key: str, at_seq: int) -> tuple[list[bytes], list[dict]]:
    """The raw log lines with seq <= *at_seq*, and their parsed events, in seq order.

    Reads the compaction archive first and keeps the first line per seq, like `event_log.read`.
    No lock is taken: a lock file would be a write to the source home.
    """
    paths = [store.events_archive_path(home, key), store.events_path(home, key)]
    if not any(p.exists() for p in paths):
        paths = [store.archived_events_archive_path(home, key),
                 store.archived_events_path(home, key)]
    by_seq: dict[int, tuple[bytes, dict]] = {}
    for path in paths:
        if not path.exists():
            continue
        for line in path.read_bytes().split(b"\n"):
            try:
                ev = json.loads(line)
            except ValueError:
                continue
            seq = ev.get("seq") if isinstance(ev, dict) else None
            if isinstance(seq, int) and seq <= at_seq:
                by_seq.setdefault(seq, (line, ev))
    if not by_seq:
        raise store.MaestroError(f"{key}: no events at or before seq {at_seq} in {home}")
    ordered = [by_seq[s] for s in sorted(by_seq)]
    return [line for line, _ in ordered], [ev for _, ev in ordered]


def _commits(key: str, at_seq: int, events: list[dict], source: Path,
             base_branch: str) -> tuple[str, str, list[str]]:
    """``(commit to check out, base commit, origin branches that start at the base)``."""
    recorded = [e["payload"] for e in events if e.get("type") == E.WORKTREE_BASE_RECORDED]
    if not recorded:
        raise store.MaestroError(
            f"{key}: cannot replay seq {at_seq}: no base commit recorded (a WorktreeBaseRecorded "
            "event) at or before it")
    base = _resolve(source, recorded[-1].get("base_sha"))
    if base is None:
        raise store.MaestroError(
            f"{key}: cannot replay seq {at_seq}: recorded base commit "
            f"{recorded[-1].get('base_sha')!r} does not resolve in {source}")
    heads = [e["payload"]["head_sha"] for e in events
             if e.get("type") in _HEAD_EVENTS and e["payload"].get("head_sha")]
    checkout = (_resolve(source, heads[-1]) if heads else None) or base
    # A rewritten branch can leave the recorded base off the head's history.
    merge_base = _git(source, "merge-base", base, checkout, check=False).stdout.strip()
    branches = [base_branch]
    ref = str(recorded[-1].get("base_ref") or "").removeprefix("origin/")
    if ref and ref != base_branch:
        branches.append(ref)
    return checkout, merge_base or checkout, branches


def _resolve(repo: Path, sha) -> str | None:
    if not isinstance(sha, str) or not _SHA_RE.fullmatch(sha):
        return None
    proc = _git(repo, "rev-parse", "--verify", "--quiet", f"{sha}^{{commit}}", check=False)
    return proc.stdout.strip() if proc.returncode == 0 else None


def build_repo(out: Path, key: str, source: Path, checkout: str, base: str,
                base_branches: list[str], branch: str, *, push_branch: bool) -> None:
    """An origin, a clone of it and *key*'s worktree, holding only *checkout*'s history.

    Objects are fetched by sha into an empty repo: a clone of *source* would copy every ref.
    """
    origin, repo, wt = out / "origin.git", out / "repo", store.worktree_path(out, key)
    _git(out, "init", "-q", "--bare", "-b", base_branches[0], str(origin))
    _git(origin, "fetch", "-q", "--no-tags", "--no-write-fetch-head",
         "--upload-pack=git -c uploadpack.allowAnySHA1InWant=true upload-pack",
         str(source), checkout)
    for name in base_branches:
        _git(origin, "update-ref", f"refs/heads/{name}", base)
    if push_branch:
        _git(origin, "update-ref", f"refs/heads/{branch}", checkout)
    # A local-path clone copies every object, so *checkout* comes along even with no ref on it.
    _git(out, "clone", "-q", str(origin), str(repo))
    for setting, value in (("user.name", "maestro replay"), ("user.email", "replay@localhost")):
        _git(repo, "config", setting, value)
    wt.parent.mkdir(parents=True, exist_ok=True)
    _git(repo, "worktree", "add", "-q", "-b", branch, str(wt), checkout)
    ops.mark_worktree_complete(wt)


def _git(cwd: Path, *args: str, check: bool = True) -> subprocess.CompletedProcess:
    # No hooks, and no inherited GIT_DIR and friends pointing git at another repo.
    env = {k: v for k, v in os.environ.items() if not k.startswith("GIT_")}
    try:
        proc = subprocess.run(["git", "-C", str(cwd), "-c", f"core.hooksPath={os.devnull}", *args],
                              capture_output=True, text=True, timeout=_GIT_TIMEOUT, env=env)
    except (OSError, subprocess.TimeoutExpired) as exc:
        raise store.MaestroError(f"git {' '.join(args)} in {cwd} did not complete: {exc}") from exc
    if check and proc.returncode != 0:
        raise store.MaestroError(f"git {' '.join(args)} in {cwd} failed: {proc.stderr.strip()}")
    return proc


def _write_home(cfg: Config, out: Path, key: str, lines: list[bytes], spec: str,
                repo_name: str | None) -> None:
    write_home_config(cfg, out, repo_name)
    store.events_path(out, key).write_bytes(b"".join(line + b"\n" for line in lines))
    store.atomic_write(store.spec_path(out, key), spec)
    snap_mod.rebuild(out, key)


def write_home_config(cfg: Config, out: Path, repo_name: str | None) -> None:
    """The directories and config.toml of a home at *out* that reaches no real service."""
    for name in ("events", "inbox", "tickets", "derived/snapshots", "derived/cursors",
                 "derived/claims", "derived/context", "derived/locate", "agent-logs"):
        (out / name).mkdir(parents=True, exist_ok=True)
    store.atomic_write(config_path(out), _toml(_replay_config(cfg, out, repo_name)))


def _replay_config(cfg: Config, out: Path, repo_name: str | None) -> dict:
    """The source config.toml with the clone as its only repo and no route to a real service."""
    data = {k: v for k, v in cfg.raw.items() if k not in _DROPPED_TABLES}
    maestro = {k: v for k, v in data.get("maestro", {}).items()
               if not k.startswith(_DROPPED_KEY_PREFIXES) and k != "backup_dir"}
    clone = str(out / "repo")
    maestro.update(repo_path=clone, backup_interval=0, reconcile_strict_mcp=True,
                   reconcile_web_tools=False)
    if "reconcile_allowed_tools" in maestro:
        maestro["reconcile_allowed_tools"] = _without_gh(maestro["reconcile_allowed_tools"])
    data["maestro"] = maestro
    providers = dict(data.get("providers", {}))
    providers.update(tracker="none", vcs="none", fetcher="none")
    data["providers"] = providers

    # The ticket's own table, else the default one `repos.implicit_default` would pick.
    tables = cfg.raw.get("repos", {})
    name = repo_name if repo_name in cfg.repos else next(
        (n for n, t in cfg.repos.items() if t.get("default")), None)
    if name is not None:
        table = {k: v for k, v in tables[name].items()
                 if k not in _DROPPED_REPO_KEYS and not k.startswith(_DROPPED_KEY_PREFIXES)}
        table.update(path=clone, stack_tool="git")
        if "reconcile_allowed_tools" in table:
            table["reconcile_allowed_tools"] = _without_gh(table["reconcile_allowed_tools"])
        data["repos"] = {name: table}
    return data


def _without_gh(tools):
    if not isinstance(tools, list):
        return tools
    return [t for t in tools if not str(t).startswith("Bash(gh")]


def _toml(data: dict) -> str:
    """*data*, as `tomllib` returns it, written back as TOML (the stdlib has no writer)."""
    return "".join(f"{_toml_key(k)} = {_toml_value(v)}\n" for k, v in data.items())


def _toml_key(key: str) -> str:
    return key if _BARE_KEY_RE.fullmatch(key) else json.dumps(key)


def _toml_value(value) -> str:
    """One TOML value on one line: nested tables are written inline."""
    if isinstance(value, bool):
        return "true" if value else "false"
    if isinstance(value, (int, float)):
        return repr(value)
    if isinstance(value, str):
        # JSON string escapes are TOML's, except that TOML also forbids a raw DEL.
        return json.dumps(value, ensure_ascii=False).replace("\x7f", "\\u007f")
    if isinstance(value, (datetime, date, time)):
        return value.isoformat()
    if isinstance(value, list):
        return "[" + ", ".join(_toml_value(v) for v in value) + "]"
    return "{" + ", ".join(f"{_toml_key(k)} = {_toml_value(v)}" for k, v in value.items()) + "}"


def discard(out: Path, *, keep_dir: bool) -> None:
    """Remove a partial build; *out* was empty or absent before it."""
    if not keep_dir:
        shutil.rmtree(out, ignore_errors=True)
        return
    for child in out.iterdir():
        if child.is_dir() and not child.is_symlink():
            shutil.rmtree(child, ignore_errors=True)
        else:
            child.unlink()
