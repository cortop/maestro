"""High-level reconciler operations — the verbs an agent uses, each correct by
construction. Every verb: appends event(s) with a deterministic step-id, then
refreshes the snapshot. Idempotent under crash-and-respawn -- the one exception
is ``worktree_ensure`` (GA-20), whose idempotence is a worktree-local marker
file rather than an event, by design (see its docstring).
"""
from __future__ import annotations

import json
import os
import random
import re
import shutil
import signal
import subprocess
import time
import urllib.error
from pathlib import Path

from . import backup
from . import claims
from . import events as E
from . import context as context_mod
from . import config as config_mod
from . import gates
from . import event_log, inbox, repos as repos_mod, schedule as schedule_mod, snapshot as snap_mod, store
from . import testlang
from .config import Config
from .dispatcher import mint_one, spec_text_on_disk
from .dispatcher import spec_hash_on_disk  # noqa: F401 (re-export)
from .idempotency import content_hash, step_id
from .statemachine import Phase, can_transition

ANSWER_COMMANDS = {"ans", "answer", "approve", "yes", "ok", "no", "reject", "discard", "retry"}

# T-140: the whole recognized `recommend_kind` value set an asker may declare
# for a recommendation -- "proceed" (a pickup approval, or a design choice
# inside the approved scope; accepting it means keep going) or "other"
# (reject, close, discard, research more, or anything else where accepting
# the recommendation does NOT mean proceed). An undeclared kind (the 3-arg
# `--question` form, or `recommend_kind=""`) fails closed in the dispatcher's
# own eligibility check (`dispatcher._fast_path_pair_eligible`) rather than
# here -- this set only guards against a typo'd kind silently recording
# something neither value nor a clean "undeclared".
_RECOMMEND_KINDS = frozenset({"proceed", "other"})


def _refuse_unminted(cfg: Config, key: str) -> None:
    """RB-17: refuse to append the FIRST event ever recorded for *key*.

    A reconciler mistakenly spawned for a key that was never minted via
    `maestro create` (a typo'd `--key`, a stale `make reconcile KEY=...`, ...)
    finds no spec.md and no ticket directory, and its own discovery of that --
    typically an eventual `maestro fail "no spec.md found"` -- used to be the
    FIRST event ever appended for that key. That single append is what made
    the key real: `dispatcher.list_keys` unions ticket dirs, event logs AND
    snapshots, so the moment an event log exists the key is permanently
    swept, and every respawn just re-discovers the same absence and fails
    again (the T-999 incident this ticket's spec documents -- four `Failed`
    events and a dead-letter entry for a key that never should have existed).
    Checked here, the one append chokepoint every mutating verb in this
    module funnels through, rather than duplicated per-verb.

    Deliberately does NOT block a key that already has event-log history,
    however it got there -- including a legacy phantom that bootstrapped
    before this guard existed. That key is already real: `maestro cmd <KEY>
    discard` must keep working on it end to end (RB-17 AC4), and this guard's
    whole job is stopping the FIRST event, not stranding one that already has
    a history. `dispatcher.list_keys`'s archived/dead-letter exclusion is
    unaffected -- this never touches list membership, only appends.
    """
    if store.spec_path(cfg.home, key).exists():
        return
    if store.ticket_dir(cfg.home, key).exists():
        return
    if event_log.read(cfg.home, key):
        return
    raise store.MaestroError(
        f"{key}: refusing to append -- no spec.md, ticket directory, or event "
        f"log exists for this key; it was never minted via `maestro create`. "
        f"Not appending the event that would bootstrap a phantom ticket into "
        f"existence (RB-17).")


def _append(cfg: Config, key: str, type: str, payload: dict, *, actor: str,
            sid: str | None, expect: int | None = None) -> dict | None:
    _refuse_unminted(cfg, key)
    ev = event_log.append(cfg.home, key, type, payload, actor=actor,
                          step_id=sid, expected_last_seq=expect)
    snap_mod.rebuild(cfg.home, key)
    context_mod.regenerate(cfg, key)
    return ev


def set_phase(cfg: Config, key: str, phase: Phase, *, reason: str = "", actor: str = "reconciler",
              requeue_in: int | None = None, expect: int | None = None, force: bool = False) -> dict | None:
    """Advance the ticket's phase.

    T-80: refuses (raises `MaestroError`, NO event appended, unconditionally --
    `force` does not override this one, same posture as the QA-failing gate
    below) a handoff to `qa` or entry into `awaiting-ci` while the CURRENT
    spec.md parses to zero acceptance criteria (`snapshot.has_acs`) -- the
    fail-closed half of T-80: the dispatcher's own due-gate (`dispatcher.dispatch`)
    is what stops a zero-AC ticket from ever reaching `implementing` in the
    ordinary case, but a human can still edit ACs back out from under a
    ticket already past that point, and this is the write-path backstop for
    that. Checked against the phase the CALLER asked for, before the
    `verifying` redirect below can substitute a different one -- refusing the
    `qa` handoff itself is the point, independent of whether it would have
    been redirected.

    Entering `awaiting-ci`, `in-review`, or `done` FROM `implementing` or `qa` is
    gated three ways (T-97: previously this fired only when the DESTINATION was
    `awaiting-ci`, so the `in-review` and `done` edges out of `implementing` --
    both already granted verbs there -- skipped it entirely; see `qa_gate_applies`
    below): a ticket with unattested ACs refuses (raises `MaestroError`, non-zero
    exit, NO event appended) unless `force=True`; one with a failing independent QA
    verdict on a current AC refuses unconditionally (`force` does not override QA —
    that gate is fixed by re-running `maestro qa-verdict`, not by a human
    override); and (T-85, `cfg.awaiting_ci_qa_gate`, default ON) one where any
    current AC has no *passing* spec-axis QA verdict at all -- not merely no
    failing one -- also refuses unconditionally, same posture as the QA-failing
    gate (see `_refuse_if_qa_incomplete`). Scoped to the SOURCE phase being
    `implementing`/`qa` so a resume that isn't skipping anything -- e.g. a
    stranded `awaiting-human` ticket's own `set-phase awaiting-ci` recovery
    (T-97 bypass 3), or the dispatcher's own `awaiting-ci -> in-review` once CI
    goes green -- is exempt. `in-review`/`done` are additionally covered
    end-to-end by `cfg.awaiting_ci_qa_gate` (off reverts them to HEAD's
    pass-through, since HEAD gated neither); `awaiting-ci` itself keeps its
    pre-T-97 posture, where only `_refuse_if_qa_incomplete` consults the knob.

    Entering `qa` from `implementing` is handled a third way (RB-14, replacing
    RB-12's earlier raise-or-force gate): if a `test_command` resolves for
    this ticket (T-83: its repo's own override, or the board-wide default)
    and this ticket isn't a `mode: local` binding, the call is transparently REDIRECTED
    to `verifying` instead — never refused, and `force` has no effect on this
    one (there is nothing left to force past: `verifying` is where the
    dispatcher's own `sync_test_runs` tick runs the suite itself, a real
    subprocess, and routes on to `qa` or back to `implementing` once it has an
    answer — see `dispatcher.sync_test_runs`). This is what dissolves the old
    `--force` hole (T-71's spec Notes: a forced transition could still land a
    captured-red tree in front of QA) — there's no longer a decision here for
    `--force` to override. `_tests_stale_reason` decides whether the redirect
    is even needed: unconfigured, `mode: local`, or a CURRENT tree state that
    already has a captured PASSING record all skip straight to `qa` exactly as
    before (ships dark; see `Config.test_command`).

    The `--force` escape hatch above is for a human overriding the
    unverified-ACs gate only now; the event log still has to show that they
    did, so a forced transition records `forced_by=<actor>` on the
    PhaseChanged event plus a Note naming what was skipped.

    `expect` (RB-7) is the fencing CAS, scoped to this one call site — the
    state-machine gate — and to nowhere else in `ops`: a caller that already
    holds the folded snapshot it decided `phase` from passes `expect=<that
    snapshot's observed_seq>`, and a lost race (something else appended after
    that fold) raises `event_log.StaleAppendError` instead of silently
    committing a decision made on stale data. `None` (the default) means the
    caller isn't asserting freshness — no CAS is applied. Callers that already
    hold that fold for free (`ask`, `ask_round`, `route_conflict`,
    `route_stale`, `dispatcher._observe_ci`, `dispatcher._observe_reviews`)
    pass it; `StaleAppendError` is deliberately left to propagate uncaught —
    it means "someone else moved this ticket first," which is a benign lost
    race, not a failure: the dispatcher's level-triggered sweep re-derives the
    ticket next pass, and nothing here should spend `failure_count` on it.
    """
    snap = snap_mod.load(cfg.home, key)
    if phase in (Phase.QA, Phase.AWAITING_CI):
        _refuse_if_missing_acs(cfg, key, phase)
    src = Phase(snap.phase)

    unverified = 0
    if _qa_gate_applies(cfg, src, phase):
        unverified = _enforce_qa_gate(cfg, key, snap, phase, force=force)
    forced_acs = unverified > 0

    # RB-14: transparent redirect, never a refusal and never forceable -- see
    # this function's docstring. `force` is deliberately not consulted here.
    # Mutually exclusive with `_qa_gate_applies` above (that requires `phase` in
    # {AWAITING_CI, IN_REVIEW, DONE}; this requires `phase == QA`), so the
    # redirect can never invalidate a gate decision already made.
    if phase == Phase.QA and src == Phase.IMPLEMENTING:
        if _tests_stale_reason(cfg, key, snap) is not None:
            phase = Phase.VERIFYING

    if src != phase and not can_transition(src, phase):
        # Not fatal — log it, but the engine trusts the agent's judgment.
        _append(cfg, key, E.NOTE, {"text": f"unusual transition {src.value}->{phase.value}"},
                actor=actor, sid=step_id(key, snap.phase, snap.observed_seq, f"note-transition-{phase.value}"))
        snap = snap_mod.load(cfg.home, key)

    payload = {"phase": phase.value, "reason": reason}
    if forced_acs:
        payload["forced_by"] = actor
    sid = step_id(key, snap.phase, snap.observed_seq, f"phase:{phase.value}")
    ev = _append(cfg, key, E.PHASE_CHANGED, payload, actor=actor, sid=sid, expect=expect)
    if forced_acs:
        _append(cfg, key, E.NOTE,
                {"text": f"forced past {unverified} unverified acceptance criteria by {actor}"},
                actor=actor, sid=step_id(key, snap.phase, snap.observed_seq, "force-ac-override"))
    if not forced_acs and phase == Phase.AWAITING_CI:
        _warn_unverified_acs(cfg, key, actor=actor)
    if requeue_in is not None:
        requeue(cfg, key, requeue_in, actor=actor)
    return ev


def _qa_gate_applies(cfg: Config, src: Phase, dest: Phase) -> bool:
    """T-97: the QA/AC gate is keyed on (source, destination) jointly -- leaving
    `implementing`/`qa` for `awaiting-ci`, `in-review` or `done`. Any other
    source (a teardown, a research handoff, a passive-phase finalize) isn't
    skipping QA. `awaiting-ci` is gated regardless of the knob (only the
    completeness check inside consults it); `awaiting_ci_qa_gate = false`
    reverts the two newer destinations to a pass-through."""
    if src not in (Phase.IMPLEMENTING, Phase.QA):
        return False
    if dest == Phase.AWAITING_CI:
        return True
    return dest in (Phase.IN_REVIEW, Phase.DONE) and cfg.awaiting_ci_qa_gate


def _enforce_qa_gate(cfg: Config, key: str, snap, dest: Phase, *,
                     force: bool = False, forceable: bool = True) -> int:
    """Refuse leaving QA for *dest* unless every current AC is verified, none
    has a failing QA verdict, and (T-85) every one has a passing one. Only the
    unverified-AC check can be forced; returns how many ACs *force* pushed
    past (0 when none were unverified)."""
    unverified = _acs_unverified_count(cfg, key, snap)
    if unverified > 0 and not force:
        hint = ", or pass --force to override" if forceable else ""
        raise store.MaestroError(
            f"{key}: refusing {dest.value} — {unverified} acceptance criteria unverified; "
            f"run `maestro verify-ac` for each{hint}")
    _refuse_if_qa_failing(cfg, key, snap)
    _refuse_if_qa_incomplete(cfg, key, snap)
    return unverified


def _annotations_active(cfg: Config, key: str) -> bool:
    """T-79: whether the annotation-aware AC gate is live for *key* right now --
    exactly the same ships-dark conditions as the T-74/RB-12 suite gate itself
    (`_tests_stale_reason`): a `test_command` resolved for *key* (T-83: its
    repo's own override, or the board-wide default), and *key* not bound
    `mode: local` (no repo/suite to run there). False means every annotated AC
    falls back to plain self-attestation, byte-identical to a spec with no
    annotations at all (see `snapshot.Snapshot.acs_unverified`'s `tree_key=None`
    behavior)."""
    binding = repos_mod.resolve(cfg, cfg.home, key)
    if not binding.test_command:
        return False
    return binding.mode != "local"


def _current_tree_key(cfg: Config, key: str) -> str:
    from .dispatcher import _worker_cwd  # lazy: avoid a module-load cycle, mirrors qa_brief

    binding = repos_mod.resolve(cfg, cfg.home, key)
    return _tree_state_key(_worker_cwd(cfg, key), timeout=binding.worktree_timeout)


def _spec_text(cfg: Config, key: str) -> str | None:
    """*key*'s spec.md text, or None if it has none -- the gates below treat a
    missing spec as nothing to check; some other failure surfaces it."""
    path = store.spec_path(cfg.home, key)
    return path.read_text(encoding="utf-8") if path.exists() else None


def _refuse_if_missing_acs(cfg: Config, key: str, phase: Phase) -> None:
    """T-80: raise (no event appended) if *key*'s current spec.md parses to
    zero acceptance criteria -- see `set_phase`'s own docstring for why this
    is unconditional (no `force` override) and checked against the requested
    *phase*, not the source. A missing spec.md is not this gate's problem
    (nothing to check); some other, unrelated failure will surface that."""
    text = _spec_text(cfg, key)
    if snap_mod.load(cfg.home, key).kind == "review":
        return  # T-251: someone else's PR has no acceptance criteria
    if text is not None and not snap_mod.has_acs(text):
        raise store.MaestroError(
            f"{key}: refusing {phase.value} — spec.md has no acceptance criteria "
            f"(its '## Acceptance criteria' section parses to zero non-blank "
            f"'- [ ] ...' lines); add at least one AC first")


def _acs_unverified_count(cfg: Config, key: str, snap) -> int:
    text = _spec_text(cfg, key)
    if text is None:
        return 0
    tree_key = _current_tree_key(cfg, key) if _annotations_active(cfg, key) else None
    return snap.acs_unverified(text, tree_key=tree_key)


def _refuse_if_qa_failing(cfg: Config, key: str, snap) -> None:
    """Block `implementing -> awaiting-ci` while an independent *spec-axis* QA
    verdict on a current AC is still `fail` — the enforced half of the
    adversarial loop: a failing verdict must send the ticket back to
    `implementing`, not let it coast onward to review. Raises (no event
    appended) rather than warning, so a reconciler that tries anyway gets a
    hard, actionable stop.

    Deliberately checks `qa_failing_acs` (spec axis) only, never
    `standards_failing_acs` (T-23) — a Standards-axis fail is advisory and
    must NOT gate this transition; that is an explicit, tested choice, not an
    oversight (see tests/test_standards_qa_axis.py)."""
    text = _spec_text(cfg, key)
    failing = snap.qa_failing_acs(text) if text is not None else []
    if failing:
        raise store.MaestroError(
            f"{key}: refusing awaiting-ci — QA verdict is fail on {len(failing)} "
            f"acceptance criteria: {'; '.join(failing)} — fix and re-run `maestro qa-verdict`")


def _refuse_if_qa_incomplete(cfg: Config, key: str, snap) -> None:
    """T-85: block `implementing -> awaiting-ci` unless every current-hash AC carries a
    PASSING spec-axis QA verdict -- stricter than `_refuse_if_qa_failing` just above,
    which only blocks a recorded *fail* (zero verdicts used to satisfy it silently, the
    bug this ticket closes). Config-gated by `cfg.awaiting_ci_qa_gate` (default ON) so a
    board can revert to HEAD's weaker check; unconditional (no `force` override) when
    live, same posture as `_refuse_if_qa_failing`."""
    if not cfg.awaiting_ci_qa_gate:
        return
    text = _spec_text(cfg, key)
    unpassed = snap.qa_unpassed_acs(text) if text is not None else []
    if unpassed:
        raise store.MaestroError(
            f"{key}: refusing awaiting-ci — {len(unpassed)} acceptance criteria have no "
            f"passing spec-axis QA verdict: {'; '.join(unpassed)} — run `maestro qa-verdict "
            f"--verdict pass` for each from the qa phase")


def _tests_stale_reason(cfg: Config, key: str, snap) -> str | None:
    """None if the RB-12/RB-14 test-run gate is already satisfied for *key*
    right now -- in which case `set_phase` lets `implementing -> qa` through
    directly, with no `verifying` detour; otherwise the human-facing reason,
    and `set_phase` redirects to `verifying` instead so the dispatcher can run
    the suite itself. Satisfied means any of: the gate is unconfigured for
    *key* (T-83: no `test_command` resolves for it — its repo's own override
    or the board-wide default — ships dark, see `Config.test_command`), *key*
    is bound `mode: local` (AD-6, no repo/suite to run), or the CURRENT tree
    state (HEAD sha + a hash of the dirty tree, see `_tree_state_key`) already
    has a captured PASSING record in `snap.test_runs` — a real subprocess
    actually ran and recorded (`capture_tests`, or `dispatcher.sync_test_runs`'s
    async equivalent), never a free-text claim (that's the whole point: see
    `Snapshot.tests_passing`). A record from a stale tree state (one more edit
    since it was captured) is invisible here — it simply isn't keyed under the
    current tree_key — so it can never satisfy this check."""
    binding = repos_mod.resolve(cfg, cfg.home, key)
    if not binding.test_command:
        return None
    if binding.mode == "local":
        return None
    from .dispatcher import _worker_cwd  # lazy: avoid a module-load cycle, mirrors qa_brief

    tree_key = _tree_state_key(_worker_cwd(cfg, key), timeout=binding.worktree_timeout)
    if snap.tests_passing(tree_key):
        return None
    rec = snap.test_runs.get(tree_key)
    if rec is None:
        return "no captured test run matches the current tree state"
    return f"captured test run at this tree state failed (exit {rec.get('exit_code')})"


def _warn_unverified_acs(cfg: Config, key: str, *, actor: str) -> None:
    """Soft-warn (a Note event) when entering awaiting-ci with unattested ACs left
    (only reachable via `force`, since the gate above otherwise refuses first)."""
    snap = snap_mod.load(cfg.home, key)
    n = _acs_unverified_count(cfg, key, snap)
    if n <= 0:
        return
    _append(cfg, key, E.NOTE,
            {"text": f"{n} acceptance criteria unverified — run `maestro verify-ac` before merge"},
            actor=actor, sid=step_id(key, snap.phase, snap.observed_seq, "warn-acs-unverified"))


# Structured evidence required by `verify_ac` — enough that a reviewer can tell
# what was actually run without re-deriving it from a free-text sentence.
EVIDENCE_FIELDS = ("what", "where", "result")


def _validate_evidence(evidence: dict) -> None:
    if not isinstance(evidence, dict):
        raise store.MaestroError(
            f"evidence must be structured with fields {EVIDENCE_FIELDS}, got {type(evidence).__name__}")
    missing = [f for f in EVIDENCE_FIELDS if not str(evidence.get(f, "")).strip()]
    if missing:
        raise store.MaestroError(
            f"evidence missing required field(s): {', '.join(missing)} (need {', '.join(EVIDENCE_FIELDS)})")


_LOCAL_BACKUP_KIND = "local-write-backup"
_LOCAL_BACKUP_TEXT = "local write backup: "


def _is_local_backup_note(ev: dict) -> bool:
    """A Note this op appended -- `kind` on everything it writes now, text
    prefix for the notes recorded before the marker existed."""
    if ev.get("type") != E.NOTE:
        return False
    payload = ev.get("payload") or {}
    return (payload.get("kind") == _LOCAL_BACKUP_KIND
            or str(payload.get("text", "")).startswith(_LOCAL_BACKUP_TEXT))


def local_write_backup(cfg: Config, key: str, *, actor: str = "reconciler",
                       now: float | None = None) -> str | None:
    """AD-6: snapshot *key*'s resolved target directory before the reconciler
    writes into it in place -- the compensating control a ``mode = "local"``
    repo binding uses in place of the PR review checkpoint a git binding gets.
    No-op unless the ticket resolves to a local-mode binding with an existing
    path (returns None); on a repeat call within the step it returns the
    archive the step already took.

    Idempotent per reconcile step: the backup is recorded under a step-id keyed
    on ``(phase, observed_seq)``, so a crash-and-respawn mid-step (after the
    tarball was already taken) does not create a second one -- it just resumes
    writing against the same backup.

    The step's ``observed_seq`` is the log's high-water mark IGNORING this op's
    own backup Notes -- NOT ``snapshot.observed_seq``, which its own append
    advances. Keying on the snapshot made the second call within a step compute
    a *different* step id and take a second tarball (masked whenever both
    landed inside one timestamp second and so shared a filename).
    """
    binding = repos_mod.resolve(cfg, cfg.home, key)
    if binding.mode != "local" or not binding.path:
        return None
    target = Path(binding.path)
    if not target.exists():
        return None
    events = event_log.read(cfg.home, key)
    observed_seq = max((e.get("seq", 0) for e in events if not _is_local_backup_note(e)),
                       default=0)
    sid = step_id(key, snap_mod.load(cfg.home, key).phase, observed_seq, _LOCAL_BACKUP_KIND)
    for e in events:
        if e.get("step_id") == sid:  # already backed up this step
            return (e.get("payload") or {}).get("archive")
    now = now if now is not None else store.now_epoch()
    archive = backup.backup_local_target(target, now)
    _append(cfg, key, E.NOTE,
            {"text": f"{_LOCAL_BACKUP_TEXT}{archive}", "kind": _LOCAL_BACKUP_KIND,
             "archive": str(archive)},
            actor=actor, sid=sid)
    return str(archive)


# ---------------------------------------------------------------------------
# GA-20: idempotent worktree create-or-adopt + config-declared `prime`.
#
# Call ONLY from a reconciler session (ready.md's `maestro worktree ensure`) --
# NEVER from dispatch(). `prime` is arbitrary shell read from config.toml, and
# the dispatcher runs as an unsandboxed launchd LaunchAgent with no session
# sandbox; MR-3 deliberately kept its own git work to removal-on-merge. Nothing
# in this module's dispatcher-facing code path (dispatcher.py) calls any
# function below.
# ---------------------------------------------------------------------------

_GIT_TIMEOUT = 30       # seconds; fast rev-parse/status plumbing calls only -- NOT
                        # `worktree add`/adopt itself, see `worktree_timeout` (MTO-1: a
                        # ~230k-file monorepo checkout measured ~56s, well past this)
# T-90: no more hard-coded prime default here -- `worktree_ensure`'s `prime_timeout`
# kwarg now defaults to None and falls back to the resolved binding's own
# `prime_timeout` (config-declared, board-wide + per-repo), the same shape as
# `worktree_timeout` below.

# GA-7-derived: gitignored-by-convention names a fresh `git worktree add` never
# brings (tracked files only) that this op mirrors from the source checkout.
_PRIMED_EXTRA_FILES = ("CLAUDE.local.md", ".claude/settings.local.json")
_PRIMED_NODE_MODULES = "node_modules"
_NODE_MODULES_SYNCED_MARKER = "maestro-node-modules-synced"

# MTO-1: staged/unstaged deletions at or above this count reads as a truncated index (the
# 2026-08-10 incident: 229,695), never a legitimate small in-flight delete a human or agent
# is mid-committing inside the worktree.
_MASS_DELETE_THRESHOLD = 50

# T-81: the positive completion witness. Written under the worktree's OWN git dir (see
# `_git_dir`, same posture as `_NODE_MODULES_SYNCED_MARKER`) ONLY after
# `_worktree_create_or_adopt` returns successfully -- never inferred from `worktree_health`,
# which is a heuristic (an ordinary mid-refactor `rm` of 50+ tracked files trips the same
# "mass deletion" signature an interrupted checkout does) and cannot tell "never finished
# creating" apart from "a live worktree in a state the heuristic dislikes". Teardown in
# `worktree_ensure` is gated on this marker's ABSENCE, not on `worktree_health`'s verdict --
# see that function's docstring.
_WORKTREE_COMPLETE_MARKER = "maestro-worktree-complete"


