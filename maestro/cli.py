"""The ``maestro`` command — the single interface for humans and agents.

Humans use a tiny verb set (create / ans / cmd / status / show). Agents inside a
reconcile session use the state verbs (snapshot / fold-inbox / set-phase / ask /
fail / requeue / finalize) — every one correct-by-construction. The dispatcher
(launchd) calls ``dispatch``.
"""
from __future__ import annotations

import argparse
import json
import sys
import time
from datetime import datetime
from datetime import timezone
from pathlib import Path

from . import backup
from . import claims
from . import context as context_mod
from . import credentials
from . import decision_labels
from . import dispatcher as disp
from . import episode
from . import event_log
from . import events
from . import fleet
from . import health
from . import human_actions
from . import implementing_brief
from . import inbox
from . import ops
from . import outcomes
from . import pr_flow
from . import projection
from . import ratelimit
from . import replay
from . import repos as repos_mod
from . import review as review_mod
from . import schedule
from . import skills_install
from . import slack_watcher
from . import snapshot as snap_mod
from . import steplog
from . import store
from .config import DEFAULT_CONFIG_TOML
from .config import Config
from .config import config_path
from .config import load
from .config import runner_path
from .providers import ollama as ollama_mod
from .providers import pi as pi_mod
from .sessions import DryRunSessions
from .sessions import build_routing_sessions
from .sessions import list_pruned
from .sessions import list_sessions
from .statemachine import Phase

HOME_DIRS = ["events", "inbox", "tickets", "worktrees",
             "derived/snapshots", "derived/cursors", "derived/claims", "derived/context",
             "derived/locate", "agent-logs"]


def _cfg(args) -> Config:
    return load(getattr(args, "home", None))


def _print(obj) -> None:
    print(json.dumps(obj, indent=2, default=str) if not isinstance(obj, str) else obj)


# Verbs a spawned reconciler may invoke via the maestro CLI, rendered into
# `Bash(maestro <verb>:*)` rules by `sessions._reconciler_tool_grants`.
#
# MTO-5: sourced from `dispatcher.AGENT_TOOL_VERBS`, not defined locally here
# -- so `health.check_reconciler_permissions` can read the exact same tuple
# without an import cycle (health.py -> cli.py would cycle back through
# cli.py's own `from . import health`; `dispatcher` has neither problem,
# cli.py already imports it). Re-exported under this name for backward-compat
# imports (`tests/test_web_tools.py` imports `_AGENT_TOOL_VERBS` from here).
# Kept as an explicit constant rather than derived from build_parser()'s
# "[agent]" help tags at runtime -- reading argparse's per-choice help strings
# means reaching into a private API (`_SubParsersAction._choices_actions`),
# fine for a test's drift guard but too fragile to depend on in production
# code. See tests/test_web_tools.py::test_agent_grant_matches_cli_agent_tags,
# which walks build_parser() with that private API and fails if this list and
# the "[agent]"-tagged verbs there ever drift apart.
_AGENT_TOOL_VERBS = disp.AGENT_TOOL_VERBS


def _nudge(cfg: Config) -> disp.DispatchReport:
    """In-process dispatch sweep after a human-input verb (ans/cmd/create).

    Spawns are detached Popen so this returns quickly. This call can race a
    concurrent launchd-timer sweep -- disp.dispatch() serialises the two via
    its own spawn-region lock (T-52, see dispatcher._spawn_lock_target), so
    whichever one loses the race simply blocks until the other has committed
    its spawns, then reads them in its own ``active`` set. The per-key claim
    file is what lets that read recognize an already-live reconciler; the lock
    is what makes the read-then-spawn decision itself safe to race at all.
    Returns the report so callers can react (e.g. a paused-fleet notice); every
    call site inherits that notice for free since the print lives here.

    QW-5 (T-27): this always passes ``model=cfg.reconcile_model``, unlike
    ``cmd_dispatch`` below which lets ``--model`` override it -- not a bug,
    just no analogous flag exists here: ans/cmd/create (this function's only
    callers) have no ``--model`` argument of their own to plumb through, and
    adding one would collide with ``create``'s own (differently-scoped)
    ``--model`` flag and be scope creep beyond this ticket's one-line fix.
    Every other keyword this constructor call passes matches
    ``cmd_dispatch``'s construction 1:1 -- see
    ``test_nudge_and_dispatch_construct_session_manager_with_same_kwargs``,
    which fails loudly if a future param is added to one site and not the
    other.
    """
    # Every registered backend is wired by the one factory (RF-2/OC-4/PI-8).
    sessions = build_routing_sessions(cfg)
    report = disp.dispatch(cfg, sessions, now=store.now_epoch())
    if report.repo_blockers:
        if cfg.repos:
            # Named [repos.*] tables configured -- attribute each warning to its
            # own repo (a bound repo's tickets are the only ones actually gated).
            for name, blockers in report.repo_blockers_by_repo.items():
                print(f"warning: repo '{name}' is blocked ({'; '.join(blockers)}) "
                      "— no reconciler spawned for its tickets", file=sys.stderr)
        else:
            # Back-compat: a single-repo board (no [repos.*] tables) keeps the
            # exact pre-MR-5 message, unattributed.
            print(f"warning: repo_path is blocked ({'; '.join(report.repo_blockers)}) "
                  "— no reconciler spawned", file=sys.stderr)
    if report.paused:
        print("fleet is paused — queued, will run on resume")
    return report


# --- lifecycle / human verbs -------------------------------------------------
def cmd_init(args) -> int:
    cfg = _cfg(args)
    for d in HOME_DIRS:
        (cfg.home / d).mkdir(parents=True, exist_ok=True)
    cp = config_path(cfg.home)
    if not cp.exists():
        store.atomic_write(cp, DEFAULT_CONFIG_TOML)
    _print(f"initialized maestro home at {cfg.home}")
    return 0


_SEED_SPEC_TEMPLATE = """\
# {title}

<!-- HUMAN-OWNED. Edit freely, anytime. Agents read this; they never rewrite it. -->

priority: {priority}
dependsOn: []

## Intent
{intent}

## Acceptance criteria
- [ ] \
"""


def _prompt(prompt_text: str, default: str = "") -> str:
    """Prompt user with optional default; return stripped input or default on empty."""
    display = f"{prompt_text} [{default}]: " if default else f"{prompt_text}: "
    raw = input(display).strip()
    return raw if raw else default


def _warn_missing_acs(spec_text: str) -> None:
    """T-80: WARN-only, never gates creation -- seeding-then-filling is a
    legitimate flow (a freshly-seeded spec's own dangling ``- [ ] `` parses to
    zero ACs every time, until the human fills it in). Same "zero ACs"
    definition every other T-80 gate shares (`snapshot.has_acs`): a bare
    ``- `` bullet and a checkbox with empty/whitespace-only text both count."""
    if not snap_mod.has_acs(spec_text):
        print("warning: spec has no acceptance criteria yet -- fill in "
              "'## Acceptance criteria' with '- [ ] ...' items before this "
              "ticket reaches implementing", file=sys.stderr)


def _editor_intent(title: str, priority: int) -> str | None:
    """Open $EDITOR with a pre-filled seed spec; return intent text on save."""
    import os
    import tempfile
    editor = os.environ.get("EDITOR", "").strip()
    if not editor:
        return None
    seed = _SEED_SPEC_TEMPLATE.format(title=title, priority=priority, intent="")
    with tempfile.NamedTemporaryFile(suffix=".md", mode="w", delete=False) as f:
        f.write(seed)
        tmp = f.name
    os.system(f"{editor} {tmp}")
    with open(tmp) as f:
        content = f.read()
    os.unlink(tmp)
    # T-80: warn on what the human actually left in the editor buffer's own AC
    # section -- the ONE place `create` has direct visibility into it; the
    # `intent_lines` extraction below discards everything else in `content`.
    _warn_missing_acs(content)
    intent_lines = []
    in_intent = False
    for line in content.splitlines():
        if line.strip() == "## Intent":
            in_intent = True
            continue
        if in_intent:
            if line.startswith("## "):
                break
            intent_lines.append(line)
    return "\n".join(intent_lines).strip() or None


def _stdin_intent() -> str | None:
    """Fallback: read multi-line intent from stdin (end with a blank line)."""
    print("Intent (blank line to finish):")
    lines = []
    while True:
        try:
            line = input()
        except EOFError:
            break
        if line == "":
            break
        lines.append(line)
    return "\n".join(lines).strip() or None


def _warn_runner_model(home, runner, runner_model, *, cfg=None) -> None:
    """UX-1: WARN-only, never gates creation -- prints when a non-claude
    `runner_model` is absent from its runner's catalogue / not tool-capable,
    or that runner's own daemon/binary is unreachable. Mirrors the exact
    verdict `health.check_ollama_models`/`health.check_pi_models` computes
    board-wide, just run here so the human sees it immediately at
    `create`/`runner` time instead of waiting for the next `maestro doctor`.
    A model released after this code was written must still be accepted with
    no code change -- this only ever prints to stderr, it never changes the
    caller's exit code.

    T-61: sourced from the runner's OWN provider module -- opencode from
    `providers/ollama.py`, pi from `providers/pi.py` (needs *home* to resolve
    `store.pi_agent_dir`) -- never ollama's for a pi `runner_model`."""
    if not runner or runner == "claude" or not runner_model:
        return
    if runner == "pi":
        models, reason = pi_mod.fetch_models(
            store.pi_agent_dir(home),
            path=runner_path(cfg) if cfg is not None else None)
        verdict, vreason = pi_mod.verdict_for_model(models, reason, runner_model)
        source = "pi"
        suggestions = pi_mod.model_names(models) if models else []
    else:
        models, reason = ollama_mod.fetch_models()
        verdict, vreason = ollama_mod.verdict_for_model(models, reason, runner_model)
        source = "ollama daemon"
        suggestions = ollama_mod.model_names(models, tool_capable_only=True) if models else []
    if verdict == "unreachable":
        print(f"warning: {source} unreachable ({vreason}) -- "
              "runner_model not validated", file=sys.stderr)
    elif verdict == "missing":
        print(f"warning: {vreason}; available models: {suggestions or '(none)'}",
              file=sys.stderr)


def cmd_create(args) -> int:
    cfg = _cfg(args)
    # T-99 AC6: a missing/uninitialized home used to silently materialize a
    # partial one (`inbox.append_new`'s own `store.append_line` mkdir's just
    # enough for the queued create to sit in limbo -- Repro 3). A `partial`
    # home (T-135) is refused too -- e.g. the `~/.maestro` vs
    # `~/.maestro/maestro-dev` trap, where the bare default has stray
    # `events`/`inbox` files but no `tickets`/`config.toml`. Checked before
    # any prompt or write below; `store.board_state` itself is read-only, so
    # this refusal creates no files or directories either.
    board = store.board_state(cfg.home)
    if board["state"] in ("missing", "uninitialized", "partial"):
        missing = ", ".join(board["missing_paths"])
        msg = (f"error: {cfg.home} is not a maestro board ({board['state']}, "
               f"missing {missing}) -- run `maestro --home {cfg.home} init` "
               f"before creating a ticket")
        hint = store.find_did_you_mean(cfg.home)
        if hint is not None:
            msg += f" (did you mean --home {hint}?)"
        print(msg, file=sys.stderr)
        return 2
    title_flag = getattr(args, "title_flag", None)
    if title_flag is not None and args.title is not None:
        print("error: pass the title either positionally or via --title, not both",
              file=sys.stderr)
        return 2
    title = args.title if title_flag is None else title_flag

    if title is None:
        if not sys.stdin.isatty():
            print(
                "error: the following arguments are required: title\n"
                "To create interactively, run 'maestro create' from a terminal.",
                file=sys.stderr,
            )
            return 2
        # Interactive guided flow
        try:
            title = _prompt("Title")
        except (EOFError, KeyboardInterrupt):
            print("\nAborted.")
            return 0
        if not title:
            print("Aborted (empty title).")
            return 0
        try:
            priority_str = _prompt("Priority", str(args.priority))
            key_str = _prompt("Key (blank = auto)", "")
        except (EOFError, KeyboardInterrupt):
            print("\nAborted.")
            return 0
        try:
            priority = int(priority_str)
        except ValueError:
            priority = args.priority
        key = key_str.strip() or None
        try:
            intent = _editor_intent(title, priority)
            if intent is None:
                intent = _stdin_intent()
        except (EOFError, KeyboardInterrupt):
            print("\nAborted.")
            return 0
        # UX-1 AC3: the guided flow deliberately stays title/priority/intent
        # only -- it already silently drops kind/model/effort/repo/notes/depends_on
        # today, and stacking on more "blank = default" prompts would trade away
        # the guided flow's whole point (a fast, low-friction path) for parity the
        # flag form already gives you. Set the runner via `maestro runner <KEY>`
        # (before implementation starts) or `--runner`/`--runner-model` on the
        # flag form instead.
        a: dict = {"priority": priority, "auto_acs": True}
        if intent:
            a["intent"] = intent
        inbox.append_new(cfg.home, title, key=key, args=a)
        _print(f"queued create: {key or '(auto-key)'} — {title}")
        if not args.no_nudge and cfg.nudge_on_human_input:
            _nudge(cfg)
        return 0

    if getattr(args, "repo", None) and args.repo not in cfg.repos:
        names = ", ".join(sorted(cfg.repos)) or "(none configured)"
        print(f"error: unknown repo '{args.repo}' — configured repos: {names}",
              file=sys.stderr)
        return 2

    a = {"priority": args.priority, "auto_acs": True}
    acs = [x for x in (getattr(args, "ac", None) or []) if x.strip()]
    if acs:
        a["acs"] = acs
    if args.intent:
        a["intent"] = args.intent
    if getattr(args, "kind", None):
        a["kind"] = args.kind
    if getattr(args, "repo", None):
        a["repo"] = args.repo
    if getattr(args, "model", None):
        a["model"] = args.model
    if getattr(args, "effort", None):
        a["effort"] = args.effort
    if getattr(args, "notes", None):
        a["notes"] = args.notes
    depends_on = getattr(args, "depends_on", None) or []
    if depends_on:
        a["depends_on"] = depends_on
    runner = getattr(args, "runner", None)
    runner_model = getattr(args, "runner_model", None)
    if runner:
        a["runner"] = runner
    if runner_model:
        a["runner_model"] = runner_model

    if getattr(args, "json", False):
        # Synchronous mint (bypasses the `_new` inbox entirely) -- so a caller
        # that needs the assigned key right away (e.g. the awaiting-human
        # reconciler minting an implementation ticket from an approved
        # proposal) gets it back from this call instead of having to wait for,
        # then re-derive, the next dispatcher sweep's async mint.
        try:
            key = disp.mint_one(cfg, key=args.key, prefix=getattr(args, "prefix", None),
                                 title=title, ticket_args=a)
        except store.MaestroError as e:
            print(f"error: {e}", file=sys.stderr)
            return 1
        _print({"key": key})
        # UX-1 AC4: never gates creation on a model being locally installed/reachable
        # -- WARN only, after the ticket is already minted.
        _warn_runner_model(cfg.home, runner, runner_model, cfg=cfg)
        # T-80: same WARN-only posture -- read back the spec `mint_one` just wrote;
        # it still lacks ACs when auto-generation failed.
        _warn_missing_acs(store.spec_path(cfg.home, key).read_text(encoding="utf-8"))
        if not args.no_nudge and cfg.nudge_on_human_input:
            _nudge(cfg)
        return 0

    inbox.append_new(cfg.home, title, key=args.key, args=a,
                     prefix=getattr(args, "prefix", None))
    _print(f"queued create: {args.key or '(auto-key)'} — {title}")
    # UX-1 AC4: never gates creation on a model being locally installed/reachable
    # -- WARN only, after the ticket is already queued.
    _warn_runner_model(cfg.home, runner, runner_model, cfg=cfg)
    if not args.no_nudge and cfg.nudge_on_human_input:
        _nudge(cfg)
    return 0


