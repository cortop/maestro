"""The dispatcher — a level-triggered, non-blocking work queue.

This is pure Python (no LLM). A launchd ``StartInterval`` fires ``maestro dispatch``
every few minutes; each invocation:

  1. mints tickets from the ``_new`` inbox,
  2. sweeps every ticket's *snapshot* (cheap — never the full log),
  3. computes which are DUE (spec changed, inbox pending, requeue timer elapsed,
     or simply in an active phase),
  4. skips keys already claimed by a live session (per-key serialization),
  5. spawns one reconciler per remaining due key, up to ``max_concurrency``,
  6. exits immediately — it NEVER blocks on a ralph-loop.

No global lock, no wave barrier. Different keys are wholly independent.
"""
from __future__ import annotations

import contextlib
import json
import os
import re
import shlex
import shutil
import signal
import subprocess
import sys
from dataclasses import dataclass
from dataclasses import field
from pathlib import Path
from typing import Callable
from typing import Iterable
from typing import NamedTuple

from . import alarm
from . import base_ci
from . import claims
from . import config as config_mod
from . import credentials
from . import event_log
from . import events as E
from . import fleet
from . import inbox
from . import notify
from . import ratelimit
from . import review as review_mod
from . import schedule
from . import slack_watcher
from . import snapshot as snap_mod
from . import spend
from . import steplog
from . import store
from .config import Config
from .gates import backend_interlock_reason  # noqa: F401 (re-export)
from .gates import parse_spec_overrides  # noqa: F401 (re-export)
from .gates import runner_interlock_reason
from .gates import spec_priority  # noqa: F401 (re-export)
from .gates import spec_runner  # noqa: F401 (re-export)
from .idempotency import content_hash
from .sessions import SessionManager
from .statemachine import ACTIVE_PHASES
from .statemachine import SLEEPING_PHASES
from .statemachine import TERMINAL_PHASES
from .statemachine import Phase


@dataclass
class DueResult:
    due: bool
    reason: str


def spec_text_on_disk(home: Path, key: str) -> str | None:
    """*key*'s spec.md exactly as stored: decoded from bytes, so newlines are not translated."""
    path = store.spec_path(home, key)
    if not path.exists():
        return None
    return path.read_bytes().decode("utf-8")


def spec_hash_on_disk(home: Path, key: str) -> str | None:
    text = spec_text_on_disk(home, key)
    return None if text is None else content_hash(text)


_DEPENDS_ON_RE = re.compile(r"^\s*dependsOn\s*:\s*\[([^\]]*)\]", re.MULTILINE)
_KEY_RE = re.compile(r"^([A-Za-z]+)-(\d+)$")


def split_key(key: str) -> tuple:
    """Natural sort key: (0, prefix, number) for well-formed keys, (1, key, 0) for others."""
    m = _KEY_RE.match(key)
    if m:
        return (0, m.group(1), int(m.group(2)))
    return (1, key, 0)


def _rotation_cursor_path(home: Path) -> Path:
    return home / "derived" / ".rotation_cursor.json"


def _apply_rotation(home: Path, due: list, bindings_by_key: dict, cursor: dict) -> list:
    """T-63 (MTO-9 defect 4b): rotate the same-priority tiebreak, scoped per
    repo, so repeated sweeps under sustained pressure don't always favor the
    lexically-first `split_key` among equal-priority competitors. `due` must
    already be sorted (priority, split_key) -- that stays the base/fallback
    order verbatim; this only reshuffles the STARTING POINT within each
    (repo, priority) group of size > 1, never the group membership or the
    across-priority order, so MTO-7's own guarantees (priority never bypasses
    a brake, total deterministic order) are unaffected. `cursor` is
    `{repo_name: {str(priority): last_spawned_key}}`, read once by the caller
    via `store.read_json` (already degrades a missing/corrupt file to `{}`
    without raising) -- a `last_spawned_key` absent from its group (stale,
    or never set) leaves that group in its base order, so a cold cursor is
    provably identical to today's behavior.
    """
    groups: dict[tuple[str, int], list] = {}
    order: list[tuple[str, int]] = []
    for key, reason in due:
        binding = bindings_by_key.get(key)
        repo_name = binding.name if binding is not None else "default"
        gkey = (repo_name, spec_priority(home, key))
        if gkey not in groups:
            groups[gkey] = []
            order.append(gkey)
        groups[gkey].append((key, reason))

    rotated: list = []
    for gkey in order:
        group = groups[gkey]
        if len(group) > 1:
            repo_name, priority = gkey
            last_key = (cursor.get(repo_name) or {}).get(str(priority))
            idx = next((i for i, (k, _) in enumerate(group) if k == last_key), None)
            if idx is not None:
                group = group[idx + 1:] + group[:idx + 1]
        rotated.extend(group)
    return rotated


def parse_depends_on(spec_text: str) -> list[str]:
    """Extract the dependsOn list from a spec's loose frontmatter."""
    m = _DEPENDS_ON_RE.search(spec_text)
    if not m:
        return []
    raw = m.group(1)
    return [k.strip() for k in raw.split(",") if k.strip()]


# AD-7: merging is always a human decision, unconditionally -- every spawned
# reconciler is denied `gh pr merge` regardless of ticket or phase. Formerly
# gated by approval tier (`tier_denylist`, tier>=1 only); tier is gone, so this
# is now a flat constant, unioned with `phase_denylist` at the same spawn site
# as before (see the `sessions.spawn` call in `dispatch()` below).
MERGE_DENYLIST = ["Bash(gh pr merge:*)"]


# T-251: a review session only drafts; every `gh` verb that writes to GitHub is denied it.
REVIEW_POST_DENYLIST = [f"Bash(gh {verb}:*)" for verb in (
    "api", "issue", "pr close", "pr comment", "pr edit", "pr review", "pr ready", "pr reopen")]


def phase_denylist(phase: str, kind: str | None = None) -> list[str]:
    """Tool-surface denylist for a spawned reconciler, keyed by phase (RF-6).

    Unioned with ``MERGE_DENYLIST`` at spawn time. Empty for every phase except
    ``qa``: a QA reconciler judges a diff independently of the agent that wrote
    it, so it must not be able to Edit or Write the code it's reviewing. T-251: a
    `review`-kind ticket's `qa` round additionally cannot post to GitHub
    (`REVIEW_POST_DENYLIST`); it only drafts.
    """
    try:
        if Phase(phase) != Phase.QA:
            return []
    except ValueError:
        return []
    return ["Edit", "Write"] + (REVIEW_POST_DENYLIST if kind == "review" else [])


def resolved_allowed_tools(cfg: Config, binding) -> list[str]:
    """Per-key --allowedTools additions (GA-10): the board-wide
    ``reconcile_allowed_tools`` list unioned with *binding*'s own
    ``reconcile_allowed_tools`` -- an unset/empty repo list simply contributes
    nothing extra, so it inherits the board-wide list rather than replacing it.
    Threaded through ``sessions.spawn`` per key, beside ``MERGE_DENYLIST``, and
    merged by the session backend with the process-wide base grant (maestro CLI
    verbs + ``reconcile_web_tools``) into exactly ONE ``--allowedTools`` flag
    (see ``sessions.ClaudeCliSessions.spawn``).
    """
    merged = list(cfg.reconcile_allowed_tools)
    if binding is not None:
        for tool in binding.reconcile_allowed_tools:
            if tool not in merged:
                merged.append(tool)
    return merged


def resolve_credential(binding, cache: dict) -> credentials.CredentialResolution:
    """*binding*'s resolved gh credential overlay (GA-17), memoized in *cache*
    (caller-owned, keyed by ``(gh_account, token_env)``) so N keys bound to the
    same repo resolve the token once per sweep -- see ``maestro.credentials``.
    ``binding is None`` (defensive -- mirrors ``resolved_allowed_tools``'s own
    None-handling; shouldn't happen for a key already in ``bindings_by_key``)
    resolves to "nothing configured", same as a binding with neither field set.
    """
    gh_account = binding.gh_account if binding is not None else None
    token_env = binding.token_env if binding is not None else None
    return credentials.resolve_cached(gh_account, token_env, cache)


# GA-16: the FULL verb whitelist ANY spawned reconciler could ever be granted
# -- the ceiling `health.check_reconciler_permissions` measures a bound repo's
# settings against, and the universe `phase_verb_grant`/`phase_verb_denylist`
# below (RB-16) partition per phase for what a given spawn ACTUALLY gets via
# --allowedTools/--disallowedTools. Lives here, not cli.py, so
# ``health.check_reconciler_permissions`` can read the very same tuple without
# an import cycle (cli.py already imports this module; the reverse would be
# circular) -- MTO-5, replacing a hand-maintained duplicate in
# ``RECONCILER_REQUIRED_TOOLS`` below that had silently drifted from what GA-3
# actually emits. ``cli._AGENT_TOOL_VERBS`` re-exports this tuple under its
# old name for backward-compat imports.
#
# NEVER add "approve" (self-clears the tier-2 gate AD-1 exists to enforce),
# "restore" (the one irreversible verb), "fleet" (launchd + the pause kill
# switch), or any other human-only verb here -- and never collapse this to
# the bare wildcard "maestro:*", which grants all of those at once.
# sorted-registry
AGENT_TOOL_VERBS = (
    # The "[agent]"-tagged verbs registered in build_parser() (enforced by
    # tests/test_web_tools.py::test_agent_grant_matches_cli_agent_tags), plus
    # env/show/create, which skills genuinely invoke but build_parser() doesn't tag.
    "append",
    "ask",
    "brief",
    "capture-tests",
    "check-conflicts",
    "check-merged",
    "checked",
    "create",  # maestro-reconcile-awaiting-human.md mints implementation tickets
    "env",  # every phase preamble's first command, all phase files
    "events",
    "fail",
    "finalize",
    "fold-inbox",
    "fold-steps",
    "handoff",
    "impl-turn",
    "inbox-ack",
    "local-backup",
    "locate",
    "observe-spec",
    "open-pr",
    "pr-size",
    "qa-brief",
    "qa-verdict",
    "release",
    "reply-review",
    "requeue",
    "review-brief",
    "review-finding",
    "set-phase",
    "show",  # maestro-reconcile-passive.md reads pending_inbox through it
    "slack-cursor",  # the Slack watcher session (never a reconciler phase)
    "slack-intake",  # the Slack watcher session (never a reconciler phase)
    "snapshot",
    "sync-base",
    "verify-ac",
    "worktree",
)

# The coarse wildcard a human grants by hand in a settings file (see this
# repo's own ``.claude/settings.json``) -- a different trust boundary than the
# spawner emitting it itself (AD-1's concern is specifically the spawner
# self-widening), so it stays an accepted -- but no longer the *only*
# accepted -- form of the 'maestro' requirement below. MUST equal
# ``AGENT_TOOL_VERBS``'s render prefix; ``sessions._reconciler_tool_grants``
# asserts this constant is ``RECONCILER_REQUIRED_TOOLS[0]`` so the two can
# never silently drift apart.
MAESTRO_COARSE_GRANT = "Bash(maestro:*)"


def maestro_verb_grant(verbs=AGENT_TOOL_VERBS) -> list[str]:
    """The verb-scoped ``Bash(maestro <verb>:*)`` rules for *verbs* -- the
    literal rule shape GA-3 emits in place of the bare ``Bash(maestro:*)``
    wildcard, which the spawner is tested to never emit (AD-1,
    ``tests/test_web_tools.py::test_bare_wildcard_never_appears``). Called
    with the default (the full ``AGENT_TOOL_VERBS`` ceiling) by
    ``health.check_reconciler_permissions`` (the settings.json doctor check --
    a bound repo's static permissions must cover everything ANY phase could
    ever request) and with a phase-narrowed subset by ``phase_verb_grant``/
    ``phase_verb_denylist`` below (RB-16 -- what a given spawn actually gets).
    One render function, so neither drifts from the ``Bash(maestro <verb>:*)``
    shape the other expects.
    """
    return [f"Bash(maestro {verb}:*)" for verb in verbs]


# RB-16: the maestro-verb SUBSET each phase's own skill file actually invokes
# (see skills/maestro-reconcile-<suffix>.md), replacing the flat
# AGENT_TOOL_VERBS every spawned reconciler was granted regardless of phase
# before this ticket. Keyed by the same skill suffix `_PHASE_COMMAND_SUFFIX`
# resolves (defined below, beside `resolve_reconcile_command`) -- so a
# phase's verb grant always matches the verb set of the skill it is actually
# about to spawn, never a second, independently-drifting phase->verb table.
# Hand-authored, same "exhaustive table + drift test" posture as
# `PHASE_CLASS`/`_PHASE_COMMAND_SUFFIX` themselves -- runtime-parsing the
# skill markdown would tie this to one specific install layout (maestro is
# project-agnostic; a bound repo's skills may not even live at this path), so
# the sanctioned fallback (RB-16 spec Notes) is a hand table plus a test
# that fails on drift: `tests/test_phase_verb_grant.py` greps every skill
# file -- and, for `implementing`, the maestro/_implementing_rounds/*.md
# round files `maestro brief` renders into the round instructions a spawned
# reconciler actually follows -- for `maestro <verb>` invocations and fails
# if one names a verb its phase isn't granted here.
#
# `capture-tests`/`check-conflicts`/`check-merged`/`fold-steps` are granted to
# NO phase: all four are dispatcher-owned (`ops.route_conflict`/`ops.
# check_merged` run in-process, actor="dispatcher", never via a reconciler's
# own Bash; `capture-tests` is for a `test_command`-configured board whose
# `implementing` skill calls it explicitly -- unset on this board, so its own
# skill file doesn't yet, see that skill's step 2). `events` USED to be in
# this granted-to-nothing set too -- T-128 gave `implementing` its first
# caller (reading a review comment's raw `comment_id` for `reply-review`,
# which `maestro snapshot` doesn't surface), so it moved to that phase's own
# row below instead.
_PHASE_VERB_GRANT_BY_SUFFIX: dict[str, tuple[str, ...]] = {
    "triaging": ("ask", "env", "fold-inbox", "locate", "observe-spec", "release", "snapshot"),
    "awaiting-human": ("append", "create", "env", "finalize", "fold-inbox", "inbox-ack",
                        "observe-spec", "release", "set-phase", "snapshot"),
    "ready": ("ask", "env", "fold-inbox", "inbox-ack", "observe-spec", "release", "requeue",
              "set-phase", "snapshot", "worktree"),
    "researching": ("append", "ask", "env", "fold-inbox", "observe-spec", "release", "snapshot"),
    "implementing": ("append", "ask", "brief", "env", "events", "fail", "finalize", "fold-inbox",
                      "handoff", "impl-turn", "local-backup", "locate", "observe-spec",
                      "open-pr", "pr-size", "release", "reply-review", "set-phase", "snapshot",
                      "sync-base", "verify-ac", "worktree"),
    "qa": ("append", "ask", "env", "fail", "fold-inbox", "locate", "observe-spec", "qa-brief",
           "qa-verdict", "release", "set-phase"),
    # T-251: a review ticket's `qa` round -- it drafts findings and a brief; the brief verb
    # itself parks the ticket, so no set-phase/ask.
    "review": ("env", "fail", "fold-inbox", "locate", "release", "review-brief",
               "review-finding", "show", "snapshot"),
    "passive": ("append", "ask", "checked", "env", "finalize", "fold-inbox", "inbox-ack",
                "observe-spec", "release", "set-phase", "show", "snapshot"),
}


def _phase_verb_suffix(phase: str, kind: str | None = None) -> str:
    """Same resolution `resolve_reconcile_command` uses for which skill file
    spawns -- an unrecognized *phase* falls back to "passive" here too, so a
    phase this table hasn't caught up with yet still gets *a* working verb
    set (fail toward working, never toward wedged). T-251: a `review`-kind ticket's
    `qa` round resolves to the `review` suffix."""
    if kind == "review" and phase == Phase.QA.value:
        return "review"
    try:
        return _PHASE_COMMAND_SUFFIX[Phase(phase)]
    except (ValueError, KeyError):
        return "passive"


def phase_verbs_by_suffix(suffix: str) -> tuple[str, ...]:
    """RB-16: the raw (unrendered) maestro-verb tuple for skill-file SUFFIX
    *suffix* (e.g. ``"qa"``, ``"passive"``) -- the same key
    ``skills_install.PHASE_FILES``/``_PHASE_COMMAND_SUFFIX`` already share.
    The one place ``_PHASE_VERB_GRANT_BY_SUFFIX`` is read from, so every
    consumer of a phase's verb set -- a claude spawn's ``--allowedTools``
    (`phase_verb_grant`/`phase_verb_denylist` below), an opencode agent
    stub's own ``permission.bash`` override (`skills_install`), a pi spawn's
    guard data (`sessions.PiCliSessions.spawn` via `verbs_from_allowed_tools`
    below) -- reads the identical set, never a second hand-typed one.
    """
    return _PHASE_VERB_GRANT_BY_SUFFIX[suffix]


def phase_verb_grant(phase: str, kind: str | None = None) -> list[str]:
    """The ``Bash(maestro <verb>:*)`` ALLOW rules a *phase*-spawned reconciler
    is granted (RB-16) -- the phase-narrowed replacement for handing every
    spawn the full ``maestro_verb_grant(AGENT_TOOL_VERBS)``. Resolved per key
    at the same spawn site as `phase_denylist`/`resolved_allowed_tools` (see
    `dispatch()` below), so a `qa` spawn and a `triaging` spawn in the same
    sweep -- sharing one `SessionManager` -- get different verb grants.
    """
    return maestro_verb_grant(phase_verbs_by_suffix(_phase_verb_suffix(phase, kind)))


def skill_grant(command: str) -> list[str]:
    """The ``Skill(<name>)`` ALLOW rule for the ONE reconcile command this
    spawn is about to invoke.

    A reconciler is told to load ``/maestro-reconcile-<phase>``, and the model
    reaches for the ``Skill`` tool to do it. Those files are installed as slash
    COMMANDS (``skills_install``), never as registry skills, and a Skill call
    whose target is a command is permission-gated -- which in headless ``-p``
    is auto-declined. Measured on the dogfood board: 249 sessions, one denial
    each, 142 of them on the session's literal first turn. The reconciler then
    recovers (it reads the file or improvises the step), so the cost is a burnt
    turn per session rather than a lost step -- but it is burnt every session,
    every phase.

    Scoped to the single resolved command on purpose. A bare ``Skill`` rule
    would admit every skill and slash command resolvable from the worktree --
    80 and 142 respectively in a dd-source checkout, including ones that delete
    caches or implement tickets -- the same self-widening AD-1 forbids for
    ``Bash(maestro:*)``.

    Not in ``sessions._reconciler_tool_grants``: that is built once per sweep before
    the per-key loop, so it structurally cannot vary by phase (RB-16 moved the
    verb grant out for the same reason). Not in ``.claude/settings.json``
    either: 57 of the 249 ran with a cwd under ``derived``-adjacent scratch,
    which carries only a ``.claude/commands`` symlink and no settings file.
    """
    name = command.lstrip("/")
    return [f"Skill({name})"] if name else []


def qa_skill_grant(phase: str, binding) -> list[str]:
    """The ``Skill(<name>)`` ALLOW rule for *binding*'s ``qa_skill``, on a
    ``qa`` spawn only -- the QA reconcile command invokes it in-session, and
    an ungranted Skill call is auto-declined in headless ``-p`` (see
    ``skill_grant``). Every other phase gets nothing."""
    if phase != Phase.QA.value or binding is None or not binding.qa_skill:
        return []
    return skill_grant(binding.qa_skill)


def phase_verb_denylist(phase: str, kind: str | None = None) -> list[str]:
    """The ``Bash(maestro <verb>:*)`` DENY rules for every verb `phase_verb_grant`
    does NOT grant *phase* -- the enforcement half of RB-16's narrowing.

    Emitted via ``--disallowedTools`` (unioned with `MERGE_DENYLIST`/
    `phase_denylist` at the same `dispatch()` spawn site) rather than left to
    mere omission from ``--allowedTools``: a bound repo's OWN Claude settings
    can separately grant the coarse ``Bash(maestro:*)`` wildcard for humans
    (this repo's own ``.claude/settings.json`` does exactly that, left
    untouched by design -- RB-16 spec Notes/AC3), and Claude Code lets an
    explicit deny win over any allow -- the same precedent `phase_denylist`'s
    Edit/Write block for `qa` already relies on (that block would be just as
    moot under `permission_mode="acceptEdits"` otherwise). Without an explicit
    deny, a narrower ``--allowedTools`` alone would be silently defeated in
    exactly the repo that most needs it: maestro's own dogfood checkout.
    """
    granted = set(phase_verbs_by_suffix(_phase_verb_suffix(phase, kind)))
    return maestro_verb_grant([v for v in AGENT_TOOL_VERBS if v not in granted])


# RB-16 fix round: the non-Claude runners (opencode, pi) have no --allowedTools/
# --disallowedTools flag of their own -- OpencodeCliSessions.spawn and
# PiCliSessions.spawn (sessions.py) both discard those two dispatch()-supplied
# params outright. Before this, that meant they fell back to their own static,
# board-wide permission surfaces (runner_permissions.opencode_permission_block,
# pi_guard.install), which -- unlike phase_verb_grant/phase_verb_denylist above
# -- always rendered the FULL AGENT_TOOL_VERBS ceiling regardless of phase: a
# qa-phase ticket with runner=opencode or runner=pi could still call `maestro
# finalize` (this board's own config has both runners enabled -- see
# tests/test_phase_verb_grant.py's opencode/pi coverage). Rather than thread a
# THIRD, independently-shaped phase argument through the `SessionManager`
# Protocol (four backends, every call site, every test), this recovers the
# exact same phase-narrowed verb set from the rendered `--allowedTools` list
# dispatch() already builds via `phase_verb_grant` above -- the one shared
# source every runner's own permission surface keys off, matching
# `runner_permissions._risky_verbs`'s own "extract from the rendered form,
# never a second hand-typed copy" precedent.
_MAESTRO_VERB_GRANT_RE = re.compile(r"^Bash\(maestro ([\w-]+):\*\)$")


def verbs_from_allowed_tools(allowed_tools: Iterable[str] | None) -> tuple[str, ...]:
    """Recover the raw maestro-verb tuple `phase_verb_grant` rendered into
    *allowed_tools* (a real spawn's resolved ``--allowedTools`` list) -- the
    single source a non-Claude runner's own declarative permission surface
    keys off (see the module comment above). Any entry that isn't a
    ``Bash(maestro <verb>:*)`` rule (e.g. ``resolved_allowed_tools``'
    repo-specific grants) is silently skipped, never mistaken for a verb.
    Returns ``()`` for ``None``/empty input -- callers fall back to their own
    ceiling default (RB-16: fail toward working, not toward wedged) rather
    than treating an empty tuple as "deny everything".
    """
    if not allowed_tools:
        return ()
    return tuple(m.group(1) for rule in allowed_tools
                 if (m := _MAESTRO_VERB_GRANT_RE.match(rule)))


# GA-16 / MTO-5: the spawned-reconciler Bash surface a bound repo's Claude Code
# settings must grant, as ``health.check_reconciler_permissions`` checks it.
# Two already-specified sources, unioned:
#   (1) GA-3's maestro-verb grant, represented here by ``MAESTRO_COARSE_GRANT``
#       -- but ``check_reconciler_permissions`` treats this one entry
#       specially (dual acceptance, decided explicitly in MTO-5 rather than
#       drifted into): a repo's settings satisfy it via EITHER this coarse
#       wildcard OR the full narrowed ``maestro_verb_grant()`` set (the
#       literal form the spawner actually emits) -- so the requirement is
#       satisfiable by what GA-3 really emits, not only by a pattern the
#       spawner is forbidden to emit. The remaining entries below are plain
#       literals with the same kind of dual acceptance (T-94,
#       ``RECONCILER_LITERAL_COVERAGE`` below / ``health._literal_covered``):
#       the literal itself, or every one of its own narrower coverage rules.
#   (2) the git/gh/test-runner commands
#       ``skills/maestro-reconcile-implementing.md`` runs post-GA-12 --
#       fetch/rebase, add/commit/push, ``gh pr create``/``gh pr view``.
#       ``.venv/bin/`` -- maestro's own venv, used by that skill's
#       ``.venv/bin/python -m pytest`` -- used to live in this board-wide
#       tuple too, demanded of every bound repo regardless of toolchain
#       (wrong: a yarn/Bazel-bound repo has no such path and never will,
#       MTO-5). It now lives in ``MAESTRO_OWN_REPO_EXTRA_TOOLS`` below and is
#       required only of the binding that resolves to maestro's own repo
#       checkout (``health._is_maestro_own_repo``).
# GA-10's per-repo ``reconcile_allowed_tools`` is the *mechanism* a human uses
# to grant (2) via ``--allowedTools`` instead of a settings file -- not a fixed
# pattern list itself, so there is nothing to union in from it here.
# NOT the preamble: GA-10 already shrank every phase preamble to almost no
# bash, so a preamble-derived list would collapse to just the maestro verbs
# and miss exactly the git/gh/test-runner gap this ticket exists to catch.
RECONCILER_REQUIRED_TOOLS = (
    MAESTRO_COARSE_GRANT,
    "Bash(git:*)",
    "Bash(gh:*)",
    "Bash(python3:*)",
)

# Module-load-time guard: was `sessions._reconciler_tool_grants`'s own assert
# before RB-16 moved the maestro-verb grant out of that (process-wide, phase-
# blind) function into `phase_verb_grant`/`phase_verb_denylist` above (per-key,
# phase-scoped). Lives here now instead -- both sides of the equality are
# module-level constants of THIS module, so this needs no call site to run.
assert RECONCILER_REQUIRED_TOOLS[0] == MAESTRO_COARSE_GRANT == "Bash(maestro:*)", \
    "RECONCILER_REQUIRED_TOOLS's maestro-verb entry moved -- update phase_verb_denylist too"

# MTO-5: required only of the binding that resolves to maestro's own repo
# checkout -- see ``health._is_maestro_own_repo``. A foreign yarn/Bazel-bound
# repo is never measured against this.
MAESTRO_OWN_REPO_EXTRA_TOOLS = (
    "Bash(.venv/bin/:*)",
)

# T-94: the coverage-aware dual-accept for the four non-maestro literals above
# (``_missing_maestro_grant``'s own mechanism, generalized past just the
# maestro verb): a repo whose allow list carries EVERY one of a literal's
# narrower rules here, instead of the coarse literal itself, still satisfies
# it -- e.g. ``Bash(gh pr:*)`` alone covers ``Bash(gh:*)``. Each value is the
# minimal set of narrower rules that, together, cover every concrete
# invocation ANY reconciler skill actually makes of that command (never a
# blanket "any narrower rule accepted" -- a strict subset, e.g. only
# ``Bash(gh api:*)``, must still warn, T-94's own no-false-negative AC).
# Matching stays exact-string per entry (``health._literal_covered``), so
# there is no prefix ambiguity to get token boundaries wrong on -- e.g.
# ``Bash(ghq:*)`` can never collide with ``Bash(gh pr:*)``.
#   - gh: only ``gh pr`` (create/view, both in
#     skills/maestro-reconcile-implementing.md -- the only reconciler skill
#     that invokes ``gh`` at all).
#   - git: fetch/merge/rebase/log/add/commit/push (same skill's rebase +
#     commit flow) plus branch (T-126's stacked-PR split: one label per stack
#     entry on the existing linear commit history, no rewrite) plus diff
#     (skills/maestro-reconcile-qa.md's read-only ``git diff --no-index``,
#     T-94's rewritten test grants only the 7 implementing-side subcommands
#     and confirms it still WARNs on the missing ``diff`` one) plus checkout
#     (T-132: the gt-path "Approved split" section checks out each stack
#     entry's own commit before ``gt create``-ing its branch -- only reachable
#     when ``stack_tool`` resolves to ``"gt"``, which today's dogfood board
#     never does, so this narrower rule is unexercised there in practice).
#     test_dispatcher.py's
#     test_reconciler_literal_coverage_matches_skills keeps this whole table
#     honest against a fresh grep of every skills/maestro-reconcile-*.md, so
#     a future skill invoking e.g. ``gh run view`` or ``git stash`` doesn't
#     silently stay "covered" by a narrower grant that predates it.
#   - python3: not invoked bare by name in any reconciler skill today
#     (``prime``/``test_command`` run as a dispatcher-owned subprocess, never
#     the agent's own Bash tool -- see ``ops._run_prime``/``ops.run_test``);
#     it exists for an agent-run test/lint surface with no ``.venv/bin/``
#     (a ``mode: local`` target, MODE == local's own "prove it" step).
#     Every documented python3 invocation in this repo (config.py's own
#     ``prime`` template, DOGFOOD.md) uses the ``-m <module>`` form, so
#     that's the one narrower rule accepted in its place.
#   - .venv/bin/: only ``.venv/bin/python`` -- the implementing skill's own
#     ``.venv/bin/python -m pytest``.
RECONCILER_LITERAL_COVERAGE: dict[str, tuple[str, ...]] = {
    "Bash(gh:*)": ("Bash(gh pr:*)",),
    "Bash(git:*)": (
        "Bash(git add:*)", "Bash(git commit:*)", "Bash(git diff:*)", "Bash(git log:*)",
        "Bash(git merge:*)", "Bash(git push:*)", "Bash(git rebase:*)",
    ),
    "Bash(python3:*)": ("Bash(python3 -m:*)",),
    "Bash(.venv/bin/:*)": ("Bash(.venv/bin/python:*)",),
}


# Sleeping phases whose progress the dispatcher drives itself; an elapsed requeue timer
# never wakes them (awaiting-human and degraded still wake on one).
DISPATCHER_OWNED_PHASES = frozenset({Phase.AWAITING_CI, Phase.IN_REVIEW, Phase.VERIFYING})


def is_due(home: Path, key: str, snap: snap_mod.Snapshot, *, inbox_pending: bool,
           current_spec_hash: str | None, now: float,
           blocked_dep: bool = False) -> DueResult:
    phase = Phase(snap.phase)
    if phase in TERMINAL_PHASES:
        return DueResult(False, "terminal")
    if inbox_pending:
        return DueResult(True, "inbox")
    # A reconciler that crashed between fold-inbox and set-phase leaves answered_questions
    # populated but inbox already acked. Wake the ticket so it can finish the transition.
    if phase == Phase.AWAITING_HUMAN and snap.answered_questions:
        return DueResult(True, "answered-pending")
    # Safety net: awaiting-human with no open question, no pending answer, and no timer
    # has nothing left to wait on — it is stranded (e.g. a direct set-phase that never
    # asked). Wake it so the reconciler can recover instead of sleeping forever.
    if phase == Phase.AWAITING_HUMAN and not snap.open_questions and not snap.answered_questions:
        return DueResult(True, "stranded")
    if current_spec_hash is not None and current_spec_hash != snap.spec_hash:
        return DueResult(True, "spec-changed")
    if phase == Phase.READY and blocked_dep:
        return DueResult(False, "blocked-dep")
    # A pending requeue timer holds the ticket in EVERY non-terminal phase, not only
    # the sleeping ones: a reconciler that asked to sleep from an *active* phase
    # (`maestro requeue`) must be obeyed, or it comes back due on the very next sweep
    # (the 2026-07-19 runaway, 21,731 no-op sessions).
    if snap.next_requeue_at is not None:
        if snap.next_requeue_at > now:
            return DueResult(False, "backoff")
        # An elapsed timer wakes a phase only when a reconciler has work there. The
        # dispatcher itself advances these three (`sync_vcs`, `sync_test_runs`), so a
        # spawned reconciler would only run `checked` and exit.
        if phase not in DISPATCHER_OWNED_PHASES:
            return DueResult(True, "timer")
    # No timer pending (or an elapsed one on a dispatcher-owned phase). A sleeping
    # phase waits for a signal; anything else has work.
    if phase in SLEEPING_PHASES:
        return DueResult(False, "sleeping")
    # RB-9: this used to be an unconditional `return DueResult(True, "active")` --
    # anything that fell through terminal/sleeping/needs-approval above was
    # active by default, so an unclassified phase silently got spawned forever
    # (2026-07-19, 2026-08-14). PHASE_CLASS is asserted exhaustive at import
    # time, so this branch should only ever see an ACTIVE_PHASES member -- but
    # check explicitly and fail closed (never spawn) rather than fall through
    # to active if that invariant is ever wrong.
    if phase not in ACTIVE_PHASES:
        return DueResult(False, "unclassified")
    return DueResult(True, "active")


# T-122: the small literal allowlist an answer_fast_path route recognizes as
# an unambiguous human approval. Deliberately narrow and approval-only (no
# "no"/"reject"/etc) -- the fast path can only ever route TOWARD `ready`,
# never toward a rejection/discard the dispatcher has no business deciding
# on its own; every other answer keeps today's spawn so a real reconciler
# reads it.
_FAST_PATH_LITERAL_ANSWERS = frozenset({
    "ok", "okay", "yes", "y", "approve", "approved", "go", "go ahead",
    "proceed", "lgtm", "sounds good",
})
# ops.ask's own qid default (idempotency.content_hash) -- excludes every
# named qid (`conflict-*`, `research-approval-*`, `missing-acs-*`,
# `blocked-*`, `runner-*`, `test-deletion-*`, ...), where a plain "ok"
# means something other than "route to ready".
_FAST_PATH_QID_RE = re.compile(r"^[0-9a-f]{16}$")

# T-140: a short, unqualified approval prefix -- one of these words at the
# START of the answer, at most 80 chars, with no contrastive/hedging word and
# no "?"/";" anywhere in it. Measured against 84 labeled human answers (see
# the spec's Notes) -- deliberately conservative, since a false POSITIVE here
# (routing an answer that was actually qualifying/declining) is unsafe while
# a false negative (falling through to a spawn) never is.
_FAST_PATH_PREFIX_RE = re.compile(r"^(yes|ok|approved?|lgtm|go ahead|proceed)\b", re.IGNORECASE)
_FAST_PATH_PREFIX_BLOCK_RE = re.compile(
    r"\b(but|not|except|only|wait|instead|however|unless|first|also|and then)\b",
    re.IGNORECASE)
_FAST_PATH_PREFIX_MAX_LEN = 80

# T-140: defense in depth -- never treat accepting a recommendation as
# "proceed", no matter what kind the asker declared, when the recommendation
# text itself starts with a rejection/discard word (T-72's shape: "Reject/
# close T-72 as not a real defect"). A stale or mistaken `recommend_kind` on
# the QuestionAsked must not be enough on its own to reopen that hole.
_FAST_PATH_REJECT_RE = re.compile(
    r"^(reject|close|won't|do not|don't|drop|abandon)\b", re.IGNORECASE)