def _run_recovery_git(args: list[str], *, timeout: int, what: str) -> subprocess.CompletedProcess:
    """`subprocess.run` for the worktree-recovery path (`_cleanup_partial_worktree` and both
    `worktree_health` probes) -- *timeout* is always the caller's `worktree_timeout`, never the
    short plumbing `_GIT_TIMEOUT`, and a `TimeoutExpired`/`OSError` is wrapped into
    `store.MaestroError` here rather than left to escape as a raw traceback (T-81 finding 2:
    every call on this path used to run under 30s, uncaught, so cleanup itself could time out
    and leave a poison-pill directory behind)."""
    try:
        return subprocess.run(args, capture_output=True, text=True, timeout=timeout)
    except (subprocess.TimeoutExpired, OSError) as exc:
        raise store.MaestroError(
            f"{what} did not complete within {timeout}s ({exc}) -- raise `worktree_timeout` in "
            f"config.toml if this repo's git operations legitimately take longer.") from exc


def _git_dir(wt: Path, *, timeout: int = _GIT_TIMEOUT) -> Path:
    """The worktree-SPECIFIC git dir (e.g. ``<repo>/.git/worktrees/<KEY>``) --
    distinct from ``--git-common-dir``/``--git-path``, which resolve to the
    dir SHARED by every worktree of the repo. Self-cleaning: `git worktree
    remove` (dispatcher.py's merge-triggered cleanup) deletes this whole
    directory, so anything stored under it never outlives its worktree.

    *timeout* defaults to the short plumbing `_GIT_TIMEOUT` for call sites
    that only ever run after a worktree is already known-good (marker writes
    in `_worktree_create_or_adopt`/`_prime_worktree_extras`). Callers on
    `worktree_ensure`'s hot path (`_worktree_witness_path`, checked on every
    `ensure` before any recovery logic runs) pass `cfg.worktree_timeout`
    instead, and a `TimeoutExpired`/`OSError` here is wrapped into
    `store.MaestroError` rather than left to escape as a raw traceback --
    T-81 AC5, round 2: this call used to be unguarded on that same hot path,
    reintroducing the exact poison-pill-timeout bug class the rest of this
    module's recovery path already closed via `_run_recovery_git`. A non-zero
    exit (not a worktree at all) still raises `CalledProcessError`, unchanged
    -- callers that treat "not a worktree" as a legitimate answer (e.g.
    `_worktree_witness_path`) catch that themselves."""
    try:
        out = subprocess.run(["git", "-C", str(wt), "rev-parse", "--git-dir"],
                             capture_output=True, text=True, timeout=timeout, check=True).stdout.strip()
    except (subprocess.TimeoutExpired, OSError) as exc:
        raise store.MaestroError(
            f"`git rev-parse --git-dir` on {wt} did not complete within {timeout}s ({exc}) -- "
            f"raise `worktree_timeout` in config.toml if this repo's git operations legitimately "
            f"take longer.") from exc
    p = Path(out)
    return p if p.is_absolute() else wt / p


def _has_prior_implementing_history(cfg: Config, key: str) -> bool:
    """True iff *key*'s own event log already recorded a `PhaseChanged` into
    `implementing` (archive included, so it survives a compaction) -- the
    signal that an adopt-fallback branch plausibly belongs to THIS ticket's
    current run, not a stale branch left behind by an earlier incarnation
    that merely reused this key (T-44)."""
    return any(
        e.get("type") == E.PHASE_CHANGED
        and (e.get("payload") or {}).get("phase") == Phase.IMPLEMENTING.value
        for e in event_log.read(cfg.home, key)
    )


def _worktree_has_index(wt: Path, *, timeout: int = _GIT_TIMEOUT) -> bool:
    """True iff `git -C wt rev-parse --git-path index` resolves to a file that
    actually exists on disk. False for anything that isn't a usable git
    worktree at all: not-a-worktree, killed rev-parse (non-zero exit), missing
    index -- every one of those means "not safe to treat as complete". A
    `TimeoutExpired`/`OSError` running the probe itself is NOT one of those --
    it means the check never got an answer, not that the worktree is
    unhealthy (T-81 AC5), so it raises `store.MaestroError` (via
    `_run_recovery_git`) rather than silently returning False."""
    result = _run_recovery_git(
        ["git", "-C", str(wt), "rev-parse", "--git-path", "index"],
        timeout=timeout, what=f"health probe (`git rev-parse --git-path index` on {wt})")
    if result.returncode != 0:
        return False
    out = result.stdout.strip()
    if not out:
        return False
    p = Path(out)
    if not p.is_absolute():
        p = wt / p
    return p.exists()


def _worktree_status_clean_enough(wt: Path, *, timeout: int = _GIT_TIMEOUT) -> bool:
    """False iff `git status --porcelain` carries a mass deletion block (>=
    `_MASS_DELETE_THRESHOLD` lines whose worktree-status column is `D`) -- the
    signature of a truncated index (files present on disk, index believes
    them gone). A probe timeout raises `store.MaestroError` rather than
    silently returning False -- see `_worktree_has_index`."""
    result = _run_recovery_git(
        ["git", "-C", str(wt), "status", "--porcelain"],
        timeout=timeout, what=f"health probe (`git status --porcelain` on {wt})")
    if result.returncode != 0:
        return False
    deletions = sum(1 for line in result.stdout.splitlines() if line[1:2] == "D")
    return deletions < _MASS_DELETE_THRESHOLD


def worktree_health(wt: Path, *, timeout: int = _GIT_TIMEOUT, index_probe=None) -> dict:
    """The postcondition for "is *wt* a complete, usable worktree" -- `maestro
    doctor`'s detective check (health.py) and `worktree_ensure`'s
    witnessed-but-unhealthy refusal (see that function's docstring; NOT its
    teardown gate -- that's the completion witness, `_WORKTREE_COMPLETE_MARKER`).
    Bare directory existence (the pre-MTO-1 check) says nothing about whether
    `git worktree add` actually finished; an interrupted one can leave the
    directory behind with no index at all, or an index that never got the
    checkout it describes -- `git status` then reports every tracked file as a
    staged deletion. Two independent probes because MTO-1's one root cause (an
    interrupted `worktree add`) produced both symptoms depending on exactly
    when it was killed.

    *timeout* should be the caller's `worktree_timeout`, not the default short
    `_GIT_TIMEOUT` (T-81 AC3) -- callers with a `Config` in hand (both call
    sites do) should pass `cfg.worktree_timeout` explicitly.

    Returns ``{"healthy": bool, "reason": str | None}``. Unlike before T-81,
    this CAN raise `store.MaestroError` if a probe itself times out or errors
    -- a probe timeout is not evidence of an unhealthy worktree and must never
    be silently folded into "unhealthy" (AC5); `health.check_worktree_health`
    catches this per-worktree so one slow probe can't crash `maestro doctor`.

    *index_probe* is an optional zero-arg callable standing in for the
    `_worktree_has_index` probe, so a caller that already asked (doctor's shared
    pass) does not spawn git twice; the verdict is unchanged."""
    if not wt.exists():
        return {"healthy": False, "reason": "missing"}
    if not (index_probe() if index_probe else _worktree_has_index(wt, timeout=timeout)):
        return {"healthy": False, "reason": "no index"}
    if not _worktree_status_clean_enough(wt, timeout=timeout):
        return {"healthy": False, "reason": "mass deletion in git status"}
    return {"healthy": True, "reason": None}


def worktree_branch(wt: Path, *, timeout: int = _GIT_TIMEOUT) -> str | None:
    """The branch *wt* has checked out, or None when HEAD is DETACHED.

    Deliberately NOT folded into `worktree_health`. That verdict drives
    `worktree_ensure`'s refusal, and refusing is the wrong answer here: the
    adopt path is exactly what re-attaches a detached worktree to the ticket's
    own branch, so a human's `maestro cmd <KEY> retry` heals this today.
    Making it "unhealthy" would turn the one working recovery into a refusal.
    This is a read-only accessor for the detective check beside it.
    """
    try:
        p = subprocess.run(["git", "-C", str(wt), "symbolic-ref", "--quiet", "--short", "HEAD"],
                           capture_output=True, text=True, timeout=timeout)
    except (OSError, subprocess.TimeoutExpired) as exc:
        raise store.MaestroError(f"worktree_branch({wt}): {type(exc).__name__}: {exc}") from exc
    return (p.stdout or "").strip() or None


def _cleanup_partial_worktree(repo: str, wt: Path, *, branch: str | None = None,
                              base: str | None = None, timeout: int) -> None:
    """Tear down *wt* regardless of how far its creation got -- git may or may
    not have finished registering it. `git worktree remove --force` first
    (the clean path: deregisters the repo's own worktree admin dir too, not
    just the directory); if git itself doesn't consider *wt* a worktree yet
    (e.g. `worktree add` was killed before it linked anything), fall back to a
    raw `rmtree`. Either way, finish with `worktree prune` so a half-linked
    admin entry never makes the next `worktree add` for the same path fail
    with "already exists".

    Callers only ever reach this when the completion witness
    (`_WORKTREE_COMPLETE_MARKER`) is ABSENT -- i.e. *wt*'s creation never
    finished -- never on a witnessed, completed worktree just because
    `worktree_health` dislikes its current state (T-81).

    *timeout* is the caller's `worktree_timeout` (T-81 AC3) -- every call here
    used to run under the short 30s `_GIT_TIMEOUT`, uncaught, so on a large
    repo the cleanup itself could time out and leave a poison-pill directory
    behind (finding 2); `_run_recovery_git` now bounds each call by *timeout*
    and wraps a `TimeoutExpired`/`OSError` into `store.MaestroError`.

    When *branch*/*base* are given, ALSO discards the local *branch* ref if it
    carries zero commits beyond ``origin/<base>`` -- indistinguishable from a
    branch `worktree add -b` just created (fast) moments before being killed
    mid-checkout (slow), never touched since. Left alone otherwise: a branch
    WITH real commits ahead is the genuine T-44 resume case
    (`_worktree_create_or_adopt`'s adopt fallback exists for exactly that) and
    must never be discarded here. This is what lets the very next
    `_worktree_create_or_adopt` call recreate with a plain `-b` instead of
    colliding with its own interrupted attempt's leftover empty branch and
    falling through to the T-44 guard, which would then correctly-but-
    unhelpfully refuse (no prior `implementing` history yet, this early)."""
    removed = _run_recovery_git(["git", "-C", repo, "worktree", "remove", "--force", str(wt)],
                                timeout=timeout, what=f"`git worktree remove --force {wt}`")
    if removed.returncode != 0 and wt.exists():
        shutil.rmtree(wt, ignore_errors=True)
    _run_recovery_git(["git", "-C", repo, "worktree", "prune"],
                      timeout=timeout, what="`git worktree prune`")
    if branch and base and _is_empty_branch(repo, branch, base, timeout=timeout):
        _run_recovery_git(["git", "-C", repo, "branch", "-D", branch],
                          timeout=timeout, what=f"`git branch -D {branch}`")


def _is_empty_branch(repo: str, branch: str, base: str, *, timeout: int) -> bool:
    """True if *branch* exists locally with zero commits ahead of
    ``origin/<base>`` -- indistinguishable from a branch `worktree add -b`
    just created (fast) moments before being killed mid-checkout (slow), or
    from a never-touched leftover of some earlier, never-run incarnation of
    this key (T-44) -- either way, nothing this repo would lose by discarding
    it. A branch WITH real commits ahead always returns False here, however
    this is called: that's the genuine T-44 resume case (or a stranger's real
    history), and only a human's explicit archive/rename may discard it."""
    ahead = _run_recovery_git(
        ["git", "-C", repo, "rev-list", "--count", f"origin/{base}..{branch}"],
        timeout=timeout, what=f"`git rev-list --count origin/{base}..{branch}`")
    return ahead.returncode == 0 and ahead.stdout.strip() == "0"


def _worktree_create_or_adopt(cfg: Config, key: str, repo: str, wt: Path, branch: str, base: str,
                              *, timeout: int, fetch_timeout: int, actor: str) -> None:
    """Create *wt* on a fresh branch off ``origin/<base>``, or adopt *branch*
    if it already exists -- the same create-then-fallback the old ready.md
    prose did. Raises loudly (never a silent no-op) if both attempts fail.

    *timeout* bounds each `worktree add`/adopt attempt (`worktree_timeout`,
    config-declared, NOT the short `_GIT_TIMEOUT` used for plumbing calls
    elsewhere in this module -- MTO-1: a real monorepo checkout took ~56s).
    A `TimeoutExpired` on the CREATE attempt is caught, the partial worktree
    AND its just-orphaned empty branch cleaned up (`_cleanup_partial_worktree`,
    branch-pruning armed only here -- never on the adopt attempt below, which
    exists specifically to preserve a branch's real commits), and re-raised as
    `store.MaestroError` -- never left to escape as a raw traceback that
    leaves a poison-pill directory for every retry to skip past.

    The adopt fallback exists ONLY to resume a branch THIS TICKET'S CURRENT RUN
    already pushed commits to (its worktree dir got removed, the branch
    survives) -- never to bind a fresh incarnation of a reused key to some
    stranger's history. Ticket keys are reused across board incarnations, and
    a repo accumulates `maestro/<key>` branches from all of them (T-44: this
    repo alone carries 100+); adopting one on nothing but a name match can
    silently check out a tree that predates today's tooling entirely. So
    before adopting, this requires `_has_prior_implementing_history` --
    proof *this* run has been in `implementing` before -- and refuses
    (`store.MaestroError`, no event appended, non-zero exit) naming the
    branch and telling the operator to archive/rename it, rather than
    adopting-and-hoping.

    Before even reaching that history gate, though, a same-named branch that
    is empty (`_is_empty_branch`: zero commits ahead of `origin/<base>`) is
    auto-pruned and the create retried once. There is no history to lose --
    unlike the adopt fallback, this discards nothing a human would recognize
    as work -- and this is precisely the shape a stale leftover from an
    earlier, never-implemented incarnation of a reused key takes (T-2,
    2026-09-09: `worktree ensure` refused forever on exactly this, looping the
    ticket through `triaging`/`awaiting-human` until a human manually
    archived the branch). Only once the branch carries real commits does this
    fall through to the history-gated adopt-or-refuse path above.

    On success (create, prune-then-create, or adopt), writes the completion
    witness (`_WORKTREE_COMPLETE_MARKER`, under *wt*'s own git dir) that
    `worktree_ensure` gates teardown on -- never before this point, so a
    crash/timeout anywhere above leaves no witness behind (T-81)."""
    try:
        fetch = subprocess.run(["git", "-C", repo, "fetch", "-q", "origin", base],
                               capture_output=True, text=True, timeout=fetch_timeout)
    except (subprocess.TimeoutExpired, OSError) as exc:
        raise store.MaestroError(
            f"git fetch origin {base!r} in {repo} did not complete within {fetch_timeout}s "
            f"({exc}) -- raise `worktree_fetch_timeout` in config.toml if this repo's fetch "
            f"legitimately takes longer") from exc
    if fetch.returncode != 0:
        raise store.MaestroError(
            f"git fetch origin {base!r} in {repo} failed (rc={fetch.returncode}): "
            f"{fetch.stderr.strip()}")

    def _add(args: list[str], attempt: str, *, prune_branch: bool) -> subprocess.CompletedProcess:
        try:
            return subprocess.run(["git", "-C", repo, "worktree", "add", *args],
                                  capture_output=True, text=True, timeout=timeout)
        except subprocess.TimeoutExpired:
            _cleanup_partial_worktree(repo, wt, branch=branch if prune_branch else None,
                                      base=base if prune_branch else None, timeout=timeout)
            raise store.MaestroError(
                f"{key}: `git worktree add` ({attempt}) exceeded its {timeout}s "
                f"worktree_timeout in {repo} -- killed and cleaned up the partial worktree "
                f"at {wt}; raise `worktree_timeout` in config.toml if this repo's checkout "
                f"legitimately takes longer.")

    created = _add([str(wt), "-b", branch, f"origin/{base}"], "create", prune_branch=True)
    if created.returncode != 0 and _is_empty_branch(repo, branch, base, timeout=timeout):
        _run_recovery_git(["git", "-C", repo, "branch", "-D", branch],
                          timeout=timeout, what=f"`git branch -D {branch}`")
        created = _add([str(wt), "-b", branch, f"origin/{base}"], "create", prune_branch=True)
    if created.returncode == 0:
        # Before the witness: a crash in between leaves the base already on record.
        _record_worktree_base(cfg, key, wt, branch, base, timeout=timeout, actor=actor)
    else:
        if not _has_prior_implementing_history(cfg, key):
            raise store.MaestroError(
                f"{key}: refusing to adopt existing branch {branch!r} in {repo} -- {key}'s event "
                f"log has no prior `implementing` phase, so this branch cannot be this run's own "
                f"history (create off origin/{base} failed: {created.stderr.strip()}). It is "
                f"almost certainly a stale branch left by an earlier ticket that reused this key "
                f"-- archive or rename it (e.g. `git -C {repo} branch -m {branch} "
                f"archive/{branch}`) and re-run `maestro worktree ensure {key}`.")
        adopted = _add([str(wt), branch], "adopt", prune_branch=False)
        if adopted.returncode != 0:
            raise store.MaestroError(
                f"git worktree add failed for {wt} in {repo}: create "
                f"({created.stderr.strip()}) and adopt ({adopted.stderr.strip()}) both failed")

    mark_worktree_complete(wt)


def mark_worktree_complete(wt: Path) -> None:
    """Write the completion witness `worktree_ensure` requires before it keeps *wt*."""
    witness = _git_dir(wt) / _WORKTREE_COMPLETE_MARKER
    witness.parent.mkdir(parents=True, exist_ok=True)
    witness.write_text(store.iso_now() + "\n", encoding="utf-8")


def _record_worktree_base(cfg: Config, key: str, wt: Path, branch: str, base: str,
                          *, timeout: int, actor: str) -> None:
    """Append the commit the just-created *branch* starts from (T-304), read off *wt*'s HEAD."""
    head = _run_recovery_git(["git", "-C", str(wt), "rev-parse", "HEAD"],
                             timeout=timeout, what=f"`git rev-parse HEAD` on {wt}")
    if head.returncode != 0:
        raise store.MaestroError(
            f"`git rev-parse HEAD` on {wt} failed (rc={head.returncode}): {head.stderr.strip()}")
    base_sha = head.stdout.strip()
    _append(cfg, key, E.WORKTREE_BASE_RECORDED,
            {"base_sha": base_sha, "base_ref": f"origin/{base}", "branch": branch},
            actor=actor, sid=step_id(key, "worktree", 0, f"base:{branch}:{base_sha}"))


def _prime_worktree_extras(repo: str, wt: Path, *, timeout: int = _GIT_TIMEOUT) -> None:
    """GA-7, absorbed: exclude the mirrored names from `git add` via the
    git-COMMON `info/exclude` (idempotent -- shared across every worktree of
    the repo), then mirror CLAUDE.local.md / .claude/settings.local.json /
    node_modules from the source checkout into *wt*. A real, write-isolated
    copy (never a symlink or hardlink -- see the `cp` ladder below), so an
    install run inside *wt* never writes through into *repo* or a sibling
    worktree. Every step is a no-op when the source doesn't have it.

    T-95: *timeout* should be the caller's `worktree_timeout`, not the
    default short `_GIT_TIMEOUT` -- `worktree_ensure` passes it explicitly.
    The leading `git rev-parse --git-path info/exclude` used to run
    unguarded (short-timeout `subprocess.run(..., check=True)`) on
    `worktree_ensure`'s hot path, so a hung or failing git there escaped as a
    raw `subprocess.CalledProcessError` traceback instead of a loud
    `store.MaestroError` -- `cli.main` only catches the latter (T-81's own
    finding, missed here). Routed through `_run_recovery_git` like the rest
    of the recovery path."""
    result = _run_recovery_git(
        ["git", "-C", str(wt), "rev-parse", "--git-path", "info/exclude"],
        timeout=timeout, what=f"`git rev-parse --git-path info/exclude` on {wt}")
    if result.returncode != 0:
        raise store.MaestroError(
            f"`git rev-parse --git-path info/exclude` on {wt} failed (rc={result.returncode}): "
            f"{result.stderr.strip()}")
    exclude_path = Path(result.stdout.strip())
    if not exclude_path.is_absolute():
        exclude_path = wt / exclude_path
    existing = (exclude_path.read_text(encoding="utf-8").splitlines()
               if exclude_path.exists() else [])
    names = _PRIMED_EXTRA_FILES + (f"{_PRIMED_NODE_MODULES}/",)
    missing = [n for n in names if n not in existing]
    if missing:
        exclude_path.parent.mkdir(parents=True, exist_ok=True)
        with exclude_path.open("a", encoding="utf-8") as f:
            for n in missing:
                f.write(n + "\n")

    repo_path = Path(repo)
    for name in _PRIMED_EXTRA_FILES:
        src = repo_path / name
        if src.exists():
            dst = wt / name
            dst.parent.mkdir(parents=True, exist_ok=True)
            # dst can already be a symlink (e.g. back to src itself) if something
            # other than this function created it between runs -- unlink first so
            # copyfile always lands a real, write-isolated file rather than
            # raising SameFileError or silently writing through a stale symlink.
            dst.unlink(missing_ok=True)
            shutil.copyfile(src, dst)

    src_nm = repo_path / _PRIMED_NODE_MODULES
    dst_nm = wt / _PRIMED_NODE_MODULES
    if src_nm.is_dir():
        # MTO-1: gated by a completion marker written ONLY after the sync returns 0 --
        # never by `dst_nm.exists()`, which a partial copy (killed/timed-out mid-run)
        # already satisfies, so every retry used to skip it forever (the 2.6-of-5.2 GB
        # truncation this ticket reproduced). The marker lives under the worktree's OWN
        # git dir (see `_git_dir`), same as `maestro-primed` below, so it self-cleans on
        # `git worktree remove`.
        #
        # rsync -a preserves the write-isolated, real-copy guarantee the old `cp` ladder
        # gave (never a symlink/hardlink -- an in-place write inside *wt* must never reach
        # *repo* or a sibling worktree); unlike a one-shot `cp`, it is also idempotent and
        # resumable -- a re-run only transfers what's missing or size/mtime-mismatched, so
        # completing a partial copy from a prior kill is a normal, cheap re-run rather than
        # a full re-copy. `--delete` clears anything rsync's own check finds truncated.
        # Trailing "/" on both sides syncs node_modules' *contents* into place instead of
        # nesting a second node_modules inside it.
        marker = _git_dir(wt) / _NODE_MODULES_SYNCED_MARKER
        if not marker.exists():
            dst_nm.mkdir(parents=True, exist_ok=True)
            result = subprocess.run(["rsync", "-a", "--delete", f"{src_nm}/", f"{dst_nm}/"],
                                    capture_output=True, text=True)
            if result.returncode != 0:
                raise store.MaestroError(
                    f"node_modules sync into {dst_nm} failed (rsync rc={result.returncode}): "
                    f"{result.stderr.strip()}")
            marker.parent.mkdir(parents=True, exist_ok=True)
            marker.write_text(store.iso_now() + "\n", encoding="utf-8")


def _run_prime(binding: repos_mod.RepoBinding, wt: Path, repo: str, key: str, timeout: int) -> None:
    env = {**os.environ, "WT": str(wt), "REPO": repo, "KEY": key}
    try:
        result = subprocess.run(binding.prime, shell=True, cwd=wt, env=env,
                                capture_output=True, text=True, timeout=timeout)
    except subprocess.TimeoutExpired:
        raise store.MaestroError(
            f"prime for repo {binding.name!r} ({key}) exceeded its {timeout}s prime_timeout -- "
            f"raise `prime_timeout` in config.toml ([maestro] board-wide, or "
            f"[repos.{binding.name}] to override just this repo) if this repo's cold "
            f"dependency install legitimately takes longer.")
    if result.returncode != 0:
        detail = (result.stderr or result.stdout or "").strip()
        raise store.MaestroError(
            f"prime for repo {binding.name!r} ({key}) failed (rc={result.returncode}): {detail}")


def _worktree_witness_path(wt: Path, *, timeout: int = _GIT_TIMEOUT) -> Path | None:
    """Path to *wt*'s completion witness (`_WORKTREE_COMPLETE_MARKER`), or
    None if *wt* isn't even a usable git worktree yet -- in which case no
    witness could possibly exist. A directory that exists but isn't a real
    git worktree (no index at all, T-44/MTO-1's "no index" repro) makes
    `_git_dir`'s `rev-parse --git-dir` fail non-zero (`check=True`,
    `CalledProcessError`), which reads the same as "no witness" here.

    *timeout* should be `cfg.worktree_timeout` -- this runs unconditionally
    on `worktree_ensure`'s hot path, before any recovery logic, so a
    `TimeoutExpired`/`OSError` probing it is NOT "no witness": that would
    make `worktree_ensure` mistake "we don't know" for "creation never
    finished" and tear down a live, witnessed worktree -- the exact failure
    this ticket exists to close. `_git_dir` wraps that case into
    `store.MaestroError`, which is deliberately NOT caught here and
    propagates up as a loud, non-zero-exit failure instead (T-81 AC5,
    round 2)."""
    if not wt.exists():
        return None
    try:
        return _git_dir(wt, timeout=timeout) / _WORKTREE_COMPLETE_MARKER
    except subprocess.CalledProcessError:
        return None