def cmd_ans(args) -> int:
    cfg = _cfg(args)
    nudge = None if args.no_nudge or not cfg.nudge_on_human_input else (lambda _k: _nudge(cfg))
    human_actions.answer(cfg.home, args.key, args.text, qid=args.qid or None, nudge=nudge)
    _print(f"answer queued for {args.key}")
    return 0


def cmd_answer(args) -> int:
    """Interactive walkthrough: find every open question and record answers."""
    cfg = _cfg(args)
    if not sys.stdin.isatty():
        print(
            "maestro answer requires an interactive terminal.\n"
            "To answer non-interactively, use:\n"
            "  maestro ans <KEY> \"<answer>\" [--qid <qid>]",
            file=sys.stderr,
        )
        return 1

    keys = [args.key] if args.key else disp.list_keys(cfg.home)
    waiting_phases = {Phase.AWAITING_HUMAN.value, Phase.DEGRADED.value}

    queue: list[tuple[str, str, str]] = []  # (key, qid, question_text)
    for key in sorted(keys, key=disp.split_key):
        s = snap_mod.load(cfg.home, key)
        if review_mod.is_review(s):
            continue
        if s.phase in waiting_phases and s.open_questions:
            for qid, text in s.open_questions.items():
                queue.append((key, qid, text))

    if not queue:
        print("Nothing waiting for your input.")
        return 0

    total = len(queue)
    answered = 0
    for i, (key, qid, text) in enumerate(queue):
        remaining = total - i
        print(f"\n[{key}] ({remaining} remaining)")
        print(f"  {text}")
        try:
            raw = input("  Answer (Enter/s=skip, q=quit): ").strip()
        except EOFError:
            break
        if raw in ("q", "quit"):
            break
        if raw in ("", "s", "skip"):
            continue
        inbox.append_command(cfg.home, key, "ans", {"qid": qid, "text": raw})
        answered += 1

    print(f"\n{answered} answered, {total - answered} remaining.")
    return 0


def cmd_cmd(args) -> int:
    cfg = _cfg(args)
    inbox.append_command(cfg.home, args.key, args.command,
                         {"text": " ".join(args.rest)} if args.rest else {})
    _print(f"command '{args.command}' queued for {args.key}")
    if not args.no_nudge and cfg.nudge_on_human_input:
        _nudge(cfg)
    return 0


def _review_line(r) -> str:
    where = f"{r.slug}#{r.number}" if r.slug else r.key
    flag = " *" if r.needs_you else ""
    line = f"{r.key}  {r.status.value}{flag}  {where}  round {r.round}"
    if r.title:
        line += f"  {r.title!r}"
    if r.requested_by:
        line += f"  asked by {r.requested_by}"
    if r.requested_at and not r.requested_at_inferred:
        line += f"  at {r.requested_at}"
    if r.outcome:
        line += f"  closed: {r.outcome}"
    if r.previous_key:
        line += f"  after {r.previous_key}"
    if r.stale:
        line += "  STALE: new commits"
    return line


def cmd_reviews(args) -> int:
    """[human] list inbound reviews, or `reviews show|rereview|retry <key>` for one."""
    cfg = _cfg(args)
    rest = list(args.rest or [])
    if rest and rest[0] == "show":
        if len(rest) != 2 or not rest[1]:
            raise store.MaestroError("usage: maestro reviews show <key> [--json]")
        key = rest[1]
        if not review_mod.is_review(snap_mod.load(cfg.home, key)):
            raise store.MaestroError(f"{key}: not a review ticket")
        r = review_mod.load(cfg.home, key)
        if args.json:
            _print(r.to_dict())
        else:
            for k, v in r.to_dict().items():
                print(f"{k}: {v}")
        return 0
    if rest and rest[0] in ("rereview", "retry"):
        if len(rest) != 2 or not rest[1]:
            raise store.MaestroError(f"usage: maestro reviews {rest[0]} <key>")
        verb = ops.rereview if rest[0] == "rereview" else ops.retry_review
        res = verb(cfg, rest[1])
        if args.json:
            _print(res)
        else:
            print(f"{rest[1]}: round started at {str(res.get('head_sha') or '')[:12]}"
                  if res.get("started") else f"{rest[1]}: {res.get('reason')}")
        return 0
    if rest:
        raise store.MaestroError(
            "usage: maestro reviews [--json] [--all] | reviews show <key> | "
            "reviews rereview <key> | reviews retry <key>")
    rows = review_mod.list_reviews(cfg.home, include_closed=args.all)
    if args.json:
        _print([r.to_dict() for r in rows])
    else:
        for r in rows:
            print(_review_line(r))
    return 0


def _reviews_status(review_snaps) -> dict:
    """The `reviews` block of `maestro status`: open count, needs-you count, open reviews by status."""
    by_status: dict[str, int] = {}
    needs = 0
    for s in review_snaps:
        st = review_mod.status_of(s)
        if st == review_mod.ReviewStatus.CLOSED:
            continue
        by_status[st.value] = by_status.get(st.value, 0) + 1
        needs += review_mod.needs_you_of(s, st)
    return {"open": sum(by_status.values()), "needs_you": needs, "by_status": by_status}


def cmd_status(args) -> int:
    cfg = _cfg(args)
    board = store.board_state(cfg.home)
    keys = disp.list_keys(cfg.home)
    counts: dict[str, int] = {}
    waiting = []
    snaps = [snap_mod.load(cfg.home, k) for k in keys]
    ticket_snaps, review_snaps = review_mod.split(snaps)
    for s in ticket_snaps:
        k = s.key
        counts[s.phase] = counts.get(s.phase, 0) + 1
        if s.phase == Phase.DEGRADED.value and s.burning:
            # RB-11: a burn-parked key is NOT "quietly waiting on a human" the
            # way a generic dead-letter or an open question is -- the Intent
            # this ticket exists for. Reported under its own reason string
            # ("burning"), so it's distinguishable from `s.phase` at a glance
            # without a human first reading `last_error`.
            waiting.append((k, "burning", [s.last_error or ""]))
        elif s.phase in {Phase.AWAITING_HUMAN.value, Phase.DEGRADED.value}:
            waiting.append((k, s.phase, list(s.open_questions.values())))
    # T-99: `home`/`board` lead every payload -- a nonexistent or half-built
    # home used to print byte-identical JSON to a healthy empty board (the
    # 2026-08-20 incident). `board["missing_paths"]` is already populated by
    # `store.board_state` for a non-"ok" state, so it needs no repeating here.
    _print({"home": str(cfg.home), "board": board,
            "tickets": len(ticket_snaps), "by_phase": counts, "needs_you": waiting,
            "reviews": _reviews_status(review_snaps)})
    if board["state"] in ("missing", "uninitialized"):
        hint = store.find_did_you_mean(cfg.home)
        msg = (f"error: {cfg.home} is not a maestro board ({board['state']}) -- "
               f"run `maestro --home {cfg.home} init` to create one")
        if hint is not None:
            msg += f" (did you mean --home {hint}?)"
        print(msg, file=sys.stderr)
        return 2
    if board["state"] == "partial":
        return 1
    return 0


def cmd_show(args) -> int:
    cfg = _cfg(args)
    snap = snap_mod.rebuild(cfg.home, args.key)
    evs = event_log.read(cfg.home, args.key)
    _print({"snapshot": snap.to_dict(),
            "events": [events.without_bodies(e) for e in (evs[-args.tail:] if args.tail else evs)],
            "pending_inbox": inbox.pending(cfg.home, args.key)})
    return 0


def cmd_doctor(args) -> int:
    cfg = _cfg(args)
    now = store.now_epoch()
    rpt = health.report(cfg, now)
    rpt["rate_limit"] = ratelimit.status(cfg.home, now)
    rpt["repo_preflight"] = disp.repo_preflight(cfg)
    _print(rpt)
    if getattr(args, "strict", False) and any(c["status"] != "ok" for c in rpt["checks"]):
        return 1
    # T-99 AC5: `check_home_structure` failing (a missing/uninitialized home)
    # is fatal by default, not gated behind --strict the way every OTHER
    # check's "fail"/"warn" status still is (`check_heartbeat`'s stale-board
    # "fail", `check_provider_availability`'s no-network "fail",
    # `check_repo_preflight`'s blocked-repo "fail" all deliberately stay
    # report-only outside --strict, per their own pre-existing contracts) --
    # previously only `runaway` ever flipped the non-strict exit code, so a
    # nonexistent home reported healthy and exited 0.
    home_check = next((c for c in rpt["checks"] if c["name"] == "home_structure"), None)
    if rpt["runaway"] or (home_check is not None and home_check["status"] == "fail"):
        return 1
    return 0


def cmd_runners(args) -> int:
    """Which local models can actually drive an agent (RF-4) -- claude is
    always available; opencode's are whatever the local ollama daemon reports
    as tool-capable; pi's (T-61) are whatever this board's own pi install
    (`store.pi_agent_dir(cfg.home)`) resolves via `providers/pi.py`. Every
    probe here is discovery only, never validated -- OC-2's spawn preflight
    is where a bad choice is actually refused."""
    cfg = _cfg(args)
    models, reason = ollama_mod.fetch_models()
    if models is None:
        opencode = {"status": "unreachable", "models": None, "reason": reason}
    else:
        opencode = {"status": "ok", "models": ollama_mod.model_names(models, tool_capable_only=True),
                    "reason": None}
    pi_models, pi_reason = pi_mod.fetch_models(store.pi_agent_dir(cfg.home),
                                               path=runner_path(cfg))
    if pi_models is None:
        pi = {"status": "unreachable", "models": None, "reason": pi_reason}
    else:
        pi = {"status": "ok", "models": pi_mod.model_names(pi_models), "reason": None}
    _print({"claude": {"status": "ok"}, "opencode": opencode, "pi": pi})
    return 0


def cmd_runner(args) -> int:
    """[human] Change one ticket's `runner:`/`runner_model:` spec front-matter
    -- before implementation begins (UX-1). This is *the human* acting through
    deterministic Python, not an agent rewriting a human-owned file: unlike
    `create` (granted to agents for `awaiting-human`'s ticket-minting flow),
    this verb is never added to `_AGENT_TOOL_VERBS`."""
    cfg = _cfg(args)
    try:
        result = ops.set_runner(cfg, args.key, runner=args.runner, runner_model=args.runner_model)
    except store.MaestroError as e:
        print(f"error: {e}", file=sys.stderr)
        return 1
    if result.get("warning"):
        print(f"warning: {result['warning']}", file=sys.stderr)
    _print(result)
    return 0