def _normalize_fast_path_answer(text: str) -> str:
    # T-140: "?" and ";" are deliberately NOT in the trailing-punctuation strip
    # set (unlike ".", ",", "!", ":", which are just decoration) -- a
    # question mark changes the answer's meaning ("yes?" is not the same as
    # "yes"), so it must keep defeating every rule (literal/echo/marker too,
    # not just the prefix rule's own explicit "?"/";" check), never get
    # silently normalized away first.
    return re.sub(r"[\s.,!:]+$", "", text.strip().lower())


def _fast_path_matches_prefix(text: str) -> bool:
    """T-140's short-unqualified-approval rule, against the verbatim (not
    normalized) answer -- length and the "?"/";" checks care about the raw
    text, not the trailing-punctuation-stripped form
    `_normalize_fast_path_answer` builds for the literal/echo comparisons."""
    stripped = text.strip()
    if not stripped or len(stripped) > _FAST_PATH_PREFIX_MAX_LEN:
        return False
    if "?" in stripped or ";" in stripped:
        return False
    if not _FAST_PATH_PREFIX_RE.match(stripped):
        return False
    return not _FAST_PATH_PREFIX_BLOCK_RE.search(stripped)


class _AnswerInfo(NamedTuple):
    """One (qid, answer) pair's raw material for eligibility: the verbatim
    answer text, and whether it carried T-140's TUI accept-recommendation
    marker (``accepted_recommendation``)."""
    text: str
    marker: bool


def _fast_path_answer_source(home: Path, key: str,
                             snap: snap_mod.Snapshot) -> dict[str, _AnswerInfo] | None:
    """``{qid: _AnswerInfo}`` an answer_fast_path route would act on, or
    ``None`` if the ticket's pending inbox / already-folded answers don't have
    a shape the fast path recognizes.

    Two shapes, matching ``is_due``'s own ``"inbox"``/``"answered-pending"``
    reasons: one or more pending ``ans``/``answer`` inbox commands -- a lone
    untargeted one still applies to every currently open qid, same as T-122;
    T-140 additionally allows several pending commands to route as one round,
    but only when EVERY one of them names an explicit qid and no qid is named
    twice (T-72's shape -- two untargeted commands, or two commands naming the
    same qid, e.g. "ok" then an echo -- still falls through here exactly as
    before); or, when nothing is pending (the ``answered-pending`` crash-
    recovery shape: a reconciler folded the inbox and died before the phase
    transition), the already-folded ``answered_questions``/``answered_markers``.
    """
    pend = inbox.pending(home, key)
    if pend:
        if len(pend) > 1:
            qids: list[str] = []
            for cmd in pend:
                if cmd.get("command") not in ("ans", "answer"):
                    return None
                target = cmd.get("args", {}).get("qid")
                if not target:
                    return None
                qids.append(target)
            if len(set(qids)) != len(qids):
                return None
            return {
                cmd["args"]["qid"]: _AnswerInfo(
                    cmd.get("args", {}).get("text", cmd.get("command")),
                    bool(cmd.get("args", {}).get("accepted_recommendation")),
                )
                for cmd in pend
            }
        cmd = pend[0]
        if cmd.get("command") not in ("ans", "answer"):
            return None
        text = cmd.get("args", {}).get("text", cmd.get("command"))
        marker = bool(cmd.get("args", {}).get("accepted_recommendation"))
        target = cmd.get("args", {}).get("qid")
        qids = [target] if target else list(snap.open_questions.keys())
        if not qids:
            return None
        return {qid: _AnswerInfo(text, marker) for qid in qids}
    if snap.answered_questions:
        return {
            qid: _AnswerInfo(text, snap.answered_markers.get(qid, False))
            for qid, text in snap.answered_questions.items()
        }
    return None


def _fast_path_match_rule(info: _AnswerInfo, recommend: str | None) -> str | None:
    """Which T-140 rule this (qid, answer) pair matches -- "marker", "echo",
    "literal" or "prefix" -- or ``None`` if it matches none. Ignores the
    recommendation's declared kind and the reject-word defense in depth; the
    caller (`_fast_path_pair_eligible`) applies both, once, for the pair as a
    whole."""
    normalized = _normalize_fast_path_answer(info.text)
    if recommend is not None and normalized == _normalize_fast_path_answer(recommend):
        # The dispatcher trusts the accept marker only when the text equals
        # that qid's recommendation VERBATIM (not just after normalizing) --
        # a marker on text that merely echoes the recommendation loosely is
        # labeled "echo" instead, same gating either way.
        return "marker" if info.marker and info.text == recommend else "echo"
    if normalized in _FAST_PATH_LITERAL_ANSWERS:
        return "literal"
    if _fast_path_matches_prefix(info.text):
        return "prefix"
    return None


def _fast_path_pair_eligible(info: _AnswerInfo, recommend: str | None,
                             kind: str | None) -> str | None:
    """The matched rule name if this (qid, answer) pair qualifies for T-140's
    widened fast path, else ``None`` -- see the spec's Notes ("Eligibility
    for each (qid, answer) pair") for the exact rules this enforces."""
    rule = _fast_path_match_rule(info, recommend)
    if rule is None:
        return None
    if recommend is not None:
        if _FAST_PATH_REJECT_RE.match(recommend.strip()):
            return None
        if kind != "proceed":  # undeclared (None) kind fails closed too
            return None
    return rule


def _answer_fast_path_eligible(
    home: Path, key: str, snap: snap_mod.Snapshot, due_reason: str,
) -> tuple[list[str], dict[str, _AnswerInfo], dict[str, str]] | None:
    """``(qids, answers, rules)`` an answer_fast_path route would act on --
    *qids* in stable (answer-source) order, *answers* the verbatim
    ``_AnswerInfo`` per qid, *rules* the matched rule name per qid -- or
    ``None`` if *key* isn't eligible right now. See the spec's Notes for the
    full eligibility list this enforces. Pure/read-only, so it's safe to call
    under ``shadow`` or a ``dry_run`` preview -- only the caller decides
    whether to actually apply what this predicts.
    """
    if snap.phase != Phase.AWAITING_HUMAN.value:
        return None
    if due_reason not in ("inbox", "answered-pending"):
        return None
    if snap.kind == "research":
        return None
    answers = _fast_path_answer_source(home, key, snap)
    if not answers:
        return None
    # Every currently OPEN question must get answered by this round -- a
    # partially answered frontier round (one of several open qids left
    # untouched) keeps today's spawn instead of routing early.
    if set(snap.open_questions) - set(answers):
        return None
    if not all(_FAST_PATH_QID_RE.match(qid) for qid in answers):
        return None
    qids = list(answers)
    # T-218: an `allow` answer to an out-of-scope-paths question is never a plain approval.
    if any(qid.startswith(SCOPE_QID_PREFIXES) for qid in qids):
        return None
    rules: dict[str, str] = {}
    for qid in qids:
        rule = _fast_path_pair_eligible(
            answers[qid], snap.question_recommends.get(qid), snap.question_kinds.get(qid))
        if rule is None:
            return None
        rules[qid] = rule
    return qids, answers, rules


def _apply_answer_fast_path(cfg: Config, key: str, reason: str, *, actor: str) -> None:
    """Execute an eligible fast-path route: fold the inbox, advance straight
    to `ready` with *reason* (``"approved: <verbatim answer(s)>"``), then ack
    -- the same fold -> set_phase -> ack sequence the `awaiting-human`
    reconciler itself would run, just performed inline in the sweep instead
    of spawning a session to do it."""
    from . import ops
    ops.fold_inbox(cfg, key)
    fresh = snap_mod.load(cfg.home, key)
    ops.set_phase(cfg, key, Phase.READY, reason=reason, actor=actor,
                  expect=fresh.observed_seq)
    inbox.ack(cfg.home, key)


def list_keys(home: Path) -> list[str]:
    """All known ticket keys (union of ticket dirs, event logs, snapshots),
    excluding archived/dead-letter."""
    keys: set[str] = set()
    tickets = home / "tickets"
    if tickets.exists():
        for d in tickets.iterdir():
            if d.is_dir() and not d.name.startswith("_"):
                keys.add(d.name)
    for sub, suffix in ((home / "events", ".jsonl"),
                        (home / "derived" / "snapshots", ".json")):
        if sub.exists():
            for f in sub.iterdir():
                if f.is_file() and f.name.endswith(suffix) and not f.name.startswith("."):
                    name = f.name[: -len(suffix)]
                    if name.endswith(".archive"):
                        continue
                    keys.add(name)
    return sorted(keys, key=split_key)


def _never_minted(home: Path, key: str) -> bool:
    """True if *key* has no spec.md, no ticket directory, and no event-log
    history -- i.e. it was never minted via ``maestro create`` (every real
    minting path, ``_mint_ticket`` below included, writes spec.md before its
    first event -- see its docstring) and has never had a single event
    recorded against it either. RB-17: this is the shape a reconciler finds
    when it's spawned for a key that doesn't exist -- the guard here (and its
    twin, ``ops._refuse_unminted``) is what stops that discovery from minting
    the key by the mere act of failing against it.

    A key can be a ``list_keys`` member -- has SOME derived-only footprint,
    e.g. a stray ``derived/snapshots/<key>.json`` left over from a fold that
    ran before this guard existed -- while still being ``_never_minted``:
    that footprint carries no real history, only a fold artifact, so this
    checks the three ACTUAL sources of truth (ticket dir, spec.md, event log)
    rather than trusting ``list_keys`` membership.

    Deliberately False for a key with event-log history even if spec.md is
    now missing (deleted, or never restored) -- that key already has a real
    history; ``maestro cmd <KEY> discard`` must keep retiring it end to end
    (RB-17 AC4). This function never touches ``list_keys``'s own
    archived/dead-letter exclusion.
    """
    if store.spec_path(home, key).exists():
        return False
    if store.ticket_dir(home, key).exists():
        return False
    return not event_log.read(home, key)


# T-80: due reasons that mean "a human just answered something" -- exempted
# from the missing-ACs due-gate below (see `dispatch`'s spawn loop) so a
# ticket parked on `missing-acs-<key>` still spawns a real reconciler the
# moment its human answer is pending, rather than re-parking itself forever
# on the very sweep meant to let the human's fix take effect. Every OTHER due
# reason means "about to spawn a worker with no human response to process",
# which is exactly what this gate exists to intercept before it costs a spawn.
_MISSING_ACS_EXEMPT_DUE_REASONS = frozenset({"inbox", "answered-pending"})


def _missing_acs(home: Path, key: str) -> bool:
    """True iff *key*'s spec.md, read fresh off disk, parses to zero acceptance
    criteria (T-80's `snapshot.has_acs` definition -- a bare ``- `` bullet and
    the seed template's own dangling ``- [ ] `` both count). False for a
    missing spec.md -- nothing for this gate to act on; `_never_minted`
    (checked earlier in the same loop) is what handles that shape."""
    spec_file = store.spec_path(home, key)
    if not spec_file.exists():
        return False
    return not snap_mod.has_acs(spec_file.read_text(encoding="utf-8"))


def existing_prefixes(home: Path) -> list[str]:
    """Return sorted unique prefixes from all existing well-formed ticket keys."""
    seen: set[str] = set()
    for key in list_keys(home):
        m = _KEY_RE.match(key)
        if m:
            seen.add(m.group(1))
    return sorted(seen)


def _case_collision(home: Path, key: str) -> str | None:
    """Return an already-minted key that differs from *key* only by letter case,
    or ``None``. Filesystem-detected (probes the same case-insensitivity every
    volume either has or doesn't, never assumed) via ``list_keys``, so it costs
    an O(n) scan of existing keys -- deliberately kept OUT of ``validate_key``
    (a hot path hit on every path construction) and run only here, at
    ticket-creation time (RB-3, case (i): reject rather than canonicalise, since
    that's a creation-time check with no effect on already-minted keys)."""
    lower = key.lower()
    for existing in list_keys(home):
        if existing != key and existing.lower() == lower:
            return existing
    return None


def _report_rejected_mint(home: Path, key: str, reason: str) -> None:
    """A create request that couldn't be minted -- reported via the existing
    dead-letter surface (``tickets/_deadletter/*.md``, already surfaced by
    ``maestro doctor`` / ``health.check_dead_letters``) instead of the previous
    silent ``except MaestroError: continue`` drop (RB-3).

    The filename is derived from *key*, never *key* itself interpolated raw --
    an inbox-supplied key can fail ``validate_key`` for being path-unsafe in the
    first place (traversal, odd characters), and trusting it as a path component
    here would reopen exactly the hole ``validate_key`` exists to close. No
    ticket dir or event log exists for a rejected key, so this never collides
    with a real ticket's own dead-letter file (which is named ``<key>.md``).
    """
    safe = re.sub(r"[^A-Za-z0-9._-]", "_", key)[:128] or "unknown"
    path = home / "tickets" / "_deadletter" / f"rejected-{safe}.md"
    body = (
        f"# Rejected create request: {key!r}\n\n"
        f"Reason: {reason}\n\n"
        "This key was never minted -- no ticket dir or event log exists for it.\n"
    )
    store.atomic_write(path, body)


def _mint_lock_target(home: Path) -> Path:
    """Fed to ``store.file_lock`` (which locks a sidecar ``.<name>.lock`` next to
    it, e.g. ``derived/.mint.lock``) to guard the "pick an auto-key, then create
    its ticket dir + TicketCreated event" critical section -- shared by the
    batch ``_new``-inbox drain (``mint_new_tickets``) and the synchronous
    single-ticket mint ``create --json`` performs (``mint_one``), so the two can
    never race each other onto the same auto-assigned key."""
    return home / "derived" / "mint"


def _spawn_lock_target(home: Path) -> Path:
    """Fed to ``store.file_lock`` (-> sidecar ``derived/.spawn.lock``) to guard
    dispatch()'s read-active / compute-slots / spawn region (T-52). Nothing
    previously serialised that region: launchd's timer tick and the in-process
    ``cli._nudge`` sweep (fired on every ``maestro ans``/``cmd``/``create``) could
    overlap, both read the same stale ``active`` set, both decide the same key
    has a free slot, and both spawn it -- and since the claim was written AFTER
    Popen (see ``sessions.ClaudeCliSessions.spawn``), the second write clobbered
    the first, leaving one live reconciler with NO claim: invisible to
    ``max_concurrency`` and to ``run_watchdog`` (which iterates claims only), so
    the orphan was never reaped. Holding this lock from the ``active`` read
    through the very last claim commit in the spawn loop makes that whole
    decision one atomic step: a second, concurrent ``dispatch()`` call blocks
    here and only proceeds once the first has fully committed its spawns, so it
    always sees them in the ``active`` set it reads next. Scoped to exactly this
    region (not the whole sweep) so the mint/sync/backup/watchdog hooks above it
    -- several of which touch the network -- never contend with each other's
    dispatch() calls over this lock."""
    return home / "derived" / "spawn"


def _mint_ticket(home: Path, key: str, title: str, ticket_args: dict, *,
                  actor: str, source: str) -> None:
    """Seed the spec (if absent) and append the ``TicketCreated`` event for an
    already-resolved, already-validated *key*. The tail both mint paths share."""
    spec = store.spec_path(home, key)
    title = title or key
    if not spec.exists():
        store.atomic_write(spec, _seed_spec(key, title, ticket_args))
    ticket_payload: dict = {
        "title": title,
        "source": source,
        "spec_hash": spec_hash_on_disk(home, key),
    }
    if ticket_args.get("kind"):
        ticket_payload["kind"] = ticket_args["kind"]
    if ticket_args.get("repo"):
        ticket_payload["repo"] = ticket_args["repo"]
    if ticket_args.get("external_source"):
        ticket_payload["external_source"] = ticket_args["external_source"]
    if ticket_args.get("external_id"):
        ticket_payload["external_id"] = ticket_args["external_id"]
    if ticket_args.get("scheduled_by"):
        ticket_payload["scheduled_by"] = ticket_args["scheduled_by"]
    event_log.append(
        home, key, E.TICKET_CREATED,
        ticket_payload,
        actor=actor,
        step_id=f"create-{key}",
    )
    snap_mod.rebuild(home, key)


def _auto_acs(cfg: Config, key: str, ticket_args: dict) -> None:
    """Draft ACs for a just-minted human-created ticket (``auto_acs`` in its create args).

    Runs outside the mint lock (a model round-trip) and only warns on failure.
    """
    if not ticket_args.get("auto_acs"):
        return
    from . import ops
    res = ops.auto_suggest_acs(cfg, key)
    if res.get("warning"):
        print(f"warning: {res['warning']}", file=sys.stderr)


def mint_one(cfg: Config, *, key: str | None, prefix: str | None, title: str,
             ticket_args: dict, actor: str = "reconciler", locked: bool = False) -> str:
    """Synchronously mint exactly one ticket -- the ``create --json`` counterpart
    to the batch ``_new``-inbox drain ``mint_new_tickets`` performs on a sweep.
    Bypasses the inbox entirely, so the caller learns the assigned key
    immediately instead of having to wait for (and then re-derive) the next
    dispatcher sweep's mint.

    Locked (``_mint_lock_target``) against a concurrent call -- this or another
    process's sweep -- racing to pick the same auto-key. Raises
    ``MaestroError`` on an invalid or case-colliding explicit key. A key that
    already has events is treated as an idempotent no-op (retry-safe, exactly
    like ``mint_new_tickets``' own crash-safety semantics) and its existing key
    is returned unchanged rather than re-minted. A caller that already holds the mint
    lock passes ``locked=True`` (the lock is not reentrant).
    """
    home = cfg.home
    with (contextlib.nullcontext() if locked else store.file_lock(_mint_lock_target(home))):
        resolved = key or _auto_key(home, prefix=prefix or "T")
        store.validate_key(resolved)
        collision = _case_collision(home, resolved)
        if collision:
            raise store.MaestroError(
                f"{resolved!r} differs from existing key {collision!r} only by "
                "letter case -- would alias its event log on a case-insensitive filesystem"
            )
        if event_log.last_seq(home, resolved) > 0:
            return resolved  # already minted -- idempotent no-op
        _mint_ticket(home, resolved, title, ticket_args, actor=actor, source="cli/create --json")
    _auto_acs(cfg, resolved, ticket_args)
    return resolved


def mint_new_tickets(cfg: Config) -> list[str]:
    """Drain the keyless ``_new`` inbox into real ticket dirs + TicketCreated events.

    A create-request may carry a period-bucket ``dedup`` token (scheduled tasks do —
    see ``run_scheduled_tasks``) to close the window between that tick's ``_new``
    append and its cursor write: if a crash there causes the same period to be
    re-fired, the re-fired request carries the same token and is skipped here,
    making the re-fire a guaranteed no-op instead of a duplicate ticket.

    A request whose key would alias an existing key -- either textually
    (``validate_key``, e.g. a trailing ``.archive``) or on a case-insensitive
    filesystem (``_case_collision``) -- is rejected rather than minted, and the
    rejection is reported via ``_report_rejected_mint`` instead of dropped (RB-3).

    Locked (``_mint_lock_target``) around the per-entry auto-key-through-mint
    section so a concurrent synchronous ``mint_one`` call can never pick the
    same auto-assigned key as this sweep.
    """
    home = cfg.home
    minted: list[str] = []
    minted_path = home / "derived" / ".schedule_minted.json"
    minted_dedup = store.read_json(minted_path, {}) or {}
    dedup_changed = False
    lock_target = _mint_lock_target(home)
    for _idx, entry in inbox.pending_new(home):
        ticket_args = entry.get("args") or {}
        dedup = ticket_args.get("dedup")
        if dedup and dedup in minted_dedup:
            continue  # already minted this period — guaranteed no-op
        prefix = entry.get("prefix") or None
        with store.file_lock(lock_target):
            key = entry.get("key") or _auto_key(home, prefix=prefix or "T")
            try:
                store.validate_key(key)
            except store.MaestroError as e:
                _report_rejected_mint(home, key, str(e))
                continue
            collision = _case_collision(home, key)
            if collision:
                _report_rejected_mint(
                    home, key,
                    f"differs from existing key {collision!r} only by letter case -- "
                    "would alias its event log on a case-insensitive filesystem",
                )
                continue
            if event_log.last_seq(home, key) > 0:
                # Key already has events -- it was triaged (or otherwise advanced)
                # before this mint sweep drained the matching inbox/_new entry.
                # Appending another TicketCreated here would clobber snapshot.fold's
                # phase back to triaging, silently orphaning any progress since.
                # Treat the request as a no-op: the ticket already exists.
                if dedup:
                    minted_dedup[dedup] = key
                    dedup_changed = True
                continue
            title = entry.get("title") or key
            _mint_ticket(home, key, title, ticket_args, actor="dispatcher", source="inbox/_new")
        _auto_acs(cfg, key, ticket_args)
        minted.append(key)
        if dedup:
            minted_dedup[dedup] = key
            dedup_changed = True
    inbox.ack_new(home)
    if dedup_changed:
        store.write_json(minted_path, minted_dedup)
    return minted


def _would_mint_keys(home: Path) -> list[str]:
    """Read-only echo of what ``mint_new_tickets`` would create, for a preview's
    ``would_mint`` -- reads ``inbox/_new`` (via ``inbox.pending_new``, which does
    not drain it) and ``.schedule_minted.json``, mirrors the same dedup/existing-
    key skip rules, but writes nothing: no ``TicketCreated``, no cursor advance,
    no ``.schedule_minted.json`` update. Two un-keyed pending entries sharing a
    prefix would collide on the same auto-key if resolved independently (neither
    has created a ticket dir yet) -- ``claimed`` tracks this preview's own
    would-be keys so they don't stomp each other."""
    minted_dedup = store.read_json(home / "derived" / ".schedule_minted.json", {}) or {}
    would: list[str] = []
    claimed: set[str] = set()
    for _idx, entry in inbox.pending_new(home):
        ticket_args = entry.get("args") or {}
        dedup = ticket_args.get("dedup")
        if dedup and dedup in minted_dedup:
            continue  # already minted this period — guaranteed no-op
        key = entry.get("key")
        if not key:
            prefix = entry.get("prefix") or "T"
            n = 1
            while (home / "tickets" / f"{prefix}-{n}").exists() or f"{prefix}-{n}" in claimed:
                n += 1
            key = f"{prefix}-{n}"
        try:
            store.validate_key(key)
        except store.MaestroError:
            continue
        if event_log.last_seq(home, key) > 0:
            continue  # already has events -- not a fresh mint (see mint_new_tickets)
        claimed.add(key)
        would.append(key)
    return would


def _auto_key(home: Path, prefix: str = "T") -> str:
    """One above the highest existing number for *prefix*; never fills a gap."""
    top = 0
    tickets = home / "tickets"
    if tickets.is_dir():
        for d in tickets.iterdir():
            head, sep, num = d.name.rpartition("-")
            if sep and head == prefix and num.isdigit():
                top = max(top, int(num))
    return f"{prefix}-{top + 1}"


def _seed_spec(key: str, title: str, args: dict) -> str:
    # A create-request may carry explicit ``null`` for any field (JSON), so ``dict.get``
    # with a default is not enough — coerce None to the fallback for every field that
    # is rendered into the spec, or a null intent/title/deps would crash the sweep.
    title = title or key
    priority = args.get("priority") or 3
    depends_on = args.get("depends_on") or []
    deps_str = ", ".join(depends_on) if depends_on else ""
    lines = [
        f"# {key}: {title}",
        "",
        "<!-- HUMAN-OWNED. Edit freely, anytime. Agents read this; they never rewrite it. -->",
        "",
        f"priority: {priority}",
    ]
    if args.get("kind"):
        lines.append(f"kind: {args['kind']}")
    if args.get("model"):
        lines.append(f"model: {args['model']}")
    if args.get("effort"):
        lines.append(f"effort: {args['effort']}")
    if args.get("repo"):
        lines.append(f"repo: {args['repo']}")
    if args.get("runner"):
        lines.append(f"runner: {args['runner']}")
    if args.get("runner_model"):
        lines.append(f"runner_model: {args['runner_model']}")
    lines.append(f"dependsOn: [{deps_str}]")
    lines.append("")
    lines.append("## Intent")
    lines.append(args.get("intent") or "(describe what done looks like)")
    if args.get("notes"):
        lines.append("")
        lines.append("## Notes")
        lines.append(args["notes"])
    lines.append("")
    lines.append("## Acceptance criteria")
    acs = [str(a).strip() for a in (args.get("acs") or []) if str(a).strip()]
    if acs:
        lines.extend(f"- [ ] {a}" for a in acs)
    else:
        lines.append("- ")
    return "\n".join(lines) + "\n"


def sync_external_sources(cfg: Config, now: float) -> dict:
    """Opt-in external-tracker sync tick (e.g. Jira, Linear). No-op unless at least
    one tracker other than "none" is configured. Multiple trackers can be declared
    at once (``providers.get_trackers``) and run independently: each is gated by
    its own ``sync_interval`` via a persisted, per-name cursor (level-triggered,
    idempotent — matches ``mint_new_tickets``), and each ticket refreshes against
    the ONE tracker matching its own ``external_source`` — never another one's.
    Imports new work via ``import_new`` (which itself funnels through the audited
    ``_new`` inbox) and refreshes every tracked, not-done ticket sourced from a due
    tracker.

    T-110: the import half is opt-in per tracker (``auto_import``, default
    ``False``) -- a due tracker with ``auto_import`` unset/false skips the
    ``import_new`` call entirely but still counts as "due" for the refresh
    half below, so an already-imported ticket keeps refreshing on its
    ``sync_interval`` regardless. Bulk import then only ever happens via the
    explicit ``maestro sync-tracker`` verb (``ops.sync_tracker``), which calls
    ``import_new`` directly, bypassing both this gate and the cursor.
    """
    home = cfg.home
    # Import lazily to avoid a hard dependency from the core onto any one adapter.
    from . import providers

    trackers = providers.get_trackers(cfg)
    if not trackers:
        return {"imported": 0, "refreshed": 0}

    cursor_path = home / "derived" / ".sync_cursor.json"
    cursor = store.read_json(cursor_path, {}) or {}

    imported = 0
    due_names = []
    for name, tracker in trackers.items():
        settings = cfg.provider_config.get("tracker", {}).get(name, {})
        interval = int(settings.get("sync_interval", 900))
        if now - cursor.get(name, 0) < interval:
            continue
        due_names.append(name)
        if settings.get("auto_import", False):
            imported += tracker.import_new(home)

    if not due_names:
        return {"imported": 0, "refreshed": 0}

    due = set(due_names)
    refreshed = 0
    for key in list_keys(home):
        snap = snap_mod.load(home, key)
        if snap.external_source not in due:
            continue
        if Phase(snap.phase) in TERMINAL_PHASES:
            continue
        if not snap.external_id:
            continue
        refreshed += trackers[snap.external_source].refresh(home, key, snap.external_id)
        if event_log.last_seq(home, key) > snap.observed_seq:
            snap_mod.rebuild(home, key)

    for name in due_names:
        cursor[name] = now
    store.write_json(cursor_path, cursor)
    return {"imported": imported, "refreshed": refreshed}


def sync_linear_status(cfg: Config, now: float) -> dict:
    """T-144: push each Linear-linked ticket's current-phase status from the
    dispatcher sweep -- the ONE process that still holds `LINEAR_API_KEY`, now
    that `ops.set_phase`/`ops.finalize` no longer call `LinearTracker.
    push_phase_status` themselves (a reconciler session must never hold the
    tracker key; see `sessions._spawn_env`/`config_mod.scrubbed_env`, which strip
    it from every spawned env). `push_phase_status` is already idempotent per
    (key, mapped status) via `_last_pushed_status` (reading the event log, not
    a cursor), so calling it for every Linear-linked, non-terminal key on every
    sweep is safe and cheap: a phase unchanged since the last successful push
    is a zero-Linear-call no-op. Never blocks or fails the sweep --
    `push_phase_status`'s own degrade-to-`Note` behavior on a failed push is
    unchanged; `_run_sweep_hooks` isolates this call the same as every other
    hook besides. `del now` -- no cursor of its own; unlike
    `sync_external_sources`, dedup is entirely `push_phase_status`'s job.
    Linear updates may lag by up to one sweep interval as a result (spec:
    ~62s)."""
    del now
    home = cfg.home
    from . import providers  # lazy: avoids a hard dependency from the core onto any one adapter

    tracker = providers.get_trackers(cfg).get("linear")
    if tracker is None:
        return {"pushed": 0}
    pushed = 0
    for key in list_keys(home):
        snap = snap_mod.load(home, key)
        if snap.external_source != "linear" or not snap.external_id:
            continue
        pushed += tracker.push_phase_status(home, key, snap.external_id, Phase(snap.phase),
                                            actor="dispatcher")
    return {"pushed": pushed}


def _schedule_cursor_path(home: Path) -> Path:
    return home / "derived" / ".schedule_cursor.json"


def schedule_holders(cfg: Config, name: str) -> list[str]:
    """Keys of the open tickets minted by scheduled task *name*, plus a ``_new#<i>``
    marker for each of its create requests still waiting in the ``_new`` inbox."""
    home = cfg.home
    holders: list[str] = []
    for key in list_keys(home):
        try:
            if Phase(snap_mod.load(home, key).phase) in TERMINAL_PHASES:
                continue
        except ValueError:
            continue
        created = next((e for e in event_log.read(home, key)
                        if e.get("type") == E.TICKET_CREATED), None)
        if created and (created.get("payload") or {}).get("scheduled_by") == name:
            holders.append(key)
    for idx, entry in inbox.pending_new(home):
        if (entry.get("args") or {}).get("scheduled_by") == name:
            holders.append(f"_new#{idx}")
    return holders


def _max_open(task: dict) -> int:
    v = task.get("max_open", 1)
    return 1 if isinstance(v, bool) or not isinstance(v, int) or v < 0 else v


def run_scheduled_tasks(cfg: Config, now: float) -> dict:
    """Config-declared recurring-trigger tick, mirroring ``sync_external_sources``:
    for each enabled+due ``[[scheduled]]`` task, mint one create-request into the
    ``_new`` inbox and advance a single ``derived/.schedule_cursor.json``
    ({name: last_fired_ts}). Level-triggered, not edge-accumulating: a task fires
    ONCE on the next sweep after a long downtime.

    Two cadence shapes (GA-19), both behind ``schedule.is_due``/``dedup_bucket``,
    so this function never branches on 'every' vs 'cron' for anything but the
    cursor-advance: an interval task's cursor snaps to the elapsed slot boundary
    (``schedule.advance_cursor``), so a late fire never drags its whole cadence
    forward with it; a cron task's cursor snaps to the exact matched wall-clock
    slot (``schedule.cron_due_slot``), which is what makes the DST fall-back rule
    (fires exactly once across the repeated hour) hold across sweeps.
    """
    home = cfg.home
    cursor_path = _schedule_cursor_path(home)
    cursor = store.read_json(cursor_path, {}) or {}
    fired: list[str] = []
    skipped: list[str] = []
    for task in cfg.scheduled:
        if not task.get("enabled", True):
            continue
        name = task.get("name")
        if not name or not task.get("prompt") or not (task.get("every") or task.get("cron")):
            continue
        last = cursor.get(name, 0)
        if not schedule.is_due(task, last, now):
            continue
        cap = _max_open(task)
        skip = bool(cap) and len(schedule_holders(cfg, name)) >= cap
        args = {
            "intent": task["prompt"],
            "kind": task.get("kind", "implementation"),
            "priority": task.get("priority", 3),
            "scheduled_by": name,
            "dedup": f"{name}:{schedule.dedup_bucket(task, now)}",
        }
        for opt_field in schedule.OPTIONAL_MINT_FIELDS:
            val = task.get(opt_field)
            if val:
                args[opt_field] = val
        if task.get("acs"):
            args["acs"] = list(task["acs"])
        if not skip:
            inbox.append_new(
                home,
                title=task.get("title") or name,
                prefix=task.get("prefix"),
                args=args,
            )
        if task.get("cron"):
            slot = schedule.cron_due_slot(task, last, now)
            cursor[name] = slot if slot is not None else now
        else:
            cursor[name] = schedule.advance_cursor(last, now, schedule.period(task))
        (skipped if skip else fired).append(name)
    if fired or skipped:
        store.write_json(cursor_path, cursor)
    return {"fired": fired, "skipped": skipped}


def schedule_status(cfg: Config, now: float) -> list[dict]:
    """Read-only view of every configured task's cadence + cursor state, for
    ``maestro schedule list`` and the TUI schedule panel."""
    cursor = store.read_json(_schedule_cursor_path(cfg.home), {}) or {}
    rows: list[dict] = []
    for task in cfg.scheduled:
        name = task.get("name")
        last = cursor.get(name, 0) or None
        enabled = task.get("enabled", True)
        has_cadence = bool(task.get("every") or task.get("cron"))
        cap = _max_open(task)
        holders = schedule_holders(cfg, name) if cap else []
        rows.append({
            "max_open": cap,
            "holding": holders if cap and len(holders) >= cap else [],
            "acs": list(task.get("acs") or []),
            "name": name,
            "prompt": task.get("prompt"),
            "every": task.get("every"),
            "cron": task.get("cron"),
            "tz": task.get("tz") or "UTC",
            "kind": task.get("kind", "implementation"),
            "priority": task.get("priority", 3),
            "prefix": task.get("prefix"),
            "enabled": enabled,
            "repo": task.get("repo"),
            "title": task.get("title"),
            "last_fired": last,
            "next_due": schedule.next_due(task, last or 0, now) if enabled and has_cadence else None,
        })
    return rows


_REPO_PREFLIGHT_SENTINELS = ("MERGE_HEAD", "CHERRY_PICK_HEAD", "REVERT_HEAD")
_REPO_PREFLIGHT_DIRS = ("rebase-merge", "rebase-apply")


