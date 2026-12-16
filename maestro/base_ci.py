"""Base-branch CI watch: poll each opted-in repo's base branch, file one fix ticket per red episode, and excuse PRs whose failing tests already fail there.

State lives in ``derived/.base_ci.json`` (disposable, like every other ``derived/.*`` file):
``repos[<binding name>]`` holds the last poll, the latest completed run's verdict and the
failing test ids parsed from its log; ``excused[<KEY>]`` names each PR held in ``awaiting-ci``
because every failing test id of its run also fails on base. Only a completed run counts: a
pending, cancelled or unreadable result is ``unknown`` and changes nothing.

The dispatcher calls ``sync`` as a hook through ``dispatcher._run_hook`` (throttled by the VCS
``sync_interval``); ``dispatcher._observe_ci`` calls ``excuse_reason`` before it routes a
failing PR to ``implementing``; ``alarm.check`` reads ``red_reasons``. A repo with
``base_ci_watch`` off never reaches the provider.
"""
from __future__ import annotations

import re
from pathlib import Path

from . import events as E, event_log, inbox, snapshot as snap_mod, store
from .config import Config
from .statemachine import Phase

# Budget for a failed-log read used to parse test ids. Far above ``failed_log_tail``'s 2 KB
# default: pytest prints its FAILED short-summary lines at the END of the log, and a few dozen
# failures overflow 2 KB, silently dropping ids.
LOG_BYTES = 256 * 1024

_FAILED_RE = re.compile(r"\b(?:FAILED|ERROR)\s+(\S+::\S+)")
_SUMMARY_RE = re.compile(r"(\d+)\s+(?:failed|errors?)\b")


def state_path(home: Path) -> Path:
    return home / "derived" / ".base_ci.json"


def load(home: Path) -> dict:
    state = store.read_json(state_path(home), {}) or {}
    if not isinstance(state, dict):
        state = {}
    state.setdefault("repos", {})
    state.setdefault("excused", {})
    return state


def failing_test_ids(log: str, *, max_bytes: int = LOG_BYTES) -> frozenset[str]:
    """The pytest test ids a failed-job log names, or an EMPTY set when the log cannot be
    trusted to list them all: no ``FAILED``/``ERROR`` ids (a lint failure), a log that fills
    *max_bytes* (truncated), or fewer ids than a summary line's failed+error count."""
    if not log or len(log.encode("utf-8", errors="replace")) >= max_bytes:
        return frozenset()
    ids = frozenset(_FAILED_RE.findall(log))
    if not ids:
        return frozenset()
    expected = 0
    for line in log.splitlines():
        counts = _SUMMARY_RE.findall(line)
        if counts and " in " in line:
            expected = max(expected, sum(int(c) for c in counts))
    return ids if len(ids) >= expected else frozenset()


def _watched(cfg: Config) -> list:
    """Bindings with ``base_ci_watch`` on: every ``[repos.*]`` table, or the implicit default."""
    from . import repos as repos_mod
    if cfg.repos:
        bindings = [repos_mod.binding_named(cfg, name) for name in cfg.repos]
    else:
        bindings = [repos_mod.implicit_default(cfg)]
    return [b for b in bindings if b.base_ci_watch]


def _fix_ticket_args(binding, entry: dict, cfg: Config) -> dict:
    ids = entry.get("failing_ids") or []
    tests = "\n".join(f"- `{i}`" for i in ids) if ids else "- (no test ids could be parsed; see the run log)"
    where = binding.slug or binding.name
    base = binding.base_branch
    intent = (f"CI on `{where}@{base}` is red. Find the cause and fix it.\n\n"
              f"First red commit: `{entry.get('red_sha')}`\n"
              f"Run: {entry.get('url') or '(unknown)'}\n\n"
              f"Failing tests:\n{tests}")
    args = {
        "intent": intent,
        "kind": "implementation",
        "priority": 1,
        "dedup": f"base-ci:{binding.name}:{entry.get('red_sha')}",
        "acs": [f"CI on `{base}` is green again, with the failing tests listed in the intent "
                "passing (or fixed or removed with the reason stated in the PR)",
                "The root cause is named in the PR description"],
    }
    if binding.name in cfg.repos:
        args["repo"] = binding.name
    return args


def _observe(cfg: Config, binding, entry: dict, vcs, env: dict | None, now: float) -> None:
    res = vcs.branch_ci(binding.base_branch, repo=binding.slug, env=env) or {}
    state = res.get("state")
    if state not in ("passing", "failing"):
        return  # pending, cancelled or unreadable: changes nothing
    sha = res.get("head_sha")
    if state == "failing":
        if entry.get("state") != "failing":  # a new red episode
            entry.update(state="failing", red_sha=sha, red_at=now, ticketed=False,
                         url=res.get("url"))
            entry.pop("failing_ids", None)
        if entry.get("head_sha") != sha or "failing_ids" not in entry:
            log = vcs.failed_log_tail(res["run_id"], max_bytes=LOG_BYTES, repo=binding.slug,
                                      env=env) if res.get("run_id") else ""
            entry["failing_ids"] = sorted(failing_test_ids(log))
        entry.update(head_sha=sha, run_id=res.get("run_id"), latest_url=res.get("url"))
        if not entry.get("ticketed"):
            inbox.append_new(cfg.home, title=f"Fix red CI on {binding.slug or binding.name}@{binding.base_branch}",
                             args=_fix_ticket_args(binding, entry, cfg))
            entry["ticketed"] = True
    else:
        entry.update(state="passing", head_sha=sha, run_id=res.get("run_id"), failing_ids=[],
                     ticketed=False)