def cmd_spec_set(args) -> int:
    """[human] Set a ticket's spec `priority:`/`dependsOn:` front-matter via
    `ops.set_spec_fields` (validated: no typo'd key, self-dep or cycle). Like
    `cmd_runner`, never added to `_AGENT_TOOL_VERBS`."""
    cfg = _cfg(args)
    depends_on = None
    if args.depends_on is not None:
        depends_on = [d.strip() for d in args.depends_on.split(",") if d.strip()]
    priority = args.priority
    if priority is not None:
        try:
            priority = int(priority)
        except ValueError:
            print(f"error: priority must be an integer >= 0, got {priority!r}", file=sys.stderr)
            return 1
    try:
        result = ops.set_spec_fields(cfg, args.key, priority=priority,
                                     depends_on=depends_on)
    except store.MaestroError as e:
        print(f"error: {e}", file=sys.stderr)
        return 1
    _print(result)
    return 0


def cmd_stack(args) -> int:
    """[human] Start a ticket on its single unfinished dependency's branch via
    `human_actions.stack`. Like `cmd_spec_set`, never added to `_AGENT_TOOL_VERBS`."""
    cfg = _cfg(args)
    try:
        result = human_actions.stack(cfg, args.key)
    except store.MaestroError as e:
        print(f"error: {e}", file=sys.stderr)
        return 1
    _print(result)
    return 0


def cmd_add_ac(args) -> int:
    """Append a new `- [ ] <text>` line to a ticket's spec `## Acceptance
    criteria` section -- the CLI counterpart to the TUI's add-AC modal
    (T-112), for agents/humans working outside the TUI."""
    cfg = _cfg(args)
    try:
        result = ops.add_ac(cfg, args.key, args.text)
    except store.MaestroError as e:
        print(f"error: {e}", file=sys.stderr)
        return 1
    _print(result)
    return 0


def cmd_trigger_post_qa(args) -> int:
    """[human] manually fire `post_qa_skill` for one ticket right now (T-117),
    bypassing the phase/QA-verdict/dedup gates `dispatcher.sync_post_qa_skill`
    applies before firing automatically -- see `dispatcher.
    trigger_post_qa_skill`'s own docstring for exactly which gates are
    skipped and why. `--pr` (T-133) targets one entry of a split ticket's
    stack explicitly instead of whichever PR the snapshot currently tracks.
    Human-only verb, mirroring `cmd_runner`'s shape: never added to
    `_AGENT_TOOL_VERBS`."""
    cfg = _cfg(args)
    # RF-2/OC-4/PI-8: same RoutingSessions wiring as _nudge/cmd_dispatch above --
    # every registered non-claude backend, so a manual trigger can route to
    # whatever runner `post_qa_skill_runner` names.
    sessions = build_routing_sessions(cfg)
    try:
        result = disp.trigger_post_qa_skill(cfg, sessions, args.key, pr_number=args.pr)
    except store.MaestroError as e:
        print(f"error: {e}", file=sys.stderr)
        return 1
    _print(result)
    return 0


# --- dispatcher / projection (launchd) --------------------------------------
def _parse_key_filter(raw: list[str] | None) -> list[str] | None:
    """``--key`` is repeatable (``--key A --key B``) and each occurrence may
    also be comma-separated (``--key A,B``) -- flatten both into one list.
    ``None`` (the flag was never passed) means "no restriction", distinct
    from an empty list."""
    if not raw:
        return None
    keys: list[str] = []
    for group in raw:
        keys.extend(k.strip() for k in group.split(",") if k.strip())
    return keys


def cmd_dispatch(args) -> int:
    cfg = _cfg(args)
    key_filter = _parse_key_filter(args.keys)
    if args.dry_run:
        sessions = DryRunSessions()
    else:
        # RF-2/OC-4/PI-8: same wrap as _nudge above -- every registered backend wired.
        sessions = build_routing_sessions(cfg, model=args.model or cfg.reconcile_model)
    report = disp.dispatch(cfg, sessions, now=store.now_epoch(), dry_run=args.dry_run,
                            key_filter=key_filter)
    projection.write(cfg.home)
    out = {"minted" if not args.dry_run else "would_mint":
               report.minted if not args.dry_run else report.would_mint,
           "spawned" if not args.dry_run else "would_spawn": report.spawned,
           "claimed": report.claimed, "capacity_skipped": report.capacity_skipped,
           "throttled": report.throttled,
           "active_sessions": report.active_sessions,
           "scheduled_fired": report.scheduled_fired,
           "pruned_logs": report.pruned_logs,
           "pruned_bytes": report.pruned_bytes,
           "errors": report.errors,
           "paused_until": report.paused_until,
           "reaped": report.reaped,
           "due": [{"key": k, "reason": r} for k, r in report.due],
           "paused": report.paused,
           "repo_blocked": report.repo_blockers,
           "repo_blocked_by_repo": report.repo_blockers_by_repo,
           "runner_blocked": report.runner_blockers,
           "worktree_removal_errors": report.worktree_removal_errors,
           "drift_skipped": report.drift_skipped,
           "drift_skip_reasons": report.drift_skip_reasons}
    _print(out)
    return 0


def cmd_ratelimit(args) -> int:
    """Show (or clear) the fleet-wide rate-limit pause set by maestro/ratelimit.py."""
    cfg = _cfg(args)
    if args.clear:
        _print({"cleared": ratelimit.clear(cfg.home)})
        return 0
    _print(ratelimit.status(cfg.home, store.now_epoch()))
    return 0


_SCHEDULE_TASK_FLAGS = ("prompt", "every", "cron", "tz", "kind", "priority",
                        "prefix", "title", "repo", "model", "effort", "notes",
                        "depends_on", "runner", "runner_model", "enabled", "max_open", "acs")


def cmd_schedule(args) -> int:
    """[[scheduled]] tasks: `list` (read-only, the historic default) plus the
    write actions add/edit/rm/enable/disable, all funneled through
    `ops.schedule_*` -- this function itself does no load/mutate/write of
    config.toml, only translates argv into the ops call.
    """
    cfg = _cfg(args)
    if args.action == "list":
        rows = disp.schedule_status(cfg, store.now_epoch())
        _print({"scheduled": rows})
        return 0
    if not args.name:
        print(f"error: schedule {args.action} requires a task name", file=sys.stderr)
        return 2
    try:
        if args.action == "add":
            if not args.prompt or (not args.every and not args.cron):
                print("error: schedule add requires --prompt and exactly one of --every/--cron",
                      file=sys.stderr)
                return 2
            task = {"name": args.name, "prompt": args.prompt, "every": args.every,
                    "cron": args.cron, "tz": args.tz,
                    "kind": args.kind or "implementation",
                    "priority": args.priority if args.priority is not None else 3,
                    "enabled": args.enabled if args.enabled is not None else True}
            for field in ("prefix", "title", "repo", "model", "effort", "notes", "depends_on",
                          "runner", "runner_model", "max_open", "acs"):
                task[field] = getattr(args, field)
            result = ops.schedule_add(cfg, task)
        elif args.action == "edit":
            updates = {f: getattr(args, f) for f in _SCHEDULE_TASK_FLAGS if getattr(args, f) is not None}
            result = ops.schedule_edit(cfg, args.name, updates)
        elif args.action == "rm":
            result = ops.schedule_remove(cfg, args.name)
        elif args.action == "enable":
            result = ops.schedule_set_enabled(cfg, args.name, True)
        else:  # "disable"
            result = ops.schedule_set_enabled(cfg, args.name, False)
    except store.MaestroError as e:
        print(f"error: {e}", file=sys.stderr)
        return 1
    _print(result)
    return 0


def cmd_project(args) -> int:
    cfg = _cfg(args)
    written = projection.write(cfg.home)
    _print({"wrote": written})
    return 0


def _parse_until(value: str) -> float:
    """A bare epoch (int/float) or an ISO-8601 string (naive = local time)."""
    try:
        return float(value)
    except ValueError:
        pass
    return datetime.fromisoformat(value).timestamp()


def cmd_fleet(args) -> int:
    cfg = _cfg(args)
    if args.action == "up":
        _print(fleet.up(cfg.home, interval=args.interval, cfg=cfg))
    elif args.action == "down":
        _print(fleet.down(cfg.home))
    elif args.action == "pause":
        until = None
        if args.until:
            until = _parse_until(args.until)
        elif args.for_:
            until = store.now_epoch() + schedule.parse_every(args.for_)
        _print(human_actions.pause(cfg.home, until=until, reason=args.reason))
    elif args.action == "resume":
        _print(human_actions.resume(cfg.home))
    else:
        _print(fleet.status(cfg.home))
    return 0


# --- agent state verbs (used inside a reconcile session) --------------------
def cmd_hold(args) -> int:
    """[human] hold one ticket: the dispatcher never spawns it until released or
    expired. Never added to `_AGENT_TOOL_VERBS` -- a reconciler must not hold keys."""
    home = _cfg(args).home
    if args.list:
        _print(fleet.list_holds(home, store.now_epoch()))
        return 0
    if not args.key:
        print("error: hold: KEY required (or --list)", file=sys.stderr)
        return 2
    until = None
    try:
        if args.until:
            until = _parse_until(args.until)
        elif args.for_:
            until = store.now_epoch() + schedule.parse_every(args.for_)
    except ValueError as e:
        print(f"error: {e}", file=sys.stderr)
        return 2
    try:
        _print(human_actions.hold(home, args.key, until=until, reason=args.reason))
    except store.MaestroError as e:
        print(f"error: {e}", file=sys.stderr)
        return 1
    return 0


def cmd_stop(args) -> int:
    """[human] SIGTERM one key's live session (see `ops.stop_session`). Exit 0 only
    when the process stopped. Never added to `_AGENT_TOOL_VERBS`."""
    cfg = _cfg(args)
    try:
        result = human_actions.stop(cfg, args.key, wait=args.wait)
    except human_actions.StopRefused as e:
        _print(e.result)
        return 1
    _print(result)
    return 0


def cmd_reviewed(args) -> int:
    """[human] mark a review-kind ticket as already reviewed: moves it to `done` (never an agent verb)."""
    cfg = _cfg(args)
    try:
        _print(human_actions.mark_reviewed(cfg, args.key))
    except store.MaestroError as e:
        print(f"error: {e}", file=sys.stderr)
        return 1
    return 0


def cmd_unhold(args) -> int:
    """[human] release a ticket's hold (never an agent verb)."""
    home = _cfg(args).home
    try:
        _print(human_actions.release(home, args.key))
    except store.MaestroError as e:
        print(f"error: {e}", file=sys.stderr)
        return 1
    return 0


def cmd_snapshot(args) -> int:
    home = _cfg(args).home
    out = snap_mod.rebuild(home, args.key).to_dict()
    # The inbox is outside the event fold; reconciler skills read this to
    # decide whether to `fold-inbox`.
    out["inbox_pending"] = len(inbox.pending(home, args.key))
    _print(out)
    return 0


def cmd_events(args) -> int:
    evs = event_log.read(_cfg(args).home, args.key, since=args.since)
    _print([events.without_bodies(e) for e in evs])
    return 0


# Types owned by an ops verb -- a raw `maestro append` of one of these would
# bypass the invariant that verb enforces (a ceiling, a gate, evidence
# validation, an audit trail). Denylist, not allowlist: `events.SIDE_EFFECTING`
# (PrOpened/PrUpdated/Finalized/QuestionAsked) and ad-hoc types like Note or
# ResearchProposed record an action that already happened and stay appendable.
# AD-7: `events.APPROVED` is no longer here -- `ops.approve`/`maestro approve`
# are gone, so nothing owns it as an invariant anymore; it's historical-only
# (see events.py), and a raw append of it is now harmless.
_APPEND_DENYLIST = {
    events.IMPL_TURN: "impl-turn",
    events.PHASE_CHANGED: "set-phase",
    events.AC_VERIFIED: "verify-ac",
    events.AC_QA_VERDICT: "qa-verdict",
    events.TEST_RUN_CAPTURED: "capture-tests",
    # T-79: AcCheckCaptured gates awaiting-ci for an annotated AC exactly like
    # TestRunCaptured gates the suite -- a raw append could forge a passing
    # check, so it stays ops-owned even though it has no manual verb: only
    # `ops.run_ac_checks` (called from the dispatcher's own verifying stage)
    # ever appends it.
    events.AC_CHECK_CAPTURED: None,
    events.FAILED: "fail",
    events.STALLED: "fail",
}


def cmd_append(args) -> int:
    if args.type in _APPEND_DENYLIST:
        verb = _APPEND_DENYLIST[args.type]
        if verb is None:
            raise store.MaestroError(
                f"maestro append: {args.type!r} is dispatcher-owned (verifying stage) -- "
                "no manual verb")
        raise store.MaestroError(
            f"maestro append: {args.type!r} is ops-owned -- use `maestro {verb}` instead")
    cfg = _cfg(args)
    payload = json.loads(args.payload) if args.payload else {}
    if args.type == events.PR_OPENED:
        # T-131: a split PR stack (T-126) must open root-first -- refuse a
        # later entry unless the entry immediately before it is already on
        # record, so a stack can never end up with the tip open for review
        # before its own base PR exists.
        stack_meta = payload.get("stack")
        if isinstance(stack_meta, dict) and isinstance(stack_meta.get("index"), int):
            index = stack_meta["index"]
            if index > 0:
                prior_index = index - 1
                snap = snap_mod.load(cfg.home, args.key)
                if not any(e.get("index") == prior_index for e in snap.pr_stack):
                    raise store.MaestroError(
                        f"maestro append: PrOpened stack.index={index} refused -- "
                        f"entry {prior_index} is not yet in pr_stack (open the stack root-first)")
    ev = event_log.append(cfg.home, args.key, args.type, payload, actor=args.actor,
                          step_id=args.step_id,
                          expected_last_seq=args.expect)
    snap_mod.rebuild(cfg.home, args.key)
    _print(ev or {"noop": "idempotent (step_id already applied)"})
    return 0