def _probe_repo_path(repo: str) -> dict:
    """Read-only guard: is *repo* safe to fast-forward and spawn a reconciler
    into right now? Pure git probe -- no config knob, no fail-open-on-unset
    check (that's ``repo_preflight``/``repo_preflight_all``'s job); this is the
    part that's identical whether there is one repo or N.

    Three probes, all read-only, all against the SAME repo the dispatcher fast-
    forwards in ``sync_worktrees`` and spawns bare-repo reconcilers into (see
    ``_worker_cwd``): (a) an in-progress merge/rebase/cherry-pick/revert, via
    the sentinel files git leaves under the git dir; (b) unmerged index
    entries; (c) a tracked file carrying a REAL conflict hunk (both markers —
    a file that only quotes one, e.g. this feature's own tests/docs, must not
    block; see T-19 spec Notes on why ``--all-match`` is load-bearing), unless
    the file is identical to the branch's upstream (a fixture the remote ships).

    Fails OPEN — returns ``ok=True`` — on anything that makes the probe itself
    unusable (git missing, unborn HEAD, a hung subprocess): a flaky check that
    can permanently brick the fleet is a worse failure mode than the one this
    guards against, so only positive evidence of a real conflict blocks. Never
    raises into ``dispatch()``.
    """

    def _run(args, timeout=10):
        try:
            return subprocess.run(["git", "-C", repo, *args],
                                  capture_output=True, text=True, timeout=timeout)
        except (OSError, subprocess.SubprocessError):
            return None

    try:
        # One rev-parse resolves the git dir AND validates HEAD is born: a repo
        # with an unborn HEAD (or no repo at all) makes this exit non-zero even
        # though the git-dir line alone would otherwise print fine.
        head_res = _run(["rev-parse", "--absolute-git-dir", "HEAD"])
        if head_res is None or head_res.returncode != 0 or not head_res.stdout.strip():
            return {"ok": True, "blockers": ["preflight-unavailable"]}
        gitdir = Path(head_res.stdout.splitlines()[0].strip())

        blockers: list[str] = []
        for name in _REPO_PREFLIGHT_SENTINELS:
            if (gitdir / name).exists():
                blockers.append(name)
        for name in _REPO_PREFLIGHT_DIRS:
            if (gitdir / name).exists():
                blockers.append(f"{name}/")

        unmerged = _run(["ls-files", "-u"])
        if unmerged is not None and unmerged.returncode == 0 and unmerged.stdout.strip():
            blockers.append("unmerged index entries (git ls-files -u)")

        # --all-match is load-bearing: a lone quoted marker (docs, this
        # feature's own tests) must not match; a real conflict hunk always
        # carries both.
        grep_res = _run(["grep", "-I", "-l", "--all-match",
                         "-e", "^<<<<<<< ", "-e", "^>>>>>>> ", "--", "."])
        paths = []
        if grep_res is not None and grep_res.returncode == 0 and grep_res.stdout.strip():
            paths = grep_res.stdout.strip().splitlines()
        # A file byte-identical to the upstream branch shipped from the remote
        # (e.g. a merge-tool fixture), so it can't be a local conflict.
        upstream = _run(["rev-parse", "--verify", "-q", "@{upstream}"]) if paths else None
        if upstream is not None and upstream.returncode == 0 and upstream.stdout.strip():
            differing = _run(["diff", "--name-only", upstream.stdout.strip(), "--", *paths])
            if differing is not None and differing.returncode == 0:
                local = set(differing.stdout.splitlines())
                paths = [p for p in paths if p in local]
        if paths:
            shown = ", ".join(paths[:5])
            if len(paths) > 5:
                shown += f" (+{len(paths) - 5} more)"
            blockers.append(f"conflict markers in: {shown}")

        return {"ok": not blockers, "blockers": blockers}
    except Exception:
        return {"ok": True, "blockers": ["preflight-unavailable"]}


def repo_preflight(cfg: Config) -> dict:
    """Back-compat single-repo verdict for ``cfg.repo_path`` only -- what
    ``maestro doctor``'s top-level ``repo_preflight`` field and the pre-MR-5
    test suite pin. Multi-repo sweeps use ``repo_preflight_all`` instead.
    """
    if not cfg.repo_preflight:
        return {"ok": True, "blockers": []}
    repo = cfg.repo_path
    if not repo or not Path(repo).exists():
        return {"ok": True, "blockers": ["preflight-unavailable"]}
    return _probe_repo_path(repo)


def referenced_repo_bindings(cfg: Config, home: Path, keys) -> dict:
    """{name: RepoBinding} for every repo *keys* resolve to, plus the implicit
    default (always included, even with an empty *keys* -- a 1-repo board
    still gets exactly one binding). Two names resolving to the same repo
    keep only the first-seen binding under each of their own names; callers
    that need to dedup probes by realpath do so themselves (see
    ``repo_preflight_all`` / ``sync_worktrees``, both of which already dedup
    fetches this way)."""
    from . import repos as repos_mod  # lazy: repos imports us at module load time

    bindings: dict = {}
    default = repos_mod.implicit_default(cfg)
    bindings[default.name] = default
    for key in keys:
        binding = repos_mod.resolve(cfg, home, key)
        bindings.setdefault(binding.name, binding)
    return bindings


def repo_preflight_all(cfg: Config, home: Path, keys) -> dict:
    """Per-repo preflight across every repo *keys* (typically the due tickets)
    resolve to, plus the implicit default — referenced-only, so a single-repo
    board still runs exactly one probe. Probes are deduped by realpath (two
    ``[repos.*]`` names pointing at one checkout cost one probe).

    Returns ``ok`` (no referenced repo is blocked), ``blockers_by_repo``
    ({name: [blockers]}, present only for genuinely blocked repos -- a repo
    that fails OPEN because it's unset/absent/unusable never appears here,
    exactly as a fail-open ``repo_preflight`` verdict never blocks a spawn
    today), and ``blockers`` (the flat, order-stable union list existing
    single-repo readers -- the heartbeat's ``repo_blockers`` key, ``cmd_dispatch``'s
    ``repo_blocked``, ``_nudge`` — already tolerate).
    """
    if not cfg.repo_preflight:
        return {"ok": True, "blockers_by_repo": {}, "blockers": []}
    bindings = referenced_repo_bindings(cfg, home, keys)
    verdict_by_realpath: dict[str, dict] = {}
    blockers_by_repo: dict[str, list[str]] = {}
    for name, binding in bindings.items():
        path = binding.path
        if not path or not Path(path).exists():
            continue  # fails OPEN, same as repo_preflight on an unusable repo
        real = str(Path(path).resolve())
        if real not in verdict_by_realpath:
            verdict_by_realpath[real] = _probe_repo_path(path)
        verdict = verdict_by_realpath[real]
        if not verdict["ok"]:
            blockers_by_repo[name] = verdict["blockers"]
    flat: list[str] = []
    for blockers in blockers_by_repo.values():
        for b in blockers:
            if b not in flat:
                flat.append(b)
    return {"ok": not blockers_by_repo, "blockers_by_repo": blockers_by_repo, "blockers": flat}


def _drift_policy_cursor_path(home: Path) -> Path:
    return home / "derived" / ".drift_policy_cursor.json"


GIT_LOCAL_TIMEOUT = 60  # seconds; bound for every local (non-network) git call in a sweep


def sync_worktrees(cfg: Config, now: float | None = None) -> dict:
    """Keep other tickets' worktrees from drifting behind a just-merged base branch.

    Groups every ticket's worktree by its *resolved* repo (``repos.resolve`` --
    unbound tickets and single-repo boards all resolve to the same implicit
    default, so this is byte-identical to single-repo behavior when no
    ``[repos.*]`` tables are configured), keyed on ``(realpath, base_branch)``
    so two config entries pointing at one checkout with the SAME base branch
    fetch only once, while a (contrived, but never silently wrong) checkout
    tracking two different base branches still gets both fetched correctly.
    Each repo is fetched against its OWN ``base_branch`` (fast-forwarding the
    local branch of that name too, when it's checked out) at most once per
    sweep; the implicit default repo is always included even with zero due
    tickets, so a single-repo board's local ``main`` still tracks
    ``origin/main`` every sweep. The fetch + local fast-forward always run,
    independent of ``base_drift_policy`` below -- they're cheap, useful on
    their own, and never coupled to whether drift alone is allowed to route.

    For every ticket sitting in ``awaiting-ci``/``in-review`` whose worktree is
    now behind its own repo's base, whether that drift alone routes it back
    into ``implementing`` (so the reconciler rebases, exactly as it already
    does for a GitHub-reported CONFLICTING PR -- see ``ops.route_conflict``)
    is gated on THAT TICKET's own resolved repo binding's ``base_drift_policy``
    (MTO-2; T-82: the ticket's own binding, never the group's -- a group is
    keyed on ``(realpath, base_branch)`` only, so two tickets bound to
    different ``[repos.*]`` tables that happen to collide on path+base
    (a per-repo override sharing the implicit default's checkout, or two
    ``[repos.*]`` tables aliasing one checkout) can carry different policies
    within the same group; reading the group's binding here silently gave
    every ticket in it whichever policy created the group first):
    ``"always"`` routes unconditionally (today's byte-identical behavior),
    ``"on_conflict"`` never routes on drift alone (only a conflicting PR does:
    a local ``git merge-tree`` against the base here, reported under
    ``conflicted``, or GitHub's CONFLICTING via ``sync_vcs``), and ``"daily"`` routes at most
    once per calendar day per ticket, deduped via
    ``schedule.dedup_bucket``/a persisted cursor
    (``derived/.drift_policy_cursor.json``) keyed on ``(key, day-bucket)`` --
    reusing the same "have I done this today" machinery ``run_scheduled_tasks``
    already relies on, rather than hand-rolling a timestamp comparison. Under
    every policy, a ticket whose latest observed CI is ``pending``, has never
    been observed (``None``), or came back ``"unknown"`` (a ``gh`` auth
    failure, no checks registered yet, or simply stale since this hook runs
    before ``sync_vcs`` each sweep) is never routed on drift alone -- only a
    CI state positively known to be ``"passing"``/``"failing"`` counts as safe;
    "not known to be safe" is treated as not safe. Staleness only matters at
    merge time, and routing while checks are still running (or their state is
    simply unknown) is exactly what restarts CI and livelocks a fast-moving
    base (see the ticket's evidence). A ticket that's already ``implementing``
    needs no nudge — it re-syncs with its base branch on every turn on its
    own. Suppressed reroutes (policy gate, daily dedup, or unsafe CI) are
    reported under ``skipped_by_policy`` rather than silently absent, with the
    reason for each (``"policy"`` vs ``"checks_pending"``) under the
    additional ``skip_reasons`` key.

    Level-triggered and idempotent: a no-op when nothing is behind, and one
    repo's fetch/network failure is contained to that repo -- it never stalls
    sibling repos' sync or this sweep's mint/backup ticks. ``fetched`` mirrors
    the *default* repo's fetch outcome only, keeping the historical
    single-repo return contract byte-identical; per-repo detail (including
    failures) rides the additional ``errors`` key.

    Each group is preflighted (``repo_preflight``/MR-5) before its fetch: a
    mid-merge/conflicted repo is skipped entirely for THIS group only (no
    fetch, no merge, no routing -- its ``FETCH_HEAD``/local branch are left
    untouched) while every other group's sync proceeds unaffected. Blocked
    groups land in the returned ``blocked`` map ({name: [blockers]}), never in
    ``errors`` (that key stays reserved for a real git/network failure).
    """

    from . import ops
    from . import repos as repos_mod

    home = cfg.home
    now = now if now is not None else store.now_epoch()
    routed: list[str] = []
    conflicted: list[str] = []
    skipped_by_policy: list[str] = []
    # T-82: WHY each key in skipped_by_policy was suppressed -- "policy" (the
    # resolved binding's own base_drift_policy said no) vs "checks_pending"
    # (CI isn't known-safe yet: pending, unobserved, or unknown) -- so an
    # operator reading the sweep record can tell the two apart instead of one
    # opaque list (AC5/AC6).
    skip_reasons: dict[str, str] = {}
    errors: dict[str, str] = {}
    blocked: dict[str, list[str]] = {}
    # Loaded/persisted lazily -- only "daily"-policy tickets that actually
    # drift ever touch this file, so a quiet sweep (or a board with no
    # "daily" repo) costs nothing.
    daily_cursor: dict = {}
    daily_cursor_loaded = False
    daily_cursor_changed = False

    # (realpath, base_branch) -> {"binding": RepoBinding, "keys": [...]}. The
    # implicit default repo is always a group (even with no due tickets) so
    # its local base branch still tracks origin every sweep, matching
    # historical behavior.
    groups: dict[tuple[str, str], dict] = {}
    # T-82: the group's binding is only ever used for what genuinely IS
    # shared by every key in it -- the fetch target and the base branch (both
    # already pinned by the group key itself). Anything that can legitimately
    # differ per ticket even within the same (realpath, base) group --
    # `base_drift_policy`, the one field this ticket is about -- must be read
    # from the TICKET's own resolved binding, never the group's (whichever
    # binding happened to create the group first). See key_bindings below.
    key_bindings: dict[str, "repos_mod.RepoBinding"] = {}

    def _group_for(binding) -> dict | None:
        if not binding.path or not Path(binding.path).exists():
            return None
        real = str(Path(binding.path).resolve())
        base = binding.base_branch or "main"
        return groups.setdefault((real, base), {"binding": binding, "keys": []})

    default_binding = repos_mod.implicit_default(cfg)
    default_gkey = None
    if default_binding.path and Path(default_binding.path).exists():
        default_gkey = (str(Path(default_binding.path).resolve()),
                        default_binding.base_branch or "main")
        _group_for(default_binding)

    for key in list_keys(home):
        wt = store.worktree_path(home, key)
        if not wt.exists():
            continue
        snap = snap_mod.load(home, key)
        if Phase(snap.phase) not in (Phase.AWAITING_CI, Phase.IN_REVIEW):
            continue
        if review_mod.is_review(snap):
            continue  # T-294: someone else's PR; no drift routing
        binding = repos_mod.resolve(cfg, home, key)
        group = _group_for(binding)
        if group is None:
            continue
        group["keys"].append(key)
        key_bindings[key] = binding

    fetched_default = False
    for gkey, group in groups.items():
        real, base = gkey
        binding = group["binding"]
        repo_path = binding.path
        if cfg.repo_preflight:
            verdict = _probe_repo_path(repo_path)
            if not verdict["ok"]:
                blocked[binding.name] = verdict["blockers"]
                continue  # this group only -- siblings still fetch/route below
        try:
            fetch = subprocess.run(["git", "-C", repo_path, "fetch", "-q", "origin", base],
                                   capture_output=True, text=True,
                                   timeout=binding.worktree_fetch_timeout)
            if fetch.returncode != 0:
                errors[f"{real}@{base}"] = (fetch.stderr or "fetch failed").strip()
                continue
            if gkey == default_gkey:
                fetched_default = True
            # only fast-forward the shared checkout's own HEAD -- `--ff-only` operates on
            # whatever branch is checked out, so guard it explicitly rather than relying on
            # base not being checked out; a detached HEAD (symbolic-ref fails) also no-ops
            head = subprocess.run(["git", "-C", repo_path, "symbolic-ref", "--short", "HEAD"],
                                  capture_output=True, text=True, timeout=GIT_LOCAL_TIMEOUT)
            if head.returncode == 0 and head.stdout.strip() == base:
                subprocess.run(["git", "-C", repo_path, "merge", "-q", "--ff-only", f"origin/{base}"],
                               capture_output=True, text=True, timeout=GIT_LOCAL_TIMEOUT)

            for key in group["keys"]:
                wt = store.worktree_path(home, key)
                behind = subprocess.run(
                    ["git", "-C", str(wt), "rev-list", "--count", f"HEAD..origin/{base}"],
                    capture_output=True, text=True, timeout=GIT_LOCAL_TIMEOUT,
                )
                if behind.returncode != 0:
                    continue
                try:
                    count = int((behind.stdout or "0").strip())
                except ValueError:
                    count = 0
                if count == 0:
                    continue

                # GitHub reports `mergeable: UNKNOWN` until it recomputes against the
                # latest base, which a fast-moving base never lets settle between
                # polls -- so test the real merge locally. A conflict routes under
                # every policy and regardless of CI: the PR can't merge as-is.
                pr_number = snap_mod.load(home, key).pr_number
                if pr_number and _conflicts_with_base(wt, base):
                    if ops.route_conflict(cfg, key, pr_number, actor="dispatcher"):
                        conflicted.append(key)
                    continue

                # T-82: the TICKET's own resolved binding, not the group's --
                # two tickets can share a (realpath, base_branch) group (a
                # path collision between the implicit default and a
                # [repos.*] override, or two [repos.*] tables aliasing the
                # same checkout) while carrying different base_drift_policy
                # values. Reading `binding.base_drift_policy` here silently
                # gave every ticket in the group whichever binding happened
                # to create it first -- normally the implicit default -- and
                # discarded the per-repo override this whole mechanism exists
                # to honor.
                policy = key_bindings[key].base_drift_policy
                if key in base_ci.load(home)["excused"]:
                    # T-315: held in awaiting-ci until base CI is green; base_ci.sync releases it.
                    skipped_by_policy.append(key)
                    skip_reasons[key] = "policy"
                    continue
                if policy == "on_conflict":
                    skipped_by_policy.append(key)
                    skip_reasons[key] = "policy"
                    continue
                # Staleness only matters at merge time -- never restart CI that's
                # still running, under ANY policy (this is what actually breaks
                # the CI-restart livelock; see the ticket's evidence). A CI state
                # that has never been observed (None) or came back "unknown"
                # (gh auth failure, no checks registered yet, or simply stale by
                # up to sync_interval since sync_worktrees runs before sync_vcs
                # each sweep) is NOT known to be safe either -- treat "not known
                # to be safe" as not safe, the same as an explicit "pending".
                if snap_mod.load(home, key).ci_state in (None, "pending", "unknown"):
                    skipped_by_policy.append(key)
                    skip_reasons[key] = "checks_pending"
                    continue
                if policy == "daily":
                    if not daily_cursor_loaded:
                        daily_cursor = store.read_json(_drift_policy_cursor_path(home), {}) or {}
                        daily_cursor_loaded = True
                    bucket = schedule.dedup_bucket({"every": "24h"}, now)
                    if daily_cursor.get(key) == bucket:
                        skipped_by_policy.append(key)
                        skip_reasons[key] = "policy"
                        continue
                    if ops.route_stale(cfg, key, base_branch=base, policy=policy):
                        routed.append(key)
                        daily_cursor[key] = bucket
                        daily_cursor_changed = True
                    continue
                # policy == "always"
                if ops.route_stale(cfg, key, base_branch=base, policy=policy):
                    routed.append(key)
        except Exception as e:  # noqa: BLE001 - one repo's failure must never stall siblings
            errors[f"{real}@{base}"] = f"{type(e).__name__}: {e}"
            continue

    if daily_cursor_changed:
        store.write_json(_drift_policy_cursor_path(home), daily_cursor)

    return {"fetched": fetched_default, "routed": routed, "conflicted": conflicted,
            "skipped_by_policy": skipped_by_policy, "skip_reasons": skip_reasons,
            "errors": errors, "blocked": blocked}


def _conflicts_with_base(wt: Path, base: str) -> bool:
    """True iff merging ``origin/<base>`` into *wt*'s HEAD leaves a conflict.

    ``git merge-tree --write-tree`` touches no checkout; exit 1 means conflicts.
    Any other non-zero exit (a git without ``--write-tree``, a broken ref) is
    not evidence of a conflict.
    """
    result = subprocess.run(
        ["git", "-C", str(wt), "merge-tree", "--write-tree", "HEAD", f"origin/{base}"],
        capture_output=True, text=True, timeout=GIT_LOCAL_TIMEOUT,
    )
    return result.returncode == 1


def _compact_cursor_path(home: Path) -> Path:
    return home / "derived" / ".compact_cursor.json"


def run_compact_tick(cfg: Config, now: float) -> dict:
    """Cursor-gated dispatcher tick: fold pre-snapshot events into the archive
    for every ticket whose folded log has grown past ``compact_min_events``, at
    most once per ``compact_interval`` seconds (0 disables — a manual
    ``maestro compact <key>`` always works regardless)."""
    interval = cfg.compact_interval
    if not interval or interval <= 0:
        return {"compacted": []}
    home = cfg.home
    cursor_path = _compact_cursor_path(home)
    cursor = store.read_json(cursor_path, {}) or {}
    if now - cursor.get("epoch", 0) < interval:
        return {"compacted": []}

    from . import ops

    compacted = []
    for key in list_keys(home):
        snap = snap_mod.load(home, key)
        if snap.observed_seq < cfg.compact_min_events:
            continue
        result = ops.compact(cfg, key)
        if result.get("archived"):
            compacted.append(key)

    cursor["epoch"] = now
    store.write_json(cursor_path, cursor)
    return {"compacted": compacted}


def run_archive_tick(cfg: Config, now: float) -> dict:
    """Dispatcher tick: archive DONE tickets past their ``archive_after`` grace
    period (``None`` disables the tick entirely). Cheap and idempotent to run
    every sweep -- an already-archived key is absent from ``list_keys`` and a
    not-yet-old-enough DONE ticket is a fast no-op skip."""
    if cfg.archive_after is None:
        return {"archived": []}

    from . import ops

    archived = ops.archive_done(cfg, after=cfg.archive_after, now=now)
    return {"archived": archived}


def sync_base_ci(cfg: Config, now: float) -> dict:
    """T-315: poll the base-branch CI of every repo with ``base_ci_watch`` on (see
    ``base_ci.sync``). Makes no provider call at all when none is watched."""
    if cfg.providers.get("vcs", "none") in (None, "", "none") or not base_ci._watched(cfg):
        return {"polled": []}
    from . import providers  # lazy: avoid a hard import-time dependency
    credential_cache: dict = {}

    def credential_for(binding):
        cred = resolve_credential(binding, credential_cache)
        if not cred.ok:
            raise store.MaestroError(f"{binding.name}: gh credential unavailable")
        return cred.env

    return base_ci.sync(cfg, now, vcs=providers.get_vcs(cfg), credential_for=credential_for)


def _vcs_cursor_path(home: Path) -> Path:
    return home / "derived" / ".vcs_cursor.json"


def sync_vcs(cfg: Config, now: float) -> dict:
    """Cursor-gated PR-observation tick, patterned on ``sync_external_sources``:
    for every awaiting-ci / in-review ticket carrying a ``pr_number``, polls PR
    state, CI checks, and review comments via ``get_vcs(cfg)`` (opt-in — a no-op
    unless a vcs provider other than "none" is configured) and advances the
    ticket directly, so neither phase needs a reconciler spawn to make progress:

    - merged -> ``ops.check_merged`` (finalizes) + the worktree is removed
    - CONFLICTING -> ``ops.route_conflict`` (rebase/resolve in implementing)
    - failing CI -> implementing, with the failing check names in the reason
    - passing CI (from awaiting-ci) -> in-review
    - a CHANGES_REQUESTED review -> implementing, with the verbatim comment body
    - draft state (T-86): every poll folds the observed ``isDraft`` into
      ``snap.pr_draft`` (see ``_observe_pr_draft``); once CI is passing, no
      review is outstanding, and every current AC has a passing spec-axis QA
      verdict, ``gh pr ready`` undrafts the PR (see ``_maybe_undraft``)

    Replaces the reconciler's own ``gh pr checks`` shelling: CI/PR/review
    observation is now dispatcher-owned, pure-Python, and idempotent per
    PR-head-SHA/check-set (CI) or comment-id (reviews).
    """
    home = cfg.home
    vcs_name = cfg.providers.get("vcs", "none")
    if vcs_name in (None, "", "none"):
        return {"checked": 0}

    settings = cfg.provider_config.get("vcs", {}).get(vcs_name, {})
    interval = int(settings.get("sync_interval", 120))
    cursor_path = _vcs_cursor_path(home)
    cursor = store.read_json(cursor_path, {}) or {}
    last_sync = cursor.get(vcs_name, 0)
    if now - last_sync < interval:
        return {"checked": 0}

    from . import providers  # lazy: avoid a hard import-time dependency
    from . import repos  # lazy: avoid a hard import-time dependency

    vcs = providers.get_vcs(cfg)
    checked = 0
    worktree_removal_errors: dict[str, str] = {}
    # GA-17: memoized per (gh_account, token_env) for this whole sync tick.
    credential_cache: dict = {}
    for key in list_keys(home):
        snap = snap_mod.load(home, key)
        phase = Phase(snap.phase)
        if phase not in (Phase.AWAITING_CI, Phase.IN_REVIEW) or not snap.pr_number:
            continue
        checked += 1
        repo_slug = repos.resolve_vcs_slug(cfg, snap)
        binding = repos.resolve(cfg, home, key)
        cred = resolve_credential(binding, credential_cache)
        if not cred.ok:
            # Fail closed (GA-17): never let the dispatcher's own gh poll fall
            # back to the ambient account. Synthesize the same "auth" shape a
            # real `gh` credential failure would produce (see
            # providers/cli.py's classify_gh_failure) so _observe_ci's existing
            # auth-failure routing (a visible ops.fail naming the repo/PR)
            # handles this identically -- no second failure path to invent.
            status = {"state": "unknown", "mergeable": "UNKNOWN", "head_sha": None,
                     "ci_state": "unknown", "failing_checks": [], "draft": None,
                     "error": "auth"}
        else:
            status = vcs.pr_status(snap.pr_number, repo=repo_slug, env=cred.env)

        try:
            if _route_if_merged(cfg, key, status, worktree_removal_errors):
                continue
            if status.get("mergeable") == "CONFLICTING":
                from . import ops
                ops.route_conflict(cfg, key, snap.pr_number, actor="dispatcher")
                continue

            _observe_pr_draft(cfg, key, status, snap)
            _observe_ci(cfg, key, status, phase, repo_slug=repo_slug, pr_number=snap.pr_number,
                       snap=snap, binding=binding, vcs=vcs, env=(cred.env if cred.ok else None),
                       now=now)
            if cred.ok:
                # T-203: a key `_observe_ci` just routed away is not re-routed on review
                # feedback in the same sweep; the feedback is observed once it is polled again.
                if _still_polled(cfg, key):
                    _observe_reviews(cfg, key, snap.pr_number, vcs, repo=repo_slug,
                                     env=cred.env, snap=snap)
                _maybe_undraft(cfg, key, status, vcs, repo_slug=repo_slug,
                               pr_number=snap.pr_number, env=cred.env)

                # T-130: a split stack (T-126) can have more than one PR open at
                # once -- poll CI + reviews on every OTHER unmerged entry too, so a
                # failure on entry 1 isn't silently missed until entry 0 merges.
                # Merge detection and advancing to the next entry stay scoped to
                # `snap.pr_number` (the entry currently being tracked) above --
                # unchanged. Requires a working credential (no synthesized-status
                # polling of entries beyond the tracked one).
                #
                # T-131: undrafting does NOT stay scoped to the tracked entry --
                # an otherwise-eligible later entry is undrafted too, but only
                # once every entry before it (by index, per THIS sweep's stack --
                # see `_maybe_undraft_stack_entry`) is already merged or ready,
                # so the stack is never reviewable out of root-first order.
                stack_this_sweep = snap.pr_stack
                for entry in snap.pr_stack:
                    other_pr = entry.get("number")
                    if entry.get("merged") or other_pr is None or other_pr == snap.pr_number:
                        continue
                    if Phase(snap_mod.load(home, key).phase) not in (Phase.AWAITING_CI, Phase.IN_REVIEW):
                        break  # already routed away (e.g. by the tracked entry) this tick
                    other_status = vcs.pr_status(other_pr, repo=repo_slug, env=cred.env)
                    if other_status.get("mergeable") == "CONFLICTING":
                        from . import ops
                        ops.route_conflict(cfg, key, other_pr, actor="dispatcher")
                        break
                    _observe_ci(cfg, key, other_status, phase, repo_slug=repo_slug,
                               pr_number=other_pr, snap=snap, binding=binding, vcs=vcs,
                               env=cred.env, now=now)
                    if _still_polled(cfg, key):
                        _observe_reviews(cfg, key, other_pr, vcs, repo=repo_slug,
                                         env=cred.env, snap=snap)
                    _observe_stack_entry_draft(cfg, key, entry, other_status)
                    _maybe_undraft_stack_entry(cfg, key, entry, other_status, vcs,
                                               repo_slug=repo_slug, env=cred.env,
                                               stack=stack_this_sweep)

                if snap.pr_stack:
                    _detect_stack_out_of_order(cfg, key, snap_mod.load(home, key).pr_stack)
        except event_log.StaleAppendError:
            # Lost the fencing race against a concurrent writer (a human, a
            # reconciler, or another dispatcher tick) that appended between
            # this loop's fold and here -- benign, no failure_count spend, no
            # partial routing for this key. The next sweep re-derives it from
            # the now-current log, same as any other ticket this tick skipped.
            continue

    cursor[vcs_name] = now
    store.write_json(cursor_path, cursor)
    return {"checked": checked, "worktree_removal_errors": worktree_removal_errors}


def _sync_stacks(cfg: Config, now: float) -> dict:
    from . import stacking  # lazy: stacking imports this module
    return stacking.sync(cfg, now)


def sync_review_pending(cfg: Config, now: float) -> dict:
    """T-253 / M-4: finish a `review`-kind ticket whose review is already handled on the host.

    A `review`-kind ticket in `qa`, `awaiting-human` or `awaiting-ci` is polled with the
    same cursor-gated, pure-Python shape as `sync_vcs` (no reconciler spawns). It is done once
    its pull request is merged or closed, or -- with a created pending review -- once that
    review is no longer pending (submitted, or deleted on GitHub); the review checkout is
    removed. maestro never edits the pending review."""
    home = cfg.home
    vcs_name = cfg.providers.get("vcs", "none")
    if vcs_name in (None, "", "none"):
        return {"checked": 0}
    interval = int(cfg.provider_config.get("vcs", {}).get(vcs_name, {}).get("sync_interval", 120))
    cursor_path = _vcs_cursor_path(home)
    cursor = store.read_json(cursor_path, {}) or {}
    if now - cursor.get("review_pending", 0) < interval:
        return {"checked": 0}

    from . import ops
    from . import providers
    from . import repos
    vcs = providers.get_vcs(cfg)
    cache: dict = {}
    checked = 0
    watched = (Phase.QA.value, Phase.AWAITING_HUMAN.value, Phase.AWAITING_CI.value)
    for key in list_keys(home):
        snap = snap_mod.load(home, key)
        pending = snap.review_pending
        if snap.kind != "review" or snap.phase not in watched:
            continue
        m = re.match(r"^https://github\.com/([^/\s]+/[^/\s]+)/pull/(\d+)", snap.review_url or "")
        if not m and not pending:
            continue
        checked += 1
        cred = resolve_credential(repos.resolve(cfg, home, key), cache)
        if not cred.ok:
            continue
        slug = m.group(1) if m else None
        number = pending["pr_number"] if pending else int(m.group(2))
        reason = None
        outcome, review_state = None, None
        if pending and snap.phase == Phase.AWAITING_CI.value:
            state = vcs.review_state(number, pending["review_id"], repo=slug, env=cred.env)
            if state.get("ok") and state.get("state") != "PENDING":
                reason = f"review {str(state.get('state')).lower()} on GitHub"
                outcome, review_state = "submitted", state.get("state")
        if reason is None:
            status = vcs.pr_status(number, repo=slug, env=cred.env)
            if status.get("state") in ("MERGED", "CLOSED"):
                reason = f"pull request {status['state'].lower()}"
                outcome = f"pr-{status['state'].lower()}"
        if reason is None:
            if review_mod.status_of(snap) in (review_mod.ReviewStatus.BRIEF_READY,
                                              review_mod.ReviewStatus.PENDING_ON_GITHUB):
                _observe_review_head(cfg, key, snap, number, slug, vcs, cred.env)
            continue
        try:
            expect = snap.observed_seq
            if snap.phase == Phase.QA.value:  # qa -> done is not an edge; park first
                ops.set_phase(cfg, key, Phase.AWAITING_HUMAN, reason=reason,
                              actor="dispatcher", expect=expect)
                expect = snap_mod.load(home, key).observed_seq
            ops.record_review_closed(cfg, key, outcome, review_state=review_state,
                                     actor="dispatcher")
            expect = snap_mod.load(home, key).observed_seq
            ops.set_phase(cfg, key, Phase.DONE, reason=reason, actor="dispatcher", expect=expect)
        except event_log.StaleAppendError:
            continue
        remove_review_worktree(cfg, key)
    cursor["review_pending"] = now
    store.write_json(cursor_path, cursor)
    return {"checked": checked}


def _observe_review_head(cfg: Config, key: str, snap, number: int, slug: str | None, vcs,
                         env: dict | None) -> None:
    """T-296: record the PR's head for a brief-ready or pending review (`ReviewPrObserved`, only on
    change) and push `updated` once per head that differs from the reviewed one."""
    from . import notify
    from . import ops
    head = vcs.pr_head(number, slug, env=env)
    sha = head.get("head_sha")
    if head.get("error") or not sha:
        return
    seen = None
    for e in event_log.read(cfg.home, key):
        if e.get("type") == E.REVIEW_PR_OBSERVED:
            seen = (e.get("payload") or {}).get("head_sha")
    ops._record_review_pr(cfg, key, head)
    if sha != snap.review_head_sha and sha != seen:
        notify.push(cfg, key, "updated", url=snap.review_url or "",
                    requester=snap.review_author or "",
                    text=f"the PR has new commits ({sha[:12]}); the brief is for {str(snap.review_head_sha)[:12]}",
                    dedupe=sha)


def remove_review_worktree(cfg: Config, key: str) -> None:
    """Remove a review's checkout from its repo's worktree list; a timeout leaves it for gc."""
    from . import repos
    wt = store.worktree_path(cfg.home, key)
    binding = repos.resolve(cfg, cfg.home, key)
    if wt.exists() and binding.path:
        try:
            subprocess.run(["git", "-C", binding.path, "worktree", "remove", str(wt), "--force"],
                           capture_output=True, text=True, timeout=GIT_LOCAL_TIMEOUT)
        except subprocess.TimeoutExpired:
            pass  # the worktree stays; `maestro gc-worktrees` reclaims it


def _still_polled(cfg: Config, key: str) -> bool:
    """True iff *key* is still in a phase `sync_vcs` polls (nothing routed it this sweep)."""
    return Phase(snap_mod.load(cfg.home, key).phase) in (Phase.AWAITING_CI, Phase.IN_REVIEW)


def _route_if_merged(cfg: Config, key: str, status: dict,
                     worktree_removal_errors: dict | None = None) -> bool:
    """True iff `ops.check_merged` changed *key*'s state this poll -- callers
    must treat that as "the `snap`/`status` this loop iteration was holding
    are now stale, stop using them" in both of its two shapes (T-126): a
    finalize (the ticket is DONE, its worktree is removed below) OR a stacked
    PR's pointer advancing to the next entry (the ticket is NOT done -- the
    worktree stays, and the caller must re-poll the new `pr_number` fresh next
    sweep rather than keep going with this tick's now-superseded status)."""
    from . import ops
    from . import repos as repos_mod
    if not ops.check_merged(cfg, key, status.get("state", ""), actor="dispatcher"):
        return False
    if snap_mod.load(cfg.home, key).phase != Phase.DONE.value:
        return True  # advanced to the next stack entry -- not finalized, no worktree removal
    wt = store.worktree_path(cfg.home, key)
    if wt.exists():
        # Removal must run in the ticket's OWNING repo -- `git -C <worktree>
        # worktree remove` does not work; the repo's own git metadata is what
        # tracks the worktree registration.
        binding = repos_mod.resolve(cfg, cfg.home, key)
        if binding.path:
            try:
                result = subprocess.run(
                    ["git", "-C", binding.path, "worktree", "remove", str(wt), "--force"],
                    capture_output=True, text=True, timeout=GIT_LOCAL_TIMEOUT,
                )
            except subprocess.TimeoutExpired:
                result = subprocess.CompletedProcess([], 1, "", "worktree remove timed out")
            if result.returncode != 0 and worktree_removal_errors is not None:
                worktree_removal_errors[key] = (result.stderr or result.stdout
                                                or "worktree remove failed").strip()
    return True