def worktree_witness_status(wt: Path, *, timeout: int = _GIT_TIMEOUT, index_probe=None) -> dict:
    """T-95: the one predicate that decides whether a witness-less *wt* is a
    pre-T-81 worktree (backfill and treat as complete) or an interrupted
    checkout (still torn down) -- shared by `worktree_ensure`'s write path and
    `health.check_worktree_witness`'s read-only doctor report, so the two
    never drift apart.

    Returns ``{"witnessed": bool, "backfillable": bool, "witness_path": Path | None}``:
      - `witnessed` True: the completion witness already exists on disk --
        nothing to do.
      - `witnessed` False, `backfillable` True: *wt* IS a registered git
        worktree with a real index (`_worktree_has_index`) but has never
        carried a witness -- it predates T-81 (nothing ever wrote one for it),
        not an interrupted `worktree add`. Safe to backfill.
      - `witnessed` False, `backfillable` False: either *wt* isn't a usable
        git worktree at all (`_worktree_witness_path` returned None) or it is
        one but has no index -- MTO-1's interrupted-checkout signature. Must
        still be torn down and rebuilt, never backfilled.
    `witness_path` is the path a witness would live at (or already does),
    None when *wt* isn't even a usable git worktree yet.

    *index_probe*: optional zero-arg callable replacing the `_worktree_has_index`
    probe (see `worktree_health`).
    """
    witness = _worktree_witness_path(wt, timeout=timeout)
    if witness is None:
        return {"witnessed": False, "backfillable": False, "witness_path": None}
    if witness.exists():
        return {"witnessed": True, "backfillable": False, "witness_path": witness}
    backfillable = index_probe() if index_probe else _worktree_has_index(wt, timeout=timeout)
    return {"witnessed": False, "backfillable": backfillable, "witness_path": witness}


def worktree_ensure(cfg: Config, key: str, *, prime_timeout: int | None = None,
                    actor: str = "reconciler") -> dict:
    """Idempotently create-or-adopt *key*'s reconciler worktree, absorb GA-7's
    CLAUDE.local.md/.claude/settings.local.json/node_modules priming, and run
    the resolved repo binding's `prime` command exactly once inside it.

    `prime` comes ONLY from ``repos.resolve()`` (config.toml's ``[repos.<name>]
    prime`` or the ``[maestro] prime`` fallback) -- never a spec front-matter
    field or a ``TicketCreated`` payload, neither of which this function or
    anything it calls ever reads.

    T-90: *prime_timeout* defaults to None, which resolves to the same binding's
    ``prime_timeout`` (config-declared, ``[repos.<name>] prime_timeout`` or the
    ``[maestro] prime_timeout`` fallback -- the same precedence as `prime` itself).
    An explicit kwarg (as the CLI never passes, but a caller/test may) still wins
    over that resolved value. `worktree_timeout` is resolved from the same binding
    too, rather than read off *cfg* directly, so a per-repo override of either
    knob actually reaches its own subprocess.

    Idempotence (T-81, replacing the old `worktree_health`-driven gate): a
    fresh ``git worktree add`` is skipped once *wt* carries the completion
    witness written by `_worktree_create_or_adopt` on its last successful
    run -- NOT once `worktree_health` merely finds the worktree "healthy".
    `worktree_health` is a heuristic (an ordinary mid-refactor `rm` of 50+
    tracked files trips the same "mass deletion" signature a truncated
    checkout does) and cannot tell "this worktree's creation never finished"
    apart from "this is a live worktree in a state the heuristic dislikes" --
    conflating the two used to mean a live worktree holding uncommitted work
    got silently `--force` removed and reported `{"created": True}` on exit 0
    (T-81 finding 1). So (`worktree_witness_status`):
      - Witnessed already -> real no-op path below, as before.
      - Witness-less but `backfillable` (a registered worktree with a real
        index that has simply never carried a witness -- T-95: every
        worktree created before T-81 shipped looks like this, since nothing
        ever backfilled one) -> the witness is written right here, and
        *wt* falls through to the SAME witnessed/health-checked branch
        below as if it had always had one -- never torn down just for
        predating the marker.
      - Witness-less and NOT backfillable (`_worktree_witness_path` found no
        usable git worktree at *wt* at all, or one with no index) -- creation
        genuinely never finished (or *wt* doesn't exist) -- torn down
        (`_cleanup_partial_worktree`, safe: there is nothing completed to
        lose) and recreated.
      - Witnessed (or just backfilled), `worktree_health` healthy -> real
        no-op.
      - Witnessed (or just backfilled), `worktree_health` UNHEALTHY ->
        creation genuinely finished but the worktree now looks wrong (mass
        deletion, no index anymore, ...) -- likely carrying uncommitted work.
        Ensure REFUSES (`store.MaestroError`, no event appended, non-zero CLI
        exit) naming the worktree and the remedy, rather than guessing and
        possibly discarding it; a human inspects and either fixes it in place
        or removes it themselves before re-running `ensure`.
    `prime` is skipped once its own worktree-local marker (under the
    worktree's OWN git dir -- see `_git_dir` -- so it self-cleans when the
    worktree is removed) is present. If a fresh branch can't be created (it
    already exists), the adopt fallback (see `_worktree_create_or_adopt`)
    only fires when *key*'s own event log shows it was already `implementing`
    before -- otherwise it refuses (`store.MaestroError` naming the branch,
    T-44) rather than silently binding this run to a stale branch left by an
    earlier ticket that reused this key. Raises ``store.MaestroError`` --
    never a silent success -- if worktree add/adopt fails or times out
    (`worktree_timeout`), or if `prime` exits non-zero or exceeds
    *prime_timeout*; the CLI wrapper surfaces that as a non-zero exit with the
    repo name and rc in stderr, and appends nothing beyond the base record below,
    so no phase transition follows a failed ensure.

    T-304: creating *branch* appends `events.WORKTREE_BASE_RECORDED` right after
    the `worktree add`, so it stands even if priming then fails. Adopting an
    existing branch or worktree appends nothing.

    AD-6 ``mode = "local"`` bindings have no worktree at all: a successful,
    side-effect-free no-op.
    """
    binding = repos_mod.resolve(cfg, cfg.home, key)
    if binding.mode == "local":
        return {"created": False, "primed": False}
    if not binding.path:
        raise store.MaestroError(f"{key}: repo binding {binding.name!r} has no path configured")

    # T-90: resolved from the binding (per-repo override, else the board-wide
    # default), NOT read off cfg directly -- so a [repos.<name>] override of
    # either knob actually reaches its own subprocess. An explicit kwarg still
    # wins over the resolved worktree_timeout.
    worktree_timeout = binding.worktree_timeout
    effective_prime_timeout = prime_timeout if prime_timeout is not None else binding.prime_timeout

    repo = binding.path
    wt = store.worktree_path(cfg.home, key)
    branch = f"{binding.branch_prefix}{key}"
    status = worktree_witness_status(wt, timeout=worktree_timeout)
    if status["backfillable"]:
        # T-95: a registered git worktree with a real index but no witness --
        # this worktree's creation genuinely finished, it simply predates
        # T-81 (nothing ever wrote one for it). Backfill and fall through to
        # the witnessed/health-checked branch below instead of destroying it.
        witness = status["witness_path"]
        witness.parent.mkdir(parents=True, exist_ok=True)
        witness.write_text(store.iso_now() + "\n", encoding="utf-8")
        status = {**status, "witnessed": True}

    created = False
    if not status["witnessed"]:
        if wt.exists():
            _cleanup_partial_worktree(repo, wt, branch=branch, base=binding.base_branch,
                                      timeout=worktree_timeout)
        _worktree_create_or_adopt(cfg, key, repo, wt, branch, binding.base_branch,
                                  timeout=worktree_timeout,
                                  fetch_timeout=binding.worktree_fetch_timeout, actor=actor)
        created = True
    else:
        health = worktree_health(wt, timeout=worktree_timeout)
        if not health["healthy"]:
            raise store.WorktreeHealthRefused(
                f"{key}: worktree at {wt} already completed creation but now fails its health "
                f"check ({health['reason']}) -- refusing to `--force` remove a worktree that may "
                f"be carrying uncommitted work. Inspect it by hand (e.g. `git -C {wt} status`); "
                f"if it is genuinely broken beyond repair, remove it yourself "
                f"(`git -C {repo} worktree remove --force {wt}`) and re-run "
                f"`maestro worktree ensure {key}`.")

    _prime_worktree_extras(repo, wt, timeout=worktree_timeout)

    primed = False
    if binding.prime:
        marker = _git_dir(wt) / "maestro-primed"
        if not marker.exists():
            _run_prime(binding, wt, repo, key, effective_prime_timeout)
            marker.parent.mkdir(parents=True, exist_ok=True)
            marker.write_text(store.iso_now() + "\n", encoding="utf-8")
            primed = True

    return {"created": created, "primed": primed}


def verify_ac(cfg: Config, key: str, ac_index: int, evidence: dict, *, actor: str = "reconciler") -> str:
    """Attest AC #ac_index (1-based, in spec order) with structured evidence.

    `evidence` must have non-empty `what` (what was run), `where` (file:line or
    test name), and `result` (the observed outcome) fields — a call missing any
    of them is rejected before anything is appended.

    Identified by content hash of the AC's own spec line, not by index, so a
    human edit to that line invalidates the attestation (`acs_unverified` counts
    it again) instead of silently mismatching a different AC at the same index.
    """
    _validate_evidence(evidence)
    spec_path = store.spec_path(cfg.home, key)
    if not spec_path.exists():
        raise store.MaestroError(f"{key}: no spec.md to verify ACs against")
    acs = snap_mod.parse_acs(spec_path.read_text(encoding="utf-8"))
    if not (1 <= ac_index <= len(acs)):
        raise store.MaestroError(f"{key}: AC #{ac_index} out of range (spec has {len(acs)} AC(s))")
    ac_text = acs[ac_index - 1]
    h = snap_mod.ac_hash(ac_text)
    _append(cfg, key, E.AC_VERIFIED,
            {"ac_hash": h, "ac_index": ac_index, "ac_text": ac_text, "evidence": evidence},
            actor=actor, sid=f"acverified-{key}-{h}")
    return h


QA_VERDICTS = {"pass", "fail"}
QA_AXES = {"spec", "standards"}


def _qa_brief_ac_entry(index: int, text: str, tree_key: str, snap) -> dict:
    """One `qa_brief` AC row (T-79): index/text/hash, unchanged, plus -- only
    for an annotated AC -- its annotation and latest current-tree captured
    check, if the verifying stage has already run one at this tree state."""
    h = snap_mod.ac_hash(text)
    entry = {"index": index, "text": text, "ac_hash": h}
    ann = snap_mod.parse_ac_annotation(text)
    if ann is not None:
        entry["annotation"] = {"kind": ann.kind, "raw": ann.raw}
        rec = snap.ac_check_record(tree_key, h)
        if rec is not None:
            entry["captured_check"] = rec
    return entry


def ac_evidence_rows(snap, spec_text: str, tree_key: str | None) -> list[dict]:
    """Read-only per-AC evidence matrix for the TUI (T-167): each current AC
    (spec order) with its self-attestation, spec- and standards-axis QA
    verdicts and latest captured check. *tree_key* is the current tree state,
    or ``None`` when the ticket has no worktree (no check is ever "current").
    Deliberately separate from `qa_brief`, whose packet must not show the
    independent QA agent prior verdicts or attestations."""
    rows = []
    for i, text in enumerate(snap_mod.parse_acs(spec_text), start=1):
        h = snap_mod.ac_hash(text)
        row = _qa_brief_ac_entry(i, text, tree_key or "", snap)
        row.pop("captured_check", None)
        row["self"] = snap.ac_verified.get(h)
        row["qa_spec"] = snap.qa_verdicts.get(h)
        row["qa_std"] = snap.qa_verdicts_standards.get(h)
        check = None
        if "annotation" in row:
            for tk, recs in snap.ac_checks.items():  # fold order: last holder wins
                if h in recs:
                    check = {"tree_key": tk, "current": tree_key is not None and tk == tree_key,
                             **recs[h]}
        row["check"] = check
        rows.append(row)
    return rows


def qa_brief(cfg: Config, key: str) -> dict:
    """Build the Implementer->QA hand-off packet for *key*, deterministically.

    Read-only: appends no event and mutates nothing, so it is safe to call on
    every QA round and safe to retry.

    The hand-off used to be assembled by the implementer itself -- run
    `git diff`, then re-type the AC list and that diff text into the QA
    sub-agent's prompt. That is the one step of the loop with no plumbing
    behind it, and a weaker model drops it: the sub-agent gets an empty or
    truncated diff and verdicts against nothing. Minting the packet here makes
    the briefing a CLI result the QA agent reads, not prose the implementer has
    to marshal -- the same reason `verify_ac`/`record_qa_verdict` own AC
    indexing rather than trusting an agent to count.

    The diff is taken in `dispatcher._worker_cwd` -- the ticket's worktree when
    one exists, else its resolved repo binding -- so the packet always describes
    the tree the reconciler is actually working in, and against the binding's
    own `base_branch` rather than an assumed "main".
    """
    from .dispatcher import _worker_cwd

    spec_file = store.spec_path(cfg.home, key)
    if not spec_file.exists():
        raise store.MaestroError(f"{key}: no spec.md to brief QA against")
    spec_text = spec_file.read_text(encoding="utf-8")
    # T-80: `has_acs` (not a bare `parse_acs` truthiness check) -- a spec whose
    # AC section parses to one entry with empty/whitespace-only text (the seed
    # template's own dangling "- [ ] ") must refuse here too, not just a spec
    # that parses to no entries at all; minting a QA packet with one blank AC
    # is exactly the empty-packet shape this refusal exists to prevent.
    if not snap_mod.has_acs(spec_text):
        raise store.MaestroError(f"{key}: spec.md has no acceptance criteria to check")
    acs = snap_mod.parse_acs(spec_text)

    binding = repos_mod.resolve(cfg, cfg.home, key)
    base = binding.base_branch
    cwd = _worker_cwd(cfg, key)
    diff, base_ref, ahead, stderr = _qa_diff(cwd, base)
    tree_key = _tree_state_key(cwd, timeout=binding.worktree_timeout)
    snap = snap_mod.load(cfg.home, key)
    return {
        "key": key,
        # T-79: each AC's own `test:`/`check:` annotation (if any) plus its
        # latest CURRENT-tree captured check, so QA can audit test-vs-AC
        # fidelity -- does the named test's assertions actually match the AC's
        # words? -- instead of re-deriving that from the raw diff every time.
        # An unannotated AC carries neither key, unchanged from before.
        "acs": [_qa_brief_ac_entry(i, t, tree_key, snap) for i, t in enumerate(acs, start=1)],
        "phase": snap.phase,
        "pr_number": snap.pr_number,
        "inbox_pending": len(inbox.pending(cfg.home, key)),
        "base_ref": base_ref,
        "cwd": str(cwd),
        "diff": diff,
        "diff_empty": not diff.strip(),
        # Disambiguates the two very different states that both yield an empty
        # diff: nothing implemented yet (0 commits) vs. work already merged into
        # the base (>0 commits, content identical). A QA agent that can't tell
        # them apart verdicts "fail -- nothing changed" on finished work.
        "commits_ahead": ahead,
        "warning": stderr or None,
    }


def write_qa_packet(cfg: Config, key: str) -> dict:
    """Persist `qa_brief` to ``derived/qa-brief/<KEY>/{packet.json,diff.patch}``
    and return a bounded index: the packet minus its diff, plus both paths and
    the diff's size. QA reads those files in full instead of an ad-hoc diff."""
    packet = qa_brief(cfg, key)
    out_dir = cfg.home / "derived" / "qa-brief" / store.validate_key(key)
    diff = packet["diff"]
    store.atomic_write(out_dir / "diff.patch", diff)
    store.atomic_write(out_dir / "packet.json", json.dumps(packet, indent=2) + "\n")
    index = {k: v for k, v in packet.items() if k != "diff"}
    index.update(packet_path=str(out_dir / "packet.json"), diff_path=str(out_dir / "diff.patch"),
                 diff_lines=len(diff.splitlines()), diff_bytes=len(diff.encode("utf-8")))
    return index


def _qa_diff(cwd, base: str) -> tuple[str, str, int, str]:
    """``git diff`` for the QA packet, preferring ``origin/<base>`` over ``<base>``.

    Diffs against the MERGE-BASE, not the base tip and not ``<base>...HEAD``.
    Each of the obvious forms is wrong in a way that misleads QA:

    - ``git diff origin/<base> --`` (what the skill ran) compares the worktree to
      the base TIP, so every commit that landed on the base after branching leaks
      in as inverted noise. Measured on a real dogfood worktree: 72,573 bytes
      against 10,876 for the same one-commit branch.
    - ``git diff origin/<base>...HEAD`` excludes that noise but is a
      commit-to-commit diff, so it silently DROPS uncommitted work -- and
      mid-`implementing` the agent frequently has not committed yet. QA would be
      briefed with an empty diff on a tree full of changes.

    ``git diff <merge-base> --`` gets both: everything this branch changed,
    committed or not, with no base advancement.

    Returns ``(diff, base_ref_used, commits_ahead, stderr)``. A worktree with no
    fetched ``origin/<base>`` (a fresh clone, an offline box) falls back to the
    local branch, then to the base tip if no merge-base exists, rather than
    raising -- an empty diff with a warning routes back to `implementing`,
    whereas an exception would fail the whole reconcile step.
    """
    import subprocess

    def _git(*args):
        return subprocess.run(["git", "-C", str(cwd), *args],
                              capture_output=True, text=True)

    proc = None
    for ref in (f"origin/{base}", base):
        mb = _git("merge-base", ref, "HEAD")
        anchor = mb.stdout.strip() if mb.returncode == 0 and mb.stdout.strip() else ref
        proc = _git("diff", anchor, "--")
        if proc.returncode == 0:
            count = _git("rev-list", "--count", f"{ref}..HEAD")
            ahead = int(count.stdout.strip() or 0) if count.returncode == 0 else 0
            return proc.stdout + _untracked_diff(_git), ref, ahead, ""
    return "", base, 0, ((proc.stderr if proc else "") or "").strip()[:400]


# A brand-new file the implementer has not `git add`-ed yet is invisible to
# `git diff` at any anchor -- and "add the new module + its test" is the single
# most common shape of an implementing step. Briefing QA without them produces
# the exact false FAIL ("no test was added") this verb exists to prevent.
_UNTRACKED_FILE_CAP = 50


def _untracked_diff(_git) -> str:
    """Diff hunks for untracked, non-ignored files, appended to the packet.

    Uses ``git diff --no-index /dev/null <path>``, which renders a real
    add-file hunk WITHOUT touching the index -- `git add -N` would have made
    this verb a mutation. ``--no-index`` exits 1 when the files differ (the
    normal case here), so only exit >1 counts as an error.
    """
    listed = _git("ls-files", "--others", "--exclude-standard")
    if listed.returncode != 0:
        return ""
    paths = [p for p in listed.stdout.splitlines() if p.strip()]
    if not paths:
        return ""
    out = []
    for path in paths[:_UNTRACKED_FILE_CAP]:
        d = _git("diff", "--no-index", "--", "/dev/null", path)
        if d.returncode <= 1 and d.stdout:
            out.append(d.stdout)
    if len(paths) > _UNTRACKED_FILE_CAP:
        out.append(f"\n[maestro] {len(paths) - _UNTRACKED_FILE_CAP} further untracked "
                   f"file(s) omitted from this packet\n")
    return "".join(out)


# RB-12: how long a real `cfg.test_command` subprocess may run before
# `capture_tests` gives up and records it as a failure -- generous, same
# posture as `worktree_timeout` (MTO-1): a killed-mid-run suite must read as
# "failed", never wedge the reconciler that's waiting on it.
_TEST_RUN_TIMEOUT = 1800  # seconds


def _tree_state_key(cwd: Path, *, timeout: int = _GIT_TIMEOUT) -> str:
    """"<HEAD sha>:<hash of the dirty tree>" at *cwd* -- the RB-12 gate's
    binding key, chosen so it changes exactly when the code does (the spec's
    "bind the record to the tree, not the ticket" note): a passing capture
    from before one more edit never matches after it. The dirty half covers
    both tracked changes (`git diff HEAD`) and untracked new files (the same
    `_untracked_diff` helper `_qa_diff` briefs QA with), so a brand-new,
    not-yet-`git add`-ed file still moves the key. A non-git *cwd* (rev-parse
    fails) degrades to an all-empty key rather than raising -- `capture_tests`
    is never called for a `mode: local` binding, so this is a defensive
    fallback, not an expected path.

    *timeout* defaults to the short plumbing `_GIT_TIMEOUT`, but `git diff
    HEAD` plus the untracked-file walk are real tree-walking work, not the
    fast rev-parse/status this default was sized for -- a caller with a repo
    binding in hand should pass its `worktree_timeout` (same posture as
    `worktree_health`/MTO-1: a large monorepo measured well past 30s here).
    """
    def _git(*args):
        return subprocess.run(["git", "-C", str(cwd), *args],
                              capture_output=True, text=True, timeout=timeout)

    head = _git("rev-parse", "HEAD")
    sha = head.stdout.strip() if head.returncode == 0 else ""
    dirty = _git("diff", "HEAD", "--")
    dirty_text = (dirty.stdout if dirty.returncode == 0 else "") + _untracked_diff(_git)
    return f"{sha}:{content_hash(dirty_text)}"


# RB-14: bounded tail of a failing run's combined stdout+stderr kept on its
# TestRunCaptured event -- generous enough to show the actual pytest failure
# (a traceback, an assertion diff), capped so a giant red log can never bloat
# the append-only event log the way an unbounded one would (spec Notes: "bound
# the size"). A passing run carries no excerpt at all -- nothing to show.
_EXCERPT_TAIL_CHARS = 4000


def _bounded_excerpt(output: str) -> str:
    if not output:
        return ""
    return output[-_EXCERPT_TAIL_CHARS:]


def _record_test_run(cfg: Config, key: str, *, tree_key: str, command: str,
                      exit_code: int, output: str, actor: str) -> dict:
    """Append one TestRunCaptured event -- the single place BOTH the
    synchronous, agent-invoked `capture_tests` below and the dispatcher-owned
    async runner (`dispatcher.sync_test_runs`/`_fold_test_run`, RB-14) build
    the payload, so the two callers can never drift on what fields a captured
    run carries. `output` is the run's combined stdout+stderr; only a bounded
    tail is kept, and only on a failing run (see `_bounded_excerpt`)."""
    passed = exit_code == 0
    payload = {"tree_key": tree_key, "command": command, "exit_code": exit_code, "passed": passed}
    if not passed:
        payload["failure_excerpt"] = _bounded_excerpt(output)
    _append(cfg, key, E.TEST_RUN_CAPTURED, payload, actor=actor,
            sid=f"testrun-{key}-{tree_key}-{content_hash(command)}")
    return payload


def capture_tests(cfg: Config, key: str, *, actor: str = "reconciler") -> dict:
    """Run *key*'s resolved `test_command` (T-83: its repo's own override, or
    the board-wide `[maestro] test_command` default -- see
    `repos.resolve(...).test_command`) for real -- a subprocess, ITS OWN exit code
    -- at *key*'s current tree state, and record the result as a
    TestRunCaptured event. This is the only thing `_tests_stale_reason`
    (consulted by `set_phase`'s `implementing -> qa`/`verifying` redirect)
    ever trusts; a Note, a `verify-ac`, or any other free-text claim of "tests
    pass" satisfies nothing (RB-12: "the evidence must be captured, never
    claimed"). RB-14 made calling this manually optional -- the dispatcher's
    own `sync_test_runs` tick now does the same thing asynchronously once a
    ticket reaches `verifying` -- but it stays available (and this caching
    rule keeps it cheap to call anyway, e.g. a human checking early).

    Caching -- the chosen rule for "do not run the suite on every sweep": if a
    record already exists for this exact tree_key (HEAD sha + a hash of the
    dirty tree, see `_tree_state_key`), the command is NOT re-run at all; the
    existing record is returned as-is. Only a tree state maestro has never
    captured before triggers a real subprocess call, so a matching tree state
    across repeated calls (e.g. two dispatcher sweeps back to back) costs
    exactly one suite run, not one per call.

    No-ops (`{"skipped": "..."}`, no event appended) when no `test_command`
    resolves for *key* (the gate is disabled for it) or *key*'s repo binding
    is `mode: local` (AD-6 -- a plain, non-git target with no suite to run).
    """
    binding = repos_mod.resolve(cfg, cfg.home, key)
    if not binding.test_command:
        return {"skipped": "unconfigured"}
    if binding.mode == "local":
        return {"skipped": "local"}
    from .dispatcher import _worker_cwd  # lazy: avoid a module-load cycle, mirrors qa_brief

    cwd = _worker_cwd(cfg, key)
    tree_key = _tree_state_key(cwd, timeout=binding.worktree_timeout)
    snap = snap_mod.load(cfg.home, key)
    cached = snap.test_runs.get(tree_key)
    if cached is not None:
        return {**cached, "tree_key": tree_key, "cached": True}
    try:
        proc = subprocess.run(binding.test_command, shell=True, cwd=cwd,
                              capture_output=True, text=True, timeout=_TEST_RUN_TIMEOUT,
                              env=config_mod.scrubbed_env(cfg))
        exit_code = proc.returncode
        output = (proc.stdout or "") + (proc.stderr or "")
    except subprocess.TimeoutExpired:
        exit_code = -1
        output = "[maestro] test run timed out after " + str(_TEST_RUN_TIMEOUT) + "s"
    payload = _record_test_run(cfg, key, tree_key=tree_key, command=binding.test_command,
                               exit_code=exit_code, output=output, actor=actor)
    return {**payload, "cached": False}