def cmd_set_phase(args) -> int:
    cfg = _cfg(args)
    ev = ops.set_phase(cfg, args.key, Phase(args.phase), reason=args.reason or "",
                       actor=args.actor, requeue_in=args.requeue, force=args.force,
                       expect=args.expect)
    _print(ev or {"noop": "phase already set"})
    return 0


def cmd_ask(args) -> int:
    cfg = _cfg(args)
    if args.questions:
        if args.text:
            raise store.MaestroError(
                "maestro ask: pass either TEXT or --question (repeatable), not both")
        items = []
        for q in args.questions:
            if len(q) not in (3, 4):
                raise store.MaestroError(
                    "maestro ask: --question takes TEXT RECOMMENDED QID, optionally "
                    f"followed by KIND (3 or 4 values) -- got {len(q)}: {q!r}")
            text, recommend, qid = q[0], q[1] or None, q[2] or None
            kind = (q[3] or None) if len(q) == 4 else None
            items.append((text, recommend, qid, kind))
        qids = ops.ask_round(cfg, args.key, items, actor=args.actor)
        _print({"asked": qids})
        return 0
    if not args.text:
        raise store.MaestroError("maestro ask: TEXT or --question is required")
    qid = ops.ask(cfg, args.key, args.text, qid=args.qid, actor=args.actor)
    _print({"asked": qid})
    return 0


def cmd_fold_inbox(args) -> int:
    folded = ops.fold_inbox(_cfg(args), args.key)
    _print({"folded": folded})
    return 0


def cmd_slack_cursor(args) -> int:
    """[agent] T-255: print the Slack message cursor (a ts) the watcher reads from."""
    print(slack_watcher.load_state(_cfg(args).home).get("cursor") or "0")
    return 0


def cmd_slack_intake(args) -> int:
    """[agent] T-255: queue reviews from Slack messages (a JSON list on stdin or --file);
    the keep/ignore decision is made here in Python, never by the calling session."""
    raw = Path(args.file).read_text(encoding="utf-8") if args.file else sys.stdin.read()
    try:
        messages = json.loads(raw)
    except json.JSONDecodeError as exc:
        raise store.MaestroError(f"slack-intake: input is not JSON: {exc}") from None
    if not isinstance(messages, list):
        raise store.MaestroError("slack-intake: input must be a JSON list of messages")
    _print(slack_watcher.intake(_cfg(args), messages))
    return 0


def cmd_inbox_ack(args) -> int:
    n = inbox.ack(_cfg(args).home, args.key)
    _print({"cursor": n})
    return 0


def cmd_observe_spec(args) -> int:
    _print({"spec_hash": ops.observe_spec(_cfg(args), args.key, actor=args.actor)})
    return 0


def cmd_locate(args) -> int:
    cfg = _cfg(args)
    if args.eval:
        _print(ops.locate_eval(cfg, args.key, n=args.n))
        return 0
    if not args.key:
        print("error: a ticket key is required (or pass --eval)", file=sys.stderr)
        return 2
    _print(ops.locate(cfg, args.key))
    return 0


def cmd_requeue(args) -> int:
    ops.requeue(_cfg(args), args.key, args.seconds, actor=args.actor)
    _print({"requeued_in_s": args.seconds})
    return 0


def cmd_fail(args) -> int:
    _print({"result": ops.fail(_cfg(args), args.key, args.error, actor=args.actor)})
    return 0


def cmd_impl_turn(args) -> int:
    """[agent] record one implementing turn; parks the ticket if this crosses max_impl_turns."""
    _print(ops.record_impl_turn(_cfg(args), args.key, role=args.role, actor=args.actor))
    return 0


def cmd_check_conflicts(args) -> int:
    """Route a CONFLICTING PR back to implementing for auto-resolution (idempotent)."""
    if args.state != "CONFLICTING":
        _print({"conflict": False, "reason": f"mergeable={args.state}"})
        return 0
    routed = ops.route_conflict(_cfg(args), args.key, args.pr_number, actor=args.actor)
    _print({"conflict": True, "routed_to": "implementing", "moved": routed})
    return 0


def cmd_pr_size(args) -> int:
    """[agent] report this ticket's lines-changed vs base and whether it exceeds
    the resolved pr_split_threshold (T-126) -- deterministic measurement the
    `implementing` skill checks before opening/growing a PR."""
    _print(ops.pr_size(_cfg(args), args.key))
    return 0


def cmd_sync_base(args) -> int:
    """[agent] incorporate the remote PR branch, then base; report clean or conflicted."""
    _print(pr_flow.sync_base(_cfg(args), args.key))
    return 0


def cmd_open_pr(args) -> int:
    """[agent] push, create or adopt the draft PR (or approved stack), record PrOpened."""
    stack = json.loads(args.stack) if args.stack else None
    _print(pr_flow.open_pr(_cfg(args), args.key, title=args.title or "", body=args.body or "",
                           stack=stack, actor=args.actor))
    return 0


def cmd_handoff(args) -> int:
    """[agent] move to qa or awaiting-ci, chosen from the implementing round and pr_draft."""
    _print(pr_flow.handoff(_cfg(args), args.key, summary=args.summary, actor=args.actor))
    return 0


def cmd_verify_ac(args) -> int:
    """[agent] attest AC #n with structured evidence — content-hash keyed, idempotent."""
    evidence = {"what": args.what, "where": args.where, "result": args.result}
    h = ops.verify_ac(_cfg(args), args.key, args.ac, evidence, actor=args.actor)
    _print({"verified_ac_hash": h})
    return 0


def cmd_reply_review(args) -> int:
    """[agent] reply to one PR review comment in its own thread (T-128) --
    never an improvised new top-level comment. Idempotent per (comment id,
    tree sha)."""
    _print(ops.reply_review(_cfg(args), args.key, args.comment_id, args.body, actor=args.actor))
    return 0


def cmd_capture_tests(args) -> int:
    """[agent] run the configured test_command for real (a subprocess, its own exit
    code) at the current tree state and record it -- the RB-12 gate `set-phase qa`
    checks. Reused, not re-run, when a record already matches the tree; no-ops
    when test_command is unset or the ticket is a mode=local binding."""
    _print(ops.capture_tests(_cfg(args), args.key, actor=args.actor))
    return 0


def cmd_brief(args) -> int:
    """[agent] one call for an implementing reconcile: env, snapshot, spec, dossier and this round's instructions.

    The round is classified from the last transition into implementing; `--round`
    overrides it to print another round's instructions (`sync` prints the base-sync
    steps alone). An unrecognised reason prints every round's instructions.
    """
    cfg = _cfg(args)
    key = args.key
    try:
        env_key = _env_key_payload(cfg, key)
    except ValueError as e:
        print(f"error: {e}", file=sys.stderr)
        return 1
    spec_hash = ops.observe_spec(cfg, key, actor=args.actor)
    snap = snap_mod.rebuild(cfg.home, key).to_dict()
    snap["inbox_pending"] = len(inbox.pending(cfg.home, key))
    round_name, reason = implementing_brief.current_round(cfg.home, key)
    shown = args.round or round_name
    spec_p = store.spec_path(cfg.home, key)
    ctx_p = context_mod.context_path(cfg.home, key)
    head = {"round": round_name, "reason": reason, "spec_hash": spec_hash,
            "env": env_key, "home_env": _env_home_payload(cfg), "snapshot": snap}
    if shown != round_name:
        head["instructions_for"] = shown
    spec_text = spec_p.read_text(encoding="utf-8") if spec_p.exists() else "(no spec.md)"
    ctx_text = ctx_p.read_text(encoding="utf-8") if ctx_p.exists() else "(no context folded yet)"
    print("\n".join([
        "# Brief", "```json", json.dumps(head, indent=2, default=str), "```", "",
        "# Spec", spec_text.rstrip(), "",
        "# Context", ctx_text.rstrip(), "",
        "# Instructions", implementing_brief.instructions(shown), ""]))
    return 0


def cmd_qa_brief(args) -> int:
    """[agent] mint the Implementer->QA hand-off packet (AC list + diff) for one ticket.

    Writes the packet under derived/qa-brief/<KEY>/ and prints a bounded index
    naming the files; the QA sub-agent reads them in full instead of diff text
    the implementer re-types into the prompt -- see ops.write_qa_packet.
    """
    _print(ops.write_qa_packet(_cfg(args), args.key))
    return 0


def cmd_qa_verdict(args) -> int:
    """[agent] record an independent QA verdict (pass/fail) for AC #n with evidence,
    on either the "spec" axis (default; gates awaiting-ci) or the T-23 "standards"
    axis (advisory only, config-gated by qa_standards_axis)."""
    h = ops.record_qa_verdict(_cfg(args), args.key, args.ac, args.verdict, args.evidence,
                              axis=args.axis, actor=args.actor)
    _print({"qa_verdict_ac_hash": h, "verdict": args.verdict, "axis": args.axis})
    return 0


def cmd_finalize(args) -> int:
    cfg = _cfg(args)
    ops.finalize(cfg, args.key, actor=args.actor)
    _print({"finalized": args.key})
    return 0


def cmd_check_merged(args) -> int:
    """Finalize if the GitHub PR state is MERGED; no-op otherwise."""
    finalized = ops.check_merged(_cfg(args), args.key, args.state, actor=args.actor)
    _print({"finalized": finalized})
    return 0


def cmd_compact(args) -> int:
    _print(ops.compact(_cfg(args), args.key))
    return 0


def cmd_archive_done(args) -> int:
    cfg = _cfg(args)
    moved = ops.archive_done(cfg, after=args.after, now=store.now_epoch())
    _print({"archived": moved})
    return 0


def cmd_why(args) -> int:
    """The recent per-sweep dispatcher decisions recorded for one key, from the
    `derived/dispatch.jsonl` ledger's tail -- what made it due/skipped/spawned,
    and any hook errors on those sweeps."""
    cfg = _cfg(args)
    _print({"key": args.key,
            "decisions": disp.key_decisions(cfg.home, args.key, tail=args.tail)})
    return 0


def cmd_scorecard(args) -> int:
    """Regenerate + print the answer->route label scorecard
    (`derived/labels/answers.jsonl`) -- counts by label, plus, when the
    dispatch ledger holds any `would_route_answer`/`answer_routed` outcome
    (T-122's shadow/live routing ledger), the agreement rate and current
    consecutive-agreement streak against them. Read-only: never appends an
    event."""
    cfg = _cfg(args)
    if args.kind == "tickets":
        cutoff = datetime.fromisoformat(args.cutoff) if args.cutoff else None
        if cutoff is not None and cutoff.tzinfo is None:
            cutoff = cutoff.replace(tzinfo=timezone.utc)
        _print(outcomes.scorecard(cfg, cutoff=cutoff))
        return 0
    if args.kind == "friction":
        from . import friction
        _print(friction.scorecard(cfg))
        return 0
    if args.kind == "reward":
        from . import reward
        _print(reward.scorecard(cfg))
        return 0
    rows = decision_labels.regenerate(cfg.home)
    out = {"rows": len(rows), "by_label": decision_labels.label_counts(rows),
           "path": str(decision_labels.answers_path(cfg.home))}
    agree = decision_labels.agreement(rows, cfg.home)
    if agree is not None:
        out["agreement"] = agree
    _print(out)
    return 0


def cmd_rl_tasks_build(args) -> int:
    """Write the task manifest mined from a repo's merged ticket commits."""
    from .rl import tasks
    _print(tasks.build(_cfg(args), args.repo, args.out, validate=args.validate))
    return 0


def cmd_rl_tasks_run(args) -> int:
    """Run one manifest task as an episode and print its record."""
    import tempfile

    from .rl import baseline
    from .rl import episode as task_episode
    task = baseline.find_task(baseline.load_manifest(args.manifest), args.task)
    task_episode.check_limits(args.max_steps, args.timeout)
    source = task_episode.source_for(_cfg(args), args.repo)
    out = args.out or tempfile.mkdtemp(prefix="maestro-rl-episode-")
    _print(task_episode.run(source, task, out, max_steps=args.max_steps, timeout=args.timeout))
    return 0


def cmd_rl_tasks_baseline(args) -> int:
    """Roll out a manifest split under hard caps and print its pass rate."""
    from .rl import baseline
    _print(baseline.run(_cfg(args), args.manifest, args.split, max_usd=args.max_usd,
                        max_rollouts=args.max_rollouts, run_dir=args.run_dir,
                        repeats=args.repeats, repo=args.repo, max_steps=args.max_steps,
                        timeout=args.timeout))
    return 0


def cmd_rl_evolve(args) -> int:
    """Evolve a reconcile skill under hard caps; non-zero when the run was cut short."""
    from .rl import evolve
    summary = evolve.run(_cfg(args), args.manifest, args.phase, max_usd=args.max_usd,
                         max_rollouts=args.max_rollouts, run_dir=args.run_dir,
                         iterations=args.iterations, proposer_model=args.proposer_model,
                         repo=args.repo, max_steps=args.max_steps, timeout=args.timeout)
    _print(summary)
    return 1 if summary["stopped_by"] in evolve.FAILED_STOPS else 0