def _observe_ci(cfg: Config, key: str, status: dict, phase: Phase, *,
                repo_slug: str | None = None, pr_number: int | None = None,
                snap=None, binding=None, vcs=None, env: dict | None = None,
                now: float | None = None) -> None:
    error = status.get("error")
    if error == "transient":
        # A retryable gh-side blip (timeout, network hiccup): not observed at
        # all. No event, no phase change, no failure_count spend, and — since
        # nothing is appended — no risk of overwriting an already-known
        # ci_state with "unknown". Free retry on the next poll.
        return

    ci_state = status.get("ci_state", "unknown")
    failing = sorted(status.get("failing_checks") or [])
    head_sha = status.get("head_sha") or "unknown"

    # T-123: opt-in CI auto-rerun-once-per-head -- resolved per-repo the same
    # "table wins, unset inherits" way as test_command/prime_timeout. `binding`
    # is None only for a caller that predates this ticket (e.g. a direct test
    # of `_observe_ci` with no repo binding); such a caller gets the
    # board-wide default, same as an unbound key always has.
    auto_rerun = binding.ci_auto_rerun if binding is not None else cfg.ci_auto_rerun
    grace = binding.ci_rerun_grace if binding is not None else cfg.ci_rerun_grace
    excerpt_on = binding.ci_failure_excerpt if binding is not None else cfg.ci_failure_excerpt

    existing_rerun = (snap.ci_reruns.get(head_sha) if snap is not None else None) if auto_rerun else None
    now = now if now is not None else store.now_epoch()
    in_grace = False
    if existing_rerun is not None:
        in_grace = (now - (existing_rerun.get("at") or 0)) < grace

    # The existing content-only check-key is the dedup trap the spec calls
    # out: a post-rerun poll with the SAME failing set as the pre-rerun one
    # would otherwise hash identically and never produce the "fresh"
    # CiObserved the routing branch needs once the grace window elapses. The
    # marker folds the rerun/grace state in -- but ONLY when auto_rerun is on,
    # so an unset knob stays byte-identical (AC1).
    marker = ""
    if auto_rerun and existing_rerun is not None:
        marker = ":rerun-pending" if in_grace else ":rerun-elapsed"
    # `error` participates in the check-key so a genuine auth/not_found result
    # is never deduped against a pre-existing bare {"state": "unknown"}
    # CiObserved (minted before this classification existed, or by an
    # "unknown"-class result) — it always hashes differently and so always
    # gets a fresh event to route on. Repeats of the SAME error still dedupe
    # by construction (same hash in -> same step-id -> `ops.fail` runs once).
    check_key = content_hash(ci_state + ":" + ",".join(failing) + ":" + (error or "") + marker)
    # T-130: a split stack polls more than one PR per tick -- fold pr_number
    # into the step-id so two entries' observations never collide, and stamp
    # pr_number/stack_index onto the payload so `snapshot.fold` can attribute
    # this observation to the right stack entry. A non-stack ticket (empty
    # `pr_stack`) keeps the pre-T-130 sid/payload shape byte-identical (AC4).
    stack = snap.pr_stack if snap is not None else []
    stack_index = next((e.get("index") for e in stack if e.get("number") == pr_number), None)
    sid = f"ci-{key}-{pr_number}-{head_sha}-{check_key}" if stack else f"ci-{key}-{head_sha}-{check_key}"
    detail = f"{len(failing)} check(s) failing: {', '.join(failing)}" if failing else ""
    payload = {"state": ci_state, "failing_checks": failing, "detail": detail,
               "head_sha": head_sha}
    if error:
        payload["error"] = error
    if stack:
        payload["pr_number"] = pr_number
        if stack_index is not None:
            payload["stack_index"] = stack_index

    # T-123: the excerpt only makes sense on the observation that will
    # actually route to `implementing` -- capturing it on the rerun-triggering
    # poll (whose failure text is about to be superseded by the rerun) or on
    # an in-grace poll (not yet trusted as the rerun's real outcome) would
    # label a stale/pending run as the "rerun outcome". A routing observation
    # is: ci_state == "failing" AND (auto_rerun is off, OR this head has
    # already had its rerun and grace has elapsed).
    will_route_failing = (
        ci_state == "failing" and not error
        and (not auto_rerun or (existing_rerun is not None and not in_grace))
    )
    failure_excerpt = None
    if excerpt_on and will_route_failing and vcs is not None:
        run_ids = (existing_rerun or {}).get("run_ids") or []
        failure_excerpt = _ci_failure_excerpt(vcs, run_ids, repo_slug, env)
        if failure_excerpt:
            payload["failure_excerpt"] = failure_excerpt

    ev = event_log.append(cfg.home, key, E.CI_OBSERVED, payload,
                          actor="dispatcher", step_id=sid)
    if ev is None:
        # T-202: a duplicate passing observation still routes a key that is
        # back in awaiting-ci without a push; every other duplicate is a no-op.
        if (ci_state == "passing" and not error and phase == Phase.AWAITING_CI
                and (not stack or snap is None or pr_number == snap.pr_number)):
            cur = snap_mod.load(cfg.home, key)
            if cur.phase == Phase.AWAITING_CI.value:
                from . import ops
                ops.set_phase(cfg, key, Phase.IN_REVIEW, reason="CI passing", actor="dispatcher",
                              expect=cur.observed_seq)
        return
    fresh = snap_mod.rebuild(cfg.home, key)
    from . import ops
    if error in ("auth", "not_found"):
        where = f"{repo_slug or '?'}#{pr_number if pr_number is not None else '?'}"
        ops.fail(cfg, key, f"gh {error}: could not read PR {where}", actor="dispatcher")
    elif ci_state == "failing":
        if auto_rerun and existing_rerun is None:
            # First failing observation for this head SHA -- request the one
            # rerun instead of routing. A resolution/rerun failure (ok=False)
            # falls straight through to the routing branch below instead,
            # exactly as if auto_rerun were unset for this poll.
            if _trigger_ci_rerun(cfg, key, head_sha, pr_number, repo_slug, vcs, env, now):
                return
        elif auto_rerun and in_grace:
            # Still waiting out the post-rerun grace window -- recorded above,
            # not routed.
            return
        # T-130: name the PR in the reason once there's more than one in
        # flight, so a failure on a non-tracked entry doesn't read as if it
        # were about `snap.pr_number`. A non-stack ticket keeps the bare
        # pre-T-130 reason text (AC4).
        # T-315: failing tests all also failing on base: stay in awaiting-ci.
        # Only awaiting-ci is excused: `base_ci._release_green` releases from no other phase,
        # so an excused in-review PR would stay red forever.
        if phase == Phase.AWAITING_CI and base_ci.excuse_reason(
                cfg, key, binding, status, vcs, repo_slug, env) is not None:
            return
        prefix = f"PR #{pr_number}: " if stack else ""
        reason = f"{prefix}CI failing: {', '.join(failing)}"
        if failure_excerpt:
            reason += f"\n{failure_excerpt}"
        ops.set_phase(cfg, key, Phase.IMPLEMENTING, reason=reason, actor="dispatcher",
                      expect=fresh.observed_seq)
    elif ci_state == "passing" and phase == Phase.AWAITING_CI and (
            not stack or snap is None or pr_number == snap.pr_number):
        # T-130: awaiting-ci -> in-review only fires off the entry currently
        # being tracked -- a non-tracked stack entry going green must not
        # advance the ticket-wide phase on its own.
        ops.set_phase(cfg, key, Phase.IN_REVIEW, reason="CI passing", actor="dispatcher",
                      expect=fresh.observed_seq)


def _trigger_ci_rerun(cfg: Config, key: str, head_sha: str, pr_number: int | None,
                      repo_slug: str | None, vcs, env: dict | None, now: float) -> bool:
    """T-123: request the one rerun for *head_sha* and record it. Returns
    True (and appends CiRerunRequested) only when the VCS confirms it
    actually requested a rerun -- False leaves no record, so the caller
    treats this poll exactly as if ci_auto_rerun were unset."""
    if vcs is None or pr_number is None:
        return False
    result = vcs.rerun_failed(pr_number, head_sha, repo=repo_slug, env=env)
    if not result.get("ok"):
        return False
    event_log.append(cfg.home, key, E.CI_RERUN_REQUESTED,
                     {"head_sha": head_sha, "run_ids": result.get("run_ids", []), "at": now},
                     actor="dispatcher", step_id=f"cirerun-{key}-{head_sha}")
    # The CiObserved append just above already rebuilt the persisted snapshot
    # (`fresh` in the caller) -- but that was BEFORE this event landed, so
    # `ci_reruns` wouldn't reach disk without this second rebuild. Nothing
    # here goes through `ops._append`, which would otherwise do this for us.
    snap_mod.rebuild(cfg.home, key)
    return True


def _ci_failure_excerpt(vcs, run_ids: list, repo_slug: str | None, env: dict | None,
                        max_bytes: int = 2048) -> str:
    """T-123: concatenate `failed_log_tail` for each of *run_ids* (the ones
    resolved when the rerun was requested), capped at *max_bytes* total."""
    parts = []
    budget = max_bytes
    for run_id in run_ids:
        if budget <= 0:
            break
        tail = vcs.failed_log_tail(run_id, max_bytes=budget, repo=repo_slug, env=env)
        if tail:
            parts.append(tail)
            budget -= len(tail.encode("utf-8", errors="replace"))
    return "\n".join(parts)[:max_bytes] if parts else ""


def _review_noise_match(cfg: Config, body: str, author: str | None) -> str | None:
    """T-125: the matched pattern (or ``author:<login>``) if *body*/*author* is
    configured noise, else ``None``. A pattern must FULLMATCH the body (not
    search) -- a substring match would silently swallow a real comment that
    merely starts or ends with boilerplate. Called for every state except
    CHANGES_REQUESTED, which the caller never subjects to this check at all."""
    for pat in cfg.review_noise_patterns:
        if re.fullmatch(pat, body or ""):
            return pat
    if author and author in cfg.review_noise_authors:
        return f"author:{author}"
    return None


def _observe_reviews(cfg: Config, key: str, pr_number: int, vcs, repo: str | None = None,
                     env: dict | None = None, snap=None) -> None:
    stack = snap.pr_stack if snap is not None else []
    changes_requested_body: str | None = None
    # T-108: a plain COMMENTED review with substantive body content also
    # earns one implementing pass -- just a lower-priority one than an
    # explicit CHANGES_REQUESTED, so a review round that carries both only
    # routes once, on the CHANGES_REQUESTED reason. An APPROVED review, or a
    # COMMENTED review with an empty body, stays a no-op exactly like today.
    commented_body: str | None = None
    # T-117: an APPROVED review that carries a body and/or new inline
    # review-thread comments is the lowest-priority reason. T-147: inline and
    # Conversation-tab comments without an approval in the round route too
    # (as a "review comment:"), ranking above approved-with-comments only
    # when no approval accompanies them.
    approved_new = False
    approved_body = ""
    inline_new: list[str] = []
    own_ids = set(snap.own_comment_ids) if snap is not None else set()
    for r in vcs.review_feedback(pr_number, repo=repo, env=env):
        cid = r.get("id")
        if not cid:
            continue
        if cid in own_ids:  # T-147: maestro's own reply -- never route on it
            continue
        # T-130: stamp pr_number/stack_index onto the payload once there's a
        # stack, so `snapshot.fold` can attribute this comment to the right
        # entry -- a non-stack ticket's payload stays byte-identical (AC4).
        stack_index = next((e.get("index") for e in stack if e.get("number") == pr_number), None)
        ev = event_log.append(
            cfg.home, key, E.REVIEW_FEEDBACK_RECEIVED,
            {"comment_id": cid, "state": r.get("state"), "body": r.get("body", ""),
             "author": r.get("author"),
             **({"path": r["path"], "line": r.get("line")} if r.get("path") else {}),
             **({"pr_number": pr_number, **({"stack_index": stack_index}
                                            if stack_index is not None else {})}
                if stack else {})},
            actor="dispatcher", step_id=f"review-{key}-{cid}",
        )
        if ev is None:
            continue
        state = r.get("state")
        body = r.get("body", "")
        author = r.get("author")
        # T-125: CHANGES_REQUESTED is never filtered -- everything else is
        # checked. A noise match nulls only this item's CONTRIBUTION to the
        # routing reason below (never appended to changes_requested_body);
        # ReviewFeedbackReceived above is already recorded regardless.
        noise = None if state == "CHANGES_REQUESTED" else _review_noise_match(cfg, body, author)
        if noise is not None:
            event_log.append(
                cfg.home, key, E.NOTE,
                {"text": f"review comment skipped as noise ({noise}): {body[:200]}"},
                actor="dispatcher", step_id=f"review-noise-{key}-{cid}",
            )
        if state == "CHANGES_REQUESTED":
            changes_requested_body = body
        elif state == "COMMENTED" and body and noise is None:
            commented_body = body
        elif state == "APPROVED":
            approved_new = True
            if noise is None:
                approved_body = body
        elif state in ("INLINE_COMMENT", "ISSUE_COMMENT") and body and noise is None:
            where = f"{r['path']}:{r['line']}: " if r.get("path") and r.get("line") else (
                f"{r['path']}: " if r.get("path") else "")
            inline_new.append(f"{where}{body}")
    # T-130: name the PR once there's more than one in flight (AC2) -- a
    # non-stack ticket keeps the bare pre-T-130 reason text (AC4).
    prefix = f"PR #{pr_number}: " if stack else ""
    if changes_requested_body is not None:
        reason = f"{prefix}changes requested: {changes_requested_body}"
    elif commented_body is not None:
        reason = f"{prefix}review comment: {commented_body}"
    elif inline_new and not approved_new:
        reason = f"{prefix}review comment: {' | '.join(inline_new)}"
    elif approved_new and (approved_body or inline_new):
        parts = ([approved_body] if approved_body else []) + inline_new
        reason = f"{prefix}approved with comments: {' | '.join(parts)}"
    else:
        return
    fresh = snap_mod.rebuild(cfg.home, key)
    from . import ops
    ops.set_phase(cfg, key, Phase.IMPLEMENTING,
                 reason=reason, actor="dispatcher",
                 expect=fresh.observed_seq)


def _observe_pr_draft(cfg: Config, key: str, status: dict, snap) -> None:
    """T-86: `pr_status` now polls `isDraft` -- fold the freshly observed value
    into `snap.pr_draft` on every poll, instead of leaving it frozen at whatever
    the implementer's original `PrOpened` append set (the bug this ticket
    fixes: nothing else ever refreshed it). No-op when unobserved
    (`status.get("draft")` is `None` -- an error poll, or a credential
    failure's synthesized status) or unchanged from the current snapshot, so an
    unmoved draft state produces no event on a later poll."""
    observed = status.get("draft")
    if observed is None or observed == snap.pr_draft:
        return
    ev = event_log.append(cfg.home, key, E.PR_UPDATED, {"number": snap.pr_number, "draft": observed},
                          actor="dispatcher", step_id=f"draftobs-{key}-{snap.pr_number}-{observed}")
    if ev is not None:
        snap_mod.rebuild(cfg.home, key)


def _observe_stack_entry_draft(cfg: Config, key: str, entry: dict, status: dict) -> None:
    """T-131: the per-entry analogue of `_observe_pr_draft` -- a non-tracked
    stack *entry*'s own `pr_stack` row needs its `isDraft` refreshed
    independent of whether it's eligible to be undrafted this sweep (the
    root-first check in `_maybe_undraft_stack_entry` reads OTHER entries'
    persisted draft state, so it must stay current even on a sweep where
    THIS entry doesn't undraft). No-op when unobserved or unchanged, exactly
    like the tracked-entry version."""
    observed = status.get("draft")
    if observed is None or observed == entry.get("draft"):
        return
    ev = event_log.append(cfg.home, key, E.PR_UPDATED,
                          {"stack_index": entry["index"], "draft": observed},
                          actor="dispatcher", step_id=f"draftobs-{key}-{entry['number']}-{observed}")
    if ev is not None:
        snap_mod.rebuild(cfg.home, key)


def _maybe_undraft(cfg: Config, key: str, status: dict, vcs, *, repo_slug: str | None,
                   pr_number: int, env: dict | None) -> None:
    """T-86/T-102: undrafts a PR (`gh pr ready`) once CI is `passing`, the
    ticket is still in a reviewable phase, and every current-hash spec AC
    carries a passing spec-axis QA verdict (`Snapshot.qa_all_passing` -- note
    the weaker guarantee until T-85 made `qa` phase-gated and unskippable, per
    the spec). What actually blocks a *fresh* `CHANGES_REQUESTED` is the phase
    guard below, not the `unresolved_reviews` conjunct that follows it:
    `_observe_reviews` runs immediately before this call in the same tick and
    routes a fresh `CHANGES_REQUESTED` straight to `Phase.IMPLEMENTING`, and
    that `PhaseChanged` zeroes `unresolved_reviews` in the fold -- so by the
    time this function would read the counter, the phase guard has already
    returned. The `unresolved_reviews` conjunct also deliberately does NOT
    re-block on an already-observed, still-undismissed review on a later
    sweep: GitHub never auto-dismisses a review, so blocking on any
    undismissed `CHANGES_REQUESTED` would wedge a ticket whose objection was
    fixed and re-QA'd until a human manually dismissed the stale review --
    see the round-trip test in `tests/test_undraft.py`. Idempotent:
    `status["draft"]` is this exact poll's freshest truth from GitHub, so a
    second sweep after an already-successful undraft (or a PR that was never
    draft) no-ops immediately. A failed `gh pr ready` (permissions, transient)
    is recorded as a Note, deduped by its error text, and never routes the
    ticket or spends failure_count -- the next sweep retries it."""
    if not status.get("draft"):
        return
    if status.get("ci_state") != "passing":
        return
    from . import repos  # lazy: repos imports us at module load time
    if repos.stacked_dep(cfg.home, key):
        return  # stacked on an unfinished dependency: stays draft until that merges
    fresh = snap_mod.rebuild(cfg.home, key)
    if Phase(fresh.phase) not in (Phase.AWAITING_CI, Phase.IN_REVIEW):
        return  # routed away by a sibling observation earlier this tick
    # Practically unreachable on the normal path (see docstring): the ONLY way
    # this still reads nonzero is a lost fencing CAS in `_observe_reviews`'
    # `set_phase` call -- the ReviewFeedbackReceived event lands but
    # StaleAppendError aborts the following PhaseChanged, leaving the counter
    # set with phase still AWAITING_CI/IN_REVIEW (this also leaves the ticket
    # unroutable, since the review event itself dedupes by comment id on
    # retry). Kept as a narrow safety net for that race rather than deleted.
    if fresh.unresolved_reviews:
        return
    spec_path = store.spec_path(cfg.home, key)
    if not spec_path.exists() or not fresh.qa_all_passing(spec_path.read_text(encoding="utf-8")):
        return
    result = vcs.pr_ready(pr_number, repo=repo_slug, env=env)
    if not result.get("ok"):
        error = result.get("error", "unknown")
        event_log.append(cfg.home, key, E.NOTE,
                         {"text": f"gh pr ready failed ({error}) -- will retry"},
                         actor="dispatcher", step_id=f"undraft-err-{key}-{pr_number}-{error}")
        return
    ev = event_log.append(cfg.home, key, E.PR_UPDATED, {"number": pr_number, "draft": False},
                          actor="dispatcher", step_id=f"undraft-{key}-{pr_number}")
    if ev is not None:
        snap_mod.rebuild(cfg.home, key)


def _maybe_undraft_stack_entry(cfg: Config, key: str, entry: dict, status: dict, vcs, *,
                               repo_slug: str | None, env: dict | None,
                               stack: list[dict]) -> None:
    """T-131: the non-tracked-entry counterpart to `_maybe_undraft` -- entry 0
    (or whichever entry is currently tracked) is the only one that PR-wide
    quality gate covers, since only it ever passes through the ticket's own
    `qa` phase; a later, not-yet-tracked entry has no verdict of its own to
    check, so its eligibility here is simply its OWN CI passing (already
    freshly observed this same poll, via `_observe_ci` immediately above this
    call) and the ticket still being in a reviewable phase -- same phase guard
    as `_maybe_undraft`, since a failing CI or a fresh review on ANY entry
    (this one or another) may have just routed the whole ticket away.

    Root-first (this ticket's whole point): even once eligible, entry *n* is
    refused `gh pr ready` while an earlier entry (`index < n`, from *stack* --
    this SWEEP's stack, fetched once at the top of this key's poll, not a
    live re-fold) is still a draft and not merged. This is what keeps our own
    actions from ever creating the out-of-order state
    `_detect_stack_out_of_order` reports -- it only ever catches drift from
    outside maestro (e.g. a human running `gh pr ready` directly). Passing the
    pre-sweep `stack` (rather than re-loading fresh) is also what makes
    undrafting proceed strictly one entry per sweep once a blocker clears:
    entry 0 undrafting earlier in this very tick doesn't unblock entry 1 until
    the NEXT sweep re-folds a stack where entry 0's own row shows it ready."""
    if not status.get("draft"):
        return
    if status.get("ci_state") != "passing":
        return
    fresh = snap_mod.rebuild(cfg.home, key)
    if Phase(fresh.phase) not in (Phase.AWAITING_CI, Phase.IN_REVIEW):
        return  # routed away by a sibling observation earlier this tick
    blocker = next((e for e in stack
                    if e.get("index", -1) < entry.get("index", -1)
                    and not e.get("merged") and e.get("draft", True)), None)
    if blocker is not None:
        return  # root-first: entry n waits for entry n-1 (or earlier) to be ready first
    result = vcs.pr_ready(entry["number"], repo=repo_slug, env=env)
    if not result.get("ok"):
        error = result.get("error", "unknown")
        event_log.append(cfg.home, key, E.NOTE,
                         {"text": f"gh pr ready failed ({error}) -- will retry"},
                         actor="dispatcher", step_id=f"undraft-err-{key}-{entry['number']}-{error}")
        return
    ev = event_log.append(cfg.home, key, E.PR_UPDATED,
                          {"stack_index": entry["index"], "draft": False},
                          actor="dispatcher", step_id=f"undraft-{key}-{entry['number']}")
    if ev is not None:
        snap_mod.rebuild(cfg.home, key)


def _detect_stack_out_of_order(cfg: Config, key: str, stack: list[dict]) -> None:
    """T-131 AC4: a later entry observed ready (not a draft) while an
    earlier, unmerged entry is still a draft means the stack is reviewable
    out of root-first order -- e.g. a human ran `gh pr ready` on it directly,
    bypassing maestro's own root-first-gated undraft paths (which never
    create this state themselves). Reported once, naming both PR numbers,
    deduped by the pair via `step_id` -- a repeat sweep observing the exact
    same drift is a no-op, not a fresh Note every tick."""
    for earlier in stack:
        if earlier.get("merged") or not earlier.get("draft", True):
            continue
        for later in stack:
            if later.get("index", -1) <= earlier.get("index", -1):
                continue
            if later.get("merged") or later.get("draft", True):
                continue
            event_log.append(
                cfg.home, key, E.NOTE,
                {"text": f"stack out of order: PR #{later.get('number')} is ready for review "
                         f"while PR #{earlier.get('number')} (an earlier entry) is still a draft"},
                actor="dispatcher",
                step_id=f"stack-order-{key}-{earlier.get('number')}-{later.get('number')}",
            )
            return


def _post_qa_tree_key(snap) -> str:
    """T-115: a fingerprint of *snap*'s current spec-axis QA verdicts, used by
    `sync_post_qa_skill` as its idempotency key -- NOT the PR's head sha (a
    fresh push doesn't necessarily mean a fresh independent QA pass happened;
    see that function's docstring for why observed_seq/head-sha are the wrong
    axis here).

    Each verdict's `ac_hash` key is the AC's own TEXT, unchanged round to
    round (only the code changes on a fix round) -- so this hashes each
    entry's `evidence` alongside its hash and verdict: a genuinely new
    independent QA pass records fresh `AcQaVerdict` events with new evidence
    text (referencing the new diff), producing a different fingerprint even
    though the `ac_hash` keys themselves are identical. A conflict-only or
    review-feedback pass that re-enters `awaiting-ci` WITHOUT a fresh QA
    re-check leaves `qa_verdicts` byte-identical (never reset by a phase
    change -- see `Snapshot.qa_verdicts`), so this yields the exact same
    fingerprint and `sync_post_qa_skill`'s step-id dedup makes that a pure
    no-op, never a second fire -- the T-115 spec's "NOT ... PR creation in
    implementing" and "a second QA pass after a CHANGES_REQUESTED round-trip
    never double-fires" requirements fall out of this for free.
    """
    parts = sorted(
        f"{h}:{v.get('verdict')}:{v.get('evidence', '')}"
        for h, v in snap.qa_verdicts.items()
    )
    return content_hash("|".join(parts))


def _post_qa_skill_runner(cfg: Config, binding) -> tuple[str, str | None]:
    """T-117: resolve `post_qa_skill`'s own runner/runner_model -- deliberately
    NOT `resolve_runner` (that one reads spec `runner:` front-matter gated by
    `runner_eligible_phases`; this knob has no spec line and no phase-eligible
    concept of its own, it's a board/repo config pair). `binding.
    post_qa_skill_runner`/`post_qa_skill_runner_model` are already resolved
    against the board-wide `[maestro]` defaults by `repos.resolve` -- unset
    means "claude" / `cfg.runner_model` respectively, the same fallback shape
    `resolve_runner` gives a real reconciler spawn with no spec override (see
    both fields' own docstrings in `repos.RepoBinding`).
    """
    runner = binding.post_qa_skill_runner or "claude"
    runner_model = binding.post_qa_skill_runner_model or cfg.runner_model
    return runner, runner_model


def _spawn_post_qa_skill(cfg: Config, sessions: SessionManager, key: str, skill: str,
                         runner: str, runner_model: str | None, binding,
                         pr_number: int | None = None, pr_url: str | None = None,
                         pr_branch: str | None = None, pr_base: str | None = None) -> int | None:
    """T-117: the one `sessions.spawn` call for `post_qa_skill`, shared by
    `sync_post_qa_skill` (automatic, gated on a fresh QA pass) and
    `trigger_post_qa_skill` (manual, ungated) -- "exactly one definition" of
    both the tool-grant composition and the runner kwargs, so the two paths
    can never silently diverge on what a fired skill is allowed to touch.

    `allowed_tools` grants exactly `Bash(maestro show:*)` -- the one
    read-only `AGENT_TOOL_VERBS` entry this skill needs (reading the linked
    Linear ticket via the snapshot's `external_id`/`external_source`) --
    unioned with the repo binding's own `resolved_allowed_tools` (its git/gh/
    test surface); every other maestro verb stays withheld, per T-115's own
    "must never move the ticket's phase" intent. `disallowed_tools` is the
    flat `MERGE_DENYLIST` -- merging is always a human decision (AD-7),
    unconditionally. `skill_grant` rides along for the same reason it does on
    the reconcile path: `post_qa_skill` names a slash command, so invoking it
    through the Skill tool is permission-gated. That is latent rather than live
    today only because `post_qa_skill_runner` is pi, which discards
    allowedTools -- flip it back to claude and the denial appears.

    T-133: *pr_number*/*pr_url*, when given, name the ONE PR this spawn is
    for -- carried in via env overlay (`MAESTRO_POST_QA_PR_NUMBER`/
    `MAESTRO_POST_QA_PR_URL`) rather than the flattened `f"{command} {key}"`
    prompt, so the shared prompt-composition shape every other spawn also
    uses stays untouched. The spawned skill must use these instead of
    inferring the target from the snapshot's `pr_number` mirror, which for a
    stacked ticket tracks only whichever entry is CURRENTLY the active poll
    target. Omitted (both None, the pre-T-133 call shape) leaves the env
    byte-identical to before this ticket.

    *pr_branch*/*pr_base* (`MAESTRO_POST_QA_BRANCH`/`MAESTRO_POST_QA_BASE`)
    are that stack entry's own head and base branches: the worktree sits on
    whichever entry was last checked out, so the skill must switch to
    *pr_branch* and scope its diff to `pr_base...HEAD` before touching the PR.
    """
    cwd = _worker_cwd(cfg, key)
    model, effort = _resolve_model_effort(cfg, key)
    allowed_tools = (["Bash(maestro show:*)"] + skill_grant(skill)
                     + resolved_allowed_tools(cfg, binding))
    env_overlay: dict[str, str] = {}
    if pr_number is not None:
        env_overlay["MAESTRO_POST_QA_PR_NUMBER"] = str(pr_number)
    if pr_url is not None:
        env_overlay["MAESTRO_POST_QA_PR_URL"] = pr_url
    if pr_branch is not None:
        env_overlay["MAESTRO_POST_QA_BRANCH"] = pr_branch
    if pr_base is not None:
        env_overlay["MAESTRO_POST_QA_BASE"] = pr_base
    return sessions.spawn(key, skill, cwd, model=model, effort=effort,
                          allowed_tools=allowed_tools, disallowed_tools=MERGE_DENYLIST,
                          env_overlay=env_overlay or None,
                          runner=runner, runner_model=runner_model)


def sync_post_qa_skill(cfg: Config, sessions: SessionManager, now: float, *,
                       runner_probe: Callable[[str], dict] | None = None,
                       runner_verdict: Callable[[str], Callable] | None = None) -> dict:
    """T-115: fires the config-referenced `post_qa_skill` (a human-owned slash-
    command skill -- rewrite the PR description, post a summary comment,
    notify a channel; that's the skill's business, not maestro's) exactly once
    per QA pass, at the trigger point named in the ticket's spec: the
    `qa -> awaiting-ci` transition, i.e. once a ticket carries a passing
    spec-axis QA verdict on EVERY current-hash AC (`Snapshot.qa_all_passing`,
    the same predicate T-86's `_maybe_undraft` already uses).

    Level-triggered, not edge-triggered, matching the dispatcher's own
    philosophy (see module docstring): this checks CURRENT snapshot state
    every sweep rather than diffing phase history for the literal `qa ->
    awaiting-ci` edge, so a ticket already sitting in `awaiting-ci`/
    `in-review` the first sweep after this knob is set fires once too --
    idempotency is entirely carried by `_post_qa_tree_key`'s fingerprint, not
    by which edge was observed.

    Ships dark (T-115 AC4): a key whose resolved repo binding carries no
    `post_qa_skill` is skipped before any event is ever appended -- byte-
    identical to before this knob existed, no event, no spawn.

    Idempotent per (key, tree fingerprint), append-first: the
    `PostQaSkillSpawned` event is appended BEFORE the spawn, keyed by a
    step-id folding in `_post_qa_tree_key` -- the same "the append is the
    reservation" idiom `_observe_ci`'s `check_key` uses. Only a successful
    (non-duplicate) append actually calls `sessions.spawn`, so a re-sweep
    after an already-recorded fire is one cheap event-log read, never a
    second `claude -p` launch.

    Counted against `max_concurrency` (spec Notes) via the same
    `sessions.spawn` call a reconciler spawn uses -- `DryRunSessions` can
    prove it in tests exactly like a real reconciler spawn -- but this is its
    OWN small capacity check against `sessions.list_active()`, not routed
    through the main due/claim/credential spawn loop below: a post-QA
    notification isn't a phase reconciler (the ticket isn't even `due` by
    that loop's own definition -- it's sleeping in `awaiting-ci`/
    `in-review`). Spawning under the ticket's OWN key means it still occupies
    that key's claim (`sessions.list_active()`), so a real reconciler can't
    race it into the same worktree while it runs.

    `sessions.list_active()` is fetched LAZILY, only once a real candidate
    (unset `post_qa_skill` skipped, wrong phase skipped, not-yet-all-passing
    skipped) is actually found -- a real `SessionManager` backend's
    `list_active()` is a live probe (e.g. a `ps` call; see `claims.
    active_keys`), and a board with this knob unset (the common case, ships
    dark) must add ZERO extra probes to a sweep that already takes one in the
    main spawn loop below.

    T-117: a non-claude `post_qa_skill_runner` runs through the exact same
    `_runner_preflight` (OC-2/OC-3/OC-4/PI-3) the main spawn loop uses --
    "the rule must have exactly one definition" -- but reacts to it
    differently on purpose: this hook must NEVER move a ticket's phase (spec
    Notes, unchanged since T-115), so every non-"ok" outcome (unregistered,
    disabled, binary missing, daemon unreachable, model unavailable, at its
    concurrency cap) is treated as transient-shaped and silently skips this
    key for this sweep -- no event appended, no spawn, no `_ask_park`, no
    phase change. It is retried automatically next sweep once the underlying
    condition clears, unlike the main loop's park-and-wait-for-a-human
    reaction to the very same outcomes. `runner_probe`/`runner_verdict` mirror
    `dispatch()`'s own params of the same name, threaded through by its
    caller so a test can inject a fake probe/verdict into a real sweep.

    T-133: a split ticket (`snap.pr_stack` non-empty) fires once PER unmerged
    stack entry, since only ONE PR is ever the mirror's active poll target
    (`snap.pr_number`) at a time -- the other entries would otherwise never
    get their own post-QA pass. `qa_all_passing` is still the ticket-wide gate
    (QA reviews the whole diff once, not per PR), so `_post_qa_tree_key`
    stays a single ticket-wide fingerprint; only the step-id (and so the
    idempotency key) gains the PR number, so each entry gets its own
    reservation: `postqa-{key}-{pr_number}-{tree_key}`. A merged entry is
    skipped outright. At most one spawn per key per sweep, same as the
    non-stack case -- an active-session guard already serializes further
    entries onto later sweeps, so a 3-entry stack takes 3 sweeps to clear. A
    ticket with no stack (`pr_stack` empty, the common case) is unchanged:
    one fire, keyed `postqa-{key}-{tree_key}` exactly as before this ticket.
    """
    from . import repos as repos_mod

    home = cfg.home
    fired: list[str] = []
    active: set[str] | None = None
    preflight_state: dict = {}
    for key in list_keys(home):
        snap = snap_mod.load(home, key)
        if Phase(snap.phase) not in (Phase.AWAITING_CI, Phase.IN_REVIEW):
            continue
        if review_mod.is_review(snap):
            continue  # T-294: a review has no ACs; it passes qa_all_passing vacuously
        if fleet.hold_state(home, key, now) is not None:
            continue  # held keys are never spawned, post-QA skill included
        binding = repos_mod.resolve(cfg, home, key)
        skill = binding.post_qa_skill
        if not skill:
            continue
        spec_path = store.spec_path(home, key)
        if not spec_path.exists():
            continue
        if not snap.qa_all_passing(spec_path.read_text(encoding="utf-8")):
            continue
        if active is None:
            active = _without_watcher(sessions.list_active())
        if key in active:
            continue
        if len(active) >= cfg.max_concurrency:
            break  # fleet at capacity this sweep -- no reservation burned, retried next sweep
        runner, runner_model = _post_qa_skill_runner(cfg, binding)
        if runner != "claude":
            outcome, _reason = _runner_preflight(
                cfg, runner, runner_model, active, runner_probe=runner_probe,
                runner_verdict=runner_verdict, state=preflight_state, home=home)
            if outcome != "ok":
                continue  # T-117: never _ask_park here -- retried automatically next sweep
        tree_key = _post_qa_tree_key(snap)
        if snap.pr_stack:
            # T-133: one reservation per unmerged entry -- fire at most one
            # per key this sweep (the active-session guard serializes any
            # further entries onto later sweeps, same as a real reconciler).
            for entry in sorted((e for e in snap.pr_stack if not e.get("merged")),
                                 key=lambda e: e.get("index") or 0):
                pr_number = entry.get("number")
                ev = event_log.append(
                    home, key, E.POST_QA_SKILL_SPAWNED,
                    {"skill": skill, "tree_key": tree_key, "pr_number": pr_number},
                    actor="dispatcher", step_id=f"postqa-{key}-{pr_number}-{tree_key}")
                if ev is None:
                    continue  # already fired for this entry's exact QA-pass fingerprint
                _spawn_post_qa_skill(cfg, sessions, key, skill, runner, runner_model, binding,
                                     pr_number=pr_number, pr_url=entry.get("url"),
                                     pr_branch=entry.get("branch"), pr_base=entry.get("base"))
                active = _without_watcher(sessions.list_active())
                fired.append(key)
                break
            continue
        ev = event_log.append(home, key, E.POST_QA_SKILL_SPAWNED,
                              {"skill": skill, "tree_key": tree_key},
                              actor="dispatcher", step_id=f"postqa-{key}-{tree_key}")
        if ev is None:
            continue  # already fired for this exact QA-pass fingerprint
        _spawn_post_qa_skill(cfg, sessions, key, skill, runner, runner_model, binding)
        active = _without_watcher(sessions.list_active())
        fired.append(key)
    return {"fired": fired}