def _record_ac_check(cfg: Config, key: str, *, tree_key: str, h: str, ac_index: int, ac_text: str,
                     kind: str, command: str, exit_code: int, output: str, actor: str) -> dict:
    """Append one AcCheckCaptured event -- the per-AC counterpart to
    `_record_test_run`, same shape/idempotency rule (T-79)."""
    passed = exit_code == 0
    payload = {"tree_key": tree_key, "ac_hash": h, "ac_index": ac_index, "ac_text": ac_text,
               "kind": kind, "command": command, "exit_code": exit_code, "passed": passed}
    if not passed:
        payload["failure_excerpt"] = _bounded_excerpt(output)
    _append(cfg, key, E.AC_CHECK_CAPTURED, payload, actor=actor,
            sid=f"accheck-{key}-{tree_key}-{h}")
    return payload


def _run_shell(command: str, cwd: Path, env: dict | None = None) -> tuple[int, str]:
    """*env* (T-144) is the caller's already-scrubbed child env
    (`config.scrubbed_env`) -- an AC `check:` command runs with the same
    secret-free env a test run does, never the raw ambient one. None (a caller
    that hasn't been updated) falls back to the ambient environment,
    byte-identical to before this ticket."""
    try:
        proc = subprocess.run(command, shell=True, cwd=cwd,
                              capture_output=True, text=True, timeout=_TEST_RUN_TIMEOUT,
                              env=env)
        return proc.returncode, (proc.stdout or "") + (proc.stderr or "")
    except subprocess.TimeoutExpired:
        return -1, f"[maestro] check timed out after {_TEST_RUN_TIMEOUT}s"


def _path_diff(cwd: Path, base: str, rel_path: str) -> str:
    """The branch's diff against *base*, restricted to *rel_path* -- covers
    both a tracked, modified file (anchored at the merge-base, same rule as
    `_qa_diff`, so base-advancement never leaks in) and a brand-new, not-yet
    `git add`-ed file (via `git diff --no-index`, same as `_untracked_diff`)."""
    def _git(*args):
        return subprocess.run(["git", "-C", str(cwd), *args],
                              capture_output=True, text=True, timeout=_GIT_TIMEOUT)

    tracked = _git("ls-files", "--error-unmatch", "--", rel_path).returncode == 0
    if tracked:
        for ref in (f"origin/{base}", base):
            mb = _git("merge-base", ref, "HEAD")
            anchor = mb.stdout.strip() if mb.returncode == 0 and mb.stdout.strip() else ref
            proc = _git("diff", anchor, "--", rel_path)
            if proc.returncode == 0:
                return proc.stdout
        return ""
    d = _git("diff", "--no-index", "--", "/dev/null", rel_path)
    return d.stdout if d.returncode <= 1 else ""


def _diff_numstat_files(cwd: Path, base: str) -> list[int]:
    """Per-file lines changed (additions + deletions) in *cwd*'s committed diff against
    *base* -- ``git diff --numstat <ref>...HEAD`` (the spec's own literal
    recommendation; the ``...`` form already diffs from the merge-base, same
    anchor `_qa_diff`/`_path_diff` compute by hand). Prefers ``origin/<base>``,
    falling back to the local ``<base>`` when it isn't fetched. Fails OPEN
    (returns 0, i.e. "never exceeds") on any git failure -- this is a UX gate
    on top of PR creation, not a correctness invariant, so a broken git must
    never block `implementing` from opening its PR."""
    def _git(*args: str):
        try:
            return subprocess.run(["git", "-C", str(cwd), *args],
                                  capture_output=True, text=True, timeout=_GIT_TIMEOUT)
        except (OSError, subprocess.SubprocessError):
            return None

    proc = None
    for ref in (f"origin/{base}", base):
        proc = _git("diff", "--numstat", f"{ref}...HEAD")
        if proc is not None and proc.returncode == 0:
            break
    if proc is None or proc.returncode != 0:
        return []
    counts: list[int] = []
    for line in proc.stdout.splitlines():
        added, removed = (line.split("\t", 2) + ["", ""])[:2]
        try:
            counts.append(int(added) + int(removed))
        except ValueError:
            continue  # a binary file renders "-\t-\t<path>" -- not a line count
    return counts


# A proposed split entry must be at least this fraction of the largest entry.
_SPLIT_MIN_RATIO = 3


def _split_viable(file_counts: list[int]) -> bool:
    """True when the files can be grouped into >=2 entries whose smallest is
    >= 1/`_SPLIT_MIN_RATIO` of the largest. Greedy: for each entry count k,
    assign files largest-first to the lightest entry and check the ratio. A
    single file is never viable."""
    files = sorted((c for c in file_counts if c > 0), reverse=True)
    for k in range(2, len(files) + 1):
        bins = [0] * k
        for c in files:
            bins[bins.index(min(bins))] += c
        if min(bins) * _SPLIT_MIN_RATIO >= max(bins):
            return True
    return False


def pr_size(cfg: Config, key: str) -> dict:
    """T-126: *key*'s worktree diff size vs its resolved base branch, and
    whether it exceeds the resolved `pr_split_threshold` -- the deterministic
    measurement the `implementing` skill checks before `gh pr create` (and
    before pushing further commits to an already-open PR) instead of
    eyeballing the diff itself. threshold 0 means the check is disabled:
    `exceeds` is always False regardless of size. `tree` is a short hash of
    the current tree state (same `_tree_state_key` + `content_hash[:8]` idiom
    as the H4 test-deletion gate's own qid) -- the skill binds a split
    proposal's `--qid` to it so an already-answered proposal for this exact
    tree passes straight through and a new tree (a further commit)
    re-evaluates from scratch. T-129: once the ticket already has an open PR
    (`pr_number` set, or a non-empty `pr_stack`), the check is skipped --
    `exceeds` is forced False and `skipped: "pr_open"` is added -- since the
    split-vs-single-PR decision only makes sense before the first PR exists;
    a fix/review/conflict round on an already-open PR must never trigger a
    split proposal against a PR reviewers are already working.
    `split_viable` is True only when `exceeds` and a balanced file-level
    split exists (see `_split_viable`)."""
    from .dispatcher import _worker_cwd  # lazy: avoid a module-load cycle, mirrors qa_brief
    binding = repos_mod.resolve(cfg, cfg.home, key)
    cwd = _worker_cwd(cfg, key)
    file_counts = _diff_numstat_files(cwd, binding.base_branch or "main")
    lines_changed = sum(file_counts)
    threshold = binding.pr_split_threshold
    tree_key = _tree_state_key(cwd, timeout=binding.worktree_timeout)
    # T-129: once a PR is open (or a split stack has its first entry open),
    # a later fix/review/conflict round pushing the diff over threshold must
    # never trigger a split proposal against a PR reviewers are already
    # working -- the check is only meaningful before the *first* PR exists.
    snap = snap_mod.load(cfg.home, key)
    if snap.pr_number is not None or snap.pr_stack:
        return {
            "lines_changed": lines_changed,
            "threshold": threshold,
            "exceeds": False,
            "split_viable": False,
            "tree": content_hash(tree_key)[:8],
            "skipped": "pr_open",
        }
    exceeds = bool(threshold) and lines_changed > threshold
    return {
        "lines_changed": lines_changed,
        "threshold": threshold,
        "exceeds": exceeds,
        "split_viable": exceeds and _split_viable(file_counts),
        "tree": content_hash(tree_key)[:8],
    }


# T-128: a reply must be short enough for a person to read at a glance -- the
# spec's own example limit.
REPLY_BODY_MAX_CHARS = 600

# A raw pasted content-hash -- both an AC-hash (snapshot.ac_hash) and a
# step-id (idempotency.step_id) are 16 lowercase hex chars -- has no meaning to
# a human reviewer and is a sign the reply was copy-pasted from internal
# reasoning rather than written for them.
_JARGON_HASH_RE = re.compile(r"\b[0-9a-f]{16}\b")
# The literal terms the spec names, in case the WORD leaks in rather than a
# raw hash value.
_JARGON_PHRASES = ("ac-hash", "ac_hash", "step id", "step-id", "step_id")
# Only the HYPHENATED phase names -- "awaiting-human", "awaiting-ci",
# "in-review" -- are unambiguous internal jargon; the single-word ones
# ("ready", "done", "qa", ...) double as ordinary English a genuine
# reviewer-facing reply needs to be able to say, so they are deliberately
# NOT blocked here.
_JARGON_PHASE_NAMES = tuple(p.value for p in Phase if "-" in p.value)


def _validate_reply_body(body: str) -> None:
    if not body or not body.strip():
        raise store.MaestroError("reply-review: --body must not be empty")
    if len(body) > REPLY_BODY_MAX_CHARS:
        raise store.MaestroError(
            f"reply-review: body is {len(body)} chars, over the {REPLY_BODY_MAX_CHARS}-char "
            f"limit -- a review reply must be short enough for a person to read at a glance")
    lowered = body.lower()
    if _JARGON_HASH_RE.search(lowered):
        raise store.MaestroError(
            "reply-review: body contains a raw content-hash (an AC-hash or step-id) -- cite "
            "the commit sha or a plain description instead, never an internal id")
    for phrase in _JARGON_PHRASES:
        if phrase in lowered:
            raise store.MaestroError(
                f"reply-review: body contains internal jargon ({phrase!r}) -- rewrite in "
                f"plain language for the reviewer")
    for name in _JARGON_PHASE_NAMES:
        if re.search(rf"(?<![\w-]){re.escape(name)}(?![\w-])", lowered):
            raise store.MaestroError(
                f"reply-review: body contains an internal phase name ({name!r}) -- rewrite "
                f"in plain language for the reviewer")


def _head_sha(cwd: Path, *, timeout: int = _GIT_TIMEOUT) -> str:
    """HEAD commit sha at *cwd* -- the tree-sha half of `reply_review`'s
    (comment_id, tree_sha) idempotency key, and the sha its reply body cites.
    Empty string on any git failure (an unborn HEAD, no repo at all) -- the
    caller treats that as unresolvable rather than posting with a broken key."""
    try:
        proc = subprocess.run(["git", "-C", str(cwd), "rev-parse", "HEAD"],
                              capture_output=True, text=True, timeout=timeout)
    except (OSError, subprocess.SubprocessError):
        return ""
    return proc.stdout.strip() if proc.returncode == 0 else ""


def reply_review(cfg: Config, key: str, comment_id: str, body: str, *,
                 actor: str = "reconciler") -> dict:
    """T-128: reply to one PR review comment IN ITS OWN THREAD, through the VCS
    provider -- never an improvised new top-level comment, which is what the
    `implementing` skill used to open by hand. An `inline-<id>` comment_id
    (the shape `providers.cli.GitHubCliVCS._inline_review_comments` mints)
    threads the reply under that inline comment via the `/replies` endpoint
    (`VCS.reply_to_review_comment`). Any other id -- a review body or a plain
    PR comment -- has no thread to reply in and is refused (T-148): a
    top-level PR comment is noise, so that feedback is answered by a code
    change (or a Note), never a post.

    Idempotent per (comment_id, tree_sha): checked against `snap.
    review_replies` (folded from prior `ReviewReplyPosted` events) BEFORE the
    real VCS call, so a re-spawned reconciler at the SAME tree state (the
    worker cwd's HEAD sha unchanged) never posts a duplicate reply. A further
    commit moves the tree_sha and is treated as a fresh reply -- same idiom as
    the H4/T-126 tree-state-keyed gates.
    """
    _validate_reply_body(body)
    if not comment_id or not comment_id.strip():
        raise store.MaestroError("reply-review: --comment-id must not be empty")
    if not comment_id.startswith("inline-"):
        raise store.MaestroError(
            f"{key}: reply-review: {comment_id!r} is not an inline review comment "
            f"(expected 'inline-<id>'); only inline comments have a thread to reply in -- "
            f"address other feedback with a code change or a Note, not a PR comment")

    snap = snap_mod.load(cfg.home, key)
    if not snap.pr_number:
        raise store.MaestroError(f"{key}: reply-review: no open PR to reply on (pr_number unset)")

    from .dispatcher import _worker_cwd, resolve_credential  # lazy: avoid a module-load cycle
    binding = repos_mod.resolve(cfg, cfg.home, key)
    cwd = _worker_cwd(cfg, key)
    tree_sha = _head_sha(cwd, timeout=binding.worktree_timeout)
    if not tree_sha:
        raise store.MaestroError(
            f"{key}: reply-review: could not resolve HEAD sha at {cwd} -- needed for both the "
            f"reply's idempotency key and the commit sha it cites")

    if tree_sha in snap.review_replies.get(comment_id, []):
        return {"posted": False, "reason": "already replied at this tree state",
                "comment_id": comment_id, "tree_sha": tree_sha}

    cred = resolve_credential(binding, {})
    if not cred.ok:
        raise store.MaestroError(
            f"{key}: reply-review: credential resolution failed ({cred.error})")

    from . import providers
    repo_slug = repos_mod.resolve_vcs_slug(cfg, snap)
    vcs = providers.get_vcs(cfg)

    # In a stack, a comment can sit on a later entry's PR than snap.pr_number;
    # its feedback event records which one.
    reply_pr = snap.pr_number
    for ev in reversed(event_log.read(cfg.home, key)):
        p = ev.get("payload") or {}
        if (ev.get("type") == E.REVIEW_FEEDBACK_RECEIVED
                and p.get("comment_id") == comment_id and p.get("pr_number")):
            reply_pr = p["pr_number"]
            break

    result = vcs.reply_to_review_comment(reply_pr, comment_id[len("inline-"):], body,
                                         repo=repo_slug, env=cred.env)

    if not result.get("ok"):
        raise store.MaestroError(
            f"{key}: reply-review: failed to post ({result.get('error', 'unknown')})")

    posted_id = result.get("id")
    _append(cfg, key, E.REVIEW_REPLY_POSTED,
            {"comment_id": comment_id, "tree_sha": tree_sha, "kind": "inline", "body": body,
             **({"posted_id": posted_id} if posted_id else {})},
            actor=actor, sid=f"reply-{key}-{comment_id}-{tree_sha}")
    return {"posted": True, "kind": "inline", "comment_id": comment_id, "tree_sha": tree_sha}


def _diff_added_test_names(cwd: Path, base: str, rel_path: str,
                           profile: "testlang.LanguageProfile") -> set[str]:
    """Test names newly introduced (an added line matching *profile*'s own
    `added_re`) by the branch's diff against *base*, restricted to
    *rel_path* -- what a `test:` annotation's gate actually checks presence
    against, never just "exists on disk" (that reproduces the T-55 seq-130
    false-attestation class: a green suite whose diff never actually added
    the named test). T-84: *profile* is the caller's already-resolved
    per-key language table entry (`testlang.resolve(binding.language)`),
    never a module-level regex -- the sole per-language selection point."""
    diff_text = _path_diff(cwd, base, rel_path)
    return {m.group(1) for line in diff_text.splitlines() if (m := profile.added_re.match(line))}


def _run_named_test(profile: "testlang.LanguageProfile", test_command: str, cwd: Path,
                    base: str, ann: "snap_mod.AcAnnotation",
                    test_selector: str | None = None,
                    env: dict | None = None) -> tuple[str, int, str]:
    """Run (or refuse to run) a `test:` annotation's check -- returns
    ``(command, exit_code, output)``, mirroring `_run_shell`'s shape so
    `run_ac_checks` can record either uniformly. *test_command* is the
    caller's already-resolved per-key command (T-83: `binding.test_command`),
    never `cfg.test_command` directly. *profile* (T-84) is the caller's
    already-resolved language table entry -- extraction (`added_re`) always
    comes from it. *test_selector* (T-98, `binding.test_selector`) is the
    caller's already-resolved, optional per-repo invocation OVERRIDE --
    selector syntax (pytest `path::id`, `go test -run`, jest `-t`, or a
    custom template) comes from `testlang.selector_for(profile,
    test_selector)`, never hardcoded here.

    Presence in the diff is checked FIRST, before anything is ever run: a
    named test (`::<id>` form -- for python, matched by its leaf name to
    allow a class-scoped `Class::test_method`) or, for a bare file-path
    form, ANY added test in that file, must actually be part of this diff --
    a suite that happens to pass with an untouched, pre-existing test of the
    same name satisfies nothing (T-79 AC4 / the T-55 class). The presence
    check is entirely name-based (unaffected by shell-quoting), so it always
    runs before the selector is ever composed."""
    added = _diff_added_test_names(cwd, base, ann.path, profile)
    formatter = testlang.selector_for(profile, test_selector)
    if ann.test_id:
        names = [ann.test_id]
        leaf = ann.test_id.rsplit("::", 1)[-1]
        not_found = leaf not in added
        not_found_msg = (
            f"[maestro] {ann.path}::{ann.test_id} not found among tests added by "
            f"this diff in {ann.path} -- a passing suite alone does not satisfy a "
            "test: annotation")
    else:
        names = sorted(added)
        not_found = not added
        not_found_msg = (
            f"[maestro] no test added by this diff in {ann.path} -- a passing "
            f"suite alone does not satisfy a test: annotation")

    # T-98: composed through the resolved selector even in the "nothing to run"
    # cases below (never the hardcoded `f"{test_command} {ann.path}"` pytest
    # shape) -- this is display-only (the command recorded on a failing check
    # and shown to the implementer), never executed when not_found is True.
    try:
        command = formatter(test_command, ann.path, names)
    except testlang.UnsafeTestName as exc:
        return (f"{test_command} {ann.path}", 1,
                f"[maestro] refusing to run -- test name {exc.args[0]!r} contains "
                "character(s) unsafe to interpolate into this repo's test_selector "
                "shell command")

    if not_found:
        return command, 1, not_found_msg

    exit_code, output = _run_shell(command, cwd, env)
    return command, exit_code, output


def run_ac_checks(cfg: Config, key: str, cwd: Path, *, actor: str = "dispatcher") -> dict:
    """Run every ANNOTATED AC's own `test:`/`check:` check at *cwd*'s current tree
    state, and record each as an AcCheckCaptured event -- the per-AC counterpart
    to `capture_tests`'s whole-suite run.

    Called by `dispatcher._route_test_run` only once the suite itself is green;
    never spawns an agent session, exactly like `capture_tests` (a plain
    `subprocess.run` in the dispatcher process). Cached per (tree_key, ac_hash):
    a tree state already checked is re-read, not re-run. No-op
    (`{"all_passed": True, "checked": [], "summary": "", "unsupported": []}`)
    when the spec has no acs section or no AC carries an annotation.

    A `test:` annotation's added/deleted-name extraction and selector syntax are
    selected per `binding.language` (`testlang.resolve_strict`), never hardcoded
    to pytest. `binding.language` is fail-closed at `config.load()`, so
    `UnsupportedLanguage` should not occur here; it is caught anyway as defense
    in depth. An UNSET `language` whose guess (the annotation path's extension)
    contradicts the python default raises `MismatchedLanguage`, caught the same
    way. Either is surfaced via the `"unsupported"` key instead of running a
    check against the wrong language's regex; `_route_test_run` turns a
    non-empty `"unsupported"` into one `ops.fail(..., dead_letter=True)`.

    `binding.language` is the EXTRACTION axis only. `binding.test_selector`
    (also fail-closed at `config.load()`) is the orthogonal INVOCATION axis:
    unset, `_run_named_test` composes through the resolved profile's
    `format_selector`; set, it overrides only how a named test is run, never
    which names are extracted from the diff.
    """
    spec_path = store.spec_path(cfg.home, key)
    if not spec_path.exists():
        return {"all_passed": True, "checked": [], "summary": "", "unsupported": []}
    text = spec_path.read_text(encoding="utf-8")
    acs = snap_mod.parse_acs(text)
    binding = repos_mod.resolve(cfg, cfg.home, key)
    if binding.mode == "local":  # defensive -- verifying never reaches mode:local
        return {"all_passed": True, "checked": [], "summary": "", "unsupported": []}
    base = binding.base_branch
    tree_key = _tree_state_key(cwd, timeout=binding.worktree_timeout)
    snap = snap_mod.load(cfg.home, key)
    cached = snap.ac_checks.get(tree_key, {})
    env = config_mod.scrubbed_env(cfg)  # T-144: every AC check: /test: run scrubbed, not ambient

    all_passed = True
    failures = []
    checked = []
    unsupported = []
    for i, t in enumerate(acs, start=1):
        ann = snap_mod.parse_ac_annotation(t)
        if ann is None:
            continue
        h = snap_mod.ac_hash(t)
        rec = cached.get(h)
        if rec is None:
            if ann.kind == "check":
                command = ann.command
                exit_code, output = _run_shell(ann.command, cwd, env)
            else:
                try:
                    # T-96: resolve_strict, not resolve -- an UNSET language
                    # whose guess (this annotation's own path extension, or
                    # the repo root's marker files) contradicts the silent
                    # python default must fail closed here too, not just an
                    # explicitly-set-but-unrecognized value.
                    profile = testlang.resolve_strict(binding.language, ann_path=ann.path,
                                                      repo_root=cwd)
                except (testlang.UnsupportedLanguage, testlang.MismatchedLanguage) as exc:
                    unsupported.append({"ac_index": i, "ac_hash": h,
                                        "language": binding.language, "error": str(exc)})
                    continue
                command, exit_code, output = _run_named_test(profile, binding.test_command,
                                                              cwd, base, ann,
                                                              test_selector=binding.test_selector,
                                                              env=env)
            rec = _record_ac_check(cfg, key, tree_key=tree_key, h=h, ac_index=i, ac_text=t,
                                   kind=ann.kind, command=command, exit_code=exit_code,
                                   output=output, actor=actor)
        checked.append({"ac_index": i, "ac_hash": h, "passed": rec["passed"]})
        if not rec["passed"]:
            all_passed = False
            failures.append(f"AC#{i} ({ann.kind}): "
                            f"{rec.get('failure_excerpt') or ('exit ' + str(rec['exit_code']))}")
    return {"all_passed": all_passed and not unsupported, "checked": checked,
            "summary": "; ".join(failures)[:2000], "unsupported": unsupported}


def record_qa_verdict(cfg: Config, key: str, ac_index: int, verdict: str, evidence: str, *,
                       axis: str = "spec", actor: str = "reconciler-qa") -> str:
    """Record an *independent* QA re-check of AC #ac_index (1-based, in spec
    order) — the counterpart to `verify_ac`'s self-attestation, meant to be
    called by a separate agent that did not write the implementation.

    `axis` (T-23) distinguishes *what* was re-checked: "spec" (default — does
    the diff satisfy this AC? the AD-4 behavior, unchanged) or "standards" (does
    the diff follow CLAUDE.md conventions + a Fowler-smell baseline? config-gated
    by `qa_standards_axis`, advisory only). The two axes fold into separate
    snapshot buckets (see snapshot.Snapshot.qa_verdicts / qa_verdicts_standards)
    and are never reranked against each other; only a "spec" fail blocks
    `set-phase awaiting-ci` (see `_refuse_if_qa_failing`).

    Content-hash keyed like `verify_ac`, but the step id also folds in the
    current `observed_seq`: unlike a self-attestation, the *same* AC is
    expected to be re-verdicted after each fix-and-retry round, so a later
    call (once the log has moved on) must record a new event rather than
    collapse into the first one.

    T-85: refuses (raises `MaestroError`, NO event appended) when the ticket's
    folded phase is not `qa`, unless `cfg.qa_phase_gate` is off (default ON) --
    the write-path counterpart to the runner-level spawn denylist
    (`dispatcher.phase_verb_denylist('implementing')`), which blocks the CLI
    verb from an `implementing`-phase runner but is a permission grant, not an
    invariant this function itself enforced until now.
    """
    if verdict not in QA_VERDICTS:
        raise store.MaestroError(f"{key}: --verdict must be one of {sorted(QA_VERDICTS)}, got {verdict!r}")
    if axis not in QA_AXES:
        raise store.MaestroError(f"{key}: --axis must be one of {sorted(QA_AXES)}, got {axis!r}")
    snap = snap_mod.load(cfg.home, key)
    if cfg.qa_phase_gate and snap.phase != Phase.QA.value:
        raise store.MaestroError(
            f"{key}: refusing qa-verdict — ticket phase is {snap.phase!r}, not 'qa'; an "
            f"independent QA verdict may only be recorded while the ticket is in the qa "
            f"phase (set qa_phase_gate = false in config.toml to disable)")
    spec_path = store.spec_path(cfg.home, key)
    if not spec_path.exists():
        raise store.MaestroError(f"{key}: no spec.md to verify ACs against")
    acs = snap_mod.parse_acs(spec_path.read_text(encoding="utf-8"))
    if not (1 <= ac_index <= len(acs)):
        raise store.MaestroError(f"{key}: AC #{ac_index} out of range (spec has {len(acs)} AC(s))")
    ac_text = acs[ac_index - 1]
    h = snap_mod.ac_hash(ac_text)
    sid = step_id(key, snap.phase, snap.observed_seq, f"qaverdict-{axis}-{h}-{verdict}")
    payload = {"ac_hash": h, "ac_index": ac_index, "ac_text": ac_text, "verdict": verdict,
               "evidence": evidence, "axis": axis}
    payload.update(_head_and_tree(cfg, key))
    _append(cfg, key, E.AC_QA_VERDICT, payload, actor=actor, sid=sid)
    return h