def cmd_rl_qa_calibrate(args) -> int:
    """Run QA on seeded-fault and clean cases under hard caps; non-zero when rate-limited."""
    from .rl import qa_calibrate
    summary = qa_calibrate.run(_cfg(args), args.manifest, max_usd=args.max_usd,
                               max_rollouts=args.max_rollouts, model=args.model,
                               seed=args.seed, run_dir=args.run_dir, repo=args.repo,
                               max_steps=args.max_steps, timeout=args.timeout)
    _print(summary)
    return 1 if summary["stopped_by"] == "rate-limit" else 0


def cmd_replay(args) -> int:
    """Build a fresh home holding one ticket as it stood at an event seq; with `--run`,
    run one reconciler step in it and print the episode record (a list when K > 1)."""
    if not args.run:
        if args.repeat is not None or args.timeout is not None:
            print("error: --repeat and --timeout need --run", file=sys.stderr)
            return 1
        _print(replay.build(_cfg(args), args.key, args.at_seq, args.out))
        return 0
    records = episode.run(_cfg(args), args.key, args.at_seq, args.out,
                          repeat=1 if args.repeat is None else args.repeat,
                          timeout=episode.DEFAULT_TIMEOUT if args.timeout is None else args.timeout)
    _print(records[0] if len(records) == 1 else records)
    return 0


def cmd_checked(args) -> int:
    """[agent] record that this reconcile step ran to completion and correctly
    found nothing due -- so the no-progress watchdog (`_allow_spawn`) does not
    mistake a healthy no-op for a crash (RB-10)."""
    ev = ops.checked(_cfg(args), args.key, actor=args.actor)
    _print(ev or {"noop": "idempotent (step_id already applied)"})
    return 0


def cmd_release(args) -> int:
    """A reconciler calls this on exit to drop its claim (best-effort)."""
    claims.release(_cfg(args).home, args.key)
    _print({"released": args.key})
    return 0


def cmd_claims(args) -> int:
    """List claim files with verified identity: key/pid/age/verdict; --purge drops
    the denied and over-age ones (leaves confirmed claims on disk)."""
    cfg = _cfg(args)
    rows = claims.describe_claims(cfg.home, max_age=cfg.unverified_claim_max_age)
    if args.purge:
        dropped = [r["key"] for r in rows if not r["claimed"]]
        for key in dropped:
            claims.release(cfg.home, key)
        _print({"purged": dropped})
    else:
        _print(rows)
    return 0


def cmd_fold_steps(args) -> int:
    """Fold notable stream steps from a session log into IMPL_STEP events."""
    cfg = _cfg(args)
    if args.log:
        n = steplog.fold_stream(cfg.home, args.key, Path(args.log))
    else:
        n = steplog.fold_current_session(cfg.home, args.key)
    _print({"folded_steps": n})
    return 0


def _print_steps(path: Path, reader) -> None:
    for step in reader(path):
        print(step)


def _render_stream_jsonl(path: Path) -> None:
    """Print a human-readable view of a stream-jsonl session log."""
    from .view import logs as logs_view
    _print_steps(path, logs_view.stream_steps)


def _render_opencode_jsonl(path: Path) -> None:
    """Print a human-readable view of an opencode.jsonl session log (OC-5)."""
    from .view import logs as logs_view
    _print_steps(path, logs_view.opencode_steps)


def _render_pi_jsonl(path: Path) -> None:
    """Print a human-readable view of a pi.jsonl session log, skipping noise unparsed."""
    from .view import logs as logs_view
    _print_steps(path, logs_view.pi_steps)


def cmd_logs(args) -> int:
    cfg = _cfg(args)
    key = getattr(args, "key_flag", None) or args.key
    if not key:
        print("error: a ticket key is required (positional or --key)", file=sys.stderr)
        return 2
    if args.list:
        _print(list_sessions(cfg.home, key, with_outcome=True))
        return 0

    if getattr(args, "summary", False):
        from .view import rounds as rounds_view
        listed = list_sessions(cfg.home, key, with_outcome=True)
        events = event_log.read(cfg.home, key)
        pruned = list_pruned(cfg.home, key)
        newest = listed[0]["path"] if listed else None
        if args.session:
            sess = next((s for s in [*listed, *pruned] if s["session_id"] == args.session), None)
            if sess is None:
                print(f"Session {args.session!r} not found.", file=sys.stderr)
                return 1
            d = rounds_view.session_digest(cfg.home, key, sess, events, newest)
            if args.json:
                _print(d)
            else:
                print("\n".join(rounds_view.session_lines(cfg.home, key, sess, events, newest)))
            return 0
        tr = rounds_view.build(cfg.home, key)
        if args.json:
            _print(rounds_view.to_json(tr))
        else:
            by_path = {s["path"]: s for s in [*listed, *pruned]}

            def nest(path: str) -> list[str]:
                sess = by_path.get(path)
                if sess is None:
                    return []
                d = rounds_view.session_digest(cfg.home, key, sess, events, newest)
                return ["    " + steplog.format_session_oneliner(sess, d)]
            print("\n".join(rounds_view.format_lines(tr, nest)))
        return 0

    sessions = list_sessions(cfg.home, key)
    if not sessions:
        print(f"No session logs found for {key}.", file=sys.stderr)
        return 1

    if args.session:
        matches = [s for s in sessions if s["session_id"] == args.session]
        if not matches:
            print(f"Session {args.session!r} not found.", file=sys.stderr)
            return 1
        sess = matches[0]
    elif args.follow:
        sess = sessions[0]  # newest -- the live one
    else:
        # T-119: the whole story, oldest-first, one file at a time.
        for s in reversed(sessions):
            _render_session(s, as_json=args.json, header=not args.json)
        return 0

    log_path = Path(sess["path"])
    is_stream = sess["format"] == "stream-json"
    is_opencode = sess["format"] == "opencode"
    is_pi = sess["format"] == "pi"

    if args.follow:
        # Tail the file; stop when the session process is gone OR its identity is
        # denied (a reused pid claiming to be this session would otherwise poll
        # pid_alive() forever, since the reused process really is alive).
        claim = claims.read_claim(cfg.home, key)
        live_pid = claim.get("pid") if claim else None
        verdict = claims.verify_claim(cfg.home, key) if claim else "unknown"
        header_done = args.json
        with log_path.open(encoding="utf-8", errors="replace") as f:
            buf = ""
            while True:
                chunk = f.read(4096)
                if chunk:
                    buf += chunk
                    if not header_done and not (is_stream or is_opencode or is_pi):
                        header_done = True
                        _print_follow_header(sess, log_path)
                    if (is_stream or is_opencode or is_pi) and not args.json:
                        # Emit complete lines only, rendered human-readable
                        while "\n" in buf:
                            line, buf = buf.split("\n", 1)
                            line = line.strip()
                            if not line:
                                continue
                            if is_pi and line.encode().startswith(steplog.PI_NOISE_PREFIXES):
                                continue
                            try:
                                obj = json.loads(line)
                            except json.JSONDecodeError:
                                continue
                            if not header_done and steplog.session_model(log_path)["model"] != "unknown":
                                header_done = True
                                _print_follow_header(sess, log_path)
                            from .view import logs as logs_view
                            if is_pi:
                                steps = logs_view.pi_record_steps(obj)
                            elif is_opencode:
                                steps = logs_view.opencode_record_steps(obj)
                            elif obj.get("type") == "assistant":
                                steps = logs_view.assistant_steps(obj)
                            elif obj.get("type") == "rate_limit_event":
                                steps = [logs_view.rate_limit_line(obj)]
                            elif obj.get("type") == "result":
                                steps = [logs_view.result_line(obj)]
                            else:
                                steps = []
                            for step in steps:
                                print(step)
                    else:
                        sys.stdout.write(chunk)
                        sys.stdout.flush()
                else:
                    if verdict == "denied":
                        break
                    if live_pid and not claims.pid_alive(live_pid):
                        break
                    if not live_pid:
                        break
                    time.sleep(0.25)
        if not header_done:  # log ended without ever naming a model
            _print_follow_header(sess, log_path)
        return 0

    _render_session(sess, as_json=args.json, header=False)
    return 0


def _print_follow_header(sess: dict, log_path: Path) -> None:
    """T-120: the session banner for ``--follow``, printed once the log names its model."""
    print(steplog.format_session_header(sess, steplog.session_outcome(log_path)["outcome"],
                                        steplog.session_model(log_path)))


def _copy_log(log_path: Path) -> None:
    """Stream *log_path* to stdout byte-for-byte without loading it into memory."""
    sys.stdout.flush()
    out = sys.stdout.buffer
    last = b""
    with log_path.open("rb") as f:
        while chunk := f.read(1 << 20):
            out.write(chunk)
            last = chunk[-1:]
    if last and last != b"\n":
        out.write(b"\n")  # keep the next session off this one's last line
    out.flush()


def _render_session(sess: dict, *, as_json: bool, header: bool) -> None:
    """Render one captured session with its own format's renderer (T-119).

    A log pruned/deleted since ``list_sessions`` is skipped with a one-line notice on
    stderr -- never a traceback. ``header`` prefixes id / start ts / format / outcome.
    """
    from . import steplog
    log_path = Path(sess["path"])
    try:
        if not log_path.exists():
            raise FileNotFoundError(log_path)
        outcome = steplog.session_outcome(log_path)["outcome"] if header else None
        if header:
            print(steplog.format_session_header(sess, outcome, steplog.session_model(log_path)))
        if as_json or sess["format"] not in ("stream-json", "opencode", "pi"):
            _copy_log(log_path)
        elif sess["format"] == "pi":
            _render_pi_jsonl(log_path)
        elif sess["format"] == "opencode":
            _render_opencode_jsonl(log_path)
        else:
            _render_stream_jsonl(log_path)
    except FileNotFoundError:
        print(f"(session {sess['session_id']}: log file missing, skipped)", file=sys.stderr)


def cmd_tui(args) -> int:
    try:
        from .tui import main as tui_main
    except ImportError:
        print(
            "textual is not installed. Install it with:\n"
            "  pip install 'maestro-orchestrator[tui]'",
            file=sys.stderr,
        )
        return 2
    return tui_main(args)


def cmd_web(args) -> int:
    try:
        from .web.app import main as web_main
    except ImportError:
        print(
            "the web UI dependencies are not installed. Install them with:\n"
            "  pip install 'maestro-orchestrator[web]'",
            file=sys.stderr,
        )
        return 2
    return web_main(args)


def cmd_prune_logs(args) -> int:
    """[human] delete stale session logs per retention settings (--dry-run to preview)."""
    cfg = _cfg(args)
    if not args.key and not args.all:
        print("error: pass a ticket key or --all", file=sys.stderr)
        return 2
    keys = None if args.all else [args.key]
    result = ops.prune_all_session_logs(cfg, now=store.now_epoch(), dry_run=args.dry_run, keys=keys)
    _print(result)
    return 0


def cmd_backup(args) -> int:
    """Snapshot the irreplaceable state (events/tickets/inbox/config) to a tarball."""
    cfg = _cfg(args)
    if args.list:
        _print({"backup_dir": str(backup.resolve_backup_dir(cfg)),
                "backups": [str(p) for p in backup.list_backups(cfg)]})
        return 0
    path = backup.create_backup(cfg, store.now_epoch())
    _print({"created": str(path)})
    return 0


def cmd_gc_worktrees(args) -> int:
    """[human] list (default) or with --apply remove the worktrees of finished tickets."""
    from . import gc_worktrees
    report = gc_worktrees.gc_worktrees(_cfg(args), apply=args.apply, force=args.force)
    _print(report) if args.json else print(gc_worktrees.render(report))
    return 0


def cmd_local_backup(args) -> int:
    """[agent] AD-6: back up a mode="local" ticket's target dir before writing in place."""
    cfg = _cfg(args)
    archive = ops.local_write_backup(cfg, args.key, actor=args.actor)
    _print({"backed_up": archive})
    return 0


def cmd_worktree(args) -> int:
    """[agent] GA-20: idempotently create/adopt a ticket's worktree and run its
    resolved repo binding's declared `prime` command inside it exactly once.
    Reconciler-only -- never called from dispatch()."""
    cfg = _cfg(args)
    if args.action == "ensure":
        _print(ops.worktree_ensure(cfg, args.key))
        return 0
    raise store.MaestroError(f"worktree: unknown action {args.action!r}")


def cmd_import_linear(args) -> int:
    """[human] T-103: mint a ticket from a Linear issue URL or bare identifier,
    on demand -- no waiting on a dispatcher sync sweep. A malformed
    URL/identifier surfaces as ``error: ...`` via `main`'s own MaestroError
    catch; a re-import of an already-minted key prints a clean no-op instead
    of a duplicate ticket."""
    cfg = _cfg(args)
    result = ops.import_linear(cfg, args.url_or_id)
    _print(result)
    if not result["minted"]:
        print(f"{result['key']} already imported", file=sys.stderr)
    return 0


def cmd_review(args) -> int:
    """[human] T-250: mint (or advance) a review ticket for someone else's PR."""
    cfg = _cfg(args)
    result = human_actions.start_review(cfg, args.pr_url, source=args.source, via="cli",
                                        requested_by=args.requested_by)
    _print(result)
    if not result["started"]:
        print(f"{result['key']}: no new review round ({result['reason']})", file=sys.stderr)
    return 0