def trigger_post_qa_skill(cfg: Config, sessions: SessionManager, key: str, *,
                          pr_number: int | None = None,
                          runner_probe: Callable[[str], dict] | None = None,
                          runner_verdict: Callable[[str], Callable] | None = None) -> dict:
    """T-117: [human] manual escape hatch for `post_qa_skill` (`maestro
    trigger-post-qa <key>` / the TUI's "Q" binding) -- fires it on demand,
    bypassing every gate `sync_post_qa_skill` applies before firing
    automatically: the phase check (`awaiting-ci`/`in-review`), the
    `qa_all_passing` verdict check, and the QA-fingerprint dedup
    (`_post_qa_tree_key`) -- a human asking for it again is not a duplicate,
    it's a request. Human-only verb, same posture as `ops.set_runner`: never
    added to `AGENT_TOOL_VERBS`.

    Unlike `sync_post_qa_skill`'s silent skip-and-retry, a non-"ok" runner
    preflight outcome here RAISES `store.MaestroError` carrying the reason --
    this is a human-initiated action, so failing loudly with why beats
    failing silently with nothing to look at.

    Still refuses if the key already has an active session (a manual fire
    can't race a live reconciler into the same worktree/claim), and still
    appends a `PostQaSkillSpawned` event -- but keyed by a step_id that folds
    in `store.now_epoch()`, so two manual triggers in a row each get their
    own event rather than colliding on the same tree-fingerprint step_id
    `sync_post_qa_skill` uses (deliberately NOT deduped: "always fires").

    Raises `store.MaestroError` if the resolved binding has no `post_qa_skill`
    configured, or if the key already has an active session. Returns
    ``{"key", "skill", "runner", "pid"}`` on success.

    `runner_probe`/`runner_verdict` are the same injectable overrides
    `sync_post_qa_skill`/`dispatch` accept, threaded straight into
    `_runner_preflight` -- unset (the CLI/TUI callers' case) falls back to the
    real default probe/verdict factories, unchanged production behavior.

    T-133: *pr_number*, when given, targets one entry of a split ticket's
    `pr_stack` explicitly (its own URL is looked up from the entry) instead
    of whichever PR the snapshot's mirror currently tracks -- raises
    `store.MaestroError` if it names a PR not in the stack. Omitted (the
    default) keeps today's behavior: the currently-tracked PR (`snap.
    pr_number`/`snap.pr_url`), unchanged for a non-stacked ticket.
    """
    from . import repos as repos_mod

    home = cfg.home
    binding = repos_mod.resolve(cfg, home, key)
    skill = binding.post_qa_skill
    if not skill:
        raise store.MaestroError(f"{key}: no post_qa_skill configured for this ticket's repo binding")
    active = _without_watcher(sessions.list_active())
    if key in active:
        raise store.MaestroError(f"{key}: already has an active session")
    runner, runner_model = _post_qa_skill_runner(cfg, binding)
    if runner != "claude":
        outcome, reason = _runner_preflight(
            cfg, runner, runner_model, active,
            runner_probe=runner_probe, runner_verdict=runner_verdict,
            state={}, home=home)
        if outcome != "ok":
            raise store.MaestroError(f"{key}: runner {runner!r} preflight failed ({outcome}): {reason}")
    snap = snap_mod.load(home, key)
    target_pr_number = snap.pr_number if pr_number is None else pr_number
    target_pr_url = snap.pr_url if target_pr_number == snap.pr_number else None
    entry = next((e for e in snap.pr_stack if e.get("number") == target_pr_number), None)
    if entry is not None:
        target_pr_url = entry.get("url")
    elif pr_number is not None and snap.pr_stack:
        raise store.MaestroError(f"{key}: PR #{pr_number} is not in this ticket's stack")
    step_id = f"postqa-manual-{key}-{store.now_epoch()}"
    payload: dict = {"skill": skill, "tree_key": "manual"}
    if target_pr_number is not None:
        payload["pr_number"] = target_pr_number
    event_log.append(home, key, E.POST_QA_SKILL_SPAWNED, payload, actor="human", step_id=step_id)
    pid = _spawn_post_qa_skill(cfg, sessions, key, skill, runner, runner_model, binding,
                               pr_number=target_pr_number, pr_url=target_pr_url,
                               pr_branch=entry.get("branch") if entry else None,
                               pr_base=entry.get("base") if entry else None)
    return {"key": key, "skill": skill, "runner": runner, "pid": pid}


# RB-14: board-wide cap on IN-FLIGHT dispatcher-owned test-run subprocesses --
# mirrors `_RUNNER_DEFAULT_CONCURRENCY`'s shape (a small, explicit, documented
# ceiling below), but is its own knob: a test run costs CPU/IO, never a token,
# so it has nothing to do with `max_concurrency` (agent sessions) or any
# per-runner LLM cap. A plain module constant, not per-repo config -- nothing
# here has ever needed per-repo tuning; raise it in code if that changes.
TEST_RUN_CONCURRENCY = 4


def _test_run_dir(home: Path, key: str) -> Path:
    return home / "derived" / "testruns" / store.validate_key(key)


def _test_run_result_path(home: Path, key: str) -> Path:
    """Where a detached test-run subprocess (`_start_test_run`) writes its own
    exit code once done -- the only way its result survives past THIS
    `dispatch()` process exiting (see `_start_test_run`'s docstring)."""
    return _test_run_dir(home, key) / "result"


def _test_run_log_path(home: Path, key: str) -> Path:
    return _test_run_dir(home, key) / "output.log"


def sync_test_runs(cfg: Config, now: float) -> dict:
    """RB-14: dispatcher-owned test verification -- the `sync_vcs` pattern
    (poll/advance a sleeping phase directly, no reconciler spawn) applied to
    each key's resolved `test_command` (T-83: its repo's own override, or the
    board-wide `[maestro] test_command` default -- see
    `repos.resolve(...).test_command`) instead of a PR. For every `verifying`
    ticket: start its test run as a tracked, detached subprocess if none is in
    flight yet, or fold one that has already finished and route the phase on
    (`qa` on a pass; back to `implementing`, with a bounded failure excerpt, on
    a fail).

    Never blocks: a started run is left running (`start_new_session=True`,
    exactly like `sessions.ClaudeCliSessions.spawn`) and this function returns
    immediately either way -- a still-running key is simply left for a later
    sweep to fold. The in-flight run holds *key*'s existing per-ticket claim
    (`claims.write_claim(..., kind="testrun")`) -- the SAME runner-agnostic
    liveness/dedup machinery a reconciler session's claim already uses
    (RF-2's Notes: `claims._verdict` keys only on pid + `start_epoch`, never
    the spawned command string), not a second mechanism.

    No-op (`{"checked": 0}`) when NEITHER the board-wide `test_command` NOR any
    `[repos.<name>] test_command` is set -- ships dark, same posture as every
    other RB-12/RB-14 gate. T-83: a board-wide unset no longer short-circuits
    the whole sweep by itself -- a `verifying` ticket whose OWN repo binding
    resolves a `test_command` still gets checked and its run started/folded,
    even while `[maestro] test_command` itself is unset.
    """
    home = cfg.home
    from . import ops
    from . import repos as repos_mod

    if not cfg.test_command and not any(t.get("test_command") for t in cfg.repos.values()):
        return {"checked": 0}

    checked = 0
    started: list[str] = []
    folded: list[str] = []
    # T-52: the same race `_spawn_lock_target` exists to close -- two
    # concurrent `dispatch()` calls (a launchd tick racing `cli._nudge`) must
    # not both decide the same key's claim is free and both Popen a test run
    # for it. Held for this whole sweep's worth of verifying keys, mirroring
    # the real spawn region's own single-lock-for-the-region shape; this
    # function always runs (and fully returns) before `dispatch()`'s own
    # `with store.file_lock(_spawn_lock_target(home)):` block, so there is no
    # nesting/deadlock risk.
    with store.file_lock(_spawn_lock_target(home)):
        for key in list_keys(home):
            snap = snap_mod.load(home, key)
            if Phase(snap.phase) != Phase.VERIFYING:
                continue
            checked += 1
            claim = claims.read_claim(home, key)
            if claim is not None and claim.get("kind") == "testrun":
                if claims.pid_alive(claim.get("pid")):
                    continue  # in flight -- fold on a later sweep
                _fold_test_run(cfg, key, claim)
                folded.append(key)
                continue
            if claim is not None:
                continue  # some other claim still holds this key -- leave it alone
            binding = repos_mod.resolve(cfg, home, key)
            if binding.mode == "local" or not binding.test_command:
                # Should never route here (the set_phase redirect excludes
                # mode:local / no-command keys), but never wedge a ticket that
                # somehow did.
                reason = ("mode:local, no suite to run" if binding.mode == "local"
                         else "no test_command resolves for this key, no suite to run")
                ops.set_phase(cfg, key, Phase.QA, reason=reason, actor="dispatcher")
                continue
            cwd = _worker_cwd(cfg, key)
            tree_key = ops._tree_state_key(cwd, timeout=binding.worktree_timeout)
            cached = snap.test_runs.get(tree_key)
            if cached is not None:
                _route_test_run(cfg, key, cached, actor="dispatcher", cwd=cwd)
                continue
            in_flight = sum(
                1 for c in claims.all_claims(home).values()
                if c.get("kind") == "testrun" and claims.pid_alive(c.get("pid")))
            if in_flight >= TEST_RUN_CONCURRENCY:
                continue  # at the board-wide cap -- retried next sweep
            _start_test_run(cfg, key, cwd, binding.test_command)
            started.append(key)
    return {"checked": checked, "started": started, "folded": folded}


def _start_test_run(cfg: Config, key: str, cwd: Path, command: str) -> None:
    """Launch *command* for *key* as a detached, tracked subprocess -- the
    Popen half of `ops.capture_tests`'s own blocking `subprocess.run`, made
    non-blocking. Wrapped in a shell so the CHILD, not this (about-to-exit)
    `dispatch()` process, writes its own exit code once done: a detached
    (`start_new_session=True`) child is reparented to init the moment this
    process exits, so a LATER `maestro dispatch` invocation is never its
    parent and can't `waitpid()` it -- it can only read what the child left
    behind for itself (`_test_run_result_path`/`_test_run_log_path`).

    T-144: runs with `config_mod.scrubbed_env(cfg)`, not the ambient dispatcher
    env -- an agent-written `test_command` gets exactly the same secret-free
    env `ops.capture_tests`'s synchronous path already does."""
    home = cfg.home
    result_path = _test_run_result_path(home, key)
    log_path = _test_run_log_path(home, key)
    result_path.parent.mkdir(parents=True, exist_ok=True)
    result_path.unlink(missing_ok=True)
    tmp_result = result_path.with_suffix(".tmp")
    wrapped = (f"{command} > {shlex.quote(str(log_path))} 2>&1; "
              f"echo $? > {shlex.quote(str(tmp_result))} && "
              f"mv {shlex.quote(str(tmp_result))} {shlex.quote(str(result_path))}")
    # T-52's own reservation order: write the claim with THIS process's own
    # pid (self-healing the instant this process dies too, before Popen even
    # runs) first, then overwrite with the real child pid -- see
    # `sessions.ClaudeCliSessions.spawn`'s identical comment; claims are
    # runner-agnostic (RF-2), so a bare subprocess needs the exact same fix,
    # not a second one.
    claims.write_claim(home, key, os.getpid(), f"testrun-{key}",
                       cwd=str(cwd), kind="testrun")
    try:
        proc = subprocess.Popen(["sh", "-c", wrapped], cwd=str(cwd),
                                stdin=subprocess.DEVNULL,
                                stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                                start_new_session=True, env=config_mod.scrubbed_env(cfg))
    except Exception:
        claims.release(home, key)
        raise
    claims.write_claim(home, key, proc.pid, f"testrun-{key}",
                       cwd=str(cwd), kind="testrun")


def _fold_test_run(cfg: Config, key: str, claim: dict) -> None:
    """Read back a finished test-run subprocess's result and route the phase
    on it. A missing/unparsable result (the wrapper shell itself was killed,
    or crashed, before it could write one) folds as a failure -- never wedges
    the ticket in `verifying` forever over a process that's already gone."""
    home = cfg.home
    result_path = _test_run_result_path(home, key)
    log_path = _test_run_log_path(home, key)
    claims.release(home, key)
    cwd = claim.get("cwd") or str(_worker_cwd(cfg, key))
    from . import ops
    from . import repos as repos_mod

    # T-83: the same per-key resolved command `_start_test_run` was launched
    # with -- never `cfg.test_command` directly, so a mid-flight config change
    # can never record a DIFFERENT command than the one that actually ran.
    binding = repos_mod.resolve(cfg, home, key)
    tree_key = ops._tree_state_key(Path(cwd), timeout=binding.worktree_timeout)
    try:
        exit_code = int(result_path.read_text(encoding="utf-8").strip())
        output = log_path.read_text(encoding="utf-8", errors="replace") if log_path.exists() else ""
    except (OSError, ValueError):
        exit_code = -1
        output = "[maestro] test-run process left no result -- treated as a failure"
    result_path.unlink(missing_ok=True)
    log_path.unlink(missing_ok=True)
    payload = ops._record_test_run(cfg, key, tree_key=tree_key, command=binding.test_command,
                                   exit_code=exit_code, output=output, actor="dispatcher")
    _route_test_run(cfg, key, payload, actor="dispatcher", cwd=Path(cwd))


def _diff_changed_paths(cwd: Path, base: str) -> list[str]:
    """T-149: every path the tree touches vs *base* (merge-base anchored,
    workdir-inclusive like `_diff_deleted_test_names`, plus untracked files).
    Empty on any git failure -- fail open, same posture as that gate."""

    def _git(*args: str):
        try:
            return subprocess.run(["git", "-C", str(cwd), *args],
                                  capture_output=True, text=True, timeout=60)
        except (OSError, subprocess.SubprocessError):
            return None

    anchor = base
    for ref in (f"origin/{base}", base):
        mb = _git("merge-base", ref, "HEAD")
        if mb is not None and mb.returncode == 0 and mb.stdout.strip():
            anchor = mb.stdout.strip()
            break
    diff = _git("diff", "--name-only", anchor)
    if diff is None or diff.returncode != 0:
        return []
    paths = set(diff.stdout.splitlines())
    untracked = _git("ls-files", "--others", "--exclude-standard")
    if untracked is not None and untracked.returncode == 0:
        paths.update(untracked.stdout.splitlines())
    return sorted(p for p in paths if p)


def _diff_deleted_test_names(cwd: Path, base: str, profile) -> list[str]:
    """Test names NET-deleted by the tree's diff against *base*, scoped to
    *profile*'s own `test_file_globs` (T-84: generalized from H4's original
    python-only, hard-`tests/`-scoped regex -- see `testlang.py`) -- a name
    both deleted and (re)added within that scope is a move, never a
    deletion. Anchored at the merge-base like `ops._path_diff`, and
    workdir-inclusive (`diff <anchor>` with no second rev) so an uncommitted
    deletion can't slip past the gate either. Empty on any git failure --
    fail open here; the gate strengthens the oracle, it is not a correctness
    invariant, and a broken git must never wedge routing."""

    def _git(*args: str):
        try:
            return subprocess.run(["git", "-C", str(cwd), *args],
                                  capture_output=True, text=True, timeout=60)
        except (OSError, subprocess.SubprocessError):
            return None

    anchor = base
    for ref in (f"origin/{base}", base):
        mb = _git("merge-base", ref, "HEAD")
        if mb is not None and mb.returncode == 0 and mb.stdout.strip():
            anchor = mb.stdout.strip()
            break
    diff = _git("diff", anchor, "--", *profile.test_file_globs)
    if diff is None or diff.returncode != 0:
        return []
    removed: set[str] = set()
    added: set[str] = set()
    for line in diff.stdout.splitlines():
        m = profile.line_re.match(line)
        if m:
            (removed if m.group(1) == "-" else added).add(m.group(2))
    return sorted(removed - added)


def _question_answered(home: Path, key: str, qid: str) -> bool:
    return any(e.get("type") == E.QUESTION_ANSWERED
               and (e.get("payload") or {}).get("qid") == qid
               for e in event_log.read(home, key))


SCOPE_QID_PREFIXES = ("allowed-paths-", "scope-")


def scope_question_text(key: str, outside: list[str], allowed: list[str]) -> str:
    """The out-of-scope-paths question (T-218): approve once, add to the
    allowlist (`allow` / `allow: <glob>`), or revert. The `[files: ...]` tail
    is what an `allow` answer adds."""
    from . import repos as repos_mod
    return (f"{key}: this diff touches {len(outside)} file(s) outside the repo's "
            f"allowed_paths ({', '.join(allowed)}): {', '.join(outside)}. Answer "
            "`approve` to allow it for this ticket only, `allow` to also add "
            "these files to allowed_paths in config.toml, `allow: <glob>` to add "
            "a glob instead, or say what must be reverted. "
            + repos_mod.files_marker(outside))


def _route_test_run(cfg: Config, key: str, record: dict, *, actor: str, cwd: Path) -> None:
    """Advance *key* off `verifying` per a captured test-run record -- the
    routing half both the freshly-folded and the tree-cache-reuse paths in
    `sync_test_runs` share, so the two can never route the same shape of
    record differently.

    T-79: a green suite is no longer the whole story -- once it passes, every
    ANNOTATED AC's own `test:`/`check:` check is also run at this same tree
    state (`ops.run_ac_checks`, itself just a `subprocess.run`, no agent
    session) before `qa` is admitted. A red check routes back to
    `implementing` exactly like a red suite does, carrying its own failure
    summary instead of the suite's.

    T-84: two more outcomes hang off the same green suite. (a) H4 -- ported
    from the unmerged pi-preflight-fixes lab branch and generalized per
    language: the diff net-deletes an existing test (`binding.language`'s
    own `test_file_globs`, never a hardcoded `tests/`) -- "a passing suite is
    a weak oracle for removal", so this routes to `awaiting-human` for a
    sign-off instead of admitting QA; the qid encodes the tree state, so an
    ANSWERED sign-off for THIS exact tree passes straight through (the
    awaiting-human round-trip re-lands the unchanged tree back here), while
    any new tree re-evaluates from scratch. (b) an annotated `test:` AC on a
    repo binding whose `language` `run_ac_checks` couldn't resolve -- should
    never actually happen (T-84: `config.load` already fails closed on an
    unrecognized `language`) but is handled here as defense in depth: one
    clear, one-time `ops.fail(..., dead_letter=True)` rather than a bounce
    back to `implementing` that could never converge. T-96: the same
    dead-letter also covers an UNSET `language` whose guess (repo-root marker
    files, here -- `testlang.resolve_strict`) contradicts the silent python
    default, so a `test_command`-set Go/TypeScript repo with no `language`
    configured fails closed once instead of bouncing forever or silently
    scanning with the wrong regex.
    """
    from . import ops
    from . import repos as repos_mod
    from . import testlang

    if snap_mod.load(cfg.home, key).kind == "review":
        # T-251: someone else's PR -- a red suite is a finding for the brief, not a bounce
        # back to `implementing`, and there are no ACs/test deletions to gate on. The
        # captured run stays in the snapshot's `test_runs` for the review session to read.
        fresh = snap_mod.rebuild(cfg.home, key)
        state = "passed" if record.get("passed") else f"failed (exit {record.get('exit_code')})"
        ops.set_phase(cfg, key, Phase.QA, reason=f"tests {state}; review round", actor=actor,
                      expect=fresh.observed_seq)
        return

    if not record.get("passed"):
        fresh = snap_mod.rebuild(cfg.home, key)
        excerpt = record.get("failure_excerpt") or ""
        reason = f"tests failed (exit {record.get('exit_code')})"
        if excerpt:
            reason += f": {excerpt}"
        ops.set_phase(cfg, key, Phase.IMPLEMENTING, reason=reason, actor=actor,
                      expect=fresh.observed_seq)
        return

    binding = repos_mod.resolve(cfg, cfg.home, key)
    if cfg.test_deletion_gate and binding.mode != "local":
        try:
            # T-96: resolve_strict, not resolve -- H4 has no single
            # annotation path to guess from, so it falls back to repo_root's
            # own marker files (go.mod/package.json); an UNSET language that
            # contradicts them must fail closed here too, same as
            # `run_ac_checks`'s presence gate -- AC6, "the same guard ...
            # also covers the H4 scan" -- rather than silently scanning a
            # Go/TypeScript diff with the python regex and never firing.
            profile = testlang.resolve_strict(binding.language, repo_root=cwd)
        except (testlang.UnsupportedLanguage, testlang.MismatchedLanguage) as exc:
            # Same defense-in-depth as `run_ac_checks`'s own catch below --
            # caught here too since H4 resolves the profile BEFORE any
            # `test:` AC's own check would.
            ops.fail(cfg, key, f"language check failed for this repo binding -- {exc}",
                    actor=actor, dead_letter=True)
            return
        deleted = _diff_deleted_test_names(cwd, binding.base_branch or "main", profile)
        if deleted:
            tree_key = ops._tree_state_key(cwd, timeout=binding.worktree_timeout)
            qid = f"test-deletion-{key}-{content_hash(tree_key)[:8]}"
            if not _question_answered(cfg.home, key, qid):
                shown = ", ".join(deleted[:10]) + (" …" if len(deleted) > 10 else "")
                ops.ask(cfg, key,
                        f"{key}: the suite is green but this diff DELETES existing "
                        f"test(s): {shown}. A passing suite is a weak oracle for "
                        "removal -- answer to approve the deletion(s) as intended, "
                        "or say what must be restored.",
                        qid=qid, actor=actor)
                return

    # T-149: a diff touching files outside the binding's `allowed_paths` needs
    # a human's approval; the qid encodes the tree state like H4's, so an
    # answered approval for THIS tree passes and a new commit re-evaluates.
    if binding.allowed_paths and binding.mode != "local":
        outside = repos_mod.outside_allowed_paths(
            _diff_changed_paths(cwd, binding.base_branch or "main"), binding.allowed_paths)
        if outside:
            tree_key = ops._tree_state_key(cwd, timeout=binding.worktree_timeout)
            qid = f"allowed-paths-{key}-{content_hash(tree_key)[:8]}"
            if not _question_answered(cfg.home, key, qid):
                ops.ask(cfg, key,
                        scope_question_text(key, outside, binding.allowed_paths),
                        qid=qid, actor=actor)
                return

    # run_ac_checks may itself append AcCheckCaptured events -- the CAS
    # `expect` below must be folded AFTER it runs, not before, or a genuinely
    # annotated AC turns every routing call into a spurious StaleAppendError
    # (silently absorbed by dispatch()'s per-hook error isolation, wedging
    # the ticket in `verifying` forever).
    ac_result = ops.run_ac_checks(cfg, key, cwd, actor=actor)
    fresh = snap_mod.rebuild(cfg.home, key)
    unsupported = ac_result.get("unsupported") or []
    if unsupported:
        detail = "; ".join(f"AC#{u['ac_index']}: {u['error']}" for u in unsupported)
        ops.fail(cfg, key, f"test: annotation can't run -- {detail}", actor=actor,
                 dead_letter=True)
        return
    if ac_result["all_passed"]:
        ops.set_phase(cfg, key, Phase.QA, reason="tests passed", actor=actor,
                      expect=fresh.observed_seq)
        return
    reason = f"annotated AC check(s) failed: {ac_result['summary']}"
    ops.set_phase(cfg, key, Phase.IMPLEMENTING, reason=reason, actor=actor,
                  expect=fresh.observed_seq)


def _restack_dir(home: Path, key: str) -> Path:
    return home / "derived" / "restacks" / store.validate_key(key)


def _restack_result_path(home: Path, key: str) -> Path:
    """Where a detached restack subprocess (`_start_restack`) writes its own
    exit code once done -- the same survives-past-this-process shape as
    `_test_run_result_path`."""
    return _restack_dir(home, key) / "result"


def _restack_log_path(home: Path, key: str) -> Path:
    return _restack_dir(home, key) / "output.log"


def sync_restacks(cfg: Config, now: float) -> dict:
    """T-132: the gt-managed-stack half of `ops.check_merged`'s advance --
    the `sync_test_runs` pattern (a tracked, detached subprocess + a later
    fold) applied to `gt sync && gt restack && gt submit` instead of a test
    command, since restacking needs the worktree and `dispatch()` itself
    never touches one directly.

    Every non-terminal key with `snap.pending_restack_index` set (RestackQueued, from
    `ops.check_merged`'s stack advance, not yet matched by a
    RestackCompleted) AND a `gt` stack_tool gets its restack started if none
    is in flight yet, or folded -- base-retargeted via the VCS provider and
    recorded -- once it's done. A `git`-stack_tool ticket is never even a
    candidate here: its own `check_merged` call never appends RestackQueued
    in the first place (see that function), so it never runs `gt` and never
    has anything here that could force-push.
    """
    home = cfg.home
    from . import repos as repos_mod

    checked = 0
    started: list[str] = []
    folded: list[str] = []
    with store.file_lock(_spawn_lock_target(home)):
        for key in list_keys(home):
            snap = snap_mod.load(home, key)
            idx = snap.pending_restack_index
            if idx is None:
                continue
            if Phase(snap.phase) in TERMINAL_PHASES:
                continue  # every entry is merged or the ticket is gone: nothing left to restack
            binding = repos_mod.resolve(cfg, home, key)
            if repos_mod.resolve_stack_tool(binding) != "gt":
                continue
            checked += 1
            claim = claims.read_claim(home, key)
            if claim is not None and claim.get("kind") == "restack":
                if claims.pid_alive(claim.get("pid")):
                    continue  # in flight -- fold on a later sweep
                _fold_restack(cfg, key, claim, idx)
                folded.append(key)
                continue
            if claim is not None:
                continue  # some other claim still holds this key -- leave it alone
            cwd = _worker_cwd(cfg, key)
            _start_restack(cfg, key, cwd)
            started.append(key)
    return {"checked": checked, "started": started, "folded": folded}


def _start_restack(cfg: Config, key: str, cwd: Path) -> None:
    """Launch *key*'s gt restack as a detached, tracked subprocess -- same
    shape as `_start_test_run`: the CHILD writes its own exit code, so a
    LATER `dispatch()` process (never this one's parent, once it exits) can
    still read the outcome. T-144: same `config_mod.scrubbed_env(cfg)` env as
    `_start_test_run` -- `gt` shells out in the ticket's own worktree and must
    not inherit a secret this key's repo binding doesn't need."""
    import shlex
    import subprocess

    home = cfg.home
    result_path = _restack_result_path(home, key)
    log_path = _restack_log_path(home, key)
    result_path.parent.mkdir(parents=True, exist_ok=True)
    result_path.unlink(missing_ok=True)
    tmp_result = result_path.with_suffix(".tmp")
    command = "gt sync --no-interactive && gt restack && gt submit --no-interactive"
    wrapped = (f"{command} > {shlex.quote(str(log_path))} 2>&1; "
              f"echo $? > {shlex.quote(str(tmp_result))} && "
              f"mv {shlex.quote(str(tmp_result))} {shlex.quote(str(result_path))}")
    claims.write_claim(home, key, os.getpid(), f"restack-{key}", cwd=str(cwd), kind="restack")
    try:
        proc = subprocess.Popen(["sh", "-c", wrapped], cwd=str(cwd),
                                stdin=subprocess.DEVNULL,
                                stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                                start_new_session=True, env=config_mod.scrubbed_env(cfg))
    except Exception:
        claims.release(home, key)
        raise
    claims.write_claim(home, key, proc.pid, f"restack-{key}", cwd=str(cwd), kind="restack")


def _fold_restack(cfg: Config, key: str, claim: dict, stack_index: int) -> None:
    """Read back a finished restack subprocess's result. A clean exit
    retargets every remaining stack entry's GitHub base and records
    RestackCompleted (`ops.record_restack_completed`) -- which clears
    `pending_restack_index` on the next fold. A nonzero exit (or a missing
    result -- the wrapper shell itself was killed before it could write one)
    leaves `pending_restack_index` set, so a later sweep just retries; it
    never force-pushes or wedges anything else in the meantime."""
    from . import ops

    home = cfg.home
    result_path = _restack_result_path(home, key)
    log_path = _restack_log_path(home, key)
    claims.release(home, key)
    try:
        exit_code = int(result_path.read_text(encoding="utf-8").strip())
    except (OSError, ValueError):
        exit_code = -1
    result_path.unlink(missing_ok=True)
    log_path.unlink(missing_ok=True)
    if exit_code == 0:
        ops.record_restack_completed(cfg, key, stack_index=stack_index, actor="dispatcher")


def maintenance_tick(home: Path, name: str, interval: int, now: float, fn) -> dict | None:
    """Generic cursor-gated maintenance tick: run ``fn()`` at most once per
    ``interval`` seconds, persisted in ``derived/.<name>_cursor.json``
    (level-triggered, idempotent — the same shape ``backup.maybe_backup`` already
    uses). ``interval <= 0`` disables the tick entirely. Returns ``fn()``'s result,
    or ``None`` when the tick didn't run this sweep. Left generic so other
    maintenance ticks (e.g. L-12's compact/archive_done) can adopt it instead of
    hand-rolling another cursor.
    """
    if not interval or interval <= 0:
        return None
    cursor_path = home / "derived" / f".{name}_cursor.json"
    cursor = store.read_json(cursor_path, {}) or {}
    if now - cursor.get("epoch", 0) < interval:
        return None
    result = fn()
    cursor["epoch"] = now
    store.write_json(cursor_path, cursor)
    return result


def prune_logs_tick(cfg: Config, now: float) -> dict | None:
    """Cursor-gated session-log pruning tick — see ``ops.prune_all_session_logs``."""
    from . import ops
    return maintenance_tick(cfg.home, "prune", cfg.prune_interval, now,
                            lambda: ops.prune_all_session_logs(cfg, now=now))


def _killpg_best_effort(pid) -> None:
    """Best-effort SIGTERM to the process group (pid == pgid, since sessions
    spawn with ``start_new_session=True``) -- a pid that's already gone is not
    an error, just one less thing to kill. The default killer; tests inject
    their own to assert *what* would be killed without a real process."""
    try:
        os.killpg(int(pid), signal.SIGTERM)
    except (ProcessLookupError, PermissionError, ValueError, TypeError, OSError):
        pass