def _head_and_tree(cfg: Config, key: str) -> dict:
    """`{"head_sha", "tree_sha"}` of *key*'s worktree HEAD, or `{}` when it has
    no resolvable git HEAD (local mode, no worktree), so such a verdict reads as
    unbound, like a legacy one."""
    from .dispatcher import _worker_cwd  # lazy: avoid a module-load cycle

    binding = repos_mod.resolve(cfg, cfg.home, key)
    if binding.mode == "local":
        return {}
    cwd = _worker_cwd(cfg, key)
    try:
        proc = subprocess.run(["git", "-C", str(cwd), "rev-parse", "HEAD", "HEAD^{tree}"],
                              capture_output=True, text=True, timeout=binding.worktree_timeout)
    except (OSError, subprocess.TimeoutExpired):
        return {}
    shas = proc.stdout.split()
    if proc.returncode != 0 or len(shas) != 2:
        return {}
    return {"head_sha": shas[0], "tree_sha": shas[1]}


def _resolved_qids(cfg: Config, key: str) -> set[str]:
    """qids from a past `QuestionAsked` for *key* that are no longer open --
    i.e. already asked AND resolved earlier in this ticket's lifetime.

    `ask`/`ask_round` key their append's step-id as `ask-{key}-{qid}` for the
    ticket's ENTIRE lifetime (`event_log.append` scans active log + archive),
    so reusing one of these qids -- either an explicit one, or an auto-derived
    `content_hash(text)` that happens to repeat -- silently no-ops the append
    forever. Before this guard, the caller didn't check that, so it went on to
    flip the ticket to `awaiting-human` anyway with nothing newly open; the
    dispatcher's stranded-recovery safety net (`is_due`) then bounced it
    straight back to `triaging`, which re-asked the same qid and looped
    forever (T-2, 2026-09-09)."""
    snap = snap_mod.load(cfg.home, key)
    asked_ever = {
        ev["payload"]["qid"] for ev in event_log.read(cfg.home, key)
        if ev["type"] == E.QUESTION_ASKED
    }
    return asked_ever - set(snap.open_questions)


def ask(cfg: Config, key: str, text: str, *, qid: str | None = None, actor: str = "reconciler") -> str:
    qid = qid or content_hash(text)
    if qid in _resolved_qids(cfg, key):
        raise store.MaestroError(
            f"{key}: refusing to ask -- qid {qid!r} was already asked and resolved earlier "
            f"in this ticket's lifetime; reusing it would silently no-op the append and still "
            f"flip the ticket to awaiting-human with nothing newly open (see `_resolved_qids`). "
            f"Pass a fresh, distinct --qid for this round.")
    _append(cfg, key, E.QUESTION_ASKED, {"qid": qid, "text": text},
            actor=actor, sid=f"ask-{key}-{qid}")
    # The QuestionAsked append just above is the fold this decision is made
    # from -- reload it (cheap, in-process) so the AWAITING_HUMAN transition is
    # fenced against exactly that observed tail, not an earlier one.
    snap = snap_mod.load(cfg.home, key)
    set_phase(cfg, key, Phase.AWAITING_HUMAN, reason="asked human", actor=actor,
              expect=snap.observed_seq)
    return qid


def ask_round(cfg: Config, key: str,
             questions: list[tuple[str, str | None, str | None]
                          | tuple[str, str | None, str | None, str | None]], *,
             actor: str = "reconciler") -> list[str]:
    """Ask the whole settled frontier in one round: N questions, numbered, each
    optionally carrying a recommended answer -- one dispatcher wake and one
    human round-trip instead of N, since a reconciler holding a settled
    question back to ask it alone next round is the most expensive schedule
    available here (a dispatcher wake + an hours-long human round-trip +
    a full reconciler spawn, paid once per question instead of once per round).

    Each item is `(text, recommend, qid)` or, additively (T-140), `(text,
    recommend, qid, kind)`; `recommend`/`qid`/`kind` may be None. `qid`
    auto-derives to `content_hash(text)`, same as plain `ask` -- an explicit
    qid is only needed for a question a later reconcile step routes on by qid
    prefix (e.g. `research-approval-<key>`). `kind` (one of `_RECOMMEND_KINDS`)
    declares what ACCEPTING *recommend* means -- "proceed" (a pickup approval,
    or a design choice inside the approved scope) or "other" (anything else,
    e.g. reject/close/discard). Only meaningful alongside a *recommend*;
    recorded on `QuestionAsked` as `recommend_kind` when given, omitted
    (undeclared) otherwise -- `dispatcher._fast_path_pair_eligible` fails
    closed on an undeclared kind, so omitting it is always safe, just slower
    (no fast-path route for that question).

    `open_questions` is already a qid-keyed dict (`ask` above), so this needs
    no event-shape change: one QuestionAsked per question, numbered in the
    human-facing text, with the recommendation folded into that same text
    field -- every existing open_questions reader (notify, projection, tui,
    context) already treats it as an opaque display string. One phase
    transition for the whole round, not one per question.
    """
    if not questions:
        raise store.MaestroError(f"{key}: ask_round needs at least one question")
    normalized: list[tuple[str, str | None, str | None, str | None]] = []
    for item in questions:
        text, recommend, qid, *rest = item
        kind = rest[0] if rest else None
        if kind and kind not in _RECOMMEND_KINDS:
            raise store.MaestroError(
                f"{key}: unrecognized recommend kind {kind!r} for {text!r} -- "
                f"must be one of {sorted(_RECOMMEND_KINDS)} or omitted/empty")
        normalized.append((text, recommend, qid, kind))
    qids = [qid or content_hash(text) for text, _recommend, qid, _kind in normalized]
    stale = sorted(set(qids) & _resolved_qids(cfg, key))
    if stale:
        raise store.MaestroError(
            f"{key}: refusing to ask -- qid(s) {stale} were already asked and resolved "
            f"earlier in this ticket's lifetime; see `_resolved_qids` for why reusing one "
            f"would silently no-op the append and still flip the ticket to awaiting-human "
            f"with nothing newly open. Pass fresh, distinct qids for this round.")
    total = len(normalized)
    for i, ((text, recommend, _qid, kind), qid) in enumerate(zip(normalized, qids), start=1):
        numbered = f"{i}/{total}. {text}" if total > 1 else text
        if recommend:
            numbered += f"{_RECOMMEND_SEP}{recommend}"
        payload = {"qid": qid, "text": numbered}
        if recommend and kind:
            payload["recommend_kind"] = kind
        _append(cfg, key, E.QUESTION_ASKED, payload,
                actor=actor, sid=f"ask-{key}-{qid}")
    # Same fencing rationale as `ask` above: reload after the last QuestionAsked
    # append and fence the phase transition against that observed tail.
    snap = snap_mod.load(cfg.home, key)
    set_phase(cfg, key, Phase.AWAITING_HUMAN,
              reason=f"asked human ({total} question(s) this round)", actor=actor,
              expect=snap.observed_seq)
    return qids


_ROUND_PREFIX_RE = re.compile(r"^(\d+)/(\d+)\. ")
_RECOMMEND_SEP = "\n   Recommended: "


def parse_round_question(text: str) -> tuple[int | None, int | None, str, str | None]:
    """Split one `open_questions` display string -- built by `ask`/`ask_round` above
    -- back into `(position, total, body, recommend)`. `position`/`total` are None
    for a plain single question (`ask`, or a one-question round); `recommend` is
    None when the question carries no recommendation. Never raises: a string that
    doesn't match the round format round-trips as `(None, None, text, None)`, so
    every existing reader that already treats `open_questions` values as opaque
    display strings is unaffected -- this is purely additive, for a reader (the
    TUI) that wants the structured pieces back out."""
    position = total = None
    m = _ROUND_PREFIX_RE.match(text)
    if m:
        position, total = int(m.group(1)), int(m.group(2))
        text = text[m.end():]
    body, sep, recommend = text.partition(_RECOMMEND_SEP)
    return position, total, body, (recommend if sep else None)


def route_conflict(cfg: Config, key: str, pr_number: int, *, actor: str = "reconciler") -> bool:
    """Route a CONFLICTING PR back into `implementing` so the agent syncs with
    the base branch, resolves the conflicts, and pushes — auto-resolution that
    actually updates the PR. Idempotent: a no-op if already implementing. Returns
    True if it moved the ticket. The agent escalates to a human (plain `maestro
    ask`) only when it cannot resolve the conflict itself."""
    snap = snap_mod.load(cfg.home, key)
    if snap.phase == Phase.IMPLEMENTING.value:
        return False
    set_phase(cfg, key, Phase.IMPLEMENTING,
              reason=f"resolve merge conflict for PR #{pr_number}", actor=actor,
              expect=snap.observed_seq)
    return True


def route_stale(cfg: Config, key: str, *, base_branch: str = "main",
                policy: str = "always", actor: str = "dispatcher") -> bool:
    """Route a ticket whose worktree has drifted behind its repo's base branch
    back into `implementing` so the reconciler syncs (idempotent — a no-op if
    already implementing). Mirrors `route_conflict`'s auto-resolution path, but
    fires from the dispatcher's proactive drift check
    (`dispatcher.sync_worktrees`) rather than a GitHub-reported CONFLICTING PR.
    `base_branch` names the ticket's actual resolved repo binding (`main` for
    an unbound ticket / single-repo board). `policy` (MTO-2: the
    `base_drift_policy` that decided this call should fire at all — the
    caller, `dispatcher.sync_worktrees`, already gated on it) is recorded in
    the reason so the event log explains *why* a given re-route was allowed.
    Returns True if it moved the ticket."""
    snap = snap_mod.load(cfg.home, key)
    if snap.phase == Phase.IMPLEMENTING.value:
        return False
    set_phase(cfg, key, Phase.IMPLEMENTING,
              reason=(f"origin/{base_branch} advanced (policy={policy}) — "
                      f"sync worktree with latest {base_branch}"),
              actor=actor, expect=snap.observed_seq)
    return True


def add_allowed_paths(cfg: Config, key: str, qid: str, paths: list[str], *,
                      actor: str = "dispatcher") -> list[str]:
    """Add *paths* to the allowlist *key*'s repo binding resolves (T-218):
    `[repos.<name>] allowed_paths`, or `[maestro]` when the ticket has no
    configured binding. Not a CLI verb -- only the dispatcher calls it, on a
    human's `allow` answer to the question *qid*. Idempotent: entries already
    present are skipped and the `AllowedPathsAdded` event's step-id is keyed on
    (key, qid), so a re-sweep or crash retry neither duplicates an entry nor
    the event. Returns the entries this call added to config.toml."""
    bad = [f"{p!r} ({why})" for p in paths if (why := repos_mod.glob_problem(p))]
    if bad or not paths:
        raise store.MaestroError(f"{key}: refusing to add to allowed_paths -- "
                                 + ("; ".join(bad) if bad else "no paths given"))
    binding = repos_mod.resolve(cfg, cfg.home, key)
    name = binding.name if binding.name in cfg.repos else None
    base = list(binding.allowed_paths if name else cfg.allowed_paths)
    added = config_mod.add_allowed_paths(cfg.home, name, paths, base)
    _append(cfg, key, E.ALLOWED_PATHS_ADDED,
            {"qid": qid, "table": f"repos.{name}" if name else "maestro", "paths": list(paths)},
            actor=actor, sid=f"allowed-paths-add-{key}-{qid}")
    return added


def ask_conflict(cfg: Config, key: str, pr_number: int, *, actor: str = "reconciler") -> bool:
    """Escalate an unresolvable PR merge conflict to the human (idempotent — skips
    if already open). Used only when the agent's own rebase in `implementing`
    cannot resolve the conflict; the normal path is `route_conflict`."""
    snap = snap_mod.load(cfg.home, key)
    qid = f"conflict-{key}-{pr_number}"
    if qid in snap.open_questions:
        return False
    text = (f"PR #{pr_number} has a merge conflict the agent could not auto-resolve. "
            f"Please rebase, resolve the conflicts, and push — or answer with guidance.")
    ask(cfg, key, text, qid=qid, actor=actor)
    return True


def check_merged(cfg: Config, key: str, pr_state: str, *, actor: str = "reconciler") -> bool:
    """Advance *key* off a MERGED poll of its currently-tracked PR — callable
    from any phase (idempotent). Returns True iff this call changed state
    (finalized OR advanced a stacked PR's pointer to the next entry), False if
    the state isn't MERGED or the ticket is already done -- callers that poll
    `snap.pr_number` (e.g. `dispatcher._route_if_merged`) should treat True as
    "my `snap`/`status` are now stale, re-poll fresh" in both cases, not just
    finalization.

    T-126: `snap.pr_stack` (empty for a today's-single-PR ticket, unaffected)
    is the ordered list of stacked PRs `implementing` opened for an approved
    split. When the just-merged PR is a non-final stack entry, this records it
    merged and advances `pr_number`/`pr_url` (via a plain PrOpened, reusing
    fold's existing mirror logic) to the NEXT entry instead of finalizing —
    the ticket completes only when the LAST stack entry merges, at which point
    this falls through to the same Finalized path a non-stacked PR always took.
    """
    if pr_state.upper() != "MERGED":
        return False
    snap = snap_mod.load(cfg.home, key)
    if snap.phase == Phase.DONE.value:
        return False
    stack = snap.pr_stack
    if stack:
        current = next((e for e in stack
                        if e.get("number") == snap.pr_number and not e.get("merged")), None)
        if current is not None:
            idx = current["index"]
            nxt = next((e for e in stack if e.get("index") == idx + 1), None)
            if nxt is not None:
                _append(cfg, key, E.PR_UPDATED, {"merged": True, "stack_index": idx},
                        actor=actor, sid=f"pr-stack-merged-{key}-{idx}")
                _append(cfg, key, E.PR_OPENED,
                        {"number": nxt["number"], "url": nxt["url"], "draft": nxt.get("draft", True)},
                        actor=actor, sid=f"pr-stack-advance-{key}-{nxt['index']}")
                # T-132: on a gt-managed stack, the remaining entries are now
                # based on a merged branch -- queue a restack (dispatcher.
                # sync_restacks does the actual gt sync/restack/submit +
                # base-retargeting, since restacking needs the worktree and
                # this function never touches it).
                binding = repos_mod.resolve(cfg, cfg.home, key)
                if repos_mod.resolve_stack_tool(binding) == "gt":
                    _append(cfg, key, E.RESTACK_QUEUED, {"stack_index": idx},
                            actor=actor, sid=f"restack-queued-{key}-{idx}")
                return True
            _append(cfg, key, E.PR_UPDATED, {"merged": True, "stack_index": idx},
                    actor=actor, sid=f"pr-stack-merged-{key}-{idx}")
    _append(cfg, key, E.PR_UPDATED, {"merged": True}, actor=actor, sid=f"pr-merged-{key}")
    finalize(cfg, key, actor=actor)
    return True


def record_ticket_stacked(cfg: Config, key: str, dep: str, *, actor: str = "human") -> dict | None:
    """Append `TicketStacked` naming *dep*; idempotent per (key, dep). Callers validate first
    (`stacking.stack`)."""
    return _append(cfg, key, E.TICKET_STACKED, {"dep": dep}, actor=actor, sid=f"stack-{key}-{dep}")


def record_stack_resolved(cfg: Config, key: str, dep: str, outcome: str, *,
                          actor: str = "dispatcher") -> dict | None:
    """Append `StackResolved` once *dep* is done ("merged" or "unmerged"); idempotent per dep."""
    return _append(cfg, key, E.STACK_RESOLVED, {"dep": dep, "outcome": outcome}, actor=actor,
                   sid=f"stack-resolved-{key}-{dep}")


def record_restack_completed(cfg: Config, key: str, *, stack_index: int,
                              actor: str = "reconciler") -> dict:
    """T-132: the second half of a gt restack -- called once
    ``dispatcher.sync_restacks``'s detached ``gt sync && gt restack &&
    gt submit`` subprocess exits 0 for the restack ``check_merged`` queued at
    *stack_index*. Retargets every remaining, unmerged stack entry's GitHub
    base -- the first remaining entry to trunk, each later one to the
    previous remaining entry's own branch -- via the VCS provider, then
    records ``RestackCompleted`` (idempotent per stack_index, like every
    other PR-stack event `check_merged` appends).

    Never raises on a VCS failure -- a base-retarget that couldn't be applied
    is recorded with the base it WOULD be (the caller only ever calls this
    once the gt-side subprocess itself already succeeded), the same
    fail-open-but-recorded posture `pr_ready`'s callers use elsewhere; a
    stuck base is visible in the recorded event and GitHub, not silently
    swallowed by this function refusing to record anything at all.
    """
    from . import providers

    snap = snap_mod.load(cfg.home, key)
    binding = repos_mod.resolve(cfg, cfg.home, key)
    vcs = providers.get_vcs(cfg)
    slug = repos_mod.resolve_vcs_slug(cfg, snap) or binding.slug
    remaining = sorted((e for e in snap.pr_stack if not e.get("merged")),
                       key=lambda e: e["index"])
    retargeted = []
    prev_branch = binding.base_branch
    for entry in remaining:
        base = prev_branch
        vcs.set_base(entry["number"], base, repo=slug)
        retargeted.append({"number": entry["number"], "base": base})
        prev_branch = entry.get("branch") or prev_branch
    payload = {"stack_index": stack_index, "retargeted": retargeted}
    _append(cfg, key, E.RESTACK_COMPLETED, payload, actor=actor,
            sid=f"restack-completed-{key}-{stack_index}")
    return payload


# UX-1: same loose-frontmatter grammar `gates.parse_spec_overrides` scans
# (stop at the first `##` header) -- kept as its own copy here, matching
# `health._spec_runner_fields`'s precedent, rather than importing a private
# name out of `gates`.
_FRONTMATTER_FIELD_RE = re.compile(r"^([a-zA-Z_]\w*)\s*:\s*(.+)$")


def _set_frontmatter_fields(spec_text: str, fields: dict) -> str:
    """Insert or replace each ``key: value`` line in *spec_text*'s loose
    frontmatter block (everything before the first ``##`` header), preserving
    every other byte untouched -- an existing field's line is rewritten in
    place (same position, same trailing newline style); a field not already
    present is inserted right before the first ``##`` header (or at the end
    of the file, if there is none). Never touches a line at or past the first
    ``##`` header, so a body mention of e.g. ``runner: foo`` in prose is
    immune."""
    lines = spec_text.splitlines(keepends=True)
    remaining = dict(fields)
    out: list[str] = []
    insert_at = None
    for line in lines:
        stripped = line.rstrip("\n")
        if insert_at is None and stripped.startswith("##"):
            insert_at = len(out)
        m = _FRONTMATTER_FIELD_RE.match(stripped) if insert_at is None else None
        if m and m.group(1) in remaining:
            newline = "\n" if line.endswith("\n") else ""
            out.append(f"{m.group(1)}: {remaining.pop(m.group(1))}{newline}")
        else:
            out.append(line)
    if insert_at is None:
        insert_at = len(out)
    if remaining:
        out[insert_at:insert_at] = [f"{k}: {v}\n" for k, v in remaining.items()]
    return "".join(out)


def set_runner(cfg: Config, key: str, *, runner: str | None = None,
               runner_model: str | None = None) -> dict:
    """[human] Rewrite *key*'s spec `runner:`/`runner_model:` front-matter
    line(s) surgically (`_set_frontmatter_fields`) -- the write-through this
    ticket's `gates.runner_editable`/`ops.schedule_*`'s `_validate_cadence`
    precedent both point at, so the CLI and (later) the TUI share one
    validating function.

    Raises `store.MaestroError` -- never a bare exception -- if neither field
    is given, no spec.md exists, or `gates.runner_editable` says *key* has
    already moved past the point a runner choice can still take effect (a
    running session's spawn args were frozen at launch; a late edit would
    silently apply only to the *next* session, which is worse than
    refusing). Appends NO event: the spec hash on disk no longer matching the
    snapshot's own recorded hash is what wakes the ticket next sweep
    (`dispatcher.is_due`'s "spec-changed" branch) -- the same mechanism any
    other direct human spec edit already relies on.

    Never gates on the model being locally installed/reachable -- WARNs only,
    the same three-valued verdict `health.check_ollama_models`
    (`health.check_pi_models` for a pi `runner`) computes, just run here so
    the human sees it immediately rather than waiting for the next `maestro
    doctor`. T-61: the catalogue is sourced from the runner's OWN provider
    module -- opencode from `providers/ollama.py`, pi from `providers/pi.py`
    (needs `cfg.home` to resolve `store.pi_agent_dir`) -- never ollama's for
    a pi `runner_model`. Returns
    ``{"runner", "runner_model", "warning": str | None}``.
    """
    if runner is None and runner_model is None:
        raise store.MaestroError(
            f"runner {key}: at least one of --runner/--runner-model is required")
    spec_file = store.spec_path(cfg.home, key)
    if not spec_file.exists():
        raise store.MaestroError(f"{key}: no spec.md to set runner on")
    snap = snap_mod.load(cfg.home, key)
    if not gates.runner_editable(cfg.home, key, snap):
        raise store.MaestroError(
            f"runner {key}: no longer editable -- a reconciler session for this "
            "key is currently in flight, and its spawn args (runner included) "
            "were already frozen at launch; wait for it to exit and try again")

    updates = {f: v for f, v in (("runner", runner), ("runner_model", runner_model))
              if v is not None}
    text = spec_file.read_text(encoding="utf-8")
    store.atomic_write(spec_file, _set_frontmatter_fields(text, updates))

    warning = None
    if runner and runner != "claude" and runner_model:
        if runner == "pi":
            from .providers import pi as pi_mod
            models, reason = pi_mod.fetch_models(store.pi_agent_dir(cfg.home),
                                                 path=config_mod.runner_path(cfg))
            verdict, vreason = pi_mod.verdict_for_model(models, reason, runner_model)
            source = "pi"
            suggestions = pi_mod.model_names(models) if models else []
        else:
            from .providers import ollama as ollama_mod
            models, reason = ollama_mod.fetch_models()
            verdict, vreason = ollama_mod.verdict_for_model(models, reason, runner_model)
            source = "ollama daemon"
            suggestions = ollama_mod.model_names(models, tool_capable_only=True) if models else []
        if verdict == "unreachable":
            warning = f"{source} unreachable ({vreason}) -- runner_model not validated"
        elif verdict == "missing":
            warning = f"{vreason}; available models: {suggestions or '(none)'}"
    return {"runner": runner, "runner_model": runner_model, "warning": warning}


def _dep_cycle_through(graph: dict[str, list[str]], key: str) -> list[str] | None:
    """The shortest-found dependsOn path ``key -> ... -> key`` in *graph*, or
    ``None``. A plain reachability walk from *key*'s own deps: exact for "does
    this edit create a cycle through key", unlike filtering
    `depgraph.find_cycles` (one cycle per DFS back edge)."""
    seen: set[str] = set()

    def walk(node: str, path: list[str]) -> list[str] | None:
        for dep in graph.get(node, []):
            if dep == key:
                return path + [key]
            if dep not in seen:
                seen.add(dep)
                found = walk(dep, path + [dep])
                if found:
                    return found
        return None

    return walk(key, [key])