def cmd_review_finding(args) -> int:
    """[agent] T-251: record one drafted review comment (file, line, severity, comment)."""
    _print(ops.record_review_finding(_cfg(args), args.key, file=args.file, line=args.line,
                                     severity=args.severity, comment=args.comment))
    return 0


def cmd_review_brief(args) -> int:
    """[agent] T-251: write the review brief and park the ticket in awaiting-human."""
    _print(ops.write_review_brief(_cfg(args), args.key, summary=args.summary, checked=args.checked,
                                  decisions=args.decisions, verdict=args.verdict,
                                  reading_order=args.reading_order))
    return 0


def cmd_sync_tracker(args) -> int:
    """[human] T-110: run a configured tracker's bulk import on demand -- the
    explicit counterpart to the dispatcher's own polled sync tick, whose
    import is now opt-in per tracker (``auto_import``, default off).
    Bypasses both the ``auto_import`` gate and the sync-interval cursor;
    prints how many issues it enqueued into the ``_new`` inbox. Idempotent --
    rerunning it enqueues nothing already imported (the same dedup guard
    ``import_new``/``mint_one`` always use)."""
    cfg = _cfg(args)
    result = ops.sync_tracker(cfg, name=args.name)
    _print(result)
    print(f"imported {result['total']} issue(s)", file=sys.stderr)
    return 0


def cmd_install_commands(args) -> int:
    """GA-15: idempotently install the eight per-phase reconcile command files —
    ``--repo <name>`` copies them into a configured repo's checkout,
    ``--user`` symlinks them into the user commands directory instead (for a
    repo the board doesn't own). Replaces DOGFOOD.md's old "vendor by hand"
    step.

    T-91: the opencode side of either target is gated on ``"opencode" in
    cfg.runner_enabled`` -- ``--all-runners`` opts into installing it anyway
    (e.g. to pre-install before flipping ``runner_enabled``, or for a
    per-ticket ``runner: opencode`` spec on an otherwise claude-only board)."""
    cfg = _cfg(args)
    if bool(args.repo) == bool(args.user):
        print("error: exactly one of --repo <name> or --user is required", file=sys.stderr)
        return 2
    if args.user:
        _print(skills_install.install_user(cfg, force_opencode=args.all_runners))
    else:
        _print(skills_install.install_repo(cfg, args.repo, force_opencode=args.all_runners))
    return 0


def cmd_restore(args) -> int:
    """Restore a backup tarball into the home, then refold snapshots + dashboards."""
    cfg = _cfg(args)
    archive = Path(args.archive) if args.archive else None
    _print(backup.restore_backup(cfg, archive, force=args.force))
    return 0


def _env_key_payload(cfg: Config, key: str) -> dict:
    """The per-ticket `maestro env --key` fields; ValueError when the repo binding is unconfigured."""
    name = repos_mod.bound_repo_name(cfg.home, key)
    if name and name not in cfg.repos:
        raise ValueError(f"{key} is bound to repo '{name}' but no [repos.{name}] table is configured")
    binding = repos_mod.resolve(cfg, cfg.home, key)
    snap = snap_mod.load(cfg.home, key)
    # GA-17: name only -- never resolve() here (that shells `gh auth token` /
    # reads the env var), just the identifier. This is a hot path (every
    # reconciler phase preamble calls `maestro env --key`), so it must stay
    # zero-cost and never touch the secret value.
    gh_credential = credentials.credential_label(binding.gh_account, binding.token_env)
    disallowed_tools = disp.MERGE_DENYLIST + disp.phase_denylist(snap.phase, snap.kind)
    # RF-2: same per-key spawn-arg resolution `dispatch()` uses right before
    # `sessions.spawn` -- surfaced here so `make reconcile` (and any human
    # inspecting a ticket) sees exactly what a real spawn would resolve to.
    model, effort = disp._resolve_model_effort(cfg, key)
    runner, runner_model = disp.resolve_runner(cfg, key, snap.phase)
    # T-132: deterministic, PATH-lookup + marker-file check -- no `gt`
    # subprocess of its own, see repos.resolve_stack_tool's docstring.
    stack_tool = repos_mod.resolve_stack_tool(binding)
    return {"repo": binding.name, "repo_path": binding.path, "slug": binding.slug,
            "base_branch": binding.base_branch, "branch_prefix": binding.branch_prefix,
            "mode": binding.mode, "gh_credential": gh_credential, "prime": binding.prime,
            "reconcile_command": disp.resolve_reconcile_command(cfg, snap.phase, snap.kind),
            "disallowed_tools": disallowed_tools,
            "model": model, "effort": effort,
            "runner": runner, "runner_model": runner_model,
            "kind": snap.kind,
            "display_key": snap.display_key,
            # T-96 AC4: surface the resolved test-verification knobs a
            # `test:` annotation's presence gate actually uses, so a
            # human/agent can see what the language guard is checking
            # against without reading config.toml directly.
            "language": binding.language, "test_command": binding.test_command,
            "lint_command": binding.lint_command,
            "allowed_paths": binding.allowed_paths,
            "qa_skill": binding.qa_skill,
            "stack_tool": stack_tool}


def _env_home_payload(cfg: Config) -> dict:
    """The board-wide key-less `maestro env` fields."""
    return {"home": str(cfg.home), "board": store.board_state(cfg.home),
            "repo_path": cfg.repo_path,
            "branch_prefix": cfg.branch_prefix, "reconcile_command": cfg.reconcile_command,
            "max_concurrency": cfg.max_concurrency, "max_impl_turns": cfg.max_impl_turns,
            "qa_standards_axis": cfg.qa_standards_axis, "providers": cfg.providers,
            "spawn_floor_s": disp.spawn_floor(cfg),
            "no_output_timeout": cfg.no_output_timeout,
            "runner": cfg.runner, "runner_model": cfg.runner_model,
            "runner_enabled": cfg.runner_enabled}


def cmd_env(args) -> int:
    """Resolved config essentials — used by the reconcile skill to find the repo."""
    cfg = _cfg(args)
    key = getattr(args, "key", None)
    if not key:
        _print(_env_home_payload(cfg))
        return 0
    try:
        _print(_env_key_payload(cfg, key))
    except ValueError as e:
        print(f"error: {e}", file=sys.stderr)
        return 1
    return 0