def _release_green(cfg: Config, state: dict, binding, entry: dict) -> None:
    """Route every PR excused on this repo to ``implementing`` (a base-drift round) once base is
    green at a commit newer than the one it was excused against; drop entries gone stale."""
    from . import ops
    for key, ex in list(state["excused"].items()):
        if ex.get("repo") != binding.name:
            continue
        snap = snap_mod.load(cfg.home, key)
        if snap.phase != Phase.AWAITING_CI.value or snap.ci_state != "failing":
            del state["excused"][key]
            continue
        if entry.get("head_sha") == ex.get("base_sha"):
            continue
        ops.route_stale(cfg, key, base_branch=binding.base_branch, policy="base-ci-green")
        del state["excused"][key]


def sync(cfg: Config, now: float, *, vcs, credential_for) -> dict:
    """Dispatcher hook: poll each watched repo's base branch (throttled), file the fix ticket,
    release excused PRs. *credential_for(binding)* returns the ``gh`` env overlay or None.
    Raises one aggregated error after saving state, so ``_run_hook`` records it."""
    watched = _watched(cfg)
    if not watched:
        return {"polled": []}
    state = load(cfg.home)
    gh = cfg.provider_config.get("vcs", {}).get(cfg.providers.get("vcs", "none"), {})
    interval = int(gh.get("sync_interval", 120))
    polled, errors = [], []
    for binding in watched:
        entry = state["repos"].setdefault(binding.name, {})
        if now - entry.get("last_poll", 0) < interval:
            continue
        entry["last_poll"] = now
        polled.append(binding.name)
        try:
            _observe(cfg, binding, entry, vcs, credential_for(binding), now)
            if entry.get("state") == "passing":
                _release_green(cfg, state, binding, entry)
        except Exception as e:  # noqa: BLE001 - one repo never stalls another
            errors.append(f"{binding.name}: {type(e).__name__}: {e}")
    store.write_json(state_path(cfg.home), state)
    if errors:
        raise RuntimeError("; ".join(errors))
    return {"polled": polled}


def excuse_reason(cfg: Config, key: str, binding, status: dict, vcs, repo_slug: str | None,
                  env: dict | None) -> str | None:
    """A reason string when every failing run of the PR (*status*) fails only tests that also fail
    on its repo's base branch -- and records the excuse; else None. A run whose log yields no test
    ids, or any failure reading state or logs, means None (route exactly as before)."""
    try:
        if not (binding.base_ci_watch if binding is not None else cfg.base_ci_watch):
            return None
        name = binding.name if binding is not None else "default"
        state = load(cfg.home)
        base = state["repos"].get(name) or {}
        base_ids = set(base.get("failing_ids") or [])
        run_ids = status.get("failing_run_ids") or []
        if base.get("state") != "failing" or not base_ids or not run_ids or vcs is None:
            return None
        pr_ids: set[str] = set()
        for run_id in run_ids:
            ids = failing_test_ids(vcs.failed_log_tail(run_id, max_bytes=LOG_BYTES,
                                                       repo=repo_slug, env=env))
            if not ids:
                return None
            pr_ids |= ids
        if not pr_ids <= base_ids:
            return None
        state["excused"][key] = {"repo": name, "base_sha": base.get("head_sha"),
                                 "ids": sorted(pr_ids)}
        store.write_json(state_path(cfg.home), state)
        reason = (f"CI failing only on tests also failing on {name} base "
                  f"({base.get('head_sha')}): {', '.join(sorted(pr_ids))}")
        event_log.append(cfg.home, key, E.NOTE, {"text": f"excused from implementing: {reason}"},
                         actor="dispatcher",
                         step_id=f"base-ci-excuse-{key}-{status.get('head_sha')}")
        return reason
    except Exception:  # noqa: BLE001 - an unreadable state or log must never block routing
        return None


def excused_note(home: Path, key: str) -> str | None:
    """``maestro why``'s line for a PR held in awaiting-ci by ``excuse_reason``."""
    ex = load(home)["excused"].get(key)
    if not ex:
        return None
    return (f"excused: CI fails only on tests also failing on {ex.get('repo')} base "
            f"({ex.get('base_sha')}): {', '.join(ex.get('ids') or [])}; "
            "waits for base to go green at a newer commit")


def red_reasons(home: Path) -> dict[str, str]:
    """``{repo name: alarm message}`` for every repo whose base branch is currently red."""
    out = {}
    for name, entry in load(home)["repos"].items():
        if entry.get("state") == "failing":
            out[name] = (f"base-branch CI is red on {name}: commit {entry.get('head_sha')} "
                         f"(first red {entry.get('red_sha')}), {entry.get('latest_url') or ''}").strip()
    return out