def set_spec_fields(cfg: Config, key: str, *, priority: int | None = None,
                    depends_on: list[str] | None = None) -> dict:
    """[human] Rewrite *key*'s spec `priority:`/`dependsOn:` front-matter lines
    surgically (`_set_frontmatter_fields`), after validating them -- the
    write-through behind `maestro spec-set` and the TUI's `M` modal.

    Raises `store.MaestroError` and leaves the file unchanged if there is no
    spec, neither field is given, *priority* isn't an int >= 0, a dep is
    *key* itself or never existed (`depgraph.key_exists_anywhere`), or the new
    edges create a cycle through *key* (reported ``A -> B -> A``). Cycles
    elsewhere in the graph are ignored. `dependsOn` is always written in the
    bracket form `dispatcher.parse_depends_on` reads. Appends NO event: the
    spec hash on disk no longer matching the snapshot wakes the ticket next
    sweep (`spec-changed`), the same mechanism `set_runner` relies on."""
    from . import depgraph

    if priority is None and depends_on is None:
        raise store.MaestroError(
            f"spec-set {key}: at least one of --priority/--depends-on is required")
    spec_file = store.spec_path(cfg.home, key)
    if not spec_file.exists():
        raise store.MaestroError(f"{key}: no spec.md to edit")
    updates: dict[str, str] = {}
    if priority is not None:
        if isinstance(priority, bool) or not isinstance(priority, int) or priority < 0:
            raise store.MaestroError(
                f"spec-set {key}: priority must be an integer >= 0, got {priority!r}")
        updates["priority"] = str(priority)
    if depends_on is not None:
        deps = list(dict.fromkeys(d.strip() for d in depends_on if d.strip()))
        for dep in deps:
            if dep == key:
                raise store.MaestroError(f"spec-set {key}: {key} cannot depend on itself")
            if not depgraph.key_exists_anywhere(cfg.home, dep):
                raise store.MaestroError(f"spec-set {key}: unknown dependency {dep} (no such ticket)")
        graph = depgraph.load(cfg.home)
        graph[key] = deps
        cycle = _dep_cycle_through(graph, key)
        if cycle:
            raise store.MaestroError(
                f"spec-set {key}: dependency cycle {' → '.join(cycle)}")
        updates["dependsOn"] = "[" + ", ".join(deps) + "]"
    text = spec_file.read_text(encoding="utf-8")
    store.atomic_write(spec_file, _set_frontmatter_fields(text, updates))
    return {"key": key, "priority": priority, "depends_on": depends_on and deps}


def _append_ac(spec_text: str, text: str) -> str:
    """Insert ``- [ ] <text>`` as the new last line of *spec_text*'s
    ``## Acceptance criteria`` section, creating the section (appended at
    the end of the file) if the spec doesn't have one yet -- the
    `_set_frontmatter_fields` precedent's surgical-edit style: every other
    byte of *spec_text* is preserved untouched.

    T-112 Q4: a freshly-minted spec's own dangling ``- [ ] `` placeholder
    line (no trailing newline, right at EOF -- see `cli._SEED_SPEC_TEMPLATE`)
    is never special-cased; the new line is simply appended after it, same
    as after any other existing AC line."""
    lines = spec_text.splitlines(keepends=True)
    header_idx = None
    for i, line in enumerate(lines):
        if line.rstrip("\n").strip() == "## Acceptance criteria":
            header_idx = i
            break
    new_line = f"- [ ] {text}\n"
    if header_idx is None:
        prefix = spec_text if spec_text.endswith("\n") else spec_text + "\n"
        if not prefix.endswith("\n\n"):
            prefix += "\n"
        return prefix + "## Acceptance criteria\n" + new_line

    insert_at = len(lines)
    for i in range(header_idx + 1, len(lines)):
        if lines[i].rstrip("\n").startswith("##"):
            insert_at = i
            break
    # The seed template's own trailing "- [ ] " placeholder has no newline
    # (it's the last byte in the file) -- give it one before inserting after.
    if insert_at > 0 and not lines[insert_at - 1].endswith("\n"):
        lines[insert_at - 1] = lines[insert_at - 1] + "\n"
    lines[insert_at:insert_at] = [new_line]
    return "".join(lines)


def add_ac(cfg: Config, key: str, text: str) -> dict:
    """[human] Append a new ``- [ ] <text>`` line to *key*'s spec
    ``## Acceptance criteria`` section (creating the section if the spec
    lacks one) -- the `ops.set_runner` / UX-1 precedent for a human-owned
    spec.md mutation that still goes through deterministic Python rather
    than direct editing, so a caller (the TUI's add-AC modal, or this same
    verb's CLI subcommand) never hand-edits the spec file itself.

    Raises `store.MaestroError` -- never a bare exception -- if *text* is
    blank/whitespace-only, or no spec.md exists for *key*.

    Appends NO event, same posture as `set_runner`: the spec hash on disk no
    longer matching the snapshot's own recorded hash is what wakes the
    ticket next sweep (`dispatcher.is_due`'s "spec-changed" branch) -- the
    same mechanism any other direct human spec edit already relies on.
    Returns ``{"text": text}``."""
    text = text.strip()
    if not text:
        raise store.MaestroError(f"add-ac {key}: AC text must not be blank")
    spec_file = store.spec_path(cfg.home, key)
    if not spec_file.exists():
        raise store.MaestroError(f"{key}: no spec.md to add an AC to")
    spec_text = spec_file.read_text(encoding="utf-8")
    store.atomic_write(spec_file, _append_ac(spec_text, text))
    return {"text": text}


_SUGGEST_ACS_TIMEOUT = 120  # seconds; a bounded, synchronous claude -p capture call

# T-118: the default prompt, a format string over `{spec}` -- overridable board-wide
# via `[maestro] suggest_acs_prompt` (validated at `config.load()`).
SUGGEST_ACS_PROMPT = (
    "Given this ticket spec (which currently has no acceptance criteria), "
    "draft 3-6 concrete, testable acceptance criteria for its "
    "`## Acceptance criteria` section. Reply with ONLY a JSON array of "
    "strings, one per suggested AC line -- no leading '- [ ]', no "
    "markdown, no commentary. Example: [\"...\", \"...\"].\n\n{spec}"
)


def suggest_acs(cfg: Config, key: str, *, run=subprocess.run) -> list[str]:
    """[human] Draft candidate acceptance criteria for *key* via a bounded,
    synchronous ``claude -p`` capture-output call -- distinct from
    `sessions.py`'s detached, agentic `claim`-tracked spawn (T-113's Notes):
    this is a single request/response round-trip with no session claim, no
    captured log file, no ``--allowedTools`` grant. The TUI's suggest-ACs
    action runs this on a worker thread and blocks on it; the caller never
    writes anything from the result -- only the human's later acceptance,
    via `add_ac` above, does that (`add_ac(cfg, key, text)` per accepted
    suggestion; this verb has no batch form of its own).

    "Deterministic plumbing in Python, intelligence in Claude": the
    suggestions themselves always come from the model, never a hardcoded
    heuristic list.

    Raises `store.MaestroError` -- never a bare exception -- if spec.md is
    missing, the invocation fails or times out, or its output can't be
    parsed into a non-empty list of strings. The caller (the TUI action)
    turns that into a single error notify (T-113 AC3); it never crashes.
    Returns the cleaned suggestion strings (no leading ``- [ ]``, no
    ordering guarantee beyond what the model returned).
    """
    spec_file = store.spec_path(cfg.home, key)
    if not spec_file.exists():
        raise store.MaestroError(f"{key}: no spec.md to suggest ACs for")
    spec_text = spec_file.read_text(encoding="utf-8")
    prompt = (cfg.suggest_acs_prompt or SUGGEST_ACS_PROMPT).format(spec=spec_text)
    cmd = ["claude", "-p", prompt, "--model", cfg.suggest_acs_model or cfg.reconcile_model,
           "--output-format", "json"]
    try:
        proc = run(cmd, capture_output=True, text=True, timeout=_SUGGEST_ACS_TIMEOUT,
                   env={**os.environ, "PATH": config_mod.runner_path(cfg)})
    except FileNotFoundError as e:
        raise store.MaestroError(f"{key}: claude not found: {e}") from e
    except subprocess.TimeoutExpired as e:
        raise store.MaestroError(
            f"{key}: suggest-acs timed out after {_SUGGEST_ACS_TIMEOUT}s") from e
    if proc.returncode != 0:
        raise store.MaestroError(
            f"{key}: claude -p exited {proc.returncode}: {proc.stderr.strip()[:500]}")
    # `--output-format json` wraps the model's final text reply in an envelope
    # (a dict with a "result" key, among others) -- unwrap it if present, but
    # tolerate a bare JSON array too (what a test double, or a future
    # `--output-format text`, would hand back directly).
    stdout = proc.stdout.strip()
    try:
        envelope = json.loads(stdout)
    except json.JSONDecodeError as e:
        raise store.MaestroError(f"{key}: could not parse claude's output: {e}") from e
    result_text = envelope["result"] if isinstance(envelope, dict) and "result" in envelope else stdout
    try:
        suggestions = result_text if isinstance(result_text, list) else json.loads(result_text)
    except (json.JSONDecodeError, TypeError) as e:
        raise store.MaestroError(f"{key}: could not parse suggested ACs: {e}") from e
    if not isinstance(suggestions, list):
        raise store.MaestroError(f"{key}: claude returned no usable suggested ACs")
    cleaned = [str(s).strip() for s in suggestions if str(s).strip()]
    if not cleaned:
        raise store.MaestroError(f"{key}: claude returned no usable suggested ACs")
    return cleaned


_suggest_run = subprocess.run  # the model boundary for `auto_suggest_acs`


def auto_suggest_acs(cfg: Config, key: str, *, run=None) -> dict:
    """[human] Write `suggest_acs` drafts into a freshly created *key*'s spec when it has no ACs.

    Never raises and never blocks creation: a spec that already has ACs is left
    verbatim (``skipped``), and a failed or timed-out model call leaves the
    empty placeholder in place and returns ``warning``.
    """
    spec_file = store.spec_path(cfg.home, key)
    if not cfg.auto_suggest_acs or not spec_file.exists():
        return {"added": 0, "skipped": True}
    if snap_mod.has_acs(spec_file.read_text(encoding="utf-8")):
        return {"added": 0, "skipped": True}
    try:
        suggestions = suggest_acs(cfg, key, run=run or _suggest_run)
    except store.MaestroError as e:
        return {"added": 0, "warning": f"{key}: could not auto-generate acceptance criteria: {e}"}
    for text in suggestions[:6]:
        add_ac(cfg, key, text)
    return {"added": min(len(suggestions), 6)}


def observe_spec(cfg: Config, key: str, *, actor: str = "reconciler") -> str | None:
    """Record the spec's hash and full text when it differs from the last one observed.

    Returns the hash on disk, or ``None`` when there is no spec.md. A spec reverted to
    an earlier observed text is recorded again, under a seq-suffixed step id.
    """
    text = spec_text_on_disk(cfg.home, key)
    if text is None:
        return None
    h = content_hash(text)
    events = event_log.read(cfg.home, key)
    observed = [e for e in events if e.get("type") == E.SPEC_OBSERVED]
    if observed and observed[-1]["payload"].get("spec_hash") == h:
        return h
    sid = f"spec-{key}-{h}"
    if any(e.get("step_id") == sid for e in events):
        sid = f"{sid}-{events[-1]['seq']}"
    _append(cfg, key, E.SPEC_OBSERVED, {"spec_hash": h, "spec_text": text}, actor=actor, sid=sid)
    return h


def spec_text_at(cfg: Config, key: str, seq: int) -> str | None:
    """The spec text in force at *seq* in *key*'s live log -- see `spec_text_from`."""
    return spec_text_from(event_log.read(cfg.home, key), seq)


def spec_text_from(events: list[dict], seq: int) -> str | None:
    """The spec text in force at *seq*: that of the latest ``SpecObserved`` at or before it.

    ``None`` when there is no such event or its text was never recorded.
    """
    observed = [e["payload"] for e in events
                if e.get("type") == E.SPEC_OBSERVED and e["seq"] <= seq]
    if not observed:
        return None
    latest = observed[-1]
    return next((p["spec_text"] for p in reversed(observed)
                 if p.get("spec_hash") == latest.get("spec_hash") and "spec_text" in p), None)


def locate(cfg: Config, key: str) -> dict:
    """T-124: (re)compute *key*'s locate hints and refresh both the on-disk
    cache and the context dossier -- a derived cache, not a log event, so this
    never funnels through `_append`/`_refuse_unminted` (there is nothing to
    fence: a stale hint is merely a worse suggestion, never a correctness bug,
    and `maestro locate` is meant to be idempotently re-runnable even before a
    ticket's first real event).
    """
    from . import locate as locate_mod
    result = locate_mod.compute(cfg, key, force=True)
    context_mod.regenerate(cfg, key)
    return result


def locate_eval(cfg: Config, key: str | None = None, *, n: int | None = None) -> dict:
    """T-124: read-only replay of the locate ranker against merged tickets'
    real changed files -- see `locate.run_eval` for the full contract. Never
    mutates the board.
    """
    from . import locate as locate_mod
    return locate_mod.run_eval(cfg, cfg.home, key, n=n)


def requeue(cfg: Config, key: str, seconds: int, *, actor: str = "reconciler") -> None:
    at = store.now_epoch() + max(0, seconds)
    snap = snap_mod.load(cfg.home, key)
    _append(cfg, key, E.REQUEUE_SCHEDULED, {"at": at}, actor=actor,
            sid=step_id(key, snap.phase, snap.observed_seq, f"requeue:{int(at)}"))


def checked(cfg: Config, key: str, *, actor: str = "reconciler") -> dict | None:
    """RB-10: record a genuine no-op -- this reconcile step ran to completion
    and correctly decided nothing was due.

    `_allow_spawn`'s no-progress watchdog (dispatcher.py) infers "crashed
    before appending a single event" from "observed_seq did not advance". A
    reconciler that runs to completion and correctly finds nothing to do also
    appends nothing, so the two opposite outcomes had an identical signature
    and the watchdog eventually failed the healthy one (the 2026-08-14 T-55
    incident, RB-10's Notes). Call this immediately before `maestro release`
    on a genuine no-op exit path so `observed_seq` advances by exactly one and
    the existing seq-comparison in `_allow_spawn` treats the sweep as
    progress -- no new watchdog mechanism, just closing the gap in the
    signal it already reads.

    Step id keyed on (key, phase, observed_seq), the same shape `requeue`/
    `record_impl_turn`/`fail` use: two attempts that both read the log at the
    same not-yet-advanced seq (a lost race between concurrent callers, or a
    retried write whose first attempt actually landed) collapse to one event
    instead of two -- but a call that runs *after* a prior `checked` already
    landed reads the advanced seq and legitimately appends a fresh one; that
    is not a duplicate, it is a second real check-in, exactly like a second
    `impl-turn` call is a second real turn. A session killed by `run_watchdog`
    (a wedged process, reaped by pgid) never reaches this call at all, so a
    kill cannot counterfeit a completed no-op; it still falls through to the
    unmodified crash path.

    Runner-agnostic by construction, not by branching on `runner`: this is a
    `maestro` CLI verb the reconcile *skill script* calls, and the identical
    script runs unmodified under `ClaudeCliSessions` and `OpencodeCliSessions`
    alike (see claims' pid+start_epoch keying for the same shape of
    argument). There is exactly one code path to this event, for both.

    Cost (quiet-path log growth, per spec AC): the payload is `{}` -- the
    envelope (type/actor/step_id/ts/seq) is the whole cost, on the order of
    150-200 bytes per event on disk. A ticket spawned at the anti-thrash floor
    (`spawn_floor_s`, 300s default) that no-ops every single spawn appends at
    most 288 of these a day, ~50KB/day, until a human unblocks it or a
    sleeping-phase fix (e.g. T-65 for `degraded`) stops it from being
    respawned at all. `Checked` carries no QA/AC/PR state, so it costs
    `fold`/`compact`/`archive` nothing beyond that same linear read+write --
    unlike `Note`, nothing downstream branches on it.

    Dispatcher-owned phases (awaiting-ci, in-review, verifying) are never
    spawned on an elapsed requeue timer, so a streak of `Checked` events on one
    key is a bug that `maestro doctor` flags (`health.check_checked_streak`).
    """
    snap = snap_mod.load(cfg.home, key)
    return _append(cfg, key, E.CHECKED, {}, actor=actor,
                   sid=step_id(key, snap.phase, snap.observed_seq, "checked"))


def record_impl_turn(cfg: Config, key: str, *, role: str = "implementer",
                      actor: str = "reconciler") -> dict:
    """Append one ``ImplTurnRecorded{turn, role}``, folding into ``snapshot.impl_turns``.

    Crossing ``cfg.max_impl_turns`` parks the ticket via `fail` (the same backoff/
    dead-letter machinery `max_spawn_attempts`'s watchdog uses) instead of letting
    it keep churning edit/test cycles -- so a non-converging implementing session
    stops on its own. The ceiling check reads the just-folded snapshot value, not
    a counter held in the calling session, so it is exact under crash-and-respawn
    (a respawned session sees the same folded count a prior one left behind).
    """
    snap = snap_mod.load(cfg.home, key)
    turn = snap.impl_turns + 1
    _append(cfg, key, E.IMPL_TURN, {"turn": turn, "role": role}, actor=actor,
            sid=step_id(key, snap.phase, snap.observed_seq, f"implturn:{turn}"))
    snap = snap_mod.load(cfg.home, key)
    parked = False
    if cfg.max_impl_turns and snap.impl_turns >= cfg.max_impl_turns:
        fail(cfg, key,
             f"max_impl_turns ceiling reached ({snap.impl_turns}/{cfg.max_impl_turns})",
             actor=actor)
        parked = True
    return {"turn": snap.impl_turns, "parked": parked}


def fail(cfg: Config, key: str, error: str, *, actor: str = "reconciler",
         dead_letter: bool = False, kind: str | None = None,
         provider_state: str | None = None) -> str:
    """Record a failure; back off, or dead-letter if over the threshold.

    ``dead_letter=True`` (T-45) skips the failure-count threshold and
    dead-letters on THIS call, for a structural failure a sweep-later retry
    cannot possibly fix (e.g. a resolved reconcile command that doesn't exist
    in the session's cwd) -- waiting out `max_failures` backed-off retries
    first would just reproduce the respawn-forever bug this exists to stop.

    ``kind`` (RB-11) tags the ``Failed``/``Stalled`` payload for a caller that
    knows THIS failure is a burn-detector park (``burn.should_park``), not a
    generic error -- folded into ``Snapshot.burning`` so the human-facing
    surfaces (``maestro status``, ``NEEDS-YOU.md``) can tell "parked, waiting
    for you" apart from "burning" (spec AC5). Omitted (``None``) for every
    other caller; never itself changes whether this call dead-letters.

    ``provider_state`` (T-89, AC5) tags the payload with ``kind: "provider"``
    plus the observed ``health.check_provider_availability`` state ("erroring"
    / "no_network") for a caller that knows the fleet's provider check was
    non-ok when this failure fired -- e.g. the watchdog reaping a wedged
    session during an outage, so it reads as provider-caused rather than a
    bare timeout (folded into ``Snapshot.last_error_kind``/
    ``last_error_state``, rendered in the TUI detail pane). Mutually
    exclusive with ``kind`` in practice (a burn park and a provider outage are
    different failure classes); if both are given, ``provider_state`` wins --
    it is the more specific, evidence-backed marker.
    """
    snap = snap_mod.load(cfg.home, key)
    marker = ({"kind": "provider", "state": provider_state} if provider_state
              else ({"kind": kind} if kind else {}))
    failed_payload = {"error": error, **marker}
    _append(cfg, key, E.FAILED, failed_payload, actor=actor,
            sid=step_id(key, snap.phase, snap.observed_seq, "fail"))
    snap = snap_mod.load(cfg.home, key)
    if dead_letter or snap.failure_count >= cfg.max_failures:
        stalled_payload = {"reason": f"{snap.failure_count} failures: {error}", **marker}
        _append(cfg, key, E.STALLED, stalled_payload,
                actor=actor, sid=f"deadletter-{key}-{snap.observed_seq}")
        _write_deadletter(cfg, key, error)
        return "dead-letter"
    delay = min(cfg.backoff_cap, cfg.backoff_base * (2 ** snap.failure_count))
    delay = int(delay * random.uniform(0.7, 1.3))  # jitter: avoid thundering herd
    requeue(cfg, key, delay, actor=actor)
    return f"backoff:{delay}s"


def _write_deadletter(cfg: Config, key: str, error: str) -> None:
    tail = event_log.read(cfg.home, key)[-8:]
    body = [f"# {key} — dead-lettered", "", f"Last error: {error}", "",
            "## Recent events"]
    for e in tail:
        body.append(f"- seq {e['seq']} {e['type']} ({e['ts']})")
    body += ["", "Revive with: `maestro cmd %s retry`  ·  Drop with: `maestro cmd %s discard`"
             % (key, key)]
    store.atomic_write(store.deadletter_path(cfg.home, key), "\n".join(body) + "\n")


def fold_inbox(cfg: Config, key: str) -> list[dict]:
    """Fold pending human commands into events (idempotent), WITHOUT acking.
    The reconciler acks only after it has advanced the phase, so a crash mid-step
    re-reads the same commands next sweep.
    """
    base = len(store.read_jsonl(store.inbox_path(cfg.home, key))) - len(inbox.pending(cfg.home, key))
    pend = inbox.pending(cfg.home, key)
    snap = snap_mod.load(cfg.home, key)
    open_qids = list(snap.open_questions.keys())
    for i, cmd in enumerate(pend):
        idx = base + i
        command = cmd.get("command", "")
        _append(cfg, key, E.COMMAND_RECEIVED, {"command": command, "args": cmd.get("args", {})},
                actor="human", sid=f"cmd-{key}-{idx}")
        if command in ANSWER_COMMANDS:
            target = cmd.get("args", {}).get("qid")
            qids = [target] if target else open_qids
            answer = cmd.get("args", {}).get("text", command)
            # T-140: carry the TUI's accept-recommendation marker additively
            # onto QuestionAnswered -- see snapshot._fold_question_answered /
            # dispatcher._fast_path_answer_source, which trust it only when
            # the answer text equals that qid's own recommendation verbatim.
            marker = bool(cmd.get("args", {}).get("accepted_recommendation"))
            for qid in qids:
                payload = {"qid": qid, "answer": answer}
                if marker:
                    payload["accepted_recommendation"] = True
                _append(cfg, key, E.QUESTION_ANSWERED, payload,
                        actor="human", sid=f"ans-{key}-{idx}-{qid}")
    return pend


def finalize(cfg: Config, key: str, *, actor: str = "reconciler") -> None:
    """T-97: `finalize` used to append `Finalized` unconditionally regardless of
    phase -- a second, one-word bypass of the QA/AC gate `set_phase` enforces on
    `implementing -> awaiting-ci`/`in-review`/`done` (bypass 2: `finalize` is
    granted to the `implementing` phase, and `implementing -> done` needs no
    `set_phase` call at all). Mirrors `set_phase`'s own (source, destination)
    gate exactly (`Phase.DONE` as the destination): active only when the
    ticket's CURRENT phase is `implementing`/`qa` -- a `terminating` teardown
    after a human rejection, an `awaiting-human` research-ticket handoff, or a
    `passive`-phase finalize after CI/review already passed, is not skipping
    anything and stays ungated, same as `set_phase`. Scoped to non-`mode: local`
    bindings only (AD-6: local mode has no QA phase to skip in the first place --
    byte-identical to before this ticket); `awaiting_ci_qa_gate = false` reverts
    this precondition entirely, same knob `set_phase` uses for the same two new
    destinations."""
    binding = repos_mod.resolve(cfg, cfg.home, key)
    snap = snap_mod.load(cfg.home, key)
    if binding.mode != "local" and _qa_gate_applies(cfg, Phase(snap.phase), Phase.DONE):
        _enforce_qa_gate(cfg, key, snap, Phase.DONE, forceable=False)
    _append(cfg, key, E.FINALIZED, {}, actor=actor, sid=f"finalize-{key}")