def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(prog="maestro", description="Per-ticket reconciler orchestrator.")
    p.add_argument("--home", help="MAESTRO_HOME (default: $MAESTRO_HOME or ~/.maestro)")
    sub = p.add_subparsers(dest="cmd", required=True)

    def add(name, fn, help=""):
        sp = sub.add_parser(name, help=help)
        sp.set_defaults(func=fn)
        return sp

    add("init", cmd_init, "scaffold a maestro home + config")

    sp = add("create", cmd_create, "queue a new ticket (no args = interactive)")
    sp.add_argument("title", nargs="?", default=None,
                    help="ticket title; omit for guided interactive flow")
    sp.add_argument("--title", dest="title_flag", default=None,
                    help="ticket title, as a flag (alias for the positional title)")
    sp.add_argument("--key")
    sp.add_argument("--priority", type=int, default=3); sp.add_argument("--intent")
    sp.add_argument("--kind", default=None, help="ticket kind (e.g. research, implementation)")
    sp.add_argument("--model", default=None, help="model override for this ticket's reconciler")
    sp.add_argument("--effort", default=None, help="effort override (low/medium/high/xhigh/max)")
    sp.add_argument("--notes", default=None, help="text for the ## Notes section")
    sp.add_argument("--ac", action="append", default=None, metavar="TEXT",
                    help="an acceptance criterion, kept verbatim (repeatable); "
                         "without one, ACs are drafted automatically")
    sp.add_argument("--depends-on", dest="depends_on", nargs="+", default=None,
                    metavar="KEY", help="ticket keys this ticket depends on")
    sp.add_argument("--repo", default=None,
                    help="[repos.<name>] binding for this ticket's reconciler")
    sp.add_argument("--json", action="store_true",
                    help="mint synchronously (bypassing the _new inbox) and print "
                         "the assigned key as JSON: {\"key\": ...}")
    sp.add_argument("--runner", default=None,
                    help="non-default runner for this ticket's `implementing` step "
                         "(e.g. opencode); requires board config `runner_enabled` to admit it")
    sp.add_argument("--runner-model", dest="runner_model", default=None,
                    help="model override passed to --runner (never validated at create time)")
    sp.add_argument("--no-nudge", action="store_true", dest="no_nudge",
                    help="skip in-process dispatch nudge after queuing")

    sp = add("ans", cmd_ans, "answer a ticket's open question")
    sp.add_argument("key"); sp.add_argument("text"); sp.add_argument("--qid")
    sp.add_argument("--no-nudge", action="store_true", dest="no_nudge",
                    help="skip in-process dispatch nudge after answering")

    sp = add("answer", cmd_answer, "interactive walkthrough of all open questions")
    sp.add_argument("key", nargs="?", default=None, help="scope to one ticket (default: all)")

    sp = add("cmd", cmd_cmd, "send an arbitrary command (retry/discard/...)")
    sp.add_argument("key"); sp.add_argument("command"); sp.add_argument("rest", nargs="*")
    sp.add_argument("--no-nudge", action="store_true", dest="no_nudge",
                    help="skip in-process dispatch nudge after sending command")

    add("status", cmd_status, "summary of all tickets")
    sp = add("reviews", cmd_reviews, "[human] list inbound PR reviews; `reviews show|rereview|retry <key>` for one")
    sp.add_argument("rest", nargs="*", help="`show <key>`, `rereview <key>` (new commits) or `retry <key>` (blocked)")
    sp.add_argument("--json", action="store_true"); sp.add_argument("--all", action="store_true",
                                                                    help="include closed reviews")
    sp = add("show", cmd_show, "snapshot + events for one ticket")
    sp.add_argument("key"); sp.add_argument("--tail", type=int, default=12)
    sp = add("logs", cmd_logs, "view captured session logs for a ticket")
    sp.add_argument("key", nargs="?", default=None)
    sp.add_argument("--key", dest="key_flag", default=None, help="ticket key (alternative to positional)")
    sp.add_argument("--list", action="store_true", help="list sessions newest-first")
    sp.add_argument("--session", help="select a specific session_id (with --summary: print its digest)")
    sp.add_argument("--follow", action="store_true", help="tail the live session log")
    sp.add_argument("--json", action="store_true", help="emit raw stream-jsonl lines (with --summary: the view-model)")
    sp.add_argument("--summary", action="store_true", help="per-round history from events only (works after logs are pruned)")
    add("runners", cmd_runners, "which local models can drive an agent (claude + tool-capable ollama + pi)")
    sp = add("runner", cmd_runner,
             "[human] change a ticket's runner/runner-model before implementation begins")
    sp.add_argument("key")
    sp.add_argument("--runner", default=None, help="non-default runner for the `implementing` step")
    sp.add_argument("--runner-model", dest="runner_model", default=None,
                    help="model override passed to --runner")
    sp = add("spec-set", cmd_spec_set,
             "[human] set a ticket's spec priority/dependsOn (validated: no unknown key, self-dep or cycle)")
    sp.add_argument("key")
    sp.add_argument("--priority", default=None, help="integer >= 0")
    sp.add_argument("--depends-on", dest="depends_on", default=None,
                    help="comma-separated ticket keys; '' clears the list")
    sp = add("stack", cmd_stack,
             "[human] start a ticket on its one unfinished dependency's branch instead of waiting for it")
    sp.add_argument("key")
    sp = add("add-ac", cmd_add_ac,
             "append a new '- [ ] <text>' acceptance criterion to a ticket's spec")
    sp.add_argument("key")
    sp.add_argument("text", help="the acceptance-criterion text (may carry a trailing "
                                  "'(test: ...)'/'(check: ...)' annotation)")
    sp = add("trigger-post-qa", cmd_trigger_post_qa,
             "[human] manually fire this ticket's post_qa_skill now, bypassing its gates")
    sp.add_argument("key")
    sp.add_argument("--pr", type=int, default=None,
                    help="target one stack entry by PR number (default: the currently-tracked PR)")
    sp = add("doctor", cmd_doctor, "fleet health (heartbeat, dead-letters, spawn-rate runaway)")
    sp.add_argument("--strict", action="store_true",
                    help="exit 1 when any check is not ok (default: only the runaway check gates exit code)")

    sp = add("why", cmd_why, "recent dispatcher decisions for one key (derived/dispatch.jsonl tail)")
    sp.add_argument("key")
    sp.add_argument("--tail", type=int, default=20, help="how many recent sweep decisions to show")

    sp = add("scorecard", cmd_scorecard,
             "print the answer->route label scorecard, or `tickets` outcomes per repo and month, `friction` tool failures, or `reward` scores")
    sp.add_argument("kind", choices=["answers", "tickets", "friction", "reward"], nargs="?", default="answers",
                    help="'answers' (label scorecard), 'tickets' (per-repo/month outcomes) or "
                         "'friction' (tool-failure signatures, writes derived/FRICTION.md) or "
                         "'reward' (one score per ticket and session, read-only)")
    sp.add_argument("--cutoff", default=None,
                    help="tickets only: fold the logs as of this ISO timestamp (UTC if naive)")

    rl = sub.add_parser("rl", help="build reinforcement-learning tasks from repo history")
    rl_sub = rl.add_subparsers(dest="rl_cmd", required=True)
    rl_tasks = rl_sub.add_parser("tasks", help="task manifests")
    tasks_sub = rl_tasks.add_subparsers(dest="rl_tasks_cmd", required=True)
    sp = tasks_sub.add_parser("build", help="write one JSON line per merged ticket commit that adds a test file")
    sp.set_defaults(func=cmd_rl_tasks_build)
    sp.add_argument("--repo", required=True, help="path of the repo to read")
    sp.add_argument("--out", required=True, help="manifest file to write (JSONL)")
    sp.add_argument("--validate", action="store_true",
                    help="run each task's added tests: they must fail at the parent and pass at the commit")

    run_sp = tasks_sub.add_parser("run", help="run one task as an episode and grade it with its hidden tests")
    run_sp.set_defaults(func=cmd_rl_tasks_run)
    run_sp.add_argument("--task", required=True, help="ticket key of the manifest row")
    run_sp.add_argument("--out", default=None,
                        help="home to build into, empty or absent (default: a new temporary directory)")
    base_sp = tasks_sub.add_parser("baseline", help="roll out a split under hard caps and report the pass rate")
    base_sp.set_defaults(func=cmd_rl_tasks_baseline)
    base_sp.add_argument("--split", required=True, choices=["held-out", "heldout", "train"])
    base_sp.add_argument("--max-usd", type=float, required=True, help="cap on the run directory's session cost")
    base_sp.add_argument("--max-rollouts", type=int, required=True, help="cap on the run directory's rollouts")
    base_sp.add_argument("--repeats", type=int, default=1, help="rollouts per task, run round-robin (default 1)")
    base_sp.add_argument("--run-dir", default=None,
                         help="ledger and episode homes; re-running resumes (default: <manifest>.<split>.run)")
    for sp in (run_sp, base_sp):
        sp.add_argument("manifest", help="manifest written by `rl tasks build`")
        sp.add_argument("--repo", default=None, help="repo the manifest was built from (default: the default binding)")
        sp.add_argument("--max-steps", type=int, default=20, help="reconcile steps per episode (default 20)")
        sp.add_argument("--timeout", type=float, default=3600.0, help="seconds per episode (default 3600)")

    sp = rl_sub.add_parser("evolve", help="propose edits to a reconcile skill and keep those that win on held-out tasks")
    sp.set_defaults(func=cmd_rl_evolve)
    sp.add_argument("manifest", help="manifest written by `rl tasks build`")
    sp.add_argument("--phase", required=True, help="skill to evolve: implementing")
    sp.add_argument("--max-usd", type=float, required=True, help="cap on the run directory's session cost")
    sp.add_argument("--max-rollouts", type=int, required=True, help="cap on the run directory's rollouts")
    sp.add_argument("--iterations", type=int, default=5, help="proposals at most (default 5)")
    sp.add_argument("--proposer-model", default=None, help="model of the proposer (default: research_model)")
    sp.add_argument("--run-dir", default=None,
                    help="ledger, homes, patch and report; re-running resumes (default: <manifest>.evolve-<phase>.run)")
    sp.add_argument("--repo", default=None, help="repo the manifest was built from (default: the default binding)")
    sp.add_argument("--max-steps", type=int, default=20, help="reconcile steps per episode (default 20)")
    sp.add_argument("--timeout", type=float, default=3600.0, help="seconds per episode or proposal (default 3600)")

    sp = rl_sub.add_parser("qa-calibrate", help="measure whether QA fails a diff with a seeded fault and passes the same diff untouched")
    sp.set_defaults(func=cmd_rl_qa_calibrate)
    sp.add_argument("manifest", help="manifest written by `rl tasks build`")
    sp.add_argument("--max-usd", type=float, required=True, help="cap on the run directory's session cost")
    sp.add_argument("--max-rollouts", type=int, required=True, help="cap on the run directory's episodes")
    sp.add_argument("--model", default=None, help="QA model (default: the config's reconcile_model)")
    sp.add_argument("--seed", type=int, default=0, help="seed choosing the hunk to drop (default 0)")
    sp.add_argument("--run-dir", default=None,
                    help="ledger and episode homes; re-running resumes (default: <manifest>.qa.run)")
    sp.add_argument("--repo", default=None, help="repo the manifest was built from (default: the default binding)")
    sp.add_argument("--max-steps", type=int, default=5, help="QA steps per episode (default 5)")
    sp.add_argument("--timeout", type=float, default=3600.0, help="seconds per episode (default 3600)")

    sp = add("replay", cmd_replay, "[human] build a fresh home holding one ticket as it stood at an event seq")
    sp.add_argument("key")
    sp.add_argument("--at-seq", type=int, required=True, dest="at_seq", help="last event seq to include")
    sp.add_argument("--out", required=True, help="directory to build into: empty or absent, outside this home")
    sp.add_argument("--run", action="store_true",
                    help="run one reconciler step in the built home, gh stubbed, and print the episode record")
    sp.add_argument("--repeat", type=int, default=None,
                    help="with --run: K episodes one after another, in <out>/ep-1..K when K > 1")
    sp.add_argument("--timeout", type=float, default=None,
                    help="with --run: seconds per episode (default 1800)")

    sp = add("ratelimit", cmd_ratelimit, "show/clear the fleet-wide rate-limit pause")
    sp.add_argument("--clear", action="store_true", help="remove any active pause")

    sp = add("dispatch", cmd_dispatch, "one dispatcher sweep (launchd calls this)")
    sp.add_argument("--dry-run", action="store_true",
                    help="preview only: report would_mint/would_spawn, no writes "
                         "except regenerated dashboards (see what WOULD happen, no "
                         "sessions launched, nothing minted, ledger/attempts untouched)")
    sp.add_argument("--model", default=None, help="override reconcile_model from config")
    sp.add_argument("--key", dest="keys", action="append", metavar="KEY",
                    help="restrict this sweep's candidate set to only the named ticket(s), "
                         "so due-checking/throttling/claims/the spawn ledger all behave "
                         "normally but scoped to just them -- repeatable (--key A --key B) "
                         "or comma-separated (--key A,B); composes with --dry-run and "
                         "--model. A throttled target idles instead of substituting a "
                         "different due key (unrestricted sweeps keep today's "
                         "substitution). Nothing is minted from the _new inbox on a "
                         "--key sweep, and an unknown key is a clear error, not a silent "
                         "empty sweep. For a foreground single-step reconcile of an "
                         "already-due ticket instead of a real sweep, see `make reconcile "
                         "KEY=...`.")
    add("project", cmd_project, "regenerate dashboards")
    sp = add("env", cmd_env, "resolved config (home, repo_path, ...)")
    sp.add_argument("--key", default=None,
                    help="resolve one ticket's repo binding instead of the bare config")

    sp = add("schedule", cmd_schedule,
             "list/add/edit/rm/enable/disable config-declared [[scheduled]] tasks")
    sp.add_argument("action", choices=["list", "add", "edit", "rm", "enable", "disable"],
                    nargs="?", default="list")
    sp.add_argument("name", nargs="?", default=None,
                    help="task name (required for add/edit/rm/enable/disable)")
    sp.add_argument("--prompt", default=None, help="add/edit: the minted ticket's intent")
    sp.add_argument("--every", default=None,
                    help="add/edit: interval cadence, e.g. 30m/6h/24h/seconds "
                         "(exactly one of --every/--cron)")
    sp.add_argument("--cron", default=None,
                    help="add/edit: 5-field cron expression, e.g. '0 9 * * 1' "
                         "(exactly one of --every/--cron)")
    sp.add_argument("--tz", default=None,
                    help="add/edit: IANA timezone for --cron (default: UTC)")
    sp.add_argument("--kind", default=None, choices=["implementation", "research"])
    sp.add_argument("--priority", type=int, default=None)
    sp.add_argument("--prefix", default=None, help="minted keys become PREFIX-1, PREFIX-2, …")
    sp.add_argument("--title", default=None)
    sp.add_argument("--repo", default=None, help="must match a [repos.<name>] table")
    sp.add_argument("--model", default=None)
    sp.add_argument("--effort", default=None)
    sp.add_argument("--notes", default=None)
    sp.add_argument("--depends-on", dest="depends_on", nargs="+", default=None, metavar="KEY")
    sp.add_argument("--runner", default=None, help="non-default runner for the minted ticket")
    sp.add_argument("--runner-model", dest="runner_model", default=None,
                    help="model override passed to --runner")
    sp.add_argument("--max-open", dest="max_open", type=int, default=None, metavar="N",
                    help="add/edit: open tickets this task may hold (default 1; 0 = no cap); "
                         "a due slot at the cap is skipped")
    sp.add_argument("--ac", dest="acs", action="append", default=None, metavar="TEXT",
                    help="add/edit: an acceptance criterion for every minted ticket (repeatable)")
    sp.add_argument("--enabled", dest="enabled", action="store_true", default=None)
    sp.add_argument("--disabled", dest="enabled", action="store_false", default=None)

    sp = add("prune-logs", cmd_prune_logs, "[human] delete stale session logs per retention settings")
    sp.add_argument("key", nargs="?", default=None, help="prune only this ticket's logs")
    sp.add_argument("--all", action="store_true", help="prune every key reachable under agent-logs/")
    sp.add_argument("--dry-run", action="store_true", help="report what would be pruned; delete nothing")

    sp = add("backup", cmd_backup, "snapshot events/tickets/inbox/config to a tarball")
    sp.add_argument("--list", action="store_true",
                    help="list existing backups instead of creating one")
    sp = add("gc-worktrees", cmd_gc_worktrees,
             "[human] list leftover worktrees of finished tickets; --apply removes them")
    sp.add_argument("--apply", action="store_true", help="remove them (default: list only)")
    sp.add_argument("--force", action="store_true",
                    help="also remove dirty worktrees and non-git leftover dirs")
    sp.add_argument("--json", action="store_true", help="emit JSON")
    sp = add("local-backup", cmd_local_backup,
             "[agent] back up a mode=\"local\" ticket's target dir before writing in place")
    sp.add_argument("key"); sp.add_argument("--actor", default="reconciler")
    sp = add("worktree", cmd_worktree,
             "[agent] idempotently create/adopt a ticket's worktree and run its repo's `prime`")
    sp.add_argument("action", choices=["ensure"])
    sp.add_argument("key")
    sp = add("import-linear", cmd_import_linear,
             "[human] mint a ticket from a Linear issue URL or bare identifier (LINEAR-<id>)")
    sp.add_argument("url_or_id", metavar="URL_OR_ID",
                    help="a Linear issue URL (https://linear.app/<org>/issue/<id>/...) or bare identifier (e.g. ENG-123)")
    sp = add("review", cmd_review,
             "[human] mint a review ticket for someone else's PR and check its head out")
    sp.add_argument("pr_url", metavar="PR_URL", help="https://github.com/<owner>/<repo>/pull/<n>")
    sp.add_argument("--source", default=None, help="optional link to where the PR was raised (e.g. a chat permalink)")
    sp.add_argument("--requested-by", default=None, metavar="NAME", help="who asked for the review")
    sp = add("review-finding", cmd_review_finding,
             "[agent] record one drafted review comment on a review ticket's PR head")
    sp.add_argument("key")
    sp.add_argument("--file", required=True)
    sp.add_argument("--line", type=int, required=True)
    sp.add_argument("--severity", required=True, choices=ops.REVIEW_SEVERITIES)
    sp.add_argument("--comment", required=True, help="drafted to be posted as is")
    sp = add("review-brief", cmd_review_brief,
             "[agent] write a review ticket's brief and hand it to the human (awaiting-human)")
    sp.add_argument("key")
    sp.add_argument("--summary", required=True, help="what the PR does")
    sp.add_argument("--checked", required=True, help="what was checked: tests, claims vs diff")
    sp.add_argument("--decisions", required=True, help="the decisions only the human can make")
    sp.add_argument("--verdict", required=True, choices=ops.REVIEW_VERDICTS)
    sp.add_argument("--reading-order", required=True, dest="reading_order",
                    help="the order to read the files in")
    sp = add("sync-tracker", cmd_sync_tracker,
             "[human] run a configured tracker's bulk import on demand (bypasses auto_import + the sync cursor)")
    sp.add_argument("--name", default=None,
                    help="tracker name to sync (default: every configured tracker)")
    sp = add("install-commands", cmd_install_commands,
             "install the eight per-phase maestro-reconcile-*.md commands into a repo or user dir")
    sp.add_argument("--repo", default=None,
                    help="[repos.<name>] (or 'default' for the legacy repo_path) to copy into")
    sp.add_argument("--user", action="store_true",
                    help="symlink into the user commands directory instead of a repo checkout")
    sp.add_argument("--all-runners", action="store_true",
                    help="also install the opencode payload even if runner_enabled doesn't admit it yet")

    sp = add("restore", cmd_restore, "restore a backup tarball into the home")
    sp.add_argument("archive", nargs="?", default=None,
                    help="tarball path to restore (default: latest)")
    sp.add_argument("--force", action="store_true",
                    help="overwrite a non-empty events/ or tickets/")

    sp = add("fleet", cmd_fleet,
             "manage the launchd dispatcher (up/down/status) and the pause kill switch")
    sp.description = (
        "pause/resume stop the DISPATCHER from minting or spawning NEW reconcilers; "
        "they do not touch sessions already running (see a T-13 watchdog for that) "
        "and do not unload the launchd agent (use 'fleet down' for that)."
    )
    sp.add_argument("action", choices=["up", "down", "status", "pause", "resume"])
    sp.add_argument("--interval", type=int, default=300, help="dispatch cadence (seconds)")
    sp.add_argument("--for", dest="for_", default=None,
                    help="pause [action=pause] for a duration (30m/6h/24h/7d/seconds)")
    sp.add_argument("--until", default=None,
                    help="pause [action=pause] until a bare epoch or ISO-8601 timestamp")
    sp.add_argument("--reason", default=None, help="pause [action=pause] reason")

    sp = add("hold", cmd_hold, "[human] hold a ticket: never spawn it until unheld/expired")
    sp.add_argument("key", nargs="?", default=None)
    sp.add_argument("--list", action="store_true", help="list held keys")
    sp.add_argument("--for", dest="for_", default=None, help="duration (30m/2h/7d/seconds)")
    sp.add_argument("--until", default=None, help="bare epoch or ISO-8601 timestamp")
    sp.add_argument("--reason", default=None)
    sp = add("unhold", cmd_unhold, "[human] release a ticket's hold"); sp.add_argument("key")

    sp = add("reviewed", cmd_reviewed,
             "[human] mark a review ticket as already reviewed: moves it to done")
    sp.add_argument("key")

    sp = add("stop", cmd_stop,
             "[human] SIGTERM a key's live session (no Failed event; refuses unless the claim's "
             "process is confirmed). Note: the ticket is usually due again next sweep and respawns "
             "unless held; repeated stops at one observed_seq count toward max_spawn_attempts")
    sp.add_argument("key"); sp.add_argument("--wait", type=float, default=10.0,
                    help="seconds to wait for the process to exit (never escalates to SIGKILL)")

    sp = add("snapshot", cmd_snapshot, "[agent] folded snapshot"); sp.add_argument("key")
    sp = add("events", cmd_events, "[agent] event log"); sp.add_argument("key"); sp.add_argument("--since", type=int, default=0)

    sp = add("append", cmd_append, "[agent] append a raw event")
    sp.add_argument("key"); sp.add_argument("--type", required=True)
    sp.add_argument("--payload"); sp.add_argument("--step-id"); sp.add_argument("--expect", type=int)
    sp.add_argument("--actor", default="reconciler")

    sp = add("set-phase", cmd_set_phase, "[agent] advance phase")
    sp.add_argument("key"); sp.add_argument("phase", choices=[p.value for p in Phase])
    sp.add_argument("--reason"); sp.add_argument("--requeue", type=int); sp.add_argument("--actor", default="reconciler")
    sp.add_argument("--force", action="store_true",
                     help="override the AC-verification gate on awaiting-ci (records --actor as forced_by)")
    sp.add_argument("--expect", type=int,
                     help="fencing CAS: the observed_seq this decision was folded from -- "
                          "rejects (StaleAppendError, non-zero exit) if the log moved on since")

    sp = add("ask", cmd_ask, "[agent] ask the human, go to awaiting-human")
    sp.add_argument("key")
    sp.add_argument("text", nargs="?", default=None,
                     help="single-question text (omit when using --question)")
    sp.add_argument("--qid")
    sp.add_argument("--question", dest="questions", action="append", nargs="+",
                     metavar="TEXT RECOMMENDED QID [KIND]",
                     help="repeatable: post one question of a multi-question frontier round "
                          "in this single call -- pass '' for RECOMMENDED when that question "
                          "has no recommended answer, and '' for QID to auto-derive it (only "
                          "give an explicit QID when a later step routes on its prefix, e.g. "
                          "research-approval-<key>). An optional 4th value, KIND, declares what "
                          "accepting RECOMMENDED means: 'proceed' (a pickup approval or an "
                          "in-scope design choice) or 'other' (anything else, e.g. reject/close) "
                          "-- omit it (or the whole 4th value) to record no kind. Mutually "
                          "exclusive with TEXT/--qid.")
    sp.add_argument("--actor", default="reconciler")

    sp = add("fold-inbox", cmd_fold_inbox, "[agent] fold pending human commands into events")
    sp.add_argument("key")
    sp = add("slack-cursor", cmd_slack_cursor,
             "[agent] print the Slack watcher's message cursor (ts to read newer messages from)")
    sp = add("slack-intake", cmd_slack_intake,
             "[agent] file reviews from a JSON list of Slack messages (stdin or --file); "
             "only direct @mentions of the configured user with a PR link count")
    sp.add_argument("--file", default=None, help="read the JSON list from this file instead of stdin")
    sp = add("inbox-ack", cmd_inbox_ack, "[agent] advance inbox cursor (after phase advance)")
    sp.add_argument("key")
    sp = add("observe-spec", cmd_observe_spec, "[agent] record current spec hash"); sp.add_argument("key"); sp.add_argument("--actor", default="reconciler")
    sp = add("locate", cmd_locate,
             "[agent] compute/refresh file+symbol hints for a ticket, or --eval the ranker against merged tickets")
    sp.add_argument("key", nargs="?", default=None,
                     help="ticket key (required unless --eval); also --eval's optional repo-binding key")
    sp.add_argument("--eval", action="store_true", help="read-only replay against merged-commit history")
    sp.add_argument("--n", type=int, default=None, help="--eval: cap the number of merged commits replayed")
    sp = add("requeue", cmd_requeue, "[agent] schedule a re-wake")
    sp.add_argument("key"); sp.add_argument("seconds", type=int); sp.add_argument("--actor", default="reconciler")
    sp = add("fail", cmd_fail, "[agent] record failure (backoff or dead-letter)")
    sp.add_argument("key"); sp.add_argument("error"); sp.add_argument("--actor", default="reconciler")
    sp = add("impl-turn", cmd_impl_turn,
             "[agent] record one implementing turn; parks the ticket past max_impl_turns")
    sp.add_argument("key"); sp.add_argument("--role", default="implementer")
    sp.add_argument("--actor", default="reconciler")
    sp = add("pr-size", cmd_pr_size,
             "[agent] report this ticket's lines-changed vs base and whether it exceeds pr_split_threshold")
    sp.add_argument("key")

    sp = add("sync-base", cmd_sync_base,
             "[agent] sync the worktree with the remote PR branch and base; reports clean or conflicted")
    sp.add_argument("key")
    sp = add("open-pr", cmd_open_pr,
             "[agent] push and create or adopt the draft PR (or --stack), recording PrOpened")
    sp.add_argument("key"); sp.add_argument("--title"); sp.add_argument("--body")
    sp.add_argument("--stack", help="JSON list of {title, body, sha} entries, root first (sha omitted on the last)")
    sp.add_argument("--actor", default="reconciler")
    sp = add("handoff", cmd_handoff,
             "[agent] set the next phase (qa or awaiting-ci) from the implementing round and pr_draft")
    sp.add_argument("key"); sp.add_argument("--actor", default="reconciler")
    sp.add_argument("--summary", help="what this round did, addressed or declined, and why "
                                      "(appended to the PhaseChanged reason)")

    sp = add("verify-ac", cmd_verify_ac, "[agent] attest AC #n with structured evidence (content-hash keyed)")
    sp.add_argument("key"); sp.add_argument("--ac", type=int, required=True, dest="ac")
    sp.add_argument("--what", required=True, help="what was run (e.g. a command or test)")
    sp.add_argument("--where", required=True, help="where it ran (file:line or test name)")
    sp.add_argument("--result", required=True, help="the observed result (e.g. PASSED, output excerpt)")
    sp.add_argument("--actor", default="reconciler")

    sp = add("reply-review", cmd_reply_review,
             "[agent] reply to a PR review comment in its own thread (T-128), idempotent per "
             "(comment id, tree sha)")
    sp.add_argument("key"); sp.add_argument("--comment-id", required=True, dest="comment_id",
                     help="'inline-<id>' for a threaded inline comment, else a review/plain id")
    sp.add_argument("--body", required=True,
                     help="1-3 plain sentences: what changed or why not, plus the commit sha "
                          "(<=600 chars, no internal jargon)")
    sp.add_argument("--actor", default="reconciler")

    sp = add("capture-tests", cmd_capture_tests,
             "[agent] run test_command for real and record the result (RB-12 implementing->qa gate)")
    sp.add_argument("key"); sp.add_argument("--actor", default="reconciler")

    sp = add("brief", cmd_brief,
             "[agent] one-call implementing preamble: env, snapshot, spec, dossier and only this round's instructions")
    sp.add_argument("key")
    sp.add_argument("--round", choices=implementing_brief.OVERRIDES,
                    help="print this round's instructions instead of the classified one")
    sp.add_argument("--actor", default="reconciler")

    sp = add("qa-brief", cmd_qa_brief,
             "[agent] mint the QA hand-off packet (AC list + diff) for one ticket")
    sp.add_argument("key")

    sp = add("qa-verdict", cmd_qa_verdict,
             "[agent] record an independent QA pass/fail verdict for AC #n (content-hash keyed)")
    sp.add_argument("key"); sp.add_argument("--ac", type=int, required=True, dest="ac")
    sp.add_argument("--verdict", required=True, choices=sorted(ops.QA_VERDICTS))
    sp.add_argument("--evidence", required=True); sp.add_argument("--actor", default="reconciler-qa")
    sp.add_argument("--axis", default="spec", choices=sorted(ops.QA_AXES),
                    help="which QA axis this verdict belongs to (default: spec, gates "
                         "awaiting-ci; standards is advisory-only, T-23)")

    sp = add("finalize", cmd_finalize, "[agent] tombstone a finished ticket"); sp.add_argument("key"); sp.add_argument("--actor", default="reconciler")
    sp = add("compact", cmd_compact, "fold pre-snapshot events into archive"); sp.add_argument("key")
    sp = add("archive-done", cmd_archive_done, "[maintenance] move DONE tickets out of the active scan")
    sp.add_argument("--after", type=float, default=0, help="grace period in seconds since the ticket's last event")
    sp = add("checked", cmd_checked,
             "[agent] record a genuine no-op: this step ran to completion and found "
             "nothing due (RB-10) -- call immediately before `maestro release`")
    sp.add_argument("key"); sp.add_argument("--actor", default="reconciler")
    sp = add("release", cmd_release, "[agent] drop this ticket's claim on exit"); sp.add_argument("key")

    sp = add("claims", cmd_claims, "list claim files with verified identity (key/pid/age/verdict)")
    sp.add_argument("--purge", action="store_true", help="release denied and over-age claims")

    sp = add("check-conflicts", cmd_check_conflicts,
             "[agent] route to implementing for auto-resolution if PR is CONFLICTING (idempotent)")
    sp.add_argument("key")
    sp.add_argument("pr_number", type=int)
    sp.add_argument("state", help="mergeable state from gh (CONFLICTING|MERGEABLE|UNKNOWN)")
    sp.add_argument("--actor", default="reconciler")

    sp = add("check-merged", cmd_check_merged,
             "[agent] finalize if PR state is MERGED — callable from any phase (idempotent)")
    sp.add_argument("key")
    sp.add_argument("state", help="GitHub PR state (MERGED|OPEN|CLOSED)")
    sp.add_argument("--actor", default="reconciler")

    sp = add("fold-steps", cmd_fold_steps, "[agent] fold stream steps into IMPL_STEP events")
    sp.add_argument("key")
    sp.add_argument("--log", default=None, help="path to a specific stream.jsonl (default: current claim log)")

    add("tui", cmd_tui, "launch the interactive TUI (requires [tui] extra)")

    sp = add("web", cmd_web, "serve the web UI (requires [web] extra)")
    sp.add_argument("--host", default="127.0.0.1", help="bind address (default 127.0.0.1)")
    sp.add_argument("--port", type=int, default=8765, help="bind port (default 8765)")
    sp.add_argument("--read-only", action="store_true",
                    help="disable every state-changing route and hide action buttons")
    sp.add_argument("--allow-remote-writes", action="store_true",
                    help="permit state-changing routes when bound to a non-loopback address")
    return p