def run_watchdog(cfg: Config, now: float, *, kill=None) -> list[str]:
    """Reap a claim that is too OLD (``max_session_seconds``, 0 disables), has
    gone SILENT (``no_output_timeout``, 0 disables), or has almost certainly
    blown its turn budget (``max_turn_wallclock_seconds``, 0 disables -- RB-15's
    dispatcher-side backstop for ``max_session_turns``, see that field's own
    docstring). ``claims.active_keys`` only checks pid-alive, so a live-but-stuck
    session -- wedged at startup with no output, no error, no exit -- holds its
    key and a concurrency slot forever; this closes that gap. All three clocks
    are independent: a fresh log survives past ``max_session_seconds``, a stale
    log is reaped even with a young claim epoch, and the turn-budget backstop
    fires off the same claim epoch as ``max_session_seconds`` but is meant to be
    configured shorter. Must run before ``active`` is computed so a reaped claim
    never counts toward concurrency. *kill* defaults to a best-effort
    SIGTERM-to-pgid (``_killpg_best_effort``); injectable so a test can assert
    the pid passed to it without spawning a real process.

    The no-output check is exempt for a claim recorded without ``log_path``
    (``capture_session_logs = false`` -- no output signal, never reap on missing
    data) -- it still falls through to the age-based checks below.

    RB-15's turn-budget backstop is deliberately wall-clock, not a real turn
    count: the dispatcher can't observe a runner's true turn count without
    parsing its transcript, and this ships without that machinery on purpose
    (see the spec's Notes) -- a killed session is still routed through
    ``ops.fail`` exactly like the other two clocks below, so it reads as a
    bounded stop (a fresh ``Failed`` event, the ticket resumable next sweep),
    never as T-68's completed-no-op ``Checked`` signal (a killed session never
    reaches that call) and never mistaken for T-45's 0-turn-spawn crash
    detection (the claim is already released by the time that check runs).
    """
    home = cfg.home
    max_seconds = cfg.max_session_seconds
    no_output_timeout = cfg.no_output_timeout
    turn_wallclock = cfg.max_turn_wallclock_seconds
    kill = kill or _killpg_best_effort
    reaped: list[str] = []
    # T-89 (AC5): computed lazily, at most once per sweep -- only once a reap
    # actually happens (most sweeps reap nothing) -- and reused across every
    # key reaped in this same call, since it's the same `now`. `_sentinel`
    # distinguishes "not computed yet" from a real `None` (provider check ok).
    provider_state: str | None = "_sentinel"
    for key, claim in claims.all_claims(home).items():
        reason = None
        log_path = claim.get("log_path")
        if no_output_timeout and log_path:
            try:
                mtime = os.stat(log_path).st_mtime
            except OSError:
                mtime = None
            if mtime is not None and now - mtime > no_output_timeout:
                reason = f"no output for over {no_output_timeout}s (log: {log_path})"
        if reason is None:
            epoch = claim.get("epoch")
            # Checked before the generic max_session_seconds rule below so a
            # session that trips both (turn_wallclock is meant to be the
            # shorter of the two) is reported with the more specific reason.
            if (turn_wallclock and isinstance(epoch, (int, float))
                    and now - epoch > turn_wallclock):
                reason = (f"RB-15 turn budget: session ran past the "
                          f"{turn_wallclock}s wall-clock backstop for "
                          f"max_session_turns")
        if reason is None:
            epoch = claim.get("epoch")
            if (max_seconds and isinstance(epoch, (int, float))
                    and now - epoch > max_seconds):
                reason = f"session exceeded {max_seconds}s"
        if reason is None and key == slack_watcher.WATCHER_KEY:
            epoch = claim.get("epoch")
            if isinstance(epoch, (int, float)) and now - epoch > slack_watcher.WATCHER_MAX_SECONDS:
                reason = f"watcher session exceeded {slack_watcher.WATCHER_MAX_SECONDS}s"
        if reason is None:
            continue
        pid = claim.get("pid")
        kill(pid)
        claims.release(home, key)
        if key == slack_watcher.WATCHER_KEY:
            reaped.append(key)  # a dispatcher-owned session, not a ticket: nothing to fail
            continue
        from . import health
        from . import ops
        if provider_state == "_sentinel":
            provider = health.check_provider_availability(cfg, now)
            provider_state = provider["state"] if provider["status"] != "ok" else None
        ops.fail(cfg, key, f"watchdog: {reason} (pid {pid})", actor="dispatcher",
                 provider_state=provider_state)
        reaped.append(key)
    return reaped


def detect_zero_turn_spawns(cfg: Config, now: float) -> list[str]:
    """Fail, on sight, any dead claim whose session's terminal ``result`` shows
    ``num_turns == 0`` (T-45) -- e.g. a resolved reconcile command that doesn't
    exist in the session's cwd: ``claude -p`` returns in ~24ms with
    ``result: "Unknown command: ..."`` before any tool could run, so no event
    could possibly have been appended. That is a structural failure the FIRST
    time it happens; left alone, ``active_keys()`` (called right after this,
    to compute ``active``) would silently release the claim as just another
    dead session and the ticket would simply respawn next sweep, forever. This
    is THE runaway net (T-58's spec: "without it there is none") -- it also
    sees a pi ``.pi.jsonl`` log (``steplog._pi_session_outcome`` synthesizes
    the same ``result.num_turns`` shape off pi's own ``turn_start`` count), so
    a board running the ``pi`` runner is not invisible to it.

    Must run before ``active = sessions.list_active()`` -- once that call
    releases a stale claim (its normal job), the ``log_path``/``cwd``/
    ``prompt`` this needs are gone. A claim whose pid is still alive, whose
    log is missing/not-yet-terminal, or whose session ran >=1 turn is left
    completely untouched -- that's the existing no-progress watchdog's
    territory (``_allow_spawn``/``max_spawn_attempts``), not this one's: a
    session that runs but appends nothing still needs N sweeps of that
    counter, unchanged.
    """
    home = cfg.home
    failed: list[str] = []
    for key, claim in claims.all_claims(home).items():
        if claims.pid_alive(claim.get("pid")):
            continue
        log_path = claim.get("log_path")
        if not log_path:
            continue
        p = Path(log_path)
        if not p.exists() or not (p.name.endswith(".stream.jsonl") or p.name.endswith(".pi.jsonl")):
            continue
        result = steplog.session_outcome(p).get("result")
        if not result or result.get("num_turns") != 0:
            continue  # no terminal result yet, or it ran real turns
        claims.release(home, key)
        if key == slack_watcher.WATCHER_KEY:
            continue  # not a ticket: no event log to fail, and the next poll retries
        from . import ops
        command = claim.get("prompt", "?")
        cwd = claim.get("cwd", "?")
        message = result.get("result", "")
        # Dead-letter on this, the first, offence -- a missing/broken reconcile
        # command will not fix itself between sweeps, so backing off and
        # retrying (ops.fail's default) would just respawn into the same
        # 0-turn death; see T-45's spec Notes for the retry-vs-dead-letter call.
        ops.fail(cfg, key,
                f"0-turn spawn: reconcile command {command!r} in cwd {cwd!r} exited "
                f"before any tool ran ({message!r})",
                actor="dispatcher", dead_letter=True)
        failed.append(key)
    return failed


def _spawn_attempts_path(home: Path) -> Path:
    return home / "derived" / ".spawn_attempts.json"


def _allow_spawn(cfg: Config, key: str, observed_seq: int, attempts: dict) -> bool:
    """Gate one spawn of *key* against the no-progress counter, mutating
    ``attempts`` in place. Returns False (and fails the ticket instead) once the
    key has been spawned ``max_spawn_attempts`` times at the same observed_seq --
    i.e. it crashed before appending a single event, every time. Any real
    progress (observed_seq advancing) resets the count to zero."""
    max_attempts = cfg.max_spawn_attempts
    if not max_attempts:
        return True
    entry = attempts.get(key)
    if not entry or entry.get("seq") != observed_seq:
        entry = {"seq": observed_seq, "count": 0}
    if entry["count"] >= max_attempts:
        from . import health
        from . import ops
        provider = health.check_provider_availability(cfg, store.now_epoch())
        reasons = steplog.terminal_reasons(cfg.home, key, entry["count"])
        text = f"watchdog: {entry['count']} spawns with no progress at seq {observed_seq}"
        if reasons:
            text += f" ({reasons})"
        ops.fail(cfg, key, text, actor="dispatcher",
                 provider_state=provider["state"] if provider["status"] != "ok" else None)
        attempts.pop(key, None)
        return False
    entry["count"] += 1
    attempts[key] = entry
    return True


def _has_unmet_deps(home: Path, key: str, cfg: Config | None = None) -> bool:
    """Return True if any dependsOn entry for *key* is not yet done.

    With *cfg*, a dependency *key* is stacked on counts as met once its branch is pushed.
    """
    from . import stacking
    spec_file = store.spec_path(home, key)
    if not spec_file.exists():
        return False
    deps = parse_depends_on(spec_file.read_text(encoding="utf-8"))
    for dep in deps:
        dep_snap = snap_mod.load(home, dep)
        if Phase(dep_snap.phase) in TERMINAL_PHASES:
            continue
        if cfg is not None and stacking.satisfies(cfg, key, dep):
            continue
        return True
    return False


@dataclass
class DispatchReport:
    minted: list[str]
    due: list[tuple[str, str]]      # (key, reason)
    claimed: list[str]              # due but a live session already owns it
    spawned: list[str]
    capacity_skipped: list[str]     # due + free but over the concurrency cap
    active_sessions: int
    scheduled_fired: list[str] = field(default_factory=list)
    throttled: list[str] = field(default_factory=list)  # due + free but under the spawn floor
    pruned_logs: int = 0
    pruned_bytes: int = 0
    errors: dict = field(default_factory=dict)  # tick name -> error string (never aborts the sweep)
    paused_until: float | None = None  # fleet-wide rate-limit gate deadline, if paused
    spend_ceiling_reason: str | None = None  # GA-11: set when the daily spend gate blocked this sweep
    reaped: list[str] = field(default_factory=list)     # watchdog: killed for age or no-progress
    paused: bool = False            # the fleet.pause() kill switch was armed this sweep
    repo_blockers: list[str] = field(default_factory=list)  # flat union; non-empty -> >=1 repo blocked
    repo_blockers_by_repo: dict = field(default_factory=dict)  # {repo name: [blockers]}, MR-5
    runner_blockers: dict = field(default_factory=dict)  # OC-2: {runner name: reason}, transient-preflight skip
    hook_errors: dict = field(default_factory=dict)     # hook name -> "ExcType: message"
    worktree_removal_errors: dict = field(default_factory=dict)  # key -> git worktree remove stderr
    would_mint: list[str] = field(default_factory=list)  # dry_run only: pending_new keys, unminted
    drift_skipped: list[str] = field(default_factory=list)  # T-82: keys sync_worktrees suppressed a reroute for
    drift_skip_reasons: dict = field(default_factory=dict)  # T-82: key -> "policy" | "checks_pending"


# Due-reasons that represent a HUMAN acting right now. These bypass the spawn-rate
# floor: a person who answers a question or edits a spec must get an immediate
# reconcile, and their own hands are the rate limit. Everything else is throttled,
# EXCEPT a phase hand-off (T-136, a separate check in `_gate_due`, not a member of
# this set): a key whose folded phase differs from the phase it was last spawned in
# also bypasses the floor, since a session that moved the ticket forward already made
# progress. A same-phase respawn -- no progress, the GA-8 runaway shape -- is still
# throttled exactly as before.
_UNTHROTTLED_REASONS = frozenset({"inbox", "spec-changed", "answered-pending"})


def _spawn_ledger_path(home: Path) -> Path:
    return home / "derived" / ".spawn_ledger.json"


# Hard cap on how many timestamps `recent` may hold per key, independent of the
# window filter -- a board with the spawn floor disabled fires many spawns within
# the same second, and the window filter alone does not bound growth when
# `now` barely advances between writes. One entry per window-second is already
# far more resolution than an hourly rate needs.
_LEDGER_RECENT_CAP = 3600  # == health.WINDOW_SECONDS; kept as a literal, health imports us


def spawn_floor(cfg: Config) -> int:
    """Minimum seconds between two spawns of the same key (0 disables)."""
    floor = cfg.min_spawn_interval
    if floor is None:
        floor = cfg.reconcile_steady_interval
    return max(0, int(floor))


def spawn_weight(cfg: Config, phase: str) -> int:
    """Expected-cost weight, in agent-equivalents, of ONE spawn of a ticket
    currently in *phase* (GA-14, retopologized by RF-7).

    AD-4/T-23's Implementer<->QA loop used to run entirely inside ONE
    `implementing` session, via `Agent`-tool sub-agent spawns -- up to
    `max_impl_turns` rounds, each firing a QA sub-agent the dispatcher's own
    spawn ledger could never see. RF-7 moved that adversarial check into its
    own dispatcher-spawned `qa` phase: each QA round is now a REAL spawn the
    ledger already counts on its own, so `implementing` no longer needs a
    preventive multiplier -- it fans out no sub-agents and weighs 1, like any
    other ordinary session.

    `qa`'s spec-axis judgment is the top-level `qa` session itself (structurally
    independent already, since `phase_denylist` denies it Edit/Write) -- no
    sub-agent there either. The Standards axis (T-23) is the one fan-out that
    stayed in-session, now inside `qa` rather than `implementing`: one extra
    `Agent`-tool sub-agent per `qa` spawn when `qa_standards_axis` is on. So
    `qa` weighs 1, or 2 with the Standards axis enabled -- one legal fan-out
    level, not a second dispatcher spawn."""
    if phase != Phase.QA.value:
        return 1
    return 1 + (1 if cfg.qa_standards_axis else 0)


def _ledger_entry_ts(entry) -> float | None:
    """One `recent` entry is either a bare timestamp (pre-GA-14 ledger, always
    weight 1) or a `[timestamp, weight]` pair (GA-14+). Returns the timestamp,
    or None if the entry is neither (a corrupt/foreign value -- never crash the
    dispatcher over a malformed ledger, just drop it)."""
    if isinstance(entry, (int, float)):
        return float(entry)
    if (isinstance(entry, (list, tuple)) and len(entry) == 2
            and isinstance(entry[0], (int, float))):
        return float(entry[0])
    return None


def _ledger_entry_weight(entry) -> int:
    """The agent-equivalent weight of one `recent` entry -- 1 for a legacy
    (pre-GA-14) bare-timestamp entry, since it predates weighting and so is
    read the same as an ordinary (non-`implementing`) session."""
    if (isinstance(entry, (list, tuple)) and len(entry) == 2
            and isinstance(entry[1], (int, float))):
        return int(entry[1])
    return 1


def _runaway_brake_state_path(home: Path) -> Path:
    return home / "derived" / ".runaway_brake.json"


def _maybe_trip_runaway_brake(cfg: Config, home: Path, now: float, health_mod) -> str | None:
    """GA-5: the auto-brake beside G4 (the ratelimit gate below). Arms
    ``fleet.pause`` on exactly the signal ``maestro doctor``'s ``runaway`` field
    reports -- ``health.spawn_rate(home, now)["total"] > health.spawn_budget(cfg)``
    and nothing else -- so doctor's verdict and the brake's verdict always agree
    (no human-signal exclusion, no second threshold). Called only when no
    fleet-wide pause is already active (G1 already returned early otherwise) and
    never during ``dry_run`` (arming a pause is a write, like ``ratelimit.probe``,
    which ``dry_run`` also skips).

    ``runaway_pause_cooldown == 0`` disables the auto-brake while leaving
    doctor's advisory intact; ``runaway_spawns_per_hour == 0`` disables both
    (``spawn_budget()`` returns 0, mirrored from ``health.report()``'s own
    ``bool(budget)`` guard).

    The resume wedge: ``health.spawn_rate`` reads a trailing ``WINDOW_SECONDS ==
    3600`` window, which almost always still exceeds the budget the moment a
    pause ends -- whether it expired naturally (G1's ``fleet.pause_state``
    auto-unlinks an elapsed ``until``) or was lifted early via ``maestro fleet
    resume`` (which touches neither this state nor the spawn ledger). A naive
    re-check right then re-arms on the spot, so the "next sweep spawns
    normally" AC would never actually hold and a human resume would be undone
    one sweep later. Fixed with our own small persisted marker
    (``derived/.runaway_brake.json``, holding the LAST armed ``until``):
    suppressed until ``prior_until + cooldown``, regardless of how that prior
    pause ended. Bounded and self-healing either way -- if the rate is still
    over budget once the grace period itself elapses, the brake fires again,
    exactly as it should for a genuinely still-runaway board.

    Returns the reason string if it armed a NEW pause this sweep, else ``None``.
    """
    cooldown = cfg.runaway_pause_cooldown
    if not cooldown:
        return None
    budget = health_mod.spawn_budget(cfg)
    if not budget:
        return None
    total = health_mod.spawn_rate(home, now)["total"]
    if total <= budget:
        return None
    state_path = _runaway_brake_state_path(home)
    prior = store.read_json(state_path, None)
    prior_until = prior.get("until") if isinstance(prior, dict) else None
    if isinstance(prior_until, (int, float)) and now < prior_until + cooldown:
        return None
    until = now + cooldown
    reason = (f"auto-pause: runaway spawn rate {total}/hour exceeds "
              f"budget {budget}/hour")
    fleet.pause(home, until=until, reason=reason)
    store.write_json(state_path, {"until": until, "armed_at": now})
    return reason


def _load_and_refresh_snapshot(home: Path, key: str) -> "snap_mod.Snapshot":
    """Load *key*'s persisted snapshot, refolding if a writer got ahead of it.

    Pulled out of the per-key sweep loop so `_run_hook` can wrap the whole
    load-then-maybe-refold step atomically per ticket (RB-2) -- a fold that
    somehow still raises must not abort the rest of the sweep.
    """
    snap = snap_mod.load(home, key)
    if event_log.last_seq(home, key) > snap.observed_seq:
        snap = snap_mod.rebuild(home, key)
    return snap


def _run_hook(name: str, hook_errors: dict, fn, *args, default=None, **kwargs):
    """Run one dispatch hook, recording (not raising) any exception.

    A single tracker/network/backup hook blowing up used to halt the ENTIRE
    sweep -- no due-computation even ran, so nothing spawned, with only a
    stale heartbeat as the symptom. Every hook now runs in isolation: a
    failure is recorded under its name in ``hook_errors`` (surfaced in
    ``maestro why``/``derived/dispatch.jsonl``) and the sweep proceeds with
    ``default`` in place of that hook's result.
    """
    try:
        return fn(*args, **kwargs)
    except Exception as e:  # noqa: BLE001 - a hook must never take the sweep down with it
        hook_errors[name] = f"{type(e).__name__}: {e}"
        return default


def _ask_park(cfg: Config, key: str, text: str, *, qid: str, actor: str,
              hook_errors: dict, decisions: dict, outcome: str,
              reason: str | None = None) -> None:
    """Park *key* in awaiting-human with a stable, permanent-by-design qid --
    the `missing-acs-<key>`/`backend-interlock-<key>`/`runner-*-<key>-...`
    family of preflight parks below, meant to ask exactly once for as long as
    the underlying condition holds. Only sets `decisions[key]["outcome"]`
    (and `["reason"]` only if *reason* is given) -- never replaces the whole
    entry, so a `reason` an earlier gate already recorded for this key (e.g.
    the due-check's own) survives untouched, same as before this helper
    existed.

    Routed through `_run_hook` (isolated the same as every other per-sweep
    hook, RB-3) because `ops.ask` now refuses a qid that was already asked
    AND resolved earlier in this same ticket's lifetime (`ops._resolved_qids`)
    -- e.g. the condition got fixed once, then recurred later. Before that
    guard existed this just silently no-op'd and stranded the ticket in an
    `awaiting-human` <-> `triaging` loop (T-2, 2026-09-09); the guard fixes
    that loop by raising instead, but an uncaught raise here would abort the
    ENTIRE sweep for every other due key -- these call sites' loops have no
    isolation of their own the way `sync_test_runs` does. On refusal, the
    entry is set to `"ask_failed"` so the key is left for a human to sort out
    (rename the qid, or resolve the recurrence somehow) rather than spawning
    or silently doing nothing.
    """
    entry = decisions.setdefault(key, {})
    entry["outcome"] = outcome
    if reason is not None:
        entry["reason"] = reason
    from . import ops
    hook_name = f"ask:{key}:{qid}"
    _run_hook(hook_name, hook_errors, ops.ask, cfg, key, text, qid=qid, actor=actor)
    if hook_name in hook_errors:
        entry["outcome"] = "ask_failed"
        entry["reason"] = hook_errors[hook_name]


# --- per-sweep decision ledger (`derived/dispatch.jsonl` + `maestro why`) ----

def dispatch_ledger_path(home: Path) -> Path:
    return home / "derived" / "dispatch.jsonl"


# Cap on how many sweep records the ledger retains -- one line per sweep, so an
# unbounded launchd cadence (the 2026-07-19 regime: sweeps every ~11s) must not
# grow the file without bound. 500 sweeps is generous history for `maestro why`.
_DISPATCH_LEDGER_MAX_LINES = 500


def _append_dispatch_ledger(home: Path, record: dict) -> None:
    path = dispatch_ledger_path(home)
    path.parent.mkdir(parents=True, exist_ok=True)
    with store.file_lock(path):
        lines = path.read_text(encoding="utf-8").splitlines() if path.exists() else []
        lines.append(json.dumps(record, separators=(",", ":"), default=str))
        lines = lines[-_DISPATCH_LEDGER_MAX_LINES:]
        tmp = path.parent / f".{path.name}.tmp.{os.getpid()}"
        tmp.write_text("\n".join(lines) + "\n", encoding="utf-8")
        tmp.replace(path)


def key_decisions(home: Path, key: str, *, tail: int = 20) -> list[dict]:
    """The most recent ``tail`` sweep decisions recorded for *key* (oldest
    first), each ``{"ts", "outcome", "reason", "hook_errors"}`` -- what
    ``maestro why`` prints."""
    records = store.read_jsonl(dispatch_ledger_path(home))
    out = []
    for rec in records:
        decision = (rec.get("decisions") or {}).get(key)
        if decision is None:
            continue
        out.append({
            "ts": rec.get("ts"),
            "outcome": decision.get("outcome"),
            "reason": decision.get("reason"),
            "hook_errors": rec.get("hook_errors") or None,
        })
    return out[-tail:] if tail else out


# --- one sweep: dispatch() and the phases it runs, in call order -------------
#
# Every gate outcome below is a literal `decisions[key]["outcome"] = "..."`
# (or dict-literal / `_ask_park(outcome=...)`) assignment through a local
# named `decisions`: `diagram.py` AST-walks this module for exactly those
# shapes to generate docs/dispatch-gates.md, so keep them literal.

@dataclass
class _Sweep:
    """Mutable state one `dispatch()` call threads through its phases."""
    cfg: Config
    now: float
    dry_run: bool
    hook_errors: dict = field(default_factory=dict)
    decisions: dict = field(default_factory=dict)     # key -> {"outcome", "reason"}
    due: list = field(default_factory=list)           # [(key, due reason)]
    claimed: list = field(default_factory=list)
    observed_seq: dict = field(default_factory=dict)  # key -> snapshot observed_seq
    phase: dict = field(default_factory=dict)         # key -> snapshot phase
    reaped: list = field(default_factory=list)
    runner_blockers: dict = field(default_factory=dict)  # runner name -> transient reason

    @property
    def home(self) -> Path:
        return self.cfg.home


@dataclass
class _HookResults:
    minted: list = field(default_factory=list)
    would_mint: list = field(default_factory=list)
    scheduled_fired: list = field(default_factory=list)
    worktree_removal_errors: dict = field(default_factory=dict)
    drift_skipped: list = field(default_factory=list)
    drift_skip_reasons: dict = field(default_factory=dict)
    pruned_logs: int = 0
    pruned_bytes: int = 0
    errors: dict = field(default_factory=dict)


def _check_key_filter(home: Path, key_filter: Iterable[str] | None) -> frozenset[str] | None:
    """MTO-4: the `--key` candidate set, validated up front (before the pause
    gate, so a typo is never swallowed by a paused board). A key with a
    derived-only footprint but no spec/ticket dir/event history (RB-17) is
    as unknown as one that doesn't exist at all."""
    if key_filter is None:
        return None
    filter_keys = frozenset(key_filter)
    known = set(list_keys(home))
    unknown = {k for k in filter_keys if k not in known}
    unknown |= {k for k in filter_keys if k not in unknown and _never_minted(home, k)}
    if unknown:
        raise store.MaestroError(
            f"dispatch --key: unknown ticket key(s): {', '.join(sorted(unknown))}")
    return filter_keys


def _refuse_if_tickets_dir_missing(home: Path, now: float) -> DispatchReport | None:
    """T-99: `tickets/` absent while events/snapshots still hold ticket data is
    RB-17's phantom-ticket shape -- `list_keys` would manufacture `triaging`
    rows with no spec.md to read. Refuse the whole unrestricted sweep (a
    `--key` sweep never calls this, so per-key `discard` still works)."""
    board = store.board_state(home)
    if not ("tickets/" in board["missing_paths"] and list_keys(home)):
        return None
    decisions: dict[str, dict] = {}
    decisions["_board"] = {
        "outcome": "board_refused",
        "reason": ("tickets/ directory missing while events/ or derived "
                   "snapshots hold ticket data -- refusing an unrestricted "
                   "sweep (see `maestro doctor` / `maestro status`); a "
                   "`dispatch --key <KEY>` sweep is unaffected"),
    }
    _write_heartbeat(home, now, 0, 0)
    _append_dispatch_ledger(home, {
        "ts": store.iso_now(), "epoch": now, "hook_errors": {},
        "decisions": decisions,
        "drift_skipped": [], "drift_skip_reasons": {},
    })
    return DispatchReport(minted=[], due=[], claimed=[], spawned=[], capacity_skipped=[],
                          active_sessions=0)


def _run_sweep_hooks(sweep: _Sweep, sessions: SessionManager, filter_keys: frozenset[str] | None, *,
                     runner_probe, runner_verdict) -> _HookResults:
    """Every per-sweep side-effecting hook, each isolated by `_run_hook` so one
    failure never halts the sweep. Under `dry_run` none of them run (GA-4:
    each mutates the log, advances a cursor, or touches the outside world);
    only `would_mint` is computed, by reading -- not draining -- inbox/_new.
    A `--key` sweep never mints: the _new inbox is keyless, so it can't be
    scoped to `filter_keys`."""
    from . import backup  # lazy: backup -> projection -> dispatcher would cycle at import time

    cfg, now, hook_errors = sweep.cfg, sweep.now, sweep.hook_errors
    if sweep.dry_run:
        return _HookResults(would_mint=[] if filter_keys is not None else _would_mint_keys(cfg.home))

    out = _HookResults()
    if filter_keys is None:
        out.minted = _run_hook("mint_new_tickets", hook_errors, mint_new_tickets, cfg, default=[])
    # T-292: file queued Slack pings before the poll, whether or not the poll is due or skipped.
    _run_hook("slack_drain", hook_errors, slack_watcher.drain, cfg, now, default={})
    # T-288: right after minting, so a slow worktree/VCS sync cannot delay the poll.
    _run_hook("slack_watcher", hook_errors, slack_watcher.sync, cfg, sessions, now, default={})
    _run_hook("sync_external_sources", hook_errors, sync_external_sources, cfg, now)
    _run_hook("sync_linear_status", hook_errors, sync_linear_status, cfg, now, default={})
    out.scheduled_fired = _run_hook("run_scheduled_tasks", hook_errors, run_scheduled_tasks,
                                    cfg, now, default={"fired": []})["fired"]
    # sync_worktrees preflight-gates itself per repo group (MR-5).
    drift = _run_hook("sync_worktrees", hook_errors, sync_worktrees, cfg, now, default={}) or {}
    out.drift_skipped = drift.get("skipped_by_policy", [])
    out.drift_skip_reasons = drift.get("skip_reasons", {})
    # T-315: before sync_vcs, so a PR polled this sweep is judged against this sweep's base CI.
    _run_hook("sync_base_ci", hook_errors, sync_base_ci, cfg, now, default={})
    vcs = _run_hook("sync_vcs", hook_errors, sync_vcs, cfg, now, default={}) or {}
    out.worktree_removal_errors = vcs.get("worktree_removal_errors", {})
    # T-132: folds any gt-managed stack restack `sync_vcs`'s own `check_merged`
    # call just queued -- same detached-subprocess shape as `sync_test_runs`
    # below, so it needs its own hook run.
    _run_hook("sync_restacks", hook_errors, sync_restacks, cfg, now, default={})
    _run_hook("sync_stacks", hook_errors, _sync_stacks, cfg, now, default={})
    _run_hook("sync_review_pending", hook_errors, sync_review_pending, cfg, now, default={})
    _run_hook("sync_test_runs", hook_errors, sync_test_runs, cfg, now, default={})
    # The one hook that needs `sessions`: it spawns the post-QA skill itself.
    _run_hook("sync_post_qa_skill", hook_errors, sync_post_qa_skill, cfg, sessions, now,
              runner_probe=runner_probe, runner_verdict=runner_verdict, default={})
    _run_hook("backup", hook_errors, backup.maybe_backup, cfg, now)
    _run_hook("compact_tick", hook_errors, run_compact_tick, cfg, now)
    _run_hook("archive_tick", hook_errors, run_archive_tick, cfg, now)
    _run_hook("ratelimit_probe", hook_errors, ratelimit.probe, cfg, now)
    _run_hook("spend_probe", hook_errors, spend.probe, cfg, now)
    _run_hook("notify", hook_errors, notify.maybe_notify, cfg, now)

    # The watchdogs run before `active` is computed: a hung claim must not count
    # toward concurrency, and a reaped key's Failed event must be fold-visible
    # before this sweep's due-check -- and before `active_keys()` silently
    # releases a dead-and-never-ran claim (T-45).
    sweep.reaped.extend(_run_hook("watchdog", hook_errors, run_watchdog, cfg, now, default=[]))
    sweep.reaped.extend(_run_hook("detect_zero_turn_spawns", hook_errors,
                                  detect_zero_turn_spawns, cfg, now, default=[]))

    prune = _run_hook("prune_tick", hook_errors, prune_logs_tick, cfg, now, default=None)
    if prune:
        out.pruned_logs = prune.get("pruned_logs", 0)
        out.pruned_bytes = prune.get("pruned_bytes", 0)
        per_key_errors = prune.get("errors") or {}
        if per_key_errors:
            out.errors["prune"] = "; ".join(f"{k}: {v}" for k, v in per_key_errors.items())
    return out


def _without_watcher(active: set[str]) -> set[str]:
    """*active* minus the Slack watcher: it neither waits for a reconciler slot nor takes one."""
    return active - {slack_watcher.WATCHER_KEY}


def _active_agent_keys(sessions: SessionManager, home: Path) -> set[str]:
    """Keys holding a live agent session. A dispatcher-owned test-run claim
    (RB-14) is not an agent and never eats into `max_concurrency`
    (`TEST_RUN_CONCURRENCY` bounds those instead). T-132: a `gt sync`/`gt
    restack`/`gt submit` restack subprocess (`_start_restack`) is the same
    shape -- detached, dispatcher-owned, not an agent session -- so it gets
    the identical exclusion."""
    active = _without_watcher(sessions.list_active())
    return active - {k for k, c in claims.all_claims(home).items()
                      if c.get("kind") in ("testrun", "restack")}


def due_check(home: Path, key: str, snap, now: float, cfg: Config | None = None) -> DueResult:
    """Read-only due verdict for *key* -- the one place the sweep and the TUI's
    Why screen both compute it, so they cannot drift."""
    if Phase(snap.phase) in TERMINAL_PHASES:
        return DueResult(False, "terminal")  # skip the inbox/spec/deps reads below
    return is_due(home, key, snap,
                  inbox_pending=inbox.has_pending(home, key),
                  current_spec_hash=spec_hash_on_disk(home, key),
                  now=now, blocked_dep=_has_unmet_deps(home, key, cfg))


def _due_check(home: Path, key: str, snap, now: float, cfg: Config | None = None) -> DueResult:
    return due_check(home, key, snap, now, cfg)


def _start_review_round(cfg: Config, key: str, snap) -> str | None:
    """T-251: start a pending review round on a `ready` review ticket.

    A round already briefed at the current head is left alone (the human's answer
    wakes the ticket back to `ready`; it must not loop). Diff size is never
    evaluated for a review. The ticket enters `verifying` when
    a `test_command` resolves (`sync_test_runs` runs it, `_route_test_run` hands on
    to `qa`), else `qa` directly. Returns what it did, or None."""
    from . import ops
    from . import repos as repos_mod
    head = snap.review_head_sha or ""
    if not head or (snap.review_brief or {}).get("head_sha") == head:
        return None
    binding = repos_mod.resolve(cfg, cfg.home, key)
    dest = Phase.VERIFYING if binding.test_command and binding.mode != "local" else Phase.QA
    try:
        ops.set_phase(cfg, key, dest, reason=f"review round at {head[:12]}", actor="dispatcher",
                      expect=snap.observed_seq)
    except event_log.StaleAppendError:
        return None  # lost a benign race; the next sweep re-derives
    return f"review round started ({dest.value})"


_BRIEF_ANSWER_COMMANDS = frozenset({"ans", "answer", "msg"})


def ops_mod_superseded() -> str:
    from . import ops
    return ops.REVIEW_SUPERSEDED_ANSWER


def _finish_superseded_review(cfg: Config, key: str, snap) -> None:
    """Set a review to `ready` after its question was superseded by a new round."""
    from . import ops
    ops.set_phase(cfg, key, Phase.READY, reason="review round started; question superseded",
                  actor="dispatcher", force=True, expect=snap.observed_seq)


def _is_brief_answer_only(home: Path, key: str, snap) -> bool:
    """True when every open question is a `review-brief-*` one and every pending inbox
    command is an answer or message aimed at it (no qid, or a brief qid)."""
    qids = [q for q in (snap.open_questions or {}) if isinstance(q, str)]
    if not qids or not all(q.startswith("review-brief-") for q in qids):
        return False
    pend = inbox.pending(home, key)
    if not pend:
        return False
    for cmd in pend:
        if cmd.get("command") not in _BRIEF_ANSWER_COMMANDS:
            return False
        target = (cmd.get("args") or {}).get("qid")
        if target and not str(target).startswith("review-brief-"):
            return False
    return True


def _consume_brief_answer(home: Path, key: str) -> None:
    """Record a Note for the pending brief answer(s), then advance the inbox cursor."""
    total = len(store.read_jsonl(store.inbox_path(home, key)))
    event_log.append(
        home, key, E.NOTE,
        {"text": "answers and messages do not resolve a review brief; use the review "
                 "actions (create the pending review, mark reviewed)"},
        actor="dispatcher", step_id=f"review-brief-answer-{key}-{total}")
    inbox.ack(home, key)
    snap_mod.rebuild(home, key)


def _reask_review_brief(cfg: Config, key: str, snap) -> str | None:
    """Re-ask a stranded review's brief under a fresh qid (the original is resolved);
    once per head -- a second stranding at the same head is left alone."""
    from . import ops
    head = snap.review_head_sha or ""
    qid = f"review-brief-{key}-{head[:12]}-reask"
    if not head or qid in ops._resolved_qids(cfg, key):
        return None
    brief = snap.review_brief or {}
    text = (f"{key}: review brief ready for {snap.review_url or key} -- suggested verdict "
            f"{brief.get('verdict')}. Read {brief.get('path')}, then decide.")
    ops.ask(cfg, key, text, qid=qid, actor="dispatcher")
    return "stranded review re-asked its brief"