def _prune_plan(cfg: Config, key: str, *, now: float | None = None) -> list[dict]:
    """Compute which of *key*'s session log files retention settings would delete,
    without touching disk. 0/None on either knob means that dimension is unlimited;
    both unlimited is a no-op. Never plans to delete the log belonging to a
    currently-live, correctly-identified reconciler (pid alive AND not a
    verified-denied identity — a reused pid is definitionally not our
    reconciler, so its stale log is fair game)."""
    from . import claims
    from .sessions import list_sessions

    from .slack_watcher import WATCHER_KEY, LOG_RETENTION_DAYS

    # T-288: one watcher session per sweep makes thousands of logs; they keep only a short window.
    retention_days = LOG_RETENTION_DAYS if key == WATCHER_KEY else cfg.session_log_retention_days
    max_per_ticket = cfg.session_log_max_per_ticket
    if not retention_days and not max_per_ticket:
        return []

    all_files = list_sessions(cfg.home, key)
    if not all_files:
        return []

    # Paths belonging to the live session (if any) are off-limits.
    live_paths: set[str] = set()
    claim = claims.read_claim(cfg.home, key)
    if (claim and claims.pid_alive(claim.get("pid"))
            and claims.verify_claim(cfg.home, key) != "denied"):
        lp = claim.get("log_path")
        if lp:
            live_paths.add(lp)
            # RF-3 / T-58: strip whichever of the four known suffixes lp actually
            # has, then reconstruct all four siblings -- a live session is exactly
            # one file, but exclude-by-stem regardless of which format it happens
            # to be logged in.
            stem = (lp.removesuffix(".stream.jsonl")
                      .removesuffix(".opencode.jsonl")
                      .removesuffix(".pi.jsonl")
                      .removesuffix(".log"))
            live_paths.add(stem + ".log")
            live_paths.add(stem + ".stream.jsonl")
            live_paths.add(stem + ".opencode.jsonl")
            live_paths.add(stem + ".pi.jsonl")

    # Group files by session_id so .log and .stream.jsonl for the same session
    # are treated as one unit for the "max" limit.
    by_id: dict[str, list[dict]] = {}
    for f in all_files:
        by_id.setdefault(f["session_id"], []).append(f)

    # Sort session ids: newest epoch first.
    sorted_ids = sorted(
        by_id,
        key=lambda sid: max(f["epoch"] for f in by_id[sid]),
        reverse=True,
    )

    to_delete: set[str] = set()
    now = now if now is not None else store.now_epoch()

    if max_per_ticket:
        kept = 0
        for sid in sorted_ids:
            files = by_id[sid]
            if any(f["path"] in live_paths for f in files):
                continue  # live sessions don't count toward the limit
            if kept < max_per_ticket:
                kept += 1
            else:
                for f in files:
                    to_delete.add(f["path"])

    if retention_days:
        cutoff = now - retention_days * 86400
        for sid in sorted_ids:
            files = by_id[sid]
            if any(f["path"] in live_paths for f in files):
                continue
            if max(f["epoch"] for f in files) < cutoff:
                for f in files:
                    to_delete.add(f["path"])

    return [f for f in all_files if f["path"] in to_delete]


def _write_digest_sidecar(cfg: Config, key: str, f: dict, plan: list[dict]) -> None:
    """Write ``<session>.summary.json`` for the log *f* about to be deleted; never raises.

    One sidecar per session id, digested from its richest file (any non-``.log`` sibling in
    *plan* first). An existing sidecar is kept.
    """
    from . import sessions as sessions_mod
    from .view import rounds as rounds_view
    try:
        target = sessions_mod.sidecar_path(cfg.home, key, f["session_id"])
        if target.exists():
            return
        sibs = [g for g in plan if g["session_id"] == f["session_id"]]
        best = next((g for g in sibs if not g["path"].endswith(".log")), sibs[0])
        if best["path"] != f["path"]:
            return  # the richest sibling writes it
        listed = sessions_mod.list_sessions(cfg.home, key, with_outcome=True)
        sess = next(s for s in listed if s["path"] == f["path"])
        busy = max(0.0, os.stat(f["path"]).st_mtime - sess["epoch"])
        digest = rounds_view.session_digest(cfg.home, key, sess, None,
                                            listed[0]["path"] if listed else None)
        figures = sessions_mod.log_figures(Path(f["path"]))
        store.atomic_write(target, json.dumps(
            {"version": 2, "session": sess, "busy": busy, "digest": digest, "figures": figures},
            sort_keys=True))
    except Exception:  # a digest failure must not keep a stale log on disk
        return


def prune_session_logs(cfg: Config, key: str, *, now: float | None = None) -> tuple[int, int]:
    """Delete stale session log files for *key* per retention settings.

    Never removes the log belonging to a currently-live reconciler (pid alive).
    Returns (files deleted, bytes reclaimed).
    """
    pruned = 0
    pruned_bytes = 0
    plan = _prune_plan(cfg, key, now=now)
    for f in plan:
        path = Path(f["path"])
        try:
            size = path.stat().st_size
        except OSError:
            continue
        _write_digest_sidecar(cfg, key, f, plan)
        try:
            path.unlink()
        except OSError:
            continue
        pruned += 1
        pruned_bytes += size
    return pruned, pruned_bytes


def prune_session_logs_dry_run(cfg: Config, key: str, *, now: float | None = None) -> tuple[int, int]:
    """Like ``prune_session_logs`` but only reports what would be deleted."""
    total_bytes = 0
    plan = _prune_plan(cfg, key, now=now)
    for f in plan:
        try:
            total_bytes += Path(f["path"]).stat().st_size
        except OSError:
            pass
    return len(plan), total_bytes


def prune_all_session_logs(cfg: Config, *, now: float | None = None,
                            dry_run: bool = False, keys: list[str] | None = None) -> dict:
    """Prune session logs for every key reachable under ``agent-logs/`` (or just
    *keys*, when given, for a targeted single-key sweep).

    Walks ``agent-logs/*`` directly rather than ``dispatcher.list_keys`` so orphaned
    log dirs (no ticket/events/snapshot) stay reachable, while launchd's live
    ``dispatch.out.log`` / ``dispatch.err.log`` are skipped (not directories) and any
    non-key-shaped name is skipped too (belt and braces alongside the directory
    check). A per-key ``OSError`` (e.g. an unreadable directory) is swallowed so one
    bad key never stops the rest of the walk.
    """
    home = cfg.home
    if keys is not None:
        candidates = list(keys)
    else:
        candidates = []
        log_root = home / "agent-logs"
        if log_root.exists():
            for entry in sorted(log_root.iterdir()):
                if not entry.is_dir():
                    continue
                try:
                    store.validate_key(entry.name)
                except store.MaestroError:
                    continue
                candidates.append(entry.name)

    per_key: dict[str, dict] = {}
    errors: dict[str, str] = {}
    total_files = 0
    total_bytes = 0
    for key in candidates:
        try:
            if dry_run:
                count, nbytes = prune_session_logs_dry_run(cfg, key, now=now)
            else:
                count, nbytes = prune_session_logs(cfg, key, now=now)
        except OSError as e:
            errors[key] = str(e)
            continue
        if count:
            per_key[key] = {"pruned_logs": count, "pruned_bytes": nbytes}
        total_files += count
        total_bytes += nbytes
    return {"per_key": per_key, "pruned_logs": total_files, "pruned_bytes": total_bytes,
            "errors": errors}


def compact(cfg: Config, key: str) -> dict:
    """Move events older than the snapshot into the archive.

    Under the active-log lock:
    - Reads snapshot to learn observed_seq (the high-water mark of the last fold).
    - Events with seq <= observed_seq are "pre-snapshot" and move to the archive.
    - Events with seq > observed_seq stay in the active log.
    - Archive grows monotonically; step_ids from archived events are still visible
      to _scan_tail so idempotency is preserved across compactions.
    """
    snap = snap_mod.load(cfg.home, key)
    cutoff = snap.observed_seq
    active_path = store.events_path(cfg.home, key)
    archive_path = store.events_archive_path(cfg.home, key)

    with store.file_lock(active_path):
        active_events = store.read_jsonl(active_path)
        pre = [e for e in active_events if isinstance(e.get("seq"), int) and e["seq"] <= cutoff]
        post = [e for e in active_events if not (isinstance(e.get("seq"), int) and e["seq"] <= cutoff)]

        if not pre:
            return {"archived": 0, "remaining": len(post), "cutoff_seq": cutoff}

        # Avoid double-archiving: only append events with seq > last archived seq.
        archived_events = store.read_jsonl(archive_path)
        last_archived_seq = max((e["seq"] for e in archived_events if isinstance(e.get("seq"), int)), default=0)
        to_archive = [e for e in pre if e["seq"] > last_archived_seq]

        # Durability ordering is what makes this move crash-safe: the archive append
        # must be flushed + fsynced to disk BEFORE the active log is replaced. If a
        # crash lands after this line but before the active log is rewritten below,
        # the to_archive events are simply duplicated (present in both files, still
        # fully readable) rather than lost -- event_log.read dedups by seq, so that
        # window folds to the same snapshot as before the compaction. Reusing
        # store.append_line (rather than hand-rolling the write) is what gives us
        # that flush+fsync for free; it's called once with all lines joined so the
        # whole batch is one durable append.
        if to_archive:
            lines = "\n".join(json.dumps(ev, separators=(",", ":")) for ev in to_archive)
            store.append_line(archive_path, lines)

        # Rewrite active log with only post-snapshot events, through the same
        # fsync-then-replace-then-fsync-dir sequence as every other durable write in
        # the package (store.atomic_write) -- a bare tmp.replace() left the
        # replacement in the page cache, so a crash right after could lose it. This
        # also picks up atomic_write's per-call mkstemp-derived tmp name (RB-5), so
        # two concurrent compactions of the same key (impossible today under
        # file_lock, but a future caller) can't collide on a fixed ".compact.tmp"
        # name.
        data = "".join(json.dumps(ev, separators=(",", ":")) + "\n" for ev in post)
        store.atomic_write(active_path, data)

    pruned_logs, pruned_bytes = prune_session_logs(cfg, key)
    return {"archived": len(to_archive), "remaining": len(post), "cutoff_seq": cutoff,
            "pruned_logs": pruned_logs, "pruned_bytes": pruned_bytes}


def _archive_key_files(home: Path, key: str) -> None:
    """Relocate every home-scanned artifact of *key* out of the active tree.

    Moving events + the snapshot (not just the ticket dir) is what makes
    ``dispatcher.list_keys`` stop sweeping the key -- it globs those two
    directories directly. ``snapshot.load`` falls back to the archived
    snapshot path, so a ``dependsOn`` on an archived-done ticket still
    resolves correctly instead of blocking forever on a phantom fresh snapshot.
    """
    pairs = [
        (store.ticket_dir(home, key), home / "tickets" / "_archive" / key),
        (store.events_path(home, key), store.archived_events_path(home, key)),
        (store.events_archive_path(home, key), store.archived_events_archive_path(home, key)),
        (store.snapshot_path(home, key), store.archived_snapshot_path(home, key)),
    ]
    for src, dst in pairs:
        if src.exists():
            dst.parent.mkdir(parents=True, exist_ok=True)
            src.replace(dst)


def archive_done(cfg: Config, *, after: float | None = None, now: float | None = None) -> list[str]:
    """Move DONE tickets out of the active scan into ``_archive`` locations.

    ``after`` (seconds) is a grace period since the ticket's last event
    (``snapshot.updated_ts``) -- a freshly-DONE ticket stays visible for that
    long before disappearing from dashboards/``list_keys``. ``None``/0 archives
    on the very next call.
    """
    from .dispatcher import list_keys
    if now is None:
        now = store.now_epoch()
    moved = []
    for key in list_keys(cfg.home):
        snap = snap_mod.load(cfg.home, key)
        if snap.phase != Phase.DONE.value:
            continue
        if after:
            if not snap.updated_ts:
                continue
            done_epoch = store.iso_to_epoch(snap.updated_ts)
            if done_epoch is None:
                continue
            if now - done_epoch < after:
                continue
        _archive_key_files(cfg.home, key)
        moved.append(key)
    return moved


# --- schedule (GA-13): the single path to config.write_scheduled ------------
# Board-wide, not per-ticket-key: these mutate `[[scheduled]]` tasks in
# config.toml rather than a ticket's event log. Both the CLI `schedule` verbs
# and the TUI's ScheduleScreen bindings (add/edit/toggle) call these -- neither
# surface loads/mutates/writes `cfg.scheduled` itself anymore, so the
# duplicate-name and task-not-found handling can't drift between them.

def _find_scheduled(tasks: list[dict], name: str) -> int:
    for i, t in enumerate(tasks):
        if t.get("name") == name:
            return i
    return -1


def _validate_cadence(task: dict, verb: str) -> None:
    """GA-19: exactly one of `every`/`cron` -- never both, never neither -- and
    whichever is set must actually parse; a set `tz` must resolve to a real IANA
    zone. Shared by `schedule_add`/`schedule_edit` so the CLI and the TUI's
    `_ScheduleModal` (which enforces the same rule client-side, for immediate
    feedback) can never drift apart on what "valid cadence" means. Raises
    `store.MaestroError` with an actionable message; never writes on failure --
    callers only reach `write_scheduled` after this returns cleanly.
    """
    every = task.get("every")
    cron = task.get("cron")
    if bool(every) == bool(cron):
        raise store.MaestroError(
            f"schedule {verb}: exactly one of 'every' or 'cron' is required")
    if every:
        try:
            schedule_mod.parse_every(every)
        except ValueError as e:
            raise store.MaestroError(f"schedule {verb}: {e}") from e
    else:
        try:
            schedule_mod.parse_cron(cron)
        except ValueError as e:
            raise store.MaestroError(f"schedule {verb}: {e}") from e
    if task.get("tz"):
        try:
            schedule_mod.resolve_tz(task["tz"])
        except ValueError as e:
            raise store.MaestroError(f"schedule {verb}: {e}") from e


def _validate_max_open(task: dict, verb: str) -> None:
    """`max_open`, when set, is a non-negative integer (0 = no cap)."""
    v = task.get("max_open")
    if v is None:
        return
    if isinstance(v, bool) or not isinstance(v, int) or v < 0:
        raise store.MaestroError(
            f"schedule {verb}: 'max_open' must be a non-negative integer (0 = no cap)")


def schedule_add(cfg: Config, task: dict) -> dict:
    """Append a new `[[scheduled]]` task and rewrite config.toml.

    Owns the validation both surfaces need: `name`/`prompt` are required,
    exactly one of `every`/`cron` must be set and parse (`_validate_cadence`),
    and `name` must not already be taken. Raises `store.MaestroError` (never a
    bare exception) on any of those, so the CLI and TUI can both catch one
    error type and surface its message as-is.
    """
    name = (task.get("name") or "").strip()
    if not name:
        raise store.MaestroError("schedule add: 'name' is required")
    if not task.get("prompt"):
        raise store.MaestroError("schedule add: 'prompt' is required")
    _validate_cadence(task, "add")
    _validate_max_open(task, "add")
    tasks = list(cfg.scheduled)
    if _find_scheduled(tasks, name) >= 0:
        raise store.MaestroError(f"schedule add: a task named {name!r} already exists")
    new_task = {**task, "name": name}
    tasks.append(new_task)
    config_mod.write_scheduled(cfg.home, tasks)
    return new_task


def schedule_edit(cfg: Config, name: str, updates: dict) -> dict:
    """Merge `updates` onto the task currently named `name` and rewrite
    config.toml. A changed `name` in `updates` renames the task (the TUI's edit
    modal always submits the full field set, `name` included, so this is what
    makes an in-place rename through it safe). Raises `store.MaestroError` if
    no task is named `name`, the merged cadence fails `_validate_cadence`, or
    the merged name is blank or already taken by a different task.
    """
    tasks = list(cfg.scheduled)
    idx = _find_scheduled(tasks, name)
    if idx < 0:
        raise store.MaestroError(f"schedule edit: no task named {name!r}")
    merged = {**tasks[idx], **updates}
    new_name = (merged.get("name") or "").strip()
    if not new_name:
        raise store.MaestroError("schedule edit: 'name' cannot be blank")
    _validate_cadence(merged, "edit")
    _validate_max_open(merged, "edit")
    for i, t in enumerate(tasks):
        if i != idx and t.get("name") == new_name:
            raise store.MaestroError(f"schedule edit: a task named {new_name!r} already exists")
    merged["name"] = new_name
    tasks[idx] = merged
    config_mod.write_scheduled(cfg.home, tasks)
    return merged


def schedule_remove(cfg: Config, name: str) -> dict:
    """Remove the task named `name` and rewrite config.toml. Raises
    `store.MaestroError` if no task is named `name`."""
    tasks = list(cfg.scheduled)
    idx = _find_scheduled(tasks, name)
    if idx < 0:
        raise store.MaestroError(f"schedule rm: no task named {name!r}")
    removed = tasks.pop(idx)
    config_mod.write_scheduled(cfg.home, tasks)
    return removed


def schedule_set_enabled(cfg: Config, name: str, enabled: bool) -> dict:
    """Set `enabled` on the task named `name` in place and rewrite
    config.toml. Raises `store.MaestroError` if no task is named `name`."""
    tasks = list(cfg.scheduled)
    idx = _find_scheduled(tasks, name)
    if idx < 0:
        verb = "enable" if enabled else "disable"
        raise store.MaestroError(f"schedule {verb}: no task named {name!r}")
    tasks[idx] = {**tasks[idx], "enabled": enabled}
    config_mod.write_scheduled(cfg.home, tasks)
    return tasks[idx]


def import_linear(cfg: Config, url_or_id: str, *, tracker: object | None = None) -> dict:
    """Turn a Linear issue URL or bare identifier into a fully minted ticket
    (T-103) -- the on-demand, TUI/CLI-driven counterpart to the polled
    ``import_filter`` sweep ``LinearTracker.import_new`` runs from
    ``sync_external_sources``. Reuses that same ``external_source``/
    ``external_id`` linkage and the same ``LINEAR-<identifier>`` key
    convention -- one source of truth, not a second importer. Works whether
    or not "linear" is a configured ``[providers] tracker`` -- this is a
    one-off, human-initiated import, not the polled sync.

    A malformed URL/identifier raises ``store.MaestroError`` (``parse_identifier``),
    never a raw traceback. A key that's already minted is a clean no-op --
    checked directly here (not left to ``mint_one``'s own idempotent-key
    check) so a re-import never hits the network for an issue maestro
    already has.

    ``tracker`` is a test-only injection point (a ``LinearTracker`` built with
    a fake ``transport=``, exactly like ``JiraTracker`` tests do) -- the only
    thing a test should ever mock is the transport, never this function.
    Production callers (the CLI/TUI) always omit it, so the real tracker is
    built from ``cfg.provider_config``.
    """
    from .providers import linear as linear_mod

    identifier = linear_mod.parse_identifier(url_or_id)
    key = f"LINEAR-{identifier}"
    if event_log.last_seq(cfg.home, key) > 0:
        return {"key": key, "minted": False}

    if tracker is None:
        settings = cfg.provider_config.get("tracker", {}).get("linear", {})
        tracker = linear_mod.LinearTracker(settings)
    try:
        issue = tracker.view(identifier)
    except (urllib.error.URLError, RuntimeError, json.JSONDecodeError) as e:
        # Normalize the transport's raw exceptions (network/auth failures raise
        # urllib.error.URLError -- HTTPError is a subclass, so a missing/invalid
        # LINEAR_API_KEY's 401 lands here too; a GraphQL error raises RuntimeError;
        # a malformed body raises json.JSONDecodeError) into store.MaestroError at
        # this ops boundary -- "never a raw traceback" (see module docstring on
        # parse_identifier) -- so both the TUI (an error toast, app stays alive)
        # and the CLI (`maestro import-linear`, a one-line error + non-zero exit)
        # handle a Linear-side failure the same, uniform way.
        raise store.MaestroError(f"Linear import failed for {identifier}: {e}") from e
    if not issue.get("identifier"):
        raise store.MaestroError(f"Linear issue not found: {identifier}")

    title = issue.get("title") or issue["identifier"]
    intent = issue.get("description") or title
    minted_key = mint_one(
        cfg, key=key, prefix=None, title=title,
        ticket_args={
            "intent": intent,
            "kind": "implementation",
            "external_source": "linear",
            "external_id": issue["identifier"],
        },
    )
    return {"key": minted_key, "minted": True}


_REVIEW_PR_URL_RE = re.compile(r"^https?://github\.com/([^/\s]+)/([^/\s]+)/pull/(\d+)(?:[/?#].*)?$")


REVIEW_SLUG_MAX = 40


def review_title_slug(title: str | None, limit: int = REVIEW_SLUG_MAX) -> str:
    """Lowercase ASCII hyphen slug of a PR title, cut at a word boundary within *limit*; '' if nothing survives."""
    import unicodedata
    text = unicodedata.normalize("NFKD", title or "").encode("ascii", "ignore").decode()
    words = re.sub(r"[^a-z0-9]+", " ", text.lower()).split()
    slug = ""
    for w in words:
        nxt = f"{slug}-{w}" if slug else w
        if len(nxt) > limit:
            break
        slug = nxt
    return slug


def review_key(number: int, title: str | None) -> str | None:
    """`R-<number>-<slug>` for a titled PR, or None when the title yields no slug."""
    slug = review_title_slug(title)
    return store.validate_key(f"R-{number}-{slug}") if slug else None


def _review_logs_for_pr(cfg: Config, owner: str, name: str, number: int) -> list[dict]:
    """Every review of this PR, oldest first, found by probing event logs (live and archived).

    Never reads a cached snapshot. Each row is ``{key, archived, events, created}``; the PR
    identity is the `external_id` on the log's `TicketCreated`, compared case-insensitively."""
    legacy = f"REVIEW-{owner}-{name}-{number}".lower()
    slug_prefix = f"r-{number}-"
    want = f"{owner}/{name}#{number}".lower()
    found = []
    for archived, folder in ((False, cfg.home / "events"), (True, cfg.home / "events" / "_archive")):
        if not folder.is_dir():
            continue
        for p in sorted(folder.glob("*.jsonl")):
            stem = p.name[:-len(".jsonl")]
            low = stem.lower()
            if stem.endswith(".archive") or not (low.startswith(legacy) or low.startswith(slug_prefix)):
                continue
            try:
                store.validate_key(stem)
                evs = event_log.read(cfg.home, stem) if not archived else \
                    store.read_jsonl(p) + store.read_jsonl(store.archived_events_archive_path(cfg.home, stem))
            except store.MaestroError:
                continue
            created = next((e for e in evs if e.get("type") == E.TICKET_CREATED), None)
            payload = (created or {}).get("payload") or {}
            if created is None or str(payload.get("external_id") or "").lower() != want:
                continue
            found.append({"key": stem, "archived": archived, "events": evs,
                          "created": str(created.get("ts") or "")})
    found.sort(key=lambda r: (r["created"], r["key"]))
    return found


def _existing_review_key(cfg: Config, owner: str, name: str, number: int) -> str | None:
    """The live review's key for this PR (the latest one), or None."""
    live = [r for r in _review_logs_for_pr(cfg, owner, name, number) if not r["archived"]]
    return live[-1]["key"] if live else None


def _dispatcher_mod():
    from . import dispatcher  # lazy: the dispatcher imports this module
    return dispatcher


def _review_key_taken(home: Path, key: str) -> bool:
    return (event_log.last_seq(home, key) > 0 or store.archived_events_path(home, key).exists()
            or store.archived_events_archive_path(home, key).exists())


def _next_review_key(home: Path, base: str) -> str:
    """*base* with the first free numeric suffix (`-2`, `-3`, ...), probing live and archived logs."""
    n = 2
    while _review_key_taken(home, f"{base}-{n}"):
        n += 1
    return store.validate_key(f"{base}-{n}")


def _review_binding(cfg: Config, slug: str) -> str | None:
    """The `[repos.<name>]` name whose slug is *slug* (case-insensitive), if any."""
    for name, table in cfg.repos.items():
        if str(table.get("slug") or "").lower() == slug.lower() and table.get("path"):
            return name
    return None


def _review_checkout(cfg: Config, key: str, binding: repos_mod.RepoBinding, number: int,
                     head_sha: str) -> Path:
    """Check the PR head out, detached, in *key*'s own worktree.

    Only the repo's object store is touched (a fetch of the PR head ref); the
    main checkout's HEAD, index and working tree never change."""
    repo, wt = binding.path, store.worktree_path(cfg.home, key)
    timeout = binding.worktree_timeout

    def _git(*args: str, cwd: str | Path) -> subprocess.CompletedProcess:
        try:
            p = subprocess.run(["git", "-C", str(cwd), *args], capture_output=True, text=True,
                               timeout=timeout)
        except (subprocess.TimeoutExpired, OSError) as exc:
            raise store.MaestroError(f"{key}: git {args[0]} did not complete ({exc})") from exc
        if p.returncode != 0:
            raise store.MaestroError(
                f"{key}: git {' '.join(args[:2])} failed (rc={p.returncode}): {p.stderr.strip()}")
        return p

    _git("fetch", "-q", "origin", f"refs/pull/{number}/head", cwd=repo)
    fetched = _git("rev-parse", "FETCH_HEAD", cwd=repo).stdout.strip()
    if fetched != head_sha:
        raise store.MaestroError(
            f"{key}: PR #{number} head moved while checking out ({fetched[:12]} != {head_sha[:12]}); "
            "re-run `maestro review` to pick up the new head")
    if wt.exists():
        _git("checkout", "-q", "--detach", head_sha, cwd=wt)
    else:
        wt.parent.mkdir(parents=True, exist_ok=True)
        _git("worktree", "add", "-q", "--detach", str(wt), head_sha, cwd=repo)
    return wt


_REVIEW_TITLE_CAP = 200
_REVIEW_NAME_CAP = 80
_REVIEW_VIAS = ("slack", "cli", "web", "tui")
_CONTROL_RE = re.compile(r"[\x00-\x1f\x7f-\x9f\u2028\u2029]+")


def _clean_display(value, cap: int) -> str | None:
    """Other people's text as display data: control characters become spaces, then capped."""
    if not isinstance(value, str):
        return None
    text = " ".join(_CONTROL_RE.sub(" ", value).split())[:cap].strip()
    return text or None