def main(argv=None) -> int:
    args = build_parser().parse_args(argv)
    err = _empty_key_error(args)
    if err:
        print(f"error: {err}", file=sys.stderr)
        return 2
    try:
        return args.func(args)
    except store.MaestroError as e:
        print(f"error: {e}", file=sys.stderr)
        return 2


def _empty_key_error(args) -> str | None:
    """T-66: a ticket key is either a real key or absent (``None``/omitted,
    meaning "board-wide" or "all tickets" for the handful of verbs that allow
    that) -- an explicit empty string is neither, and must be a hard, clear
    error at the CLI boundary rather than silently degrading to the board-wide
    or "all" behavior. This is exactly what let the opencode reconciler start
    guessing (spec Notes): ``KEY=""`` looked survivable instead of stopping.
    Checked centrally here (once, before any ``cmd_*`` dispatch) rather than
    in each ``cmd_*`` so every current and future key-taking verb is covered
    uniformly -- ``key``/``keys``/``key_flag`` are the only attribute names
    any subcommand's parser binds a ticket key to (see ``build_parser``)."""
    key = getattr(args, "key", None)
    if isinstance(key, str) and key == "":
        return "a ticket key is required, got an empty string"
    key_flag = getattr(args, "key_flag", None)
    if isinstance(key_flag, str) and key_flag == "":
        return "a ticket key is required, got an empty string"
    keys = getattr(args, "keys", None)
    if keys and any(isinstance(k, str) and k == "" for k in keys):
        return "a ticket key is required, got an empty string"
    return None


if __name__ == "__main__":
    raise SystemExit(main())