def _fold_and_gate(sweep: _Sweep, key: str, active: set[str]):
    """Fold *key* and run the pre-spawn checks that can end its sweep early
    (never minted, fold error, not due, no ACs, already claimed), recording
    that outcome. Returns ``(snap, due_reason)`` when *key* is still a
    candidate, else None."""
    home, now, dry_run = sweep.home, sweep.now, sweep.dry_run
    decisions, hook_errors = sweep.decisions, sweep.hook_errors

    # RB-17: never fold or spawn a key that was never minted. A real sweep
    # prunes the stray snapshot that would keep `list_keys` returning it.
    if _never_minted(home, key):
        if not dry_run:
            snap_path = store.snapshot_path(home, key)
            if snap_path.exists():
                snap_path.unlink()
        decisions[key] = {
            "outcome": "phantom",
            "reason": "never minted -- no spec.md, ticket directory, or event log",
        }
        return None
    # RB-2: one corrupt ticket must never abort the sweep for every other one.
    snap = _run_hook(f"fold:{key}", hook_errors, _load_and_refresh_snapshot, home, key)
    if snap is None:
        decisions[key] = {"outcome": "fold_error",
                          "reason": hook_errors.get(f"fold:{key}", "fold failed")}
        return None
    sweep.observed_seq[key] = snap.observed_seq
    sweep.phase[key] = snap.phase
    held = fleet.hold_state(home, key, now)
    if held is not None:
        decisions[key] = {"outcome": "held",
                          "reason": "held by a human" + (f": {held['reason']}" if held.get("reason") else "")}
        return None
    # T-294: a stranded review (ready, brief at the current head, no open question) is
    # re-asked under a fresh qid, once per head, so it is awaiting-human again.
    if (review_mod.is_review(snap) and review_mod.status_of(snap) == review_mod.ReviewStatus.STRANDED
            and not dry_run):
        reasked = _run_hook(f"review-reask:{key}", hook_errors, _reask_review_brief,
                            sweep.cfg, key, snap)
        if reasked:
            decisions[key] = {"outcome": "review_brief_reasked", "reason": reasked}
            return None
    # T-294: a typed answer or message to a review's brief question gets no session; the
    # brief is handled with the review actions, so the command is consumed and the question stays open.
    if (review_mod.is_review(snap) and snap.phase == Phase.AWAITING_HUMAN.value
            and _is_brief_answer_only(home, key, snap)):
        if not dry_run:
            _run_hook(f"review-brief-answer:{key}", hook_errors, _consume_brief_answer, home, key)
        decisions[key] = {"outcome": "review_brief_answer_ignored",
                          "reason": "answer to a review brief: use the review actions instead"}
        return None
    # T-296: a review whose brief/blocked question was superseded by a new round but whose phase
    # change has not landed (a crash between the two) is handed on to `ready`, never spawned.
    if (review_mod.is_review(snap) and snap.phase == Phase.AWAITING_HUMAN.value
            and not snap.open_questions and snap.answered_questions
            and list(snap.answered_questions.values())[-1] == ops_mod_superseded()):
        if not dry_run:
            _run_hook(f"review-superseded:{key}", hook_errors, _finish_superseded_review,
                      sweep.cfg, key, snap)
        decisions[key] = {"outcome": "review_superseded",
                          "reason": "a new review round replaced the question; moving to ready"}
        return None
    # T-250: a review-kind ticket's pending round (`ready`) has no reconciler yet.
    if snap.kind == "review" and snap.phase in (Phase.TRIAGING.value, Phase.READY.value):
        decisions[key] = {"outcome": "review_round_pending",
                          "reason": "review ticket: no reconciler for its round yet"}
        # T-251: a pending round starts here -- tests (verifying) then the qa-phase review.
        if snap.phase == Phase.READY.value and not dry_run:
            started = _run_hook(f"review-round:{key}", hook_errors, _start_review_round,
                                sweep.cfg, key, snap)
            if started:
                decisions[key] = {"outcome": "review_round_started", "reason": started}
        return None
    res = due_check(home, key, snap, now, sweep.cfg)
    if not res.due:
        decisions[key] = {"outcome": "not_due", "reason": res.reason}
        excused = base_ci.excused_note(home, key)
        if excused:
            decisions[key]["reason"] = f"{res.reason}; {excused}"
        return None
    # T-80: park a spec with no acceptance criteria before it reaches any spawn
    # gate -- unless a human answer is pending, which must reach a reconciler.
    # T-251: a review ticket (someone else's PR) has no ACs by design.
    if (snap.kind != "review" and res.reason not in _MISSING_ACS_EXEMPT_DUE_REASONS
            and _missing_acs(home, key)):
        if dry_run:
            decisions[key] = {
                "outcome": "would_park_missing_acs",
                "reason": "spec has no acceptance criteria",
            }
        else:
            _ask_park(sweep.cfg, key,
                      f"{key}: spec.md has no acceptance criteria (its "
                      "'## Acceptance criteria' section parses to zero non-blank "
                      "'- [ ] ...' lines) -- add at least one, then answer this "
                      "question to unpark it",
                      qid=f"missing-acs-{key}", actor="dispatcher",
                      hook_errors=hook_errors, decisions=decisions,
                      outcome="missing_acs",
                      reason="spec has no acceptance criteria")
        return None
    if key in active:
        sweep.claimed.append(key)        # per-key serialization: one reconciler per key
        decisions[key] = {"outcome": "claimed", "reason": res.reason}
        return None
    return snap, res.reason


def _record_fast_path_decision(home: Path, key: str, *, qids: list[str], answer: str,
                               route: str, outcome: str, reason: str,
                               rules: dict[str, str]) -> None:
    """T-139: durably append one `events.FAST_PATH_DECIDED` record to *key*'s
    own log -- what makes `decision_labels.agreement()` survive
    `derived/dispatch.jsonl`'s 500-line trim (or the file's outright loss).
    The step-id is content-keyed on exactly (qids, answer, route) -- NOT
    outcome/reason/rules, which differ between a "shadow" preview and an "on"
    live route of the very same round -- so a shadow decision recomputed
    every sweep against an unchanged pending answer is a no-op append, never
    a second event or an extra `observed_seq` bump. T-140: *rules* (qid ->
    "marker"/"echo"/"literal"/"prefix") rides along additively on the payload
    so agreement can be read per matched rule before anyone flips the knob to
    "on" -- it is a pure function of the already-hashed (qid, answer) inputs,
    so it doesn't need to be part of the step-id itself."""
    payload = {"qid": sorted(qids), "route": route, "outcome": outcome, "reason": reason,
               "rules": {qid: rules[qid] for qid in sorted(rules)}}
    content = json.dumps({"qid": sorted(qids), "answer": answer, "route": route},
                        sort_keys=True)
    sid = "fastpath-" + content_hash(content)
    event_log.append(home, key, E.FAST_PATH_DECIDED, payload, actor="dispatcher", step_id=sid)
    # Keep the persisted snapshot cache in step with the log, like every
    # other append path (`ops._append`) does -- otherwise a caller's
    # subsequent `snap_mod.load` (not a live fold) under-reports `observed_seq`
    # by one and a fencing `expect=` computed from it goes stale immediately.
    snap_mod.rebuild(home, key)


def _route_answer_fast_path(sweep: _Sweep, key: str, snap, due_reason: str) -> bool:
    """T-122/T-140: route an accepted-recommendation, echoed, literal or short
    unqualified approval -- a single question or a whole multi-question round
    -- straight to `ready` in this sweep instead of spawning an
    awaiting-human reconciler just to read it. Returns True when it fully
    decided *key*'s outcome. `answer_fast_path = "off"` (default) never
    computes eligibility; "shadow" (or "on" under dry_run) only predicts.
    T-139: a real (non-dry-run) "shadow" or "on" decision is also recorded
    durably (`_record_fast_path_decision`) -- GA-4 still holds, since
    `dry_run` never reaches that call."""
    cfg, home, now = sweep.cfg, sweep.home, sweep.now
    decisions = sweep.decisions
    if cfg.answer_fast_path == "off":
        return False
    eligible = _answer_fast_path_eligible(home, key, snap, due_reason)
    if eligible is None:
        return False
    qids, answers, rules = eligible
    # T-122's allowlist (and its T-140 widening) is approval-only -- see the
    # module comment above `_FAST_PATH_LITERAL_ANSWERS`.
    route = "approve"
    answer_summary = "; ".join(answers[qid].text for qid in qids)
    if cfg.answer_fast_path == "on" and not sweep.dry_run:
        reason = f"approved: {answer_summary}"
        try:
            _apply_answer_fast_path(cfg, key, reason, actor="dispatcher")
        except Exception as e:  # noqa: BLE001 -- a lost race must not abort the sweep
            sweep.hook_errors[f"answer_fast_path:{key}"] = f"{type(e).__name__}: {e}"
            eligible = None
        else:
            _record_fast_path_decision(home, key, qids=qids, answer=answer_summary, route=route,
                                       outcome="answer_routed", reason=reason, rules=rules)
            decisions[key] = {"outcome": "answer_routed", "reason": reason,
                              "qid": qids, "route": route}
            refreshed = snap_mod.load(home, key)
            sweep.observed_seq[key] = refreshed.observed_seq
            sweep.phase[key] = refreshed.phase
            # Re-check against the just-routed `ready` snapshot so its
            # reconciler spawns THIS sweep, not next interval. T-138: send it
            # through the ready fast-path route first -- when that's also
            # "on" and decides the key itself (e.g. straight on to
            # `implementing`), no `ready` reconciler spawns at all; when it's
            # "off" (or can't decide), this falls back to today's queueing.
            res = _due_check(home, key, refreshed, now, sweep.cfg)
            if res.due and not _route_ready_fast_path(sweep, key, refreshed, res.reason):
                sweep.due.append((key, res.reason))
            return True
    if eligible is None:
        return False
    reason = f"would approve: {answer_summary}"
    if not sweep.dry_run:
        _record_fast_path_decision(home, key, qids=qids, answer=answer_summary, route=route,
                                   outcome="would_route_answer", reason=reason, rules=rules)
        refreshed = snap_mod.load(home, key)
        sweep.observed_seq[key] = refreshed.observed_seq
    decisions[key] = {"outcome": "would_route_answer", "reason": reason,
                      "qid": qids, "route": route}
    sweep.due.append((key, due_reason))
    return True


def _ready_fast_path_git_eligible(binding) -> bool:
    """T-138 Notes ("Lock hold"): `worktree_ensure` can block for
    `worktree_timeout` + `prime_timeout` (600 + 600s) while it runs a
    `prime` command, and `_prime_worktree_extras` makes a real rsync copy of
    the source checkout's `node_modules`. Route inline only when neither can
    happen -- no `prime` configured, and no `node_modules` directory in the
    source checkout to mirror -- so the sweep's own spawn-region lock is
    never held for that long. Everything else (a fast `git worktree add`,
    the tiny GA-7 extras copy) is cheap enough to run inline."""
    if binding.prime:
        return False
    if binding.path and (Path(binding.path) / "node_modules").is_dir():
        return False
    return True


def _route_ready_fast_path(sweep: _Sweep, key: str, snap, due_reason: str) -> bool:
    """T-138: apply the `ready` phase's fully-scripted rules (dependsOn,
    kind/mode branch, `worktree_ensure`, `set-phase`) directly in the sweep,
    instead of spawning a `claude -p` reconciler whose job is always the same
    handful of deterministic moves. `cfg.ready_fast_path == "off"` (default)
    never computes anything here, so a sweep with the knob unset is
    byte-identical to before this route existed -- same as `answer_fast_path`
    (T-122). Returns True once it has fully decided *key*'s outcome for this
    sweep (an event appended, or a firm "nothing to do yet"); False leaves
    *key* to fall through to today's `ready` spawn -- the only path for
    whatever these rules genuinely can't decide inline: a free-text inbox
    command, a pending answer with no open question, a priming/
    node_modules-heavy binding, or a `worktree_ensure` failure that isn't
    T-81's witnessed-worktree refusal (recorded into `hook_errors` instead).

    Order matches the `ready` skill's own preamble: spec + inbox first (a
    lone pending `discard` routes straight to `terminating`; anything else
    pending falls back), then `dependsOn`, then the kind/mode branch. Only
    the git-mode `worktree ready` branch re-queues *key* for an immediate
    same-sweep spawn of its next phase (T-136's hand-off exemption is what
    makes that possible) -- research/local-mode/terminating/blocked-dep all
    land the very same sweep and pick up their own reconciler next sweep,
    same cadence the answer-fast-path's own `ready` hand-off already runs at.
    """
    cfg, home, dry_run = sweep.cfg, sweep.home, sweep.dry_run
    decisions, hook_errors = sweep.decisions, sweep.hook_errors
    if cfg.ready_fast_path != "on" or Phase(snap.phase) != Phase.READY:
        return False

    from . import ops
    from . import repos as repos_mod

    if not dry_run:
        ops.observe_spec(cfg, key, actor="dispatcher")

    pending = inbox.pending(home, key)
    if pending:
        if len(pending) == 1 and pending[0].get("command") == "discard":
            reason = "human: discard"
            if dry_run:
                decisions[key] = {"outcome": "would_route_terminating", "reason": reason}
                return True
            ops.fold_inbox(cfg, key)
            refreshed = snap_mod.load(home, key)
            ops.set_phase(cfg, key, Phase.TERMINATING, reason=reason, actor="dispatcher",
                          expect=refreshed.observed_seq)
            inbox.ack(home, key)
            decisions[key] = {"outcome": "route_terminating", "reason": reason}
            return True
        # A msg, an ans with no open question, a retry, or several commands at
        # once -- the skill's own free-text/judgment fallback; today's spawn
        # folds it instead.
        return False

    if _has_unmet_deps(home, key, cfg):
        # The wake that got us here (inbox/spec-changed) is already consumed
        # by `observe_spec` above -- no requeue needed, the next sweep's own
        # `is_due` returns "blocked-dep" directly.
        decisions[key] = {
            "outcome": "would_route_blocked_dep" if dry_run else "route_blocked_dep",
            "reason": "blocked-dep"}
        return True

    binding = repos_mod.resolve(cfg, home, key)

    if snap.kind == "research":
        reason = "research ticket: beginning exploration"
        if dry_run:
            decisions[key] = {"outcome": "would_route_researching", "reason": reason}
            return True
        refreshed = snap_mod.load(home, key)
        ops.set_phase(cfg, key, Phase.RESEARCHING, reason=reason, actor="dispatcher",
                      expect=refreshed.observed_seq)
        decisions[key] = {"outcome": "route_researching", "reason": reason}
        return True

    if binding.mode == "local":
        reason = "local target ready"
        if dry_run:
            decisions[key] = {"outcome": "would_route_implementing", "reason": reason}
            return True
        refreshed = snap_mod.load(home, key)
        ops.set_phase(cfg, key, Phase.IMPLEMENTING, reason=reason, actor="dispatcher",
                      expect=refreshed.observed_seq)
        decisions[key] = {"outcome": "route_implementing", "reason": reason}
        return True

    # git mode: worktree_ensure inline, only when it can't hold the sweep's
    # spawn-region lock for long.
    if not _ready_fast_path_git_eligible(binding):
        return False

    reason = "worktree ready"
    if dry_run:
        decisions[key] = {"outcome": "would_route_implementing", "reason": reason}
        return True

    try:
        ops.worktree_ensure(cfg, key, actor="dispatcher")
    except store.WorktreeHealthRefused as e:
        _ask_park(cfg, key, f"worktree ensure refused: {e}", qid=f"wt-{key}",
                  actor="dispatcher", hook_errors=hook_errors, decisions=decisions,
                  outcome="worktree_refused")
        return True
    except store.MaestroError as e:
        hook_errors[f"worktree_ensure:{key}"] = f"{type(e).__name__}: {e}"
        return False

    refreshed = snap_mod.load(home, key)
    ops.set_phase(cfg, key, Phase.IMPLEMENTING, reason=reason, actor="dispatcher",
                  expect=refreshed.observed_seq)
    decisions[key] = {"outcome": "route_implementing", "reason": reason}
    # T-136 hand-off: re-check due so `implementing` can spawn THIS sweep
    # instead of waiting out a sweep interval -- the one branch worth
    # chaining, since it's the median-293s-wait case T-138 exists to close.
    refreshed = snap_mod.load(home, key)
    sweep.observed_seq[key] = refreshed.observed_seq
    sweep.phase[key] = refreshed.phase
    res = _due_check(home, key, refreshed, sweep.now, cfg)
    if res.due:
        sweep.due.append((key, res.reason))
    return True


def _question_text(home: Path, key: str, qid: str) -> str:
    for e in event_log.read(home, key):
        p = e.get("payload") or {}
        if e.get("type") == E.QUESTION_ASKED and p.get("qid") == qid:
            return p.get("text") or ""
    return ""


def _apply_allowlist_answer(cfg: Config, key: str, qids: list[str],
                            answers: dict[str, "_AnswerInfo"]) -> str:
    """Apply a human's `allow` / `allow: <glob>` answers (T-218): fold the
    inbox, add the entries via `ops.add_allowed_paths`, route back, then ack.
    A malformed glob (or an `allow` whose question lists no files) writes
    nothing and re-asks with a fresh qid. Returns the PhaseChanged reason."""
    from . import ops
    from . import repos as repos_mod
    ops.fold_inbox(cfg, key)
    to_phase, notes = Phase.VERIFYING, []
    refused: list[tuple[str, str]] = []
    for qid in qids:
        kind, glob = repos_mod.parse_allow_answer(answers[qid].text)
        paths = [glob] if kind == "glob" else repos_mod.question_files(
            _question_text(cfg.home, key, qid))
        problem = ("the question lists no files" if not paths else
                   next((f"{p!r}: {why}" for p in paths
                         if (why := repos_mod.glob_problem(p))), None))
        if problem:
            refused.append((qid, problem))
            continue
        ops.add_allowed_paths(cfg, key, qid, paths, actor="dispatcher")
        notes.append(", ".join(paths))
        if qid.startswith("scope-"):
            to_phase = Phase.IMPLEMENTING
    if refused:
        qid, problem = refused[0]
        n = sum(1 for e in event_log.read(cfg.home, key)
                if e.get("type") == E.QUESTION_ASKED
                and str((e.get("payload") or {}).get("qid", "")).startswith(f"{qid}-r")) + 1
        base = _question_text(cfg.home, key, qid)
        ops.ask(cfg, key, f"Refused, nothing was written to config.toml ({problem}). {base}",
                qid=f"{qid}-r{n}", actor="dispatcher")
        inbox.ack(cfg.home, key)
        return f"allowlist answer refused: {problem}"
    fresh = snap_mod.load(cfg.home, key)
    reason = f"allowlist extended: {'; '.join(notes)}"
    ops.set_phase(cfg, key, to_phase, reason=reason, actor="dispatcher",
                  expect=fresh.observed_seq)
    inbox.ack(cfg.home, key)
    return reason


def _route_allowlist_answer(sweep: _Sweep, key: str, snap, due_reason: str) -> bool:
    """T-218: a human's `allow` / `allow: <glob>` answer to an out-of-scope-paths
    question (`SCOPE_QID_PREFIXES`) extends `allowed_paths` in this sweep, with
    no agent session -- the dispatcher does the config write. Any other answer
    (a plain approval, a revert request) returns False and keeps today's
    spawn. Returns True once it has fully decided *key*'s outcome."""
    from . import repos as repos_mod
    cfg, home = sweep.cfg, sweep.home
    if snap.phase != Phase.AWAITING_HUMAN.value or due_reason not in ("inbox", "answered-pending"):
        return False
    answers = _fast_path_answer_source(home, key, snap)
    if not answers or set(snap.open_questions) - set(answers):
        return False
    qids = list(answers)
    if not all(q.startswith(SCOPE_QID_PREFIXES) for q in qids):
        return False
    if any(repos_mod.parse_allow_answer(answers[q].text) is None for q in qids):
        return False
    summary = "; ".join(answers[q].text for q in qids)
    if sweep.dry_run:
        decisions = sweep.decisions
        decisions[key] = {"outcome": "would_extend_allowlist",
                          "reason": f"would apply: {summary}", "qid": qids}
        sweep.due.append((key, due_reason))
        return True
    try:
        reason = _apply_allowlist_answer(cfg, key, qids, answers)
    except Exception as e:  # noqa: BLE001 -- a lost race must not abort the sweep
        sweep.hook_errors[f"allowlist_answer:{key}"] = f"{type(e).__name__}: {e}"
        return False
    refreshed = snap_mod.load(home, key)
    sweep.observed_seq[key] = refreshed.observed_seq
    sweep.phase[key] = refreshed.phase
    decisions = sweep.decisions
    decisions[key] = {"outcome": "allowlist_answered", "reason": reason, "qid": qids}
    res = _due_check(home, key, refreshed, sweep.now, sweep.cfg)
    if res.due:
        sweep.due.append((key, res.reason))
    return True


def _classify_key(sweep: _Sweep, key: str, active: set[str]) -> None:
    """Decide whether *key* is due this sweep, recording its outcome. Due keys
    are appended to `sweep.due`; every other outcome is final for this sweep."""
    candidate = _fold_and_gate(sweep, key, active)
    if candidate is None:
        return
    snap, due_reason = candidate
    if _route_allowlist_answer(sweep, key, snap, due_reason):
        return
    if _route_answer_fast_path(sweep, key, snap, due_reason):
        return
    if _route_ready_fast_path(sweep, key, snap, due_reason):
        return
    decisions = sweep.decisions
    sweep.due.append((key, due_reason))
    decisions[key] = {"outcome": "due", "reason": due_reason}


def _gate_due(sweep: _Sweep, active: set[str], bindings_by_key: dict,
              repo_blockers_by_repo: dict, ledger: dict) -> tuple[list, list, list]:
    """Apply the per-key spawn gates in order -- spawn-rate floor, repo-blocked,
    concurrency slots. Returns (to_spawn, throttled, capacity_skipped). Gated
    keys stay in `report.due`, so the next sweep retries them."""
    cfg, now = sweep.cfg, sweep.now
    decisions = sweep.decisions

    # Spawn-rate floor: the ledger outlives a session that dies in <1s (whose
    # claim vanishes with it), so it bounds the per-key rate however often the
    # dispatcher itself fires. A human signal bypasses it, and so does a phase
    # hand-off (T-136): a session that moved the ticket on to its next phase
    # already made progress, so the floor is not the thing bounding it -- only
    # a same-phase respawn (the GA-8 runaway shape) is throttled.
    floor = spawn_floor(cfg)
    throttled: list[str] = []
    eligible: list[tuple[str, str]] = []
    for key, reason in sweep.due:
        if floor:
            entry = ledger.get(key)
            last = entry.get("last") if isinstance(entry, dict) else entry
            spawned_phase = entry.get("phase") if isinstance(entry, dict) else None
            hand_off = spawned_phase is not None and spawned_phase != sweep.phase.get(key)
            if (reason not in _UNTHROTTLED_REASONS and not hand_off
                    and isinstance(last, (int, float)) and now - last < floor):
                throttled.append(key)
                decisions[key]["outcome"] = "throttled"
                continue
        eligible.append((key, reason))

    # Repo-blocked: NOT bypassable by a human signal -- an answer is exactly
    # the moment you must not launch an agent into a half-merged tree.
    unblocked: list[tuple[str, str]] = []
    for key, reason in eligible:
        binding = bindings_by_key.get(key)
        if binding is not None and binding.name in repo_blockers_by_repo:
            decisions[key]["outcome"] = "repo_blocked"
            continue
        unblocked.append((key, reason))

    slots = max(0, cfg.max_concurrency - len(active))
    capacity_skipped = [k for k, _ in unblocked[slots:]]
    for key in capacity_skipped:
        decisions[key]["outcome"] = "capacity_skipped"
    return unblocked[:slots], throttled, capacity_skipped


def _repo_cap_reached(binding, counts: dict[str, int]) -> bool:
    """MR-5 `max_spawns_per_sweep`: has *binding*'s repo used its budget? The
    count is of ACTUAL launches (T-63), bumped by `_count_repo_spawn` only once
    a key clears every gate, so a key a later gate rejects never burns a slot."""
    cap = binding.max_spawns_per_sweep if binding is not None else None
    return cap is not None and counts.get(binding.name, 0) >= cap


def _count_repo_spawn(binding, counts: dict[str, int]) -> None:
    if binding is not None and binding.max_spawns_per_sweep is not None:
        counts[binding.name] = counts.get(binding.name, 0) + 1


def _preview_spawns(sweep: _Sweep, to_spawn: list, bindings_by_key: dict,
                    interlock_reason: str | None) -> list[str]:
    """dry_run's spawn phase: report what a real sweep would do, with no
    `_allow_spawn` (it can append Failed events), no spawn, no ledger write."""
    decisions = sweep.decisions
    per_repo: dict[str, int] = {}
    spawned: list[str] = []
    for key, _reason in to_spawn:
        binding = bindings_by_key.get(key)
        if _repo_cap_reached(binding, per_repo):
            decisions[key]["outcome"] = "repo_capped"
            continue
        if interlock_reason is not None:
            decisions[key]["outcome"] = "would_ask_backend_interlocked"
            continue
        spawned.append(key)
        decisions[key]["outcome"] = "would_spawn"
        _count_repo_spawn(binding, per_repo)
    return spawned


def _record_spawn(ledger: dict, key: str, now: float, weight, phase: str) -> None:
    """Append this spawn to *key*'s spawn-ledger entry, keeping only the
    health window's worth of recent entries. *phase* (T-136) is the folded
    phase this spawn is going out to spawn a reconciler INTO -- the floor
    exemption compares it against the folded phase at the NEXT due check to
    tell a hand-off from a same-phase respawn."""
    from . import health  # lazy: health -> dispatcher would cycle at import time
    prev = ledger.get(key)
    recent = list(prev.get("recent", [])) if isinstance(prev, dict) else []
    recent.append([now, weight])
    recent = [e for e in recent
              if (ts := _ledger_entry_ts(e)) is not None
              and now - ts <= health.WINDOW_SECONDS][-_LEDGER_RECENT_CAP:]
    ledger[key] = {"last": now, "recent": recent, "phase": phase}


def _admit_for_spawn(sweep: _Sweep, key: str, binding, active: set[str],
                     interlock_reason: str | None, memo: dict, *, runner_probe, runner_verdict):
    """The per-key gates between "a slot is free" and the no-progress attempts
    check, in order: burn cap, repo cap, backend interlock, credential, runner
    preflight. Records the outcome of whichever refuses. Returns
    ``(credential, runner, runner_model)`` when *key* may spawn, else None.
    *memo* holds this sweep's per-repo spawn counts and credential / runner
    probe caches."""
    from . import burn
    from . import ops

    cfg, decisions, hook_errors = sweep.cfg, sweep.decisions, sweep.hook_errors
    # RB-11: a burning key is dead-lettered before any other gate, so it
    # never spends a repo-cap slot or an attempts-ledger attempt.
    burn_reason = burn.should_park(cfg, key)
    if burn_reason:
        ops.fail(cfg, key, burn_reason, actor="dispatcher", dead_letter=True, kind="burn")
        sweep.reaped.append(key)
        decisions[key]["outcome"] = "burn_parked"
        return None
    if _repo_cap_reached(binding, memo["per_repo"]):
        decisions[key]["outcome"] = "repo_capped"
        return None
    if interlock_reason is not None:
        # A backend gap, not a per-key error: ask once, no attempts spend.
        _ask_park(cfg, key, interlock_reason, qid=f"backend-interlock-{key}",
                  actor="dispatcher", hook_errors=hook_errors,
                  decisions=decisions, outcome="backend_interlocked")
        return None
    cred = resolve_credential(binding, memo["credentials"])
    if not cred.ok:
        # GA-17: never spawn into a repo whose credential can't be resolved,
        # and never fall back to the ambient `gh` account.
        decisions[key]["outcome"] = "credential_unresolvable"
        ops.fail(cfg, key,
                 f"gh credential unresolvable for repo "
                 f"'{binding.name if binding is not None else 'default'}': {cred.error}",
                 actor="dispatcher")
        return None
    runner, runner_model = resolve_runner(cfg, key, sweep.phase.get(key, ""))
    # T-207: the interlock above reads the configured provider; this one reads
    # the runner that will actually spawn this phase.
    runner_reason = runner_interlock_reason(cfg, runner)
    if runner_reason is not None:
        _ask_park(cfg, key, runner_reason, qid=f"backend-interlock-{key}",
                  actor="dispatcher", hook_errors=hook_errors,
                  decisions=decisions, outcome="backend_interlocked")
        return None
    if runner != "claude" and not _runner_admits(
            sweep, key, runner, runner_model, active, memo["runners"],
            runner_probe=runner_probe, runner_verdict=runner_verdict):
        return None
    return cred, runner, runner_model


def _runner_admits(sweep: _Sweep, key: str, runner: str, runner_model: str | None,
                   active: set[str], state: dict, *, runner_probe, runner_verdict) -> bool:
    """Fail-closed preflight for a non-claude runner (the checks themselves live
    in `_runner_preflight`, shared with the post-QA hook). What an outcome
    MEANS is decided here: a config problem a human must fix is asked once
    (stable qid, parked in awaiting-human); a transient one (binary missing,
    daemon down, credentials unavailable, runner at capacity) skips this sweep
    with no event and no attempts-ledger spend, so an outage can't walk the board into `degraded`.
    Never falls back to spawning under claude."""
    cfg, decisions, hook_errors = sweep.cfg, sweep.decisions, sweep.hook_errors
    outcome, reason = _runner_preflight(
        cfg, runner, runner_model, active,
        runner_probe=runner_probe, runner_verdict=runner_verdict,
        state=state, home=sweep.home)
    if outcome == "unregistered":
        _ask_park(cfg, key, reason,
                  qid=f"unregistered-runner-{key}-{runner}", actor="dispatcher",
                  hook_errors=hook_errors, decisions=decisions,
                  outcome="runner_unregistered")
        return False
    if outcome == "disabled":
        _ask_park(cfg, key, reason,
                  qid=f"runner-disabled-{key}-{runner}", actor="dispatcher",
                  hook_errors=hook_errors, decisions=decisions,
                  outcome="runner_disabled")
        return False
    if outcome == "binary_missing":
        decisions[key]["outcome"] = "runner_binary_missing"
        sweep.runner_blockers[runner] = reason
        return False
    if outcome == "daemon_unreachable":
        decisions[key]["outcome"] = "runner_daemon_unreachable"
        sweep.runner_blockers[runner] = reason
        return False
    if outcome == "credential_unavailable":
        decisions[key]["outcome"] = "runner_credential_unavailable"
        sweep.runner_blockers[runner] = reason
        return False
    if outcome == "model_unavailable":
        _ask_park(cfg, key, reason,
                  qid=f"runner-model-{key}-{runner}-{runner_model}",
                  actor="dispatcher", hook_errors=hook_errors,
                  decisions=decisions, outcome="runner_model_unavailable")
        return False
    if outcome == "capped":
        # OC-4: capacity, not a broken ticket -- must never burn max_failures.
        decisions[key]["outcome"] = "runner_capped"
        return False
    return True


def spawn_tools(cfg: Config, phase: str, kind: str | None, binding,
                command: str) -> tuple[list[str], list[str]]:
    """``(disallowed_tools, allowed_tools)`` for a reconciler spawned into *phase*."""
    # RB-16: the explicit phase-verb deny is the enforcement half of the
    # narrowed grant -- an allowedTools omission alone is not enough.
    disallowed_tools = MERGE_DENYLIST + phase_denylist(phase, kind) + phase_verb_denylist(phase, kind)
    allowed_tools = (phase_verb_grant(phase, kind) + skill_grant(command)
                     + qa_skill_grant(phase, binding)
                     + resolved_allowed_tools(cfg, binding))
    return disallowed_tools, allowed_tools


def _spawn_due(sweep: _Sweep, sessions: SessionManager, to_spawn: list, active: set[str],
               bindings_by_key: dict, interlock_reason: str | None, ledger: dict,
               rotation_cursor: dict, *, runner_probe, runner_verdict) -> list[str]:
    """The real spawn phase: per key, `_admit_for_spawn`'s gates, then the
    no-progress attempts check, then the spawn itself. Persists the spawn ledger, attempts
    ledger and rotation cursor. Returns the spawned keys."""
    cfg, home, now = sweep.cfg, sweep.home, sweep.now
    decisions = sweep.decisions
    attempts_path = _spawn_attempts_path(home)
    attempts = store.read_json(attempts_path, {}) or {}
    attempts_changed = False
    rotation_changed = False
    # Per-sweep memos: repo spawn counts; one credential resolution per
    # (gh_account, token_env); one runner probe per runner name, plus
    # per-runner active counts bumped as this sweep spawns (`_runner_preflight`).
    memo: dict = {"per_repo": {}, "credentials": {}, "runners": {}}
    spawned: list[str] = []

    for key, _reason in to_spawn:
        binding = bindings_by_key.get(key)
        admitted = _admit_for_spawn(sweep, key, binding, active, interlock_reason, memo,
                                    runner_probe=runner_probe, runner_verdict=runner_verdict)
        if admitted is None:
            continue
        cred, runner, runner_model = admitted
        phase = sweep.phase.get(key, "")
        attempts_changed = True
        if not _allow_spawn(cfg, key, sweep.observed_seq.get(key, 0), attempts):
            sweep.reaped.append(key)
            decisions[key]["outcome"] = "attempts_exhausted"
            continue

        kind = snap_mod.load(cfg.home, key).kind
        command = resolve_reconcile_command(cfg, phase, kind)
        model, effort = _resolve_model_effort(cfg, key)
        disallowed_tools, allowed_tools = spawn_tools(cfg, phase, kind, binding, command)
        # RF-1: command and key go separately; each backend composes its own
        # invocation from them.
        sessions.spawn(key, command, _worker_cwd(cfg, key), model=model, effort=effort,
                       disallowed_tools=disallowed_tools, allowed_tools=allowed_tools,
                       env_overlay=cred.env, runner=runner, runner_model=runner_model)
        spawned.append(key)
        # T-122/T-138: a fast-pathed key keeps its more specific outcome.
        if decisions[key]["outcome"] not in (
                "would_route_answer", "answer_routed", "route_implementing"):
            decisions[key]["outcome"] = "spawned"
        _count_repo_spawn(binding, memo["per_repo"])
        # T-63: round-robin within a (repo, priority) group -- next sweep starts
        # just past the key that actually launched.
        repo_name = binding.name if binding is not None else "default"
        rotation_cursor.setdefault(repo_name, {})[str(spec_priority(home, key))] = key
        rotation_changed = True
        _record_spawn(ledger, key, now, spawn_weight(cfg, phase), phase)

    if spawned or attempts_changed:
        # Drop entries for keys that no longer exist, so neither ledger grows unbounded.
        known = set(list_keys(home))
        if spawned:
            store.write_json(_spawn_ledger_path(home),
                             {k: v for k, v in ledger.items() if k in known})
        if attempts_changed:
            store.write_json(attempts_path, {k: v for k, v in attempts.items() if k in known})
    if rotation_changed:
        store.write_json(_rotation_cursor_path(home), rotation_cursor)
    return spawned