def _record_review_request(cfg: Config, key: str, *, via: str, requested_ts: str | None,
                           requester: dict | None, where: dict | None, slug: str, number: int,
                           url: str, head_sha: str | None, previous_key: str | None = None,
                           again: bool = False) -> str:
    """Append one `ReviewRequested`: who asked, when and where. Idempotent per Slack message ts,
    or per `via` plus head sha for the other surfaces (plus the request time when *again*). Returns that anchor."""
    clean = None
    if isinstance(requester, dict):
        rid = _clean_display(requester.get("id"), _REVIEW_NAME_CAP)
        rname = _clean_display(requester.get("name"), _REVIEW_NAME_CAP)
        clean = {"id": rid, "name": rname} if (rid or rname) else None
    where = dict(where) if where else {"surface": via}
    payload = {"via": via, "requested_ts": requested_ts or store.iso_now(), "requester": clean,
               "where": where, "pr": {"slug": slug, "number": number, "url": url}}
    if head_sha:
        payload["head_sha"] = head_sha
    if previous_key:
        payload["previous_key"] = previous_key
    anchor = where.get("message_ts") if via == "slack" and where.get("message_ts") else \
        f"{via}-{head_sha or 'nohead'}" + (f"-{payload['requested_ts']}" if again else "")
    _append(cfg, key, E.REVIEW_REQUESTED, payload, actor="human",
            sid=f"review-requested-{key}-{anchor}")
    return str(anchor)


REVIEW_CLOSE_OUTCOMES = ("submitted", "pr-merged", "pr-closed", "dismissed")


def record_review_closed(cfg: Config, key: str, outcome: str, *, review_state: str | None = None,
                         actor: str = "human") -> None:
    """Append `ReviewClosed` (why a review ends) just before its phase change to done; once per review."""
    if outcome not in REVIEW_CLOSE_OUTCOMES:
        raise store.MaestroError(f"outcome must be one of {', '.join(REVIEW_CLOSE_OUTCOMES)} (got {outcome!r})")
    payload = {"outcome": outcome}
    if review_state:
        payload["review_state"] = review_state
    _append(cfg, key, E.REVIEW_CLOSED, payload, actor=actor, sid=f"review-closed-{key}")


def _record_review_pr(cfg: Config, key: str, head: dict) -> None:
    """Append `ReviewPrObserved` when the PR's title, state or size differs from the last record."""
    def num(name):
        v = head.get(name)
        return v if isinstance(v, int) and not isinstance(v, bool) else None
    payload = {"title": _clean_display(head.get("title"), _REVIEW_TITLE_CAP),
               "author": _clean_display(head.get("author"), _REVIEW_NAME_CAP),
               "state": head.get("state"), "draft": head.get("draft"),
               "head_sha": head.get("head_sha"), "base_ref": head.get("base_ref"),
               "additions": num("additions"), "deletions": num("deletions"),
               "changed_files": num("changed_files")}
    last = None
    for e in event_log.read(cfg.home, key):
        if e.get("type") == E.REVIEW_PR_OBSERVED:
            last = e.get("payload")
    if last == payload:
        return
    _append(cfg, key, E.REVIEW_PR_OBSERVED, payload, actor="human",
            sid=f"review-pr-observed-{key}-{content_hash(json.dumps(payload, sort_keys=True))[:16]}")


def _read_pr_head(cfg: Config, slug: str, number: int, vcs: object | None) -> dict:
    """One `vcs.pr_head` call for a bound repo, under that repo's credential."""
    repo_name = _review_binding(cfg, slug)
    binding = repos_mod._binding_from_table(cfg, repo_name, cfg.repos[repo_name])
    if vcs is None:
        from .providers import get_vcs
        vcs = get_vcs(cfg)
    from .dispatcher import resolve_credential
    env = resolve_credential(binding, {}).env or None
    return vcs.pr_head(number, slug, env=env)


def start_review(cfg: Config, pr_url: str, *, source: str | None = None,
                 vcs: object | None = None, via: str = "cli", requested_ts: str | None = None,
                 requester: dict | None = None, where: dict | None = None) -> dict:
    """[human] T-250: turn someone else's PR into a `review`-kind ticket (never
    `implementing`), keyed by the PR, with its head checked out in the ticket's
    own worktree.

    Idempotent: a re-run for the same head SHA is a no-op; a re-run after new
    commits starts another round (`ReviewRoundStarted`) on the same ticket. The
    ticket parks in `ready` between rounds, which the dispatcher holds for
    `review` tickets (`dispatcher._fold_and_gate`). A repo with no
    `[repos.<name>]` slug match, or a PR whose head is in a fork, mints the
    ticket but checks nothing out and asks a needs-you question instead.

    Every call records a `ReviewRequested` (who, when, where; *via* is one of
    `slack`/`cli`/`web`/`tui`) and, when the head is read, a `ReviewPrObserved`
    (title, state, size). The PR title and the requester are display data kept in
    the log only -- cleaned and capped, never in `spec.md` or the ticket title --
    and the PR body is never read. *vcs* is a test-only injection point for the VCS boundary."""
    if via not in _REVIEW_VIAS:
        raise store.MaestroError(f"via must be one of {', '.join(_REVIEW_VIAS)} (got {via!r})")
    m = _REVIEW_PR_URL_RE.match((pr_url or "").strip())
    if not m:
        raise store.MaestroError(f"not a GitHub pull request URL: {pr_url!r}")
    owner, name, number = m.group(1), m.group(2), int(m.group(3))
    slug = f"{owner}/{name}"
    legacy_key = store.validate_key(f"REVIEW-{owner}-{name}-{number}".lower())
    url = f"https://github.com/{slug}/pull/{number}"
    repo_name = _review_binding(cfg, slug)
    head: dict = {}
    head_error: Exception | None = None
    if repo_name is not None:  # read before the mint lock: the lock never covers a network call
        try:
            head = _read_pr_head(cfg, slug, number, vcs)
        except Exception as exc:
            head_error = exc
    req = dict(via=via, requested_ts=requested_ts, requester=requester, where=where,
               slug=slug, number=number, url=url)

    with store.file_lock(_dispatcher_mod()._mint_lock_target(cfg.home)):
        logs = _review_logs_for_pr(cfg, owner, name, number)
        latest = logs[-1] if logs else None
        key = latest["key"] if latest and not latest["archived"] else None
        snap = snap_mod.fold(key, latest["events"]) if key else None
        previous = None
        if str(head.get("state") or "").upper() in ("MERGED", "CLOSED"):
            if key:  # the request is recorded; the PR being closed starts no round
                _record_review_request(cfg, key, **req, head_sha=head.get("head_sha"))
                _record_review_pr(cfg, key, head)
            return {"key": key, "minted": False, "started": False, "reason": "pr not open"}
        if snap is not None and snap.phase == Phase.DONE.value:
            covered = {snap.review_head_sha} | {
                (e.get("payload") or {}).get("head_sha") for e in latest["events"]
                if e.get("type") == E.REVIEW_ROUND_STARTED}
            if head.get("head_sha") and head["head_sha"] in covered:
                anchor = _record_review_request(cfg, key, **req, head_sha=head["head_sha"], again=True)
                _record_review_pr(cfg, key, head)
                from . import notify
                notify.push(cfg, key, "asked-again", url=url,
                            requester=((requester or {}).get("name") or (requester or {}).get("id")),
                            dedupe=anchor)
                return {"key": key, "minted": False, "started": False, "reason": "asked again"}
            previous, key, snap = key, None, None
        elif latest is not None and latest["archived"]:
            previous = latest["key"]
        moved = bool(snap is not None and snap.review_head_sha and head.get("head_sha")
                     and head["head_sha"] != snap.review_head_sha)
        if moved and snap.review_pending:  # a new round would orphan the pending GitHub review
            anchor = _record_review_request(cfg, key, **req, head_sha=head["head_sha"], again=True)
            _record_review_pr(cfg, key, head)
            from . import notify
            notify.push(cfg, key, "asked-again", url=url,
                        requester=((requester or {}).get("name") or (requester or {}).get("id")),
                        text=("the PR has new commits; submit or delete your pending review "
                              f"(#{snap.review_pending.get('review_id')}) first, then re-run the request"),
                        dedupe=anchor)
            return {"key": key, "minted": False, "started": False, "reason": "pending review"}
        resume = moved and any(str(q).startswith("review-brief-") for q in snap.open_questions)
        if snap is not None and snap.open_questions and not resume:
            seen = head if head.get("head_sha") else {}
            _record_review_request(cfg, key, **req, head_sha=seen.get("head_sha"))
            if seen:
                _record_review_pr(cfg, key, seen)
            return {"key": key, "minted": False, "started": False, "reason": "question open"}

        refusal = None
        if repo_name is None:
            refusal = ("unbound", f"{slug} is not bound in any [repos.<name>] table. Bind it in "
                                  f"config.toml then re-run `maestro review {url}`, or dismiss this ticket.")
        else:
            binding = repos_mod._binding_from_table(cfg, repo_name, cfg.repos[repo_name])
            if head_error is not None:
                raise head_error
            if head.get("error") or not head.get("head_sha"):
                raise store.MaestroError(
                    f"{key or legacy_key}: cannot read PR head for {url} ({head.get('error') or 'no head sha'})")
            if head.get("is_fork"):
                refusal = ("fork", f"{url} comes from a fork; reviews only check out branches in "
                                   f"{slug} itself. Dismiss this ticket, or review it by hand.")

        minted = snap is None
        if minted:
            if logs:  # a later review of a PR already reviewed: the first key plus a numeric suffix
                key = _next_review_key(cfg.home, logs[0]["key"])
            else:
                key = review_key(number, head.get("title"))
                if key is None or _review_key_taken(cfg.home, key):
                    key = legacy_key  # no usable title, or another repo's PR owns the slug key
                if _review_key_taken(cfg.home, key):
                    key = _next_review_key(cfg.home, key)
            _dispatcher_mod().mint_one(
                cfg, key=key, prefix=None, title=f"Review {slug}#{number}", locked=True,
                ticket_args={"intent": f"Review {url} (someone else's pull request).",
                             "kind": "review", "repo": repo_name,
                             "external_source": "github-pr", "external_id": f"{slug}#{number}"})
            snap = snap_mod.load(cfg.home, key)
    _record_review_request(cfg, key, **req, head_sha=head.get("head_sha"), previous_key=previous)
    if head.get("head_sha"):
        _record_review_pr(cfg, key, head)
    if refusal is not None:
        qid = f"review-{refusal[0]}-{key}"
        if qid not in _resolved_qids(cfg, key):
            ask(cfg, key, f"{key}: {refusal[1]}", qid=qid, actor="human")
        return {"key": key, "minted": minted, "started": False, "reason": refusal[0]}
    return _begin_review_round(cfg, key, binding, number, head, url, source=source, minted=minted,
                               repo_name=None)


REVIEW_SUPERSEDED_ANSWER = "superseded: the review moved on"
_REVIEW_RESOLVABLE_QIDS = ("review-brief-", "review-unbound-", "review-fork-")


def _begin_review_round(cfg: Config, key: str, binding: repos_mod.RepoBinding, number: int,
                        head: dict, url: str, *, source: str | None = None, minted: bool = False,
                        repo_name: str | None = None) -> dict:
    """Start a round at *head*: check it out, append `ReviewRoundStarted`, resolve the open
    brief/blocked question as superseded, then set the phase to ready, in that order, so no
    sweep in between finds an answered question and spawns the generic awaiting-human skill
    (the dispatcher also finishes a crash-interrupted hand-over). *repo_name* binds a review
    minted unbound. One round start per review at a time."""
    with store.file_lock(cfg.home / "derived" / f"review-round-{key}"):
        snap = snap_mod.load(cfg.home, key)
        if snap.review_head_sha == head["head_sha"]:
            return {"key": key, "minted": False, "started": False, "reason": "up to date"}
        wt = _review_checkout(cfg, key, binding, number, head["head_sha"])
        payload = {"head_sha": head["head_sha"], "url": url}
        if source:
            payload["source"] = source
        if head.get("author"):
            payload["author"] = head["author"]
        if repo_name:
            payload["repo"] = repo_name
        _append(cfg, key, E.REVIEW_ROUND_STARTED, payload, actor="human",
                sid=f"review-round-{key}-{head['head_sha']}")
        for qid in list(snap.open_questions):
            if str(qid).startswith(_REVIEW_RESOLVABLE_QIDS):
                _append(cfg, key, E.QUESTION_ANSWERED,
                        {"qid": qid, "answer": REVIEW_SUPERSEDED_ANSWER},
                        actor="human", sid=f"ans-{key}-superseded-{qid}")
        if Phase(snap.phase) != Phase.READY:
            set_phase(cfg, key, Phase.READY, reason=f"review round at {head['head_sha'][:12]}",
                      actor="human", force=True)
    return {"key": key, "minted": minted, "started": True, "worktree": str(wt),
            "head_sha": head["head_sha"]}


def _review_target(cfg: Config, key: str, verb: str):
    """(snapshot, slug, number) of a `review` ticket, or a refusal."""
    from .review import model as review_model
    snap = snap_mod.load(cfg.home, key)
    if snap.kind != "review":
        raise store.MaestroError(f"{key}: {verb} only applies to a review ticket (kind={snap.kind})")
    slug, number = review_model._slug_number(snap)
    if not slug or number is None:
        raise store.MaestroError(f"{key}: {verb}: the review has no PR to read")
    return snap, slug, number


def rereview(cfg: Config, key: str, *, vcs: object | None = None) -> dict:
    """[human] T-296: start a new round for a brief-ready review whose PR head moved.

    Refuses while a pending GitHub review exists (GitHub allows one per user per PR, a new
    round would orphan it) and when the head has not moved."""
    snap, slug, number = _review_target(cfg, key, "rereview")
    if snap.review_pending:
        raise store.MaestroError(
            f"{key}: submit or delete your pending review first, then re-run `maestro reviews rereview {key}`")
    if not any(str(q).startswith("review-brief-") for q in snap.open_questions):
        raise store.MaestroError(f"{key}: rereview needs a brief-ready review (no open brief question)")
    repo_name = _review_binding(cfg, slug)
    if repo_name is None:
        raise store.MaestroError(f"{key}: {slug} is not bound in any [repos.<name>] table")
    head = _read_pr_head(cfg, slug, number, vcs)
    if head.get("error") or not head.get("head_sha"):
        raise store.MaestroError(f"{key}: cannot read PR head ({head.get('error') or 'no head sha'})")
    if head.get("head_sha") == snap.review_head_sha:
        raise store.MaestroError(f"{key}: no new commits (head is still {snap.review_head_sha[:12]})")
    if str(head.get("state") or "").upper() in ("MERGED", "CLOSED"):
        raise store.MaestroError(f"{key}: the pull request is {str(head['state']).lower()}")
    if head.get("is_fork"):
        raise store.MaestroError(f"{key}: the pull request now comes from a fork")
    _record_review_pr(cfg, key, head)
    binding = repos_mod._binding_from_table(cfg, repo_name, cfg.repos[repo_name])
    return _begin_review_round(cfg, key, binding, number, head,
                               snap.review_url or f"https://github.com/{slug}/pull/{number}")


def retry_review(cfg: Config, key: str, *, vcs: object | None = None) -> dict:
    """[human] T-296: re-run the request of a blocked review (unbound repo, or a fork PR).

    Refuses while the repo is still unbound or the PR is still from a fork."""
    snap, slug, number = _review_target(cfg, key, "retry")
    blocked = [q for q in snap.open_questions if str(q).startswith(("review-unbound-", "review-fork-"))]
    if not blocked:
        raise store.MaestroError(f"{key}: retry needs a blocked review (no open unbound/fork question)")
    repo_name = _review_binding(cfg, slug)
    if repo_name is None:
        raise store.MaestroError(f"{key}: {slug} is still not bound in any [repos.<name>] table")
    head = _read_pr_head(cfg, slug, number, vcs)
    if head.get("error") or not head.get("head_sha"):
        raise store.MaestroError(f"{key}: cannot read PR head ({head.get('error') or 'no head sha'})")
    if head.get("is_fork"):
        raise store.MaestroError(f"{key}: the pull request is still from a fork")
    if str(head.get("state") or "").upper() in ("MERGED", "CLOSED"):
        raise store.MaestroError(f"{key}: the pull request is {str(head['state']).lower()}")
    _record_review_pr(cfg, key, head)
    binding = repos_mod._binding_from_table(cfg, repo_name, cfg.repos[repo_name])
    return _begin_review_round(cfg, key, binding, number, head,
                               snap.review_url or f"https://github.com/{slug}/pull/{number}",
                               repo_name=repo_name)


REVIEW_SEVERITIES = ("blocking", "question", "nit")
REVIEW_VERDICTS = ("approve", "request-changes", "comment")


def _review_round_snap(cfg: Config, key: str, verb: str):
    """The folded snapshot of a `review` ticket in `qa`; anything else refuses."""
    snap = snap_mod.load(cfg.home, key)
    if snap.kind != "review":
        raise store.MaestroError(f"{key}: {verb} only applies to a review ticket (kind={snap.kind})")
    if snap.phase != Phase.QA.value:
        raise store.MaestroError(f"{key}: {verb} needs phase qa, ticket is in {snap.phase}")
    if not snap.review_head_sha:
        raise store.MaestroError(f"{key}: {verb}: no review round has started")
    return snap


def record_review_finding(cfg: Config, key: str, *, file: str, line: int, severity: str,
                          comment: str, actor: str = "reconciler") -> dict:
    """[agent] T-251: record one drafted review comment on the current round's PR head.

    A finding is structured data -- file, line, severity (`REVIEW_SEVERITIES`) and a
    comment drafted to be posted as is. Idempotent per content: the same finding
    twice appends once."""
    snap = _review_round_snap(cfg, key, "review-finding")
    if severity not in REVIEW_SEVERITIES:
        raise store.MaestroError(
            f"{key}: severity must be one of {', '.join(REVIEW_SEVERITIES)} (got {severity!r})")
    file = (file or "").strip()
    if not file:
        raise store.MaestroError(f"{key}: review-finding needs a non-empty --file")
    if not isinstance(line, int) or line < 1:
        raise store.MaestroError(f"{key}: --line must be a positive integer (got {line!r})")
    comment = (comment or "").strip()
    if not comment:
        raise store.MaestroError(f"{key}: review-finding needs a non-empty --comment")
    payload = {"head_sha": snap.review_head_sha, "file": file, "line": line,
               "severity": severity, "comment": comment}
    _append(cfg, key, E.REVIEW_FINDING_RECORDED, payload, actor=actor,
            sid=f"review-finding-{key}-{content_hash(json.dumps(payload, sort_keys=True))[:16]}")
    return payload


def review_brief_path(home: Path, key: str) -> Path:
    return home / "derived" / "briefs" / f"{store.validate_key(key)}.md"


def render_review_brief(snap, brief: dict, findings: list[dict]) -> str:
    """The human-readable brief: what the PR does, what was checked, the findings, the
    decisions only the human can make, a suggested verdict and a reading order."""
    link = f"[{snap.review_url}]({snap.review_url})" if snap.review_url else "(no url)"
    lines = [f"# Review brief: {snap.key}", "",
             f"PR: {link} at `{(brief.get('head_sha') or '')[:12]}`"]
    if snap.review_source:
        lines.append(f"Source: {snap.review_source}")
    lines += ["", "## What the PR does", "", brief["summary"], "", "## What was checked", "",
              brief["checked"], "",
              "> The PR has no acceptance criteria. Its claims come from the PR description "
              "and the diff was checked against those, which is weaker than checking a spec.",
              "", "## Findings", ""]
    if not findings:
        lines.append("None.")
    for f in findings:
        lines.append(f"- **{f['severity']}** `{f['file']}:{f['line']}` -- {f['comment']}")
    lines += ["", "## Decisions for you", "", brief["decisions"], "",
              "## Suggested verdict", "", brief["verdict"], "", "## Reading order", "",
              brief["reading_order"], ""]
    return "\n".join(lines)


def write_review_brief(cfg: Config, key: str, *, summary: str, checked: str, decisions: str,
                       verdict: str, reading_order: str, actor: str = "reconciler") -> dict:
    """[agent] T-251: write the round's brief, then hand the ticket to the human.

    Records `ReviewBriefWritten`, writes `derived/briefs/<KEY>.md`, and asks the human
    one question (qid per head SHA) so the ticket parks in `awaiting-human` -- the
    dispatcher's existing notification hook (`notify.maybe_notify`) fires on that
    entry. The question text is the headline; the brief file holds the detail."""
    snap = _review_round_snap(cfg, key, "review-brief")
    if verdict not in REVIEW_VERDICTS:
        raise store.MaestroError(
            f"{key}: verdict must be one of {', '.join(REVIEW_VERDICTS)} (got {verdict!r})")
    fields = {"summary": summary, "checked": checked, "decisions": decisions,
              "reading_order": reading_order}
    for name, value in fields.items():
        if not (value or "").strip():
            raise store.MaestroError(f"{key}: review-brief needs a non-empty --{name.replace('_', '-')}")
    path = review_brief_path(cfg.home, key)
    brief = {"head_sha": snap.review_head_sha, "verdict": verdict, "path": str(path),
             **{k: v.strip() for k, v in fields.items()}}
    store.atomic_write(path, render_review_brief(snap, brief, snap.review_comments))
    _append(cfg, key, E.REVIEW_BRIEF_WRITTEN, brief, actor=actor,
            sid=f"review-brief-{key}-{snap.review_head_sha}")
    blocking = sum(1 for f in snap.review_comments if f["severity"] == "blocking")
    text = (f"{key}: review brief ready for {snap.review_url or key} -- suggested verdict "
            f"{verdict}, {len(snap.review_comments)} finding(s), {blocking} blocking. "
            f"Read {path}, then decide.")
    qid = ask(cfg, key, text, qid=f"review-brief-{key}-{snap.review_head_sha[:12]}", actor=actor)
    return {"key": key, "brief": str(path), "qid": qid, "findings": len(snap.review_comments)}


def sync_tracker(cfg: Config, name: str | None = None) -> dict:
    """[human] T-110: explicit, on-demand bulk import -- the counterpart to the
    dispatcher's own polled sync tick (``dispatcher.sync_external_sources``),
    whose ``import_new`` call is gated off by default (per-tracker
    ``auto_import``, default ``False``) so a configured tracker never silently
    floods the ``_new`` inbox with every matching issue. This verb calls
    ``tracker.import_new(home)`` directly -- bypassing both the ``auto_import``
    gate and the sync-interval cursor -- for the named tracker, or every
    configured tracker when ``name`` is omitted. Idempotent on rerun:
    ``import_new``'s own dedup guard (an already-minted key is skipped) means a
    second call enqueues nothing already imported.
    """
    from . import providers

    trackers = providers.get_trackers(cfg)
    if name is not None:
        if name not in trackers:
            raise store.MaestroError(f"no tracker configured named {name!r}")
        trackers = {name: trackers[name]}
    if not trackers:
        raise store.MaestroError("no tracker configured (providers.tracker)")

    imported = {tname: tracker.import_new(cfg.home) for tname, tracker in trackers.items()}
    return {"imported": imported, "total": sum(imported.values())}


def stop_session(cfg: Config, key: str, *, wait: float = 10.0) -> dict:
    """[human] SIGTERM one key's live reconciler session, appending NOTHING to the log.

    Refuses (``stopped: False``, no signal sent) with no claim, a dispatcher-owned
    ``testrun`` / ``restack`` claim, a verdict other than ``confirmed`` (re-probed
    right before signalling), or a pid that does not lead its own process group.
    Never escalates to SIGKILL; a survivor is reported and its claim left alone. A dead
    process's claim is reclaimed by the next sweep's ``claims.active_keys``. No
    ``Failed`` event, so ``failure_count`` / backoff are untouched (unlike the watchdog).
    """
    home = cfg.home
    claim = claims.read_claim(home, key)
    out: dict = {"key": key, "pid": None, "verdict": "unknown", "stopped": False}
    if not claim:
        return {**out, "outcome": "refused: no claim"}
    out["pid"] = claim.get("pid")
    kind = claim.get("kind")
    if kind in ("testrun", "restack"):
        return {**out, "outcome": f"refused: {kind} claim is dispatcher-owned"}
    pid = claims._sanitize_pid(claim.get("pid"))
    verdict = claims.verify_claim(home, key)
    out["verdict"] = verdict
    if pid is None or verdict != "confirmed":
        return {**out, "outcome": f"refused: process identity {verdict}"}
    try:
        if os.getpgid(pid) != pid:
            return {**out, "outcome": "refused: pid does not lead its own process group"}
        os.killpg(pid, signal.SIGTERM)
    except ProcessLookupError:
        return {**out, "stopped": True, "outcome": "already gone"}
    except OSError as e:
        return {**out, "outcome": f"refused: {e}"}
    deadline = time.monotonic() + max(0.0, wait)
    while claims.pid_alive(pid):
        if time.monotonic() >= deadline:
            return {**out, "outcome": f"still running after {wait:g}s"}
        time.sleep(0.05)
    return {**out, "stopped": True, "outcome": "stopped"}