def dispatch(cfg: Config, sessions: SessionManager, now: float, dry_run: bool = False, *,
             runner_probe: Callable[[str], dict] | None = None,
             runner_verdict: Callable[[str], Callable] | None = None,
             key_filter: Iterable[str] | None = None) -> DispatchReport:
    """One sweep. ``sessions`` decides whether spawns actually launch (use
    ``DryRunSessions`` to record-without-launch). Always idempotent and safe to
    run on a timer — minting and folding are no-ops when nothing changed.

    Phases, in order: validate ``key_filter`` → fleet-pause kill switch →
    missing-``tickets/`` refusal → side-effecting hooks (`_run_sweep_hooks`) →
    classify every candidate key (`_classify_key`) → order the due set →
    sweep-level brakes (rate limit, runaway, spend ceiling) → per-key gates
    (`_gate_due`) → spawn (`_spawn_due`, or `_preview_spawns` under dry_run) →
    heartbeat + decision ledger.

    ``runner_probe`` (OC-2) overrides ``_default_runner_probe`` for the
    non-claude runner preflight -- tests inject a fake to assert every
    transient/permanent branch without a real binary or ollama daemon; real
    callers never pass it.

    ``runner_verdict`` (PI-3) overrides ``_make_default_runner_verdict(cfg)``
    for the permanent model-verdict branch -- given a runner name, it returns
    the ``(models, daemon_reason, runner_model) -> (verdict, reason)``
    function to judge that runner's catalogue with. Real callers never pass it.

    ``key_filter`` (MTO-4) restricts the candidate set to exactly these keys,
    resolved before due-checking so everything downstream -- due-checking,
    throttling, claims, the spawn ledger -- behaves normally but only ever
    considers them. An unknown key raises ``MaestroError``. Minting is skipped
    entirely. A throttled target idles rather than a different key being
    substituted, since there is no other candidate.

    ``dry_run`` (GA-4) makes the sweep strictly read-only: no ``TicketCreated``
    (``would_mint`` reports what would be minted), no hooks, no watchdog reap,
    no spawn-ledger or spawn-attempts write (so it can never trip
    ``max_spawn_attempts`` or throttle the next real sweep). It is an explicit
    flag, NEVER inferred from the ``SessionManager`` type: a direct
    ``dispatch(cfg, DryRunSessions(), now=...)`` call (most of the test suite)
    is a full real sweep in which only ``sessions.spawn()`` is a no-op. Only the
    snapshot refold and ``derived/*`` dashboards (heartbeat, decision ledger)
    are written either way -- both regenerable, never the source of truth.
    """
    home = cfg.home
    filter_keys = _check_key_filter(home, key_filter)

    if fleet.pause_state(home, now) is not None:
        # The kill switch, ahead of EVERYTHING -- not even a human signal slips
        # past it. The heartbeat is the one side effect, so a paused board
        # never reads as a dead dispatcher.
        _write_heartbeat(home, now, 0, 0, paused=True)
        return DispatchReport(
            minted=[], due=[], claimed=[], spawned=[], capacity_skipped=[],
            active_sessions=0, paused=True,
        )
    if filter_keys is None:
        refused = _refuse_if_tickets_dir_missing(home, now)
        if refused is not None:
            return refused

    from . import health  # lazy: health -> dispatcher would cycle at import time
    from . import repos as repos_mod  # lazy: repos imports us at module load time

    sweep = _Sweep(cfg=cfg, now=now, dry_run=dry_run)
    hooks = _run_sweep_hooks(sweep, sessions, filter_keys,
                             runner_probe=runner_probe, runner_verdict=runner_verdict)
    spawned: list[str] = []
    throttled: list[str] = []
    capacity_skipped: list[str] = []

    # T-52: hold the spawn-region lock from the active-read through the last
    # claim commit -- see _spawn_lock_target's docstring.
    with store.file_lock(_spawn_lock_target(home)):
        active = _active_agent_keys(sessions, home)

        # MTO-4: the candidate set, restricted to `filter_keys` when given -- every
        # downstream step (due-check, throttle, claims, spawn ledger) only ever
        # sees these keys, so an unrestricted key's due-ness never even gets
        # computed, let alone spawned.
        candidates = sorted(filter_keys, key=split_key) if filter_keys is not None else list_keys(home)
        for key in candidates:
            _classify_key(sweep, key, active)

        # MTO-7: consider due keys by (priority, key); T-63 then rotates the
        # tiebreak within each (repo, priority) group. Both only reorder --
        # neither can punch through any gate below.
        sweep.due.sort(key=lambda kr: (spec_priority(home, kr[0]), split_key(kr[0])))
        bindings_by_key = {key: repos_mod.resolve(cfg, home, key) for key, _ in sweep.due}
        rotation_cursor = store.read_json(_rotation_cursor_path(home), {})
        if not isinstance(rotation_cursor, dict):
            rotation_cursor = {}
        sweep.due = _apply_rotation(home, sweep.due, bindings_by_key, rotation_cursor)

        # Per-repo preflight, only for repos this sweep's due keys reference.
        preflight = repo_preflight_all(cfg, home, [k for k, _ in sweep.due])
        repo_blockers_by_repo = preflight["blockers_by_repo"]
        repo_blockers = preflight["blockers"]

        # Sweep-level brakes: any one of them means nothing spawns this sweep.
        # The rate-limit pause sits above the human-signal bypass (an answer
        # can't punch through a 429). The runaway brake never arms under
        # dry_run; the spend ceiling is a pure read, so it applies either way.
        paused_until_ts = ratelimit.paused_until(home, now)
        runaway_armed = (None if paused_until_ts is not None or dry_run
                         else _maybe_trip_runaway_brake(cfg, home, now, health))
        spend_ceiling_reason = (None if paused_until_ts is not None or runaway_armed is not None
                                else spend.over_ceiling(cfg, now))
        # RB-12: the detection-channel alarm, off exactly the signals that gated this sweep.
        if not dry_run:
            _run_hook("alarm", sweep.hook_errors, alarm.check, cfg, now, health,
                      runaway_reason=runaway_armed, spend_ceiling_reason=spend_ceiling_reason)
        if paused_until_ts is None and runaway_armed is None and spend_ceiling_reason is None:
            ledger = store.read_json(_spawn_ledger_path(home), {}) or {}
            to_spawn, throttled, capacity_skipped = _gate_due(
                sweep, active, bindings_by_key, repo_blockers_by_repo, ledger)
            # T-34/RF-5: config-only and read before the dry_run split, so the
            # preview reports the same refusal a real sweep would act on.
            interlock_reason = backend_interlock_reason(cfg)
            if dry_run:
                spawned = _preview_spawns(sweep, to_spawn, bindings_by_key, interlock_reason)
            else:
                spawned = _spawn_due(sweep, sessions, to_spawn, active, bindings_by_key,
                                     interlock_reason, ledger, rotation_cursor,
                                     runner_probe=runner_probe, runner_verdict=runner_verdict)

    # Dashboards, written either way. Under dry_run the heartbeat's "spawned"
    # count (read by fleet-health as sessions actually launched) stays 0, and
    # no outcome is ever "spawned", so `maestro why` can't report a phantom.
    _write_heartbeat(home, now, 0 if dry_run else len(spawned), len(active),
                     len(throttled), len(sweep.due),
                     repo_blockers=repo_blockers, repo_blockers_by_repo=repo_blockers_by_repo,
                     # The runner preflight doesn't run under dry_run, so carry
                     # the last real sweep's blockers forward instead of blanking.
                     runner_blockers=None if dry_run else sweep.runner_blockers,
                     hook_errors=sweep.hook_errors,
                     blocked=None if dry_run else blocked_keys(sweep.decisions))
    _append_dispatch_ledger(home, {
        "ts": store.iso_now(), "epoch": now,
        "hook_errors": sweep.hook_errors, "decisions": sweep.decisions,
        # T-82: surface sync_worktrees' suppressed rebases every sweep.
        "drift_skipped": hooks.drift_skipped, "drift_skip_reasons": hooks.drift_skip_reasons,
    })
    return DispatchReport(
        minted=hooks.minted, due=sweep.due, claimed=sweep.claimed, spawned=spawned,
        capacity_skipped=capacity_skipped, active_sessions=len(active),
        scheduled_fired=hooks.scheduled_fired, throttled=throttled,
        pruned_logs=hooks.pruned_logs, pruned_bytes=hooks.pruned_bytes, errors=hooks.errors,
        paused_until=paused_until_ts, spend_ceiling_reason=spend_ceiling_reason,
        reaped=sweep.reaped,
        repo_blockers=repo_blockers, repo_blockers_by_repo=repo_blockers_by_repo,
        runner_blockers=sweep.runner_blockers,
        hook_errors=sweep.hook_errors,
        worktree_removal_errors=hooks.worktree_removal_errors,
        would_mint=hooks.would_mint,
        drift_skipped=hooks.drift_skipped, drift_skip_reasons=hooks.drift_skip_reasons,
    )


# T-22: progressive disclosure -- one reconcile skill per phase, instead of a
# single file every reconciler loaded in full regardless of what its phase
# needed. Phases whose reconciler step is dispatcher-owned or a no-op share
# the "passive" file; an unrecognized phase also lands there rather than on
# a nonexistent command.
_PHASE_COMMAND_SUFFIX = {
    Phase.TRIAGING: "triaging",
    Phase.AWAITING_HUMAN: "awaiting-human",
    Phase.READY: "ready",
    Phase.RESEARCHING: "researching",
    Phase.IMPLEMENTING: "implementing",
    Phase.QA: "qa",
    Phase.AWAITING_CI: "passive",
    Phase.IN_REVIEW: "passive",
    # RB-14: sleeping, dispatcher-owned (`sync_test_runs`) -- never actually
    # spawned, since `is_due` has no signal that wakes `verifying`, but listed
    # here anyway for the same documentation-completeness reason AWAITING_CI/
    # IN_REVIEW are: if it ever somehow WERE spawned, "passive" is the
    # correct, harmless fallback (a no-op reconcile), never a nonexistent
    # `/maestro-reconcile-verifying` command.
    Phase.VERIFYING: "passive",
    Phase.DEGRADED: "passive",
    Phase.TERMINATING: "passive",
}


def resolve_reconcile_command(cfg: Config, phase: str, kind: str | None = None) -> str:
    """The ``claude -p`` command to spawn for *phase* (T-22): resolved once,
    here, beside ``_resolve_model_effort``/``MERGE_DENYLIST`` -- the dispatcher
    already resolves per-key spawn state at this point, so per-phase command
    routing is the same shape, not a new mechanism. ``maestro env --key`` also
    surfaces this (see ``cli.cmd_env``) so ``make reconcile`` routes identically
    to a real dispatcher spawn instead of re-deriving the mapping in Make/bash.
    """
    try:
        suffix = _PHASE_COMMAND_SUFFIX[Phase(phase)]
    except (ValueError, KeyError):
        suffix = "passive"
    if kind == "review" and phase == Phase.QA.value:
        suffix = "review"  # T-251: a review ticket's round has its own skill
    return f"{cfg.reconcile_command}-{suffix}"


def _resolve_model_effort(cfg: Config, key: str) -> tuple[str, str | None]:
    """Resolve the model and effort for spawning *key*'s reconciler.

    Precedence: spec front-matter → kind default (research) → config defaults.
    Returns (model, effort) where effort may be None.
    """
    spec_file = store.spec_path(cfg.home, key)
    overrides: dict = {}
    if spec_file.exists():
        overrides = parse_spec_overrides(spec_file.read_text(encoding="utf-8"))

    kind = overrides.get("kind", "implementation")
    if kind == "research":
        default_model = cfg.research_model
        default_effort: str | None = cfg.research_effort
    else:
        default_model = cfg.reconcile_model
        default_effort = cfg.default_effort

    model = overrides.get("model", default_model)
    effort = overrides.get("effort") or default_effort
    return model, effort


# RF-2/OC-4/PI-8: the registered runners -- the seam RF-2 landed (spec
# `runner:`/`runner_model:` -> resolve_runner -> RoutingSessions) was proved
# byte-identical-by-default before a second backend was added, per RF-2's ticket
# Intent. OC-4 added the second backend (``sessions.OpencodeCliSessions``);
# PI-8 the third (``sessions.PiCliSessions``). Adding a FOURTH means adding it
# here AND wiring a delegate into every RoutingSessions construction site
# (cli.py) -- one is meaningless without the other (T-53's parity test,
# tests/test_runner_registry_parity.py, fails loudly if either is missed).
_REGISTERED_RUNNERS = frozenset({"claude", "opencode", "pi"})

# OC-4/PI-8: per-runner concurrency cap defaults, consulted by
# `_runner_concurrency_cap` below when `[runner.<name>]`'s `concurrency` key
# (cfg.provider_config) is unset. "claude" is never looked up here -- the
# fleet-wide `max_concurrency` already bounds it, and it never reaches the
# non-claude branch this cap gates. opencode defaults to 1 (spec Notes, QW-3):
# it wedges intermittently at `init` and every process shares one on-disk
# sqlite db (`~/.local/share/opencode/opencode.db` + WAL), so two concurrent
# opencode reconcilers is a measured risk until proven otherwise. pi ALSO
# defaults to 1 (PI-8 spec Notes) -- not a performance default, an account
# fair-use one: the likely provider's subscription is documented as scoped to
# 1-2 concurrent projects, with enforcement against exactly maestro's fan-out
# pattern -- raise either via config, never by editing the default.
_RUNNER_DEFAULT_CONCURRENCY = {"opencode": 1, "pi": 1}

# T-54/PI-8: per-runner eligible-phase defaults, consulted by
# `runner_eligible_phases` below when `[runner.<name>]`'s `phases` key
# (cfg.provider_config) is unset -- "implementing only" for a runner with NO
# entry here at all (see `runner_eligible_phases`'s own fallback), matching
# what `resolve_runner` hardcoded before T-54, so an existing home with no
# `[runner.<name>] phases` line spawns byte-identically to before. pi gets an
# EXPLICIT empty entry here -- deliberately narrower than that universal
# fallback: PI-8's spec Notes are explicit that admitting pi to `implementing`
# is a separate, reviewable config change made only after the guard has been
# proven in production, not something this ticket's own registration should
# grant for free via the generic default. Admitting any runner to a phase
# beyond its default is always a deliberate config edit
# (`[runner.<name>] phases = [...]`), never a code change.
_RUNNER_DEFAULT_PHASES = {"opencode": frozenset({Phase.IMPLEMENTING}), "pi": frozenset()}


def runner_eligible_phases(cfg: Config, runner: str) -> frozenset:
    """The set of `Phase`s *runner* may actually be spawned for (T-54).

    Sourced from `[runner.<name>].phases` (``cfg.provider_config["runner"]
    [name]["phases"]``, a list of phase-suffix strings, e.g. ``["implementing",
    "qa"]``) if set, else `_RUNNER_DEFAULT_PHASES.get(runner)` -- which itself
    falls back to ``{Phase.IMPLEMENTING}`` when *runner* has no default entry
    either, so "implementing only" is the universal default. Same fail-soft
    idiom as `resolve_reconcile_command`'s own `try/except ValueError` around
    `Phase(phase)`: an unparseable phase name in the config list is skipped,
    never raised -- a config typo here must never wedge the spawn loop, only
    narrow the eligible set by one entry. Never raises, never spawns a
    subprocess -- called from `resolve_runner`, which must stay a pure
    config + spec read (see its own docstring).
    """
    table = (cfg.provider_config.get("runner") or {}).get(runner) or {}
    raw = table.get("phases")
    if raw is None:
        return _RUNNER_DEFAULT_PHASES.get(runner, frozenset({Phase.IMPLEMENTING}))
    out = set()
    for name in raw if isinstance(raw, list) else []:
        try:
            out.add(Phase(name))
        except ValueError:
            continue
    return frozenset(out)


def _runner_concurrency_cap(cfg: Config, runner: str) -> int | None:
    """The per-runner concurrency cap (OC-4) for *runner* -- `[runner.<name>]`'s
    `concurrency` key (``cfg.provider_config["runner"][name]["concurrency"]``,
    validated at ``config.load`` against the fail-closed key allowlist there) if
    set, else ``_RUNNER_DEFAULT_CONCURRENCY.get(runner)`` (None = uncapped, e.g.
    every runner besides opencode until one is configured). Never raises -- a
    malformed value (not int-able) falls back to the default rather than wedging
    the spawn loop over a config typo `config.load` didn't already reject."""
    table = (cfg.provider_config.get("runner") or {}).get(runner) or {}
    raw = table.get("concurrency")
    if raw is not None:
        try:
            return int(raw)
        except (TypeError, ValueError):
            pass
    return _RUNNER_DEFAULT_CONCURRENCY.get(runner)


def resolve_runner(cfg: Config, key: str, phase: str) -> tuple[str, str | None]:
    """Resolve the runner (and its optional model override) for spawning *key*'s
    reconciler (RF-2), for *phase* (T-54).

    Requirement 1, enforced HERE and only here ("THE RULE MUST HAVE EXACTLY ONE
    DEFINITION", the same posture ``gates.runner_editable`` documents): the
    spec's `runner:` choice only
    ever takes effect for a phase admitted into that runner's own eligible-phase
    set (`runner_eligible_phases`, a `Phase`-keyed table sourced from
    `[runner.<name>].phases` config, same try/except-``ValueError`` shape as
    `resolve_reconcile_command`'s `_PHASE_COMMAND_SUFFIX` lookup) -- an
    unparseable *phase*, or a phase absent from that set, both fall back to
    ``("claude", None)`` regardless of what the spec says. By default that set
    is `implementing` only for every runner, so an existing home with no
    `[runner.<name>] phases` line resolves byte-identically to before this
    ticket; admitting a runner to `triaging`/`researching`/`qa` too is a
    deliberate config change, not a code edit.

    Precedence when the phase IS eligible: spec `runner:`/`runner_model:`
    front-matter -> the bound repo's ``[repos.<name>] runner``/``runner_model``
    -> board config (``cfg.runner``/``cfg.runner_model``). The repo binding
    already inherits the board value for an unset key, so each of the two
    falls through independently.

    Pure config + spec reads -- never spawns a subprocess (``maestro env --key``
    is a hot path every reconciler preamble calls; see
    ``tests/test_gh_credentials.py`` for the no-subprocess assertion this must
    keep passing) and never raises: a missing spec file, an empty spec, or a
    malformed `runner:` line all fall back to the config default rather than
    wedging spawn-arg construction. Returns the runner name VERBATIM, whatever
    it is -- validating it's actually registered (``_REGISTERED_RUNNERS``) and
    failing closed on an unregistered name is the caller's job (``dispatch``),
    not this function's, so this stays a pure read with no side effects.
    """
    try:
        phase_enum = Phase(phase)
    except ValueError:
        return "claude", None

    spec_file = store.spec_path(cfg.home, key)
    overrides: dict = {}
    if spec_file.exists():
        overrides = parse_spec_overrides(spec_file.read_text(encoding="utf-8"))

    from . import repos as repos_mod  # lazy: repos imports us at module load time

    binding = repos_mod.resolve(cfg, cfg.home, key)
    runner = overrides.get("runner") or binding.runner
    runner_model = overrides.get("runner_model") or binding.runner_model
    if phase_enum not in runner_eligible_phases(cfg, runner):
        return "claude", None
    return runner, runner_model


def _default_runner_probe(runner: str, cfg: Config | None = None) -> dict:
    """OC-2's real preflight probe for a non-``claude`` *runner*: is its own CLI
    binary on ``PATH`` (``shutil.which`` -- covers "missing" and "unexecutable"
    in one check, since ``which`` already applies ``os.X_OK``), and, separately,
    is the local ollama daemon reachable with its model catalogue
    (``providers.ollama.fetch_models``, used below to verify a specific
    ``runner_model`` is installed and tool-capable). Never raises -- like
    ``fetch_models`` itself and ``resolve_credential`` beside it, a down binary
    or daemon must never wedge the spawn loop, only gate the one key that needs
    it. Never called for ``runner == "claude"`` (see the spawn loop below), and
    the caller -- never this function -- is what caches one call per sweep per
    runner name instead of once per key.
    """
    from .providers import ollama as ollama_mod

    models, daemon_reason = ollama_mod.fetch_models()
    binary_ok = (resolve_binary(cfg, runner) is not None if cfg is not None
                 else shutil.which(runner) is not None)
    return {"binary_ok": binary_ok,
            "models": models, "daemon_reason": daemon_reason}

def resolve_binary(cfg: Config, name: str) -> str | None:
    """Absolute path to the executable *name*, or None if it cannot be found.

    Checks `[runner.<name>] bin` first, then falls back to a PATH lookup --
    against a PATH already extended by every configured runner dir, so a
    daemon whose plist PATH predates the runner still resolves it.

    Keyed on the BINARY name, never on the runner whose spawn is being gated,
    so a probe can look up a helper binary distinct from the runner it gates
    without the lookup silently changing meaning. A configured `bin` is checked for executability here (the
    config layer validates only shape, on purpose -- see
    `config._validate_runner_bin`), so a path that is set but wrong reports
    missing instead of passing preflight and dying at Popen.
    """
    configured = config_mod.runner_bin(cfg, name)
    if configured:
        return configured if os.access(configured, os.X_OK) else None
    return shutil.which(name, path=config_mod.runner_path(cfg))


def _make_default_runner_probe(cfg: Config) -> Callable[[str], dict]:
    """The default ``runner -> probe dict`` function `_runner_preflight` uses
    when no ``runner_probe`` is injected (tests inject one-arg fakes of the
    same shape). pi has a dedicated probe; every other non-claude runner
    (today: opencode, which serves its models through ollama) uses
    `_default_runner_probe`.
    """
    def _pi_probe() -> dict:
        # T-57 (PI-5): run under maestro's own PI_CODING_AGENT_DIR (PI-4)
        # so this never depends on -- or pollutes -- a developer's real
        # `~/.pi`; `providers.pi.fetch_models` itself sets pi's offline
        # flag. `models is None` (fetch_models' failure AND zero-models
        # shape, see its own docstring) is exactly the generic
        # `probed.get("models") is None` branch in `_runner_preflight`, so a
        # credential-less/unreachable pi is TRANSIENT with no special-casing.
        from .providers import pi as pi_mod
        agent_dir, path = store.pi_agent_dir(cfg.home), config_mod.runner_path(cfg)
        models, reason = pi_mod.fetch_models(agent_dir, path=path)
        credential_reason = (pi_mod.check_api_keys(agent_dir, path=path)
                             if models is not None else None)
        return {"binary_ok": resolve_binary(cfg, "pi") is not None,
                "models": models, "daemon_reason": reason,
                "credential_reason": credential_reason}

    def _probe(runner: str) -> dict:
        if runner == "pi":
            return _pi_probe()
        return _default_runner_probe(runner, cfg)

    return _probe


def _make_default_runner_verdict(cfg: Config) -> Callable[[str], Callable]:
    """The default resolver for the permanent model-verdict branch: given a
    runner name, returns the ``(models, daemon_reason, runner_model) ->
    (verdict, reason)`` function that judges whether that runner's catalogue
    has ``runner_model`` installed and tool-capable. pi judges its own
    catalogue; every other non-claude runner (opencode) is judged against
    ollama's. Injected one-arg fakes (``lambda runner: fake_verdict_fn``)
    share this call shape.
    """
    def _resolve(runner: str) -> Callable:
        if runner == "pi":
            from .providers import pi as pi_mod
            return pi_mod.verdict_for_model
        from .providers import ollama as ollama_mod
        return ollama_mod.verdict_for_model

    return _resolve


def _runner_preflight(cfg: Config, runner: str, runner_model: str | None, active: Iterable[str],
                       *, runner_probe: Callable[[str], dict] | None,
                       runner_verdict: Callable[[str], Callable] | None,
                       state: dict, home: Path) -> tuple[str, str | None]:
    """OC-2/OC-3/OC-4/PI-3's non-claude runner preflight (registered? enabled?
    binary on PATH? daemon reachable? model tool-capable? under its
    concurrency cap?), extracted here (T-117) into the ONE shared definition
    both the main reconciler spawn loop below AND `sync_post_qa_skill`/
    `trigger_post_qa_skill` consult -- "the rule must have exactly one
    definition", the same posture `resolve_runner`'s own docstring states for
    the runner-CHOICE rule; this is that choice's preflight. Never called for
    ``runner == "claude"`` -- every caller already knows the resolved runner
    isn't claude before reaching here.

    Returns ``(outcome, reason)``, *outcome* one of "ok", "unregistered",
    "disabled", "binary_missing", "daemon_unreachable", "credential_unavailable",
    "model_unavailable" or "capped", and *reason* a human-readable sentence for
    every non-"ok" outcome (``None`` for "ok"). Deliberately returns a GENERIC classification, never a `key`-
    specific qid or an `ops.ask` call -- what a given outcome MEANS (park the
    ticket in awaiting-human? silently retry next sweep?) is the CALLER's
    decision, and the two callers disagree on purpose: the main loop asks
    (parks) for "unregistered"/"disabled"/"model_unavailable", while
    `sync_post_qa_skill` never moves a ticket's phase for ANY outcome (see its
    own docstring) -- so this classifier can't bake that decision in.

    *state* is a per-CALL-SITE-SCOPE mutable cache dict (keys
    ``"probe_cache"``, ``"active_counts"``, ``"claims_by_key"``) -- the exact
    memoization shape ("probe once per sweep per runner name, never once per
    key") the main loop already built inline before this ticket existed. Each
    caller owns and passes its OWN fresh `state` dict -- nothing here is
    shared BETWEEN the main loop's whole sweep and a single
    `sync_post_qa_skill`/`trigger_post_qa_skill` call, so a pi ticket handled
    by one never steals the other's cached probe or counts against the other's
    view of the concurrency cap seed (both still converge on the same real
    `claims.all_claims(home)` truth, just read independently).

    *active* is the caller's already-fetched set of active keys, consulted
    only by the concurrency-cap branch's claim-scan seed.
    """
    if runner not in _REGISTERED_RUNNERS:
        return ("unregistered",
                f"spec names runner {runner!r}, which has no registered SessionManager "
                f"(registered: {sorted(_REGISTERED_RUNNERS)}) -- fix the spec's `runner:` "
                "line or register the runner")
    if runner not in cfg.runner_enabled:
        return ("disabled",
                f"runner {runner!r} is not enabled on this board "
                f"(runner_enabled={sorted(cfg.runner_enabled)}) -- flip the board config's "
                "`runner_enabled` or fix the spec's `runner:` line")
    probe_cache = state.setdefault("probe_cache", {})
    probe_fn = runner_probe or _make_default_runner_probe(cfg)
    if runner not in probe_cache:
        probe_cache[runner] = probe_fn(runner)
    probed = probe_cache[runner]
    if not probed.get("binary_ok"):
        return "binary_missing", f"{runner!r} binary not found on PATH"
    if probed.get("models") is None:
        return ("daemon_unreachable",
                f"{runner!r} daemon unreachable: {probed.get('daemon_reason')}")
    if probed.get("credential_reason"):
        return ("credential_unavailable",
                f"{runner!r} credentials unavailable: {probed['credential_reason']}")
    if not runner_model:
        verdict, vreason = "missing", "no runner_model configured"
    else:
        verdict_resolver = runner_verdict or _make_default_runner_verdict(cfg)
        verdict_fn = verdict_resolver(runner)
        verdict, vreason = verdict_fn(probed["models"], probed.get("daemon_reason"), runner_model)
    if verdict != "ok":
        return ("model_unavailable",
                f"runner {runner!r} model {runner_model!r} unavailable: {vreason} -- fix "
                "the spec's `runner_model:` line or install/pull the model")
    cap = _runner_concurrency_cap(cfg, runner)
    if cap is not None:
        active_counts = state.setdefault("active_counts", {})
        if runner not in active_counts:
            if state.get("claims_by_key") is None:
                state["claims_by_key"] = claims.all_claims(home)
            claims_by_key = state["claims_by_key"]
            active_counts[runner] = sum(
                1 for k in active
                if (claims_by_key.get(k) or {}).get("runner", "claude") == runner)
        if active_counts[runner] >= cap:
            return "capped", f"runner {runner!r} at its concurrency cap ({cap})"
        active_counts[runner] += 1
    return "ok", None


def _worker_cwd(cfg: Config, key: str) -> Path:
    """Where the reconciler runs. Prefer the ticket's own worktree. Before one
    exists (e.g. the first triage step, or ``implementing`` if its worktree was
    removed): ``mode == "local"`` bindings (AD-6 -- a plain, non-git target
    directory, the deliberate write-in-place case) still land in
    ``binding.path`` unchanged. A ``git``-mode binding never does (QW-7) --
    on a single-repo board ``binding.path`` IS the human's own shared checkout,
    and every pre-worktree phase grants ``Write``/``Edit`` with
    ``--permission-mode acceptEdits``, so a relative edit would land there
    instead of in ticket-owned state. Use a per-key scratch dir instead,
    seeded with the repo's ``.claude/commands`` so the phase's slash command
    still resolves. Only if no repo is configured at all (no path to seed
    from) do we land in ``home`` (which has no ``.claude/commands`` either --
    the reconciler would no-op there, same as before this ticket)."""
    wt = store.worktree_path(cfg.home, key)
    if wt.exists():
        return wt
    from . import repos as repos_mod  # lazy: repos imports us at module load time

    binding = repos_mod.resolve(cfg, cfg.home, key)
    if binding.mode == "local":
        if binding.path:
            return Path(binding.path)
        return cfg.home
    if binding.path and Path(binding.path).exists():
        return _ensure_scratch_dir(cfg.home, key, Path(binding.path))
    return cfg.home


def _ensure_scratch_dir(home: Path, key: str, repo_path: Path) -> Path:
    """Idempotently create/refresh the per-key scratch cwd ``_worker_cwd`` uses
    for a ``git``-mode ticket before its worktree exists (QW-7): a plain,
    non-git directory under ``home/scratch/<key>/`` -- never *repo_path*
    itself -- with a symlink to *repo_path*'s ``.claude/commands`` (only that
    dir, not the whole repo; cwd-based command resolution is already proven by
    the fallback this replaces, and ``--add-dir``'s effect on slash-command
    discovery from a different cwd is unverified in this codebase, so it isn't
    load-bearing here) so the phase's ``/maestro-reconcile-<phase>`` command
    still resolves. Safe to call every sweep: re-links only if the target repo
    path changed, never touches an unexpected real file/dir at that path."""
    scratch = store.scratch_path(home, key)
    scratch.mkdir(parents=True, exist_ok=True)
    commands_src = repo_path / ".claude" / "commands"
    if not commands_src.exists():
        return scratch
    commands_link = scratch / ".claude" / "commands"
    commands_link.parent.mkdir(parents=True, exist_ok=True)
    if commands_link.is_symlink():
        if commands_link.resolve() != commands_src.resolve():
            commands_link.unlink()
            commands_link.symlink_to(commands_src)
    elif not commands_link.exists():
        commands_link.symlink_to(commands_src)
    # else: a real file/dir already sits there -- never clobber it.
    return scratch


# The decision outcomes that append NOTHING anywhere -- no event, no
# attempts-ledger spend, no ask-park -- AND mean the dispatcher wanted to act
# on a due ticket and couldn't. You cannot detect a non-event by reading a log
# of events, which is why a board can sit frozen while every surface a human
# looks at reports healthy.
#
# Deliberately excluded, though they are equally event-free:
#   not_due          -- the overwhelmingly common, entirely healthy case.
#   claimed          -- a live reconciler already holds the key. Working.
#   throttled        -- min_spawn_interval doing its job.
#   capacity_skipped / runner_capped -- a concurrency cap self-resolves on the
#                       next sweep; surfacing it as "blocked" would train a
#                       human to ignore the section.
#   would_spawn      -- a dry-run artifact, never a real sweep's verdict.
# The permanent runner outcomes (unregistered/disabled/model_unavailable) are
# absent for the opposite reason: they `_ask_park` the ticket, so they already
# appear under NEEDS-YOU's own `## Questions` and would double-report here.
_SILENT_SKIP_OUTCOMES = frozenset({
    "runner_binary_missing", "runner_daemon_unreachable", "repo_blocked",
    # T-138: the ready fast-path's own "blocked-dep" verdict -- same healthy,
    # self-resolving wait as the plain `not_due`/"blocked-dep" case above,
    # just reached via a consumed inbox/spec-changed wake instead.
    "route_blocked_dep",
})


def blocked_keys(decisions: dict) -> dict[str, str]:
    """`{key: outcome}` for every ticket this sweep silently could not act on."""
    return {key: d["outcome"] for key, d in sorted(decisions.items())
            if isinstance(d, dict) and d.get("outcome") in _SILENT_SKIP_OUTCOMES}


def _write_heartbeat(home: Path, now: float, spawned: int, active: int,
                     throttled: int = 0, due: int = 0, *, paused: bool = False,
                     repo_blockers: list[str] | None = None,
                     repo_blockers_by_repo: dict | None = None,
                     runner_blockers: dict | None = None,
                     hook_errors: dict | None = None,
                     blocked: dict | None = None) -> None:
    """Write the last-sweep verdict.

    `runner_blockers`, `hook_errors` and `blocked` are passed as None by the
    callers that genuinely did not compute them -- the fleet-pause kill switch,
    RB-17's board_refused guard, and any `--dry-run` sweep (which skips the
    runner preflight entirely, by design: `dispatch` promises to touch nothing
    outside the home, and the preflight shells out). For those, the previous
    value is CARRIED FORWARD rather than overwritten with an empty one.

    Without that, `make dry` -- or one sweep of a paused board -- would erase a
    blocker the last real sweep correctly recorded, which is precisely the
    class of bug this field exists to end. Carrying forward is also honest
    about what the heartbeat is: the last verdict, not live truth
    (`health.check_repo_preflight`'s docstring and
    tests/test_repo_preflight.py say so explicitly), and the `ts`/`epoch`
    beside it is what dates it.
    """
    previous = store.read_json(store.heartbeat_path(home), {}) if (
        runner_blockers is None or hook_errors is None or blocked is None) else {}
    store.write_json(store.heartbeat_path(home),
                     {"ts": store.iso_now(), "epoch": now,
                      "spawned": spawned, "active": active,
                      "throttled": throttled, "due": due, "paused": paused,
                      "repo_blockers": repo_blockers or [],
                      "repo_blockers_by_repo": repo_blockers_by_repo or {},
                      "runner_blockers": (previous.get("runner_blockers", {})
                                          if runner_blockers is None else runner_blockers),
                      "hook_errors": (previous.get("hook_errors", {})
                                      if hook_errors is None else hook_errors),
                      "blocked": (previous.get("blocked", {})
                                  if blocked is None else blocked)})
