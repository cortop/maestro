"""Project-agnostic configuration.

NOTHING about any specific tracker, repo, or workflow is hardcoded in the package.
A project supplies a ``config.toml`` in its MAESTRO_HOME. Providers are named here
and resolved at runtime, so the same maestro core drives Jira+GitHub, Linear+GitLab,
or a pure-local todo list.
"""
from __future__ import annotations

import json
import re
import string
import tomllib
from dataclasses import dataclass, field
from pathlib import Path

from . import schedule, store, testlang


@dataclass
class Config:
    home: Path

    # --- spawn & concurrency ---
    backoff_base: int = 30                 # seconds; exp backoff on transient failure
    backoff_cap: int = 3600
    # RB-11: threshold shared by `maestro doctor`'s per-key burn WARN (byte-identical
    # `Failed` text, or spawns piling up with `observed_seq` frozen -- see burn.py) AND,
    # if it trips, `burn.should_park`'s dead-letter park -- a per-key rate cap distinct
    # from the fleet-wide `runaway_spawns_per_hour`/`daily_spend_ceiling_usd` gates
    # (the 2026-08-14 T-55/T-56 incident: $1.40/hr per key, weeks from either ceiling).
    # 0 disables both the WARN and the park.
    burn_repeat_threshold: int = 5
    # GA-11: enforced (not advisory) fleet-wide daily spend ceiling, folded from
    # session logs' `total_cost_usd` by maestro/spend.py. None = no ceiling. Surfaced
    # by `maestro doctor` and the TUI fleet panel alongside today's actual spend.
    daily_spend_ceiling_usd: float | None = None
    max_concurrency: int = 12
    # Cumulative-failure threshold before `ops.fail` dead-letters a ticket into
    # DEGRADED (STALLED + phase change). `failure_count` is a lifetime counter
    # that never resets -- not even when a human revives a DEGRADED ticket
    # (`maestro cmd <KEY> retry` -> READY) -- so this is a ONE-SHOT trip, not a
    # per-attempt retry budget: once a ticket has failed `max_failures` times
    # ever, its very next failure re-dead-letters immediately, with no backoff
    # in between. What it does NOT bound on its own: how many times `ops.fail`
    # itself gets CALLED for an already-degraded ticket -- that was the actual
    # 2026-08-14 runaway (OC-7, T-65's spec Notes: 116 sessions / $8.63 for zero
    # progress). DEGRADED sitting in `statemachine.ACTIVE_PHASES` kept it being
    # respawned every sweep, and each no-progress spawn tripped
    # `max_spawn_attempts`'s watchdog into calling `ops.fail` again -- which,
    # already past this threshold, re-appended another Failed/Stalled pair on
    # every single call, forever, since dead-lettering never sets a backoff
    # timer the way the non-dead-letter branch does. `max_failures` was doing
    # exactly what it says (parking the ticket); the respawn loop feeding it
    # was `statemachine.SLEEPING_PHASES` missing DEGRADED plus the STALLED fold
    # arm leaving that elapsed backoff timer behind, which kept `is_due`
    # answering "timer" above the sleeping gate -- not this knob. See the
    # comments in `statemachine.PHASE_CLASS` and `snapshot`'s STALLED arm.
    max_failures: int = 4
    max_impl_turns: int = 20               # ralph-loop circuit breaker
    # Watchdog: fail a key instead of respawning once it has been spawned this many
    # times with observed_seq unchanged (no progress). Resets the moment seq advances.
    max_spawn_attempts: int = 5
    # Hard floor on how often ONE key may be re-spawned WITHOUT a phase change,
    # regardless of why it is due. Independent of claim liveness (a session that dies
    # in <1s frees its claim instantly) and of the launchd cadence, so it still bounds
    # the fleet when the dispatcher is invoked faster than intended. None = fall back
    # to reconcile_steady_interval. Human signals (inbox/spec edit) bypass it, and so
    # does a phase hand-off (T-136) -- a key whose folded phase differs from the phase
    # it was last spawned in already made progress, so only a same-phase respawn (no
    # progress) is held to this floor.
    min_spawn_interval: int | None = None
    ratelimit_fallback_pause: int = 1800  # pause length when resetsAt is missing/invalid/past
    # Fleet-wide rate-limit gate (maestro/ratelimit.py): a rejected rate_limit_event
    # pauses ALL spawns until resets_at + ratelimit_grace, clamped to ratelimit_max_pause.
    ratelimit_grace: int = 60          # seconds added after resetsAt before resuming (clock-skew buffer)
    ratelimit_max_pause: int = 21600   # cap on any single pause; 0 disables the gate
    reconcile_steady_interval: int = 300   # seconds between awaiting-ci re-checks
    # GA-5: seconds `dispatch()` arms `fleet.pause` for when it observes the same
    # `runaway` condition `maestro doctor` reports (health.spawn_rate(...)["total"]
    # > health.spawn_budget(cfg)) -- the auto-brake beside the fleet-wide rate-limit
    # gate. 0 disables the auto-brake while leaving doctor's advisory intact;
    # `runaway_spawns_per_hour = 0` disables both (spawn_budget() returns 0).
    runaway_pause_cooldown: int = 900
    # Fleet-wide spawns/hour above which `maestro doctor` trips `runaway` (exit 1).
    # None = derive from what the spawn-rate floor itself permits (see health.py);
    # 0 disables the check.
    runaway_spawns_per_hour: int | None = None

    # --- timeouts & watchdog ---
    # Ceiling (seconds) on a single foreground Bash call inside a reconciler session,
    # exported to every spawned runner as `BASH_MAX_TIMEOUT_MS` AND `BASH_DEFAULT_TIMEOUT_MS`
    # (Claude Code's own knobs; the built-in ceiling is 600s, which maestro's own ~2700-test
    # suite cannot finish inside, and the built-in default for a bare call with no explicit
    # timeout is 120s, which backgrounds a reconciler's own unannotated Bash calls). The
    # implementing skill runs the suite as ONE foreground call bounded by this, so it is the
    # budget the suite must fit in. 0 = don't export (runner default). Not per-repo: the env
    # is fixed at spawn, before the ticket's repo binding is consulted by the skill.
    bash_max_timeout: int = 1800
    # Watchdog: reap a claim whose session has run past this many seconds (0 disables).
    # Generous by default -- real implementation sessions legitimately run 30-60+ min.
    max_session_seconds: int = 7200
    # RB-15: NOT max_impl_turns -- that counter is self-reported (a session that
    # never calls `maestro impl-turn`, or calls it once, binds nothing; measured
    # 2026-08-15: turn 2 by that counter, 191 raw model turns, 61.1M input tokens,
    # ~95x off). This bounds RAW MODEL TURNS per spawned session instead, enforced
    # at a layer the agent cannot decline: natively at spawn where the runner
    # supports one (`ClaudeCliSessions` passes `--max-turns`; `OpencodeCliSessions`
    # bakes a `steps:` ceiling into the generated `--agent` stub -- see
    # `skills_install._opencode_agent_stub`), with `max_turn_wallclock_seconds`
    # below as the dispatcher-side backstop for a runner with no native cap (pi
    # has none -- checked `--help` and the compiled CLI's own strings) or that
    # ignores the one it was given. 0 (default) disables the native cap entirely
    # -- an existing home is unchanged until it opts in, matching
    # min_spawn_interval/test_command's posture.
    max_session_turns: int = 0
    # RB-15: a THIRD, independent watchdog clock -- the dispatcher-side backstop
    # for `max_session_turns`. Deliberately separate from
    # `max_session_seconds` (which stays a generous ceiling so a legitimate
    # 30-60+ min session is never killed) -- this one is meant to be set
    # SHORTER, as a wall-clock approximation of "this session has almost
    # certainly blown its turn budget by now". Wall-clock, not a real turn
    # count, on purpose: the dispatcher can't observe a runner's true turn
    # count without parsing its transcript, and RB-15 deliberately doesn't
    # build that -- see `run_watchdog`. Independent of `max_session_turns`
    # itself (a board running only `pi`, which has no native cap at all, can
    # set this alone). 0 (default) disables the backstop.
    max_turn_wallclock_seconds: int = 0
    # Watchdog: reap a claim whose session LOG hasn't been written to in this many
    # seconds (0 disables) -- catches a wedged-but-alive session (no output, no
    # error, no exit) long before max_session_seconds would ever trip, since
    # `claims.active_keys` only checks pid-liveness. Independent of the age-based
    # clock (`max_session_seconds`; a fresh no-progress log resets this even past claim epoch age).
    # Exempt when the claim has no `log_path` (capture_session_logs = false --
    # missing data, never reap on it; falls back to the age-based rule only).
    # Must be >= bash_max_timeout when non-zero: a reconciler emits NOTHING to
    # its stream log for the whole of a foreground Bash call (the test suite), so a
    # silence budget shorter than the Bash ceiling reaps a healthy session mid-suite.
    # `load()` fails closed on an explicit inconsistency rather than letting it bite
    # at 3am; an UNSET bash_max_timeout shrinks to this value instead (so a board
    # that set only this knob before the ceiling existed keeps loading).
    no_output_timeout: int = 1800
    # T-90: bounds the config-declared `prime` command (`ops._run_prime`), separate
    # from `worktree_timeout` -- raising one has zero effect on the other (the
    # trap this ticket exists to close: `worktree_timeout` raised for a slow checkout
    # while `prime` stayed capped at the old hard-coded default). Resolved the same
    # way as `prime` itself: a `[repos.<name>]` table's own `prime_timeout` wins,
    # unset inherits this board-wide default -- see `repos.RepoBinding.prime_timeout`.
    prime_timeout: int = 600
    # T-89: bounds health.check_provider_availability's confirmation TCP probe --
    # a real result is reused for this many seconds (per probed host) instead of
    # re-probing on every doctor sweep/badge refresh. 0 disables caching (always
    # probes fresh), same convention as no_output_timeout/backup_interval.
    provider_probe_interval_s: int = 300
    # Ceiling on how long an "unknown" (unverifiable identity) claim may still be
    # honored via raw pid liveness before it is released with no kill/no event.
    # Generously large so it never races T-13's max_session_seconds watchdog.
    unverified_claim_max_age: int = 24 * 3600
    # Bounds `worktree ensure`'s `git fetch origin <base>`; a large monorepo's remote can
    # be slow to start upload-pack.
    worktree_fetch_timeout: int = 240
    # MTO-1: `git worktree add`/adopt's own timeout (worktree_ensure), separate from every
    # other short git plumbing call in ops.py (those stay on the internal 30s _GIT_TIMEOUT).
    # A monorepo checkout (~230k tracked files) measured ~56s; 30s killed it mid-checkout,
    # after files were written but before the index was, leaving a worktree that looked
    # complete (directory present) but wasn't. 600s is generous headroom for that case --
    # raise it further for a larger repo still.
    worktree_timeout: int = 600

    # --- CI & review ---
    # T-315: poll the repo's base branch CI (`base_ci.sync`): alarm and file one fix
    # ticket per red episode, and keep a PR whose failing tests already fail on base
    # in awaiting-ci. False (default) makes no base-branch CI call. Per-[repos.<name>]
    # override wins, same precedence as `ci_auto_rerun`.
    base_ci_watch: bool = False
    # MTO-2: when dispatcher.sync_worktrees finds an awaiting-ci/in-review ticket's
    # worktree behind its repo's base branch, which policy decides whether that drift
    # alone re-routes it to `implementing` (and so triggers a rebase + force-push,
    # restarting CI). "always" is today's unconditional behavior (byte-identical for a
    # board that sets nothing but this to "always"); "daily" routes at most once per
    # calendar day per ticket (see schedule.dedup_bucket); "on_conflict" never routes on
    # drift alone -- only a GitHub-reported CONFLICTING PR (ops.route_conflict) still
    # rebases. Default "on_conflict": the mode that cannot livelock a fast-moving shared
    # integration branch, which is the entire reason this knob exists -- see MTO-2. A
    # board whose base branch only ever advances on its own merges can opt back into
    # "always" explicitly. Per-[repos.<name>] override wins over this board-wide default,
    # resolved the same way as base_branch/branch_prefix (see repos.RepoBinding). An
    # unrecognized value fails closed at config load (refuse to start), never silently
    # falls back -- see _BASE_DRIFT_POLICIES.
    base_drift_policy: str = "on_conflict"
    # T-123: opt-in CI auto-rerun-once-per-head. On a failing `pr_status` poll,
    # `dispatcher._observe_ci` requests one `gh run rerun --failed` for the
    # head SHA instead of immediately routing to `implementing` -- measured on
    # the dogfood board: 19 of 33 CI-failing episodes went green on a re-run
    # with no code change (two known flaky tests), each already having cost a
    # median $0.57 implementing spawn, a push and a CI cycle. False (default)
    # is byte-identical to before this knob existed. Per-[repos.<name>]
    # override wins, same "table wins, unset inherits" precedence as
    # `test_command` -- see `repos.RepoBinding.ci_auto_rerun`.
    ci_auto_rerun: bool = False
    # T-123: capture <= 2KB of the failed job's log tail (via the VCS's
    # `failed_log_tail`) into `CiObserved.payload.failure_excerpt` on the
    # observation that actually routes to `implementing` after a rerun --
    # surfaced in the routing reason and `derived/context/<KEY>.md` so the
    # next reconciler starts from the real failure text instead of
    # re-deriving it from scratch. False (default) is byte-identical. Same
    # precedence as `ci_auto_rerun`.
    ci_failure_excerpt: bool = False
    # T-123: seconds a still-failing poll withholds routing after the one
    # rerun request for a head SHA, bridging the gap before GitHub's rollup
    # reflects the rerun having actually started -- a still-failing poll past
    # this window is trusted as the rerun's real, final outcome and routes to
    # `implementing`. Same precedence as `ci_auto_rerun`.
    ci_rerun_grace: int = 900
    # T-314: shell command `pr_flow.open_pr`/`handoff` run in the worktree and refuse on
    # failure. None runs nothing. Same precedence as `ci_auto_rerun`.
    lint_command: str | None = None
    # T-126: lines changed (additions + deletions vs base) above which the
    # `implementing` skill stops before `gh pr create` (or before pushing
    # further commits to an already-open PR) and proposes a stack of smaller
    # PRs via `maestro ask` instead -- measured deterministically by
    # `ops.pr_size` (a `git diff --numstat` helper), never eyeballed by the
    # agent. 0 disables the check entirely (ships dark at that value). Per-
    # [repos.<name>] override wins, same "table wins, unset inherits"
    # precedence as `test_command` -- see `repos.RepoBinding.pr_split_threshold`.
    pr_split_threshold: int = 800
    review_noise_authors: list = field(default_factory=list)
    # T-125: review-comment noise pre-filter for `dispatcher._observe_reviews` --
    # a COMMENTED/APPROVED/INLINE_COMMENT body that fullmatches one of these
    # regexes, or whose author is listed in `review_noise_authors` (exact login,
    # e.g. "github-actions[bot]"), is still recorded as ReviewFeedbackReceived
    # (history stays complete) but contributes nothing to the routing reason --
    # CHANGES_REQUESTED is never filtered, regardless of either list. Empty by
    # default: ships byte-identical to before this ticket until a board opts in,
    # so the moment real review-comment volume appears its go/no-go can be
    # measured instead of guessed. Regexes are compiled fail-closed at
    # config.load() (see _validate_review_noise_patterns) -- a malformed pattern
    # refuses to start, naming the knob, rather than raising later mid-poll.
    review_noise_patterns: list = field(default_factory=list)

    # --- QA/AC gates ---
    # T-149: globs (`**` crosses directories) a branch's diff may touch. A diff
    # touching anything outside routes to `awaiting-human` for approval
    # (`dispatcher._route_test_run`, keyed on tree state like the H4 gate).
    # Empty (default) means no restriction. Per-[repos.<name>] override wins --
    # see `repos.RepoBinding.allowed_paths`.
    allowed_paths: list = field(default_factory=list)
    # T-85: `set_phase(..., AWAITING_CI)` refuses unless every current-hash spec AC carries a
    # PASSING spec-axis QA verdict -- not merely no *failing* one (HEAD's `_refuse_if_qa_failing`
    # only blocked a recorded fail; zero verdicts silently passed). Default ON; OFF reverts to
    # HEAD's weaker check -- see ops._refuse_if_qa_incomplete.
    awaiting_ci_qa_gate: bool = True
    # T-96: the board-wide DEFAULT for `[repos.<name>] language`, same
    # precedence as test_command (a table's own `language` wins; unset
    # inherits this). Before this field existed, `[maestro] language` was
    # accepted by `load()` (top-level `[maestro]` keys aren't fail-closed
    # against an allowlist) but silently never read anywhere -- a board-wide
    # setting that looked honored but wasn't. None (default, unchanged) means
    # no board-wide override; a repo table with no `language` of its own
    # still resolves to "python" exactly as before this field existed.
    language: str | None = None
    # T-115: board-wide DEFAULT slash-command skill to fire, exactly once per
    # QA pass, at the `qa -> awaiting-ci` trigger point -- once a ticket in
    # `awaiting-ci`/`in-review` carries a passing spec-axis QA verdict on
    # EVERY current-hash AC (`Snapshot.qa_all_passing`, the same predicate
    # T-86's undraft step already uses). A `[repos.<name>] post_qa_skill`
    # override wins, same "table wins, unset inherits" precedence as
    # `test_command`/`language` -- see `repos.RepoBinding.post_qa_skill`.
    # None (default) fires nothing -- ships dark, byte-identical to before
    # this knob existed. A set-but-malformed value (not a leading-`/`
    # slash-command name) fails `config.load()` closed, same posture as
    # `language`/`test_selector` (see `_validate_skill_name`). The spawned
    # session is dispatcher-owned (`dispatcher.sync_post_qa_skill`), counted
    # against `max_concurrency` like a reconciler spawn, and can never move
    # the ticket's phase or block `awaiting-ci` -- it carries no maestro-verb
    # `--allowedTools` grant.
    post_qa_skill: str | None = None
    # T-117: `post_qa_skill`'s own runner override -- same "table wins, unset
    # inherits" precedence as `post_qa_skill` itself (see
    # `repos.RepoBinding.post_qa_skill_runner`). None (default) means
    # "claude", byte-identical to before this knob existed: `sync_post_qa_skill`
    # never threaded a `runner` through `sessions.spawn` before T-117.
    # Deliberately UNVALIDATED at `config.load()` -- mirrors `runner`,
    # not `post_qa_skill`'s own `_validate_skill_name` fail-closed regex: this
    # is a runner name, not a slash-command, a different shape entirely, and
    # an unregistered/disabled name is instead caught by the same non-claude
    # preflight `resolve_runner`'s own callers already fail closed against
    # (`dispatcher._runner_preflight`).
    post_qa_skill_runner: str | None = None
    # T-117: `post_qa_skill`'s own runner_model override. None falls back to
    # the board-wide `runner_model` default -- the same fallback
    # `resolve_runner` gives a real reconciler spawn with no spec override.
    # Unvalidated at load, same posture as `post_qa_skill_runner`.
    post_qa_skill_runner_model: str | None = None
    # T-85: `maestro qa-verdict` refuses (raises, no event appended) unless the ticket's
    # folded phase is `qa` -- the write-path counterpart to the runner-level spawn denylist
    # (dispatcher.phase_verb_denylist('implementing') already blocks the CLI verb itself, but
    # that's a permission grant, not an invariant; this closes the gap for a runner that grants
    # it anyway). Default ON; OFF reverts to HEAD's behavior (a verdict is honored from any
    # phase) -- see ops.record_qa_verdict.
    qa_phase_gate: bool = True
    # A slash-command review skill the `qa` reconcile step runs on the diff before judging
    # the ACs; its blocking findings fail ACs (see skills/maestro-reconcile-qa.md). A
    # `[repos.<name>] qa_skill` override wins, same precedence as `post_qa_skill`. None
    # (default) runs nothing. Validated like `post_qa_skill` (`_validate_skill_name`).
    qa_skill: str | None = None
    # T-23: gate a second, parallel QA sub-agent in the `qa` reconcile step that checks
    # CLAUDE.md conventions + a Fowler-smell baseline (the "standards" axis) alongside the
    # existing AD-4 "spec" axis (does the diff satisfy the AC?) -- RF-7 moved this axis here
    # from `implementing`. Default OFF -- it roughly doubles sub-agent spend per qa step, and
    # per the T-23 spec a mandatory second axis is explicitly not approved scope. A
    # standards-axis fail is recorded (`maestro qa-verdict --axis standards`) but is advisory
    # only: unlike a spec-axis fail, it does NOT block `set-phase awaiting-ci` (see
    # ops._refuse_if_qa_failing).
    qa_standards_axis: bool = False
    # RB-12: the real command maestro itself runs (subprocess, its OWN exit code
    # captured -- never an agent's word) to prove the suite passes before it will
    # let `implementing -> qa` through (see ops.capture_tests / ops._refuse_if_tests_stale).
    # None (default) disables the gate entirely -- every existing home behaves
    # exactly as it does today until it opts in; this ships dark. A `mode: local`
    # binding (AD-6, no repo/suite) always no-ops regardless of this setting.
    # T-83: this is the board-wide DEFAULT only -- a `[repos.<name>] test_command`
    # override wins over it, same precedence as base_drift_policy (see
    # repos.RepoBinding.test_command). Every gate resolves the per-key value
    # through `repos.resolve(...).test_command`, never this field directly, so a home
    # spanning more than one repo/language can give each its own correct suite
    # command instead of leaving the whole verification tier dark.
    test_command: str | None = None
    # T-84 (H4, ported from the unmerged pi-preflight-fixes lab branch and
    # generalized per-language): a green suite is a weak oracle for REMOVAL --
    # a session that deletes an existing test keeps everything green. The
    # `verifying` stage diffs test names (per `repos.RepoBinding.language`'s
    # own test-file scope, see `testlang.py`) against base; net deletions
    # route to `awaiting-human` for sign-off instead of QA. A rename (same
    # name deleted and re-added within that language's test-file scope)
    # never counts. False disables.
    test_deletion_gate: bool = True

    # --- fast paths ---
    # T-122: whether the dispatcher's own due loop routes an exact-literal
    # human approval (a pending "ok"/"yes"/etc paired with an `ops.ask`
    # content-hash qid, non-research ticket -- see dispatcher's
    # `_answer_fast_path_eligible`) straight to `ready` itself, in the same
    # sweep, instead of spawning a full `awaiting-human` reconciler whose only
    # job in most cases is to read that literal answer and call `set-phase
    # ready`. "off" (default): byte-identical to before this knob existed.
    # "shadow": records a `would_route_answer` decision but still spawns the
    # reconciler -- the go/no-go signal for flipping to "on". "on": folds the
    # inbox, appends `PhaseChanged ready` with reason `approved: <verbatim
    # answer>` by actor "dispatcher", acks the inbox, and records
    # `answer_routed` -- every other answer (non-literal, a `kind: research`
    # ticket, a named qid, a partially-answered frontier round, two pending
    # answers for one key) keeps today's spawn. An unrecognized value fails
    # `config.load()` closed -- see `_ANSWER_FAST_PATH_MODES`.
    answer_fast_path: str = "off"
    nudge_on_human_input: bool = True  # trigger in-process dispatch after ans/cmd/create
    # T-138: whether the dispatcher's own sweep applies the `ready` phase's
    # fully-scripted rules directly (dependsOn check, kind/mode branch,
    # `worktree_ensure`, `set-phase`) instead of spawning a `claude -p`
    # reconciler whose job never varies. "off" (default): byte-identical to
    # before this knob existed -- every `ready` ticket still gets today's
    # spawn. "on": the dispatcher decides inline for whatever the rules CAN
    # decide (see `dispatcher._route_ready_fast_path`), and falls back to
    # today's spawn only for what they can't (a free-text inbox command, a
    # `prime`/`node_modules`-heavy binding, a `worktree_ensure` failure other
    # than the T-81 witnessed-worktree refusal). No "shadow" mode -- the
    # rules are deterministic, so there is nothing to A/B. An unrecognized
    # value fails `config.load()` closed -- see `_READY_FAST_PATH_MODES`.
    ready_fast_path: str = "off"

    # --- runners & models ---
    auto_suggest_acs: bool = True  # draft ACs via `ops.suggest_acs` when a human-created ticket is minted
    default_effort: str | None = None  # global effort default; None = omit --effort entirely
    permission_mode: str = "acceptEdits"   # claude permission mode for reconcilers
    # GA-10: board-wide --allowedTools additions beyond the maestro-verb grant (cli.py's
    # _AGENT_TOOL_VERBS) and reconcile_web_tools -- e.g. a repo's own git/gh/test surface.
    # Threaded per key through sessions.spawn (see dispatcher.resolved_allowed_tools), unioned
    # with the resolved repo's own [repos.<name>] reconcile_allowed_tools, into ONE
    # --allowedTools flag. Default [] -- today's behavior for every existing home.
    reconcile_allowed_tools: list = field(default_factory=list)
    # Command used to spawn a reconciler session (project may override).
    reconcile_command: str = "/maestro-reconcile"
    reconcile_model: str = "sonnet"        # model for spawned reconciler sessions
    reconcile_strict_mcp: bool = False  # claude spawns pass --strict-mcp-config (no operator MCP servers/plugins)
    reconcile_web_tools: bool = True   # grant spawned reconcilers WebSearch/WebFetch via --allowedTools
    research_effort: str = "high"      # effort for kind=research tickets
    research_model: str = "opus"       # model for kind=research tickets
    # RF-2: board-wide fallback for the implementation-spawn runner, when a spec carries
    # no `runner:`/`runner_model:` override (dispatcher.resolve_runner). "claude" and
    # "opencode" (OC-4) are the registered runners -- see dispatcher._REGISTERED_RUNNERS.
    runner: str = "claude"
    # OC-3: board-wide kill switch for which runner name(s) `dispatch()` will ever
    # spawn under -- consulted in the spawn loop BEFORE OC-2's own preflight (the
    # binary probe, the daemon probe), so flipping a spec's `runner:` to a name
    # this list doesn't carry never even reaches those probes. A scalar or a list
    # in config.toml (see `_normalize_runner_enabled`); default is claude-only, so
    # an existing home with no `[maestro] runner_enabled` line behaves exactly as
    # before this ticket. "claude" itself is never gated by this knob -- every
    # phase other than `implementing` always spawns claude regardless (RF-2), and
    # gating it here would let one typo'd list wedge the entire fleet.
    runner_enabled: list = field(default_factory=lambda: ["claude"])
    runner_model: str | None = None
    # T-118: `ops.suggest_acs` knobs. None = today's behaviour (reconcile_model / the
    # built-in `ops.SUGGEST_ACS_PROMPT`). The prompt is a format string over {spec}.
    suggest_acs_model: str | None = None
    suggest_acs_prompt: str | None = None

    # --- housekeeping ---
    archive_after: int | None = None   # seconds a DONE ticket stays visible before archive_done moves
                                        # it out of list_keys; None disables the tick, 0 = next sweep
    backup_dir: str | None = None      # where snapshots live; None = sibling of the home
    backup_interval: int = 3600        # seconds between dispatcher auto-backups (0 disables)
    backup_retention: int | None = 24  # keep most-recent N snapshots; 0/None = keep all
    capture_session_logs: bool = True
    # Maintenance ticks (dispatcher.run_compact_tick / run_archive_tick).
    compact_interval: int = 0          # seconds between dispatcher-driven compact sweeps (0 disables)
    compact_min_events: int = 200      # only compact a key once its folded log reaches this many events
    # T-124: board-wide DEFAULT for `[repos.<name>] file_hints` -- same "table
    # wins, unset inherits" precedence as test_command/language. False
    # (default) ships dark: `context.regenerate` computes no locate hints and
    # the dossier is byte-identical to before this knob existed. True makes
    # `derived/context/<KEY>.md` grow "## Suggested starting points"/"## Symbol
    # map"/"## Files edited in prior sessions" sections from `maestro/locate.py`.
    file_hints: bool = False
    # OC-1: the opencode counterpart of `user_commands_dir` -- opencode
    # resolves its own custom commands from a directory it defines, not Claude
    # Code's. None = ~/.config/opencode/command (MAESTRO_OPENCODE_COMMANDS_DIR
    # env var takes precedence -- see skills_install.opencode_user_commands_dir).
    opencode_user_commands_dir: str | None = None
    prune_interval: int = 3600          # seconds between dispatcher auto-prune ticks (0 disables)
    session_log_format: str = "stream-json"  # "stream-json" | "text"
    session_log_max_per_ticket: int | None = 200  # keep at most N logs per ticket; 0/None = unlimited
    session_log_retention_days: int | None = 14   # prune logs older than N days; 0/None = unlimited
    # GA-15: override for `maestro install-commands --user` / the doctor check's
    # user-scope fallback. None = ~/.claude/commands (MAESTRO_USER_COMMANDS_DIR
    # env var takes precedence over this when set -- see skills_install.user_commands_dir).
    user_commands_dir: str | None = None
    # GA-16: override for the doctor permission-surface check's user-scope settings
    # layer (Claude Code resolves permissions across a repo's settings.local.json/
    # settings.json AND this file). None = ~/.claude/settings.json
    # (MAESTRO_USER_SETTINGS_PATH env var takes precedence over this when set --
    # see health.user_settings_path). Injectable so no test ever reads a
    # developer's real ~/.claude/settings.json.
    user_settings_path: str | None = None

    # --- env & security ---
    branch_prefix: str = "maestro/"        # branch name prefix for ticket worktrees
    # T-205: extra directories appended to the LaunchAgent PATH (`~` expands) -- where
    # node, rg and other tools bound repos use live when they are not on the system dirs.
    # Read by `fleet.launchd_path`, so every `maestro fleet up` regenerates them.
    launchd_extra_path: list = field(default_factory=list)
    # GA-20: `prime` fallback for the implicit default binding (repos.implicit_default) --
    # lets a single-repo home with no [repos.*] table at all (e.g. this project's own
    # dogfood home) declare a dependency-install command without adopting the multi-repo
    # [repos.<name>] shape. A [repos.<name>] table's own `prime` always wins over this.
    # See RepoBinding.prime (maestro/repos.py) for what runs it, when, and how.
    prime: str | None = None
    repo_path: str | None = None           # primary repo the reconciler builds in
    # Refuse to fast-forward/spawn into repo_path while it's mid-merge/rebase or carries
    # a real conflict hunk (see dispatcher.repo_preflight). Fails open on a broken probe.
    repo_preflight: bool = True
    # T-144: exact env var names or fnmatch globs (e.g. "GH_TOKEN_*") to drop
    # from every spawned reconciler's env AND every dispatcher-run subprocess
    # (`ops.capture_tests`/`run_ac_checks`, `_start_test_run`, `_start_restack`)
    # -- for a human's own shell secrets that would otherwise ride along
    # ambiently (a nudge spawned from `ans`/`cmd`/`create`, or a foreground
    # `maestro dispatch`, inherits the invoking shell's full env). Board-wide
    # only, unlike token_env/api_key_env below (which are per-repo/per-tracker
    # and dropped automatically -- see `scrubbed_env`). Empty by default:
    # ships byte-identical to before this ticket. `GH_TOKEN` itself is never
    # dropped even if listed here (see `scrubbed_env`'s docstring).
    scrub_env: list = field(default_factory=list)

    # --- slack watcher ---
    # T-255: the PR-ping watcher (`maestro/slack_watcher.py`) ships dark -- it needs a channel,
    # the human's user id and at least one read tool before it ever spawns.
    slack_active_hours: str = "09:00-19:00"  # local "HH:MM-HH:MM" window the fast interval applies in ("" = always)
    slack_channel: str | None = None         # the one channel the watcher reads
    slack_daily_cap: int = 900               # watcher sessions per UTC day (0 = uncapped)
    slack_idle_interval: int = 1800          # seconds between polls outside the active hours
    slack_interval: int = 60                 # seconds between polls inside the active hours
    slack_mcp_config: str | None = None      # `claude --mcp-config` value (JSON file or string) for the watcher only
    slack_model: str = "haiku"               # the cheapest configured model
    slack_read_tools: list = field(default_factory=list)  # Slack plugin read tools the session is granted
    slack_user_id: str | None = None         # the human's Slack user id; only direct mentions count
    slack_workspace_url: str | None = None   # e.g. "https://acme.slack.com"; builds review source permalinks

    # --- tables & state (not [maestro] knobs) ---
    # [repos.<name>] tables: name -> {path, slug, base_branch, branch_prefix, default}.
    # Optional -- when empty, repos.resolve() synthesizes an implicit default binding
    # from repo_path/branch_prefix so every existing single-repo config works untouched.
    repos: dict = field(default_factory=dict)
    # Provider selection (names resolved by providers/registry).
    providers: dict = field(default_factory=lambda: {
        "tracker": "none",
        "vcs": "none",
        "fetcher": "none",
        "implementer": "claude_skill",
    })
    # Free-form per-provider settings, e.g. provider_config["tracker"]["project_key"].
    provider_config: dict = field(default_factory=dict)
    # Declarative recurring triggers: [[scheduled]] array-of-tables, each a dict with
    # name/prompt/every (+ optional kind/priority/prefix/enabled).
    scheduled: list = field(default_factory=list)
    # Outbound notify tick: fires on a key's first entry into awaiting-human/degraded/done.
    notify_command: str | None = None  # shell command; KEY/PHASE/QUESTION in env; None = disabled
    webhook_urls: list = field(default_factory=list)  # JSON-POSTed via stdlib urllib
    # RB-12: detection-channel alarm (maestro/alarm.py) -- fires through the SAME
    # transport above (notify_command/webhook_urls) on a runaway-brake auto-pause, a
    # daily-spend warn-threshold crossing, the daily-spend hard ceiling blocking a
    # sweep, or a spawn rate over health.spawn_budget (the exact signal `maestro
    # doctor` calls `runaway`). Own [alarm] table per this ticket's Q&A, deliberately
    # separate from [notify] -- notify.py fires on a KEYED phase transition, this is
    # fleet-wide.
    alarm_spend_warn_fractions: list = field(default_factory=lambda: [0.5, 0.8])
    # Re-announce a still-active brake/spend-hard/spawn-rate condition after this many
    # seconds (the ticket's "within the hour" bar). spend_warn_fractions is the one
    # exception -- those fire at most once per UTC date regardless of this knob.
    alarm_cooldown_s: int = 3600
    raw: dict = field(default_factory=dict)


# GA-17: the [repos.<name>] keys that exist ONLY per-repo. The full recognized
# key set (`_REPO_TABLE_KEYS`, below the knob table) adds every board-wide knob
# declared `per_repo=True`; config.load raises on anything outside it, so a
# typo'd credential field (or any other field) never gets silently ignored.
# sorted-registry
_REPO_ONLY_KEYS = frozenset({
    "base_branch",
    "branch_prefix",
    "default",
    "gh_account",
    "max_spawns_per_sweep",
    "mode",
    "path",
    "prime",
    "reconcile_allowed_tools",
    "slug",
    # T-132: this repo's PR-stack tool override -- see _STACK_TOOLS. No
    # board-wide [maestro] default exists, so this stays repo-only rather
    # than a per_repo=True Knob (unlike test_command/base_drift_policy/etc,
    # which override a board-wide default and so live in REPO_OVERRIDE_KEYS).
    "stack_tool",
    "test_selector",
    "token_env",
})

# MTO-2: the whole recognized base_drift_policy value set -- both [maestro] and
# [repos.<name>] fail closed (raise at config.load) on anything outside it,
# naming this set in the error, rather than silently falling back to a mode
# that can livelock a fast-moving base branch.
_BASE_DRIFT_POLICIES = frozenset({"always", "daily", "on_conflict"})

# T-132: the whole recognized [repos.<name>] stack_tool value set -- per-repo
# only (no board-wide [maestro] default), same fail-closed posture as
# _BASE_DRIFT_POLICIES/language. "auto" (default, unset inherits this) lets
# `repos.resolve_stack_tool` pick "gt" when the Graphite CLI is on PATH and
# the repo is Graphite-initialized, else "git"; "git" forces the legacy
# git/gh flow unconditionally, even when `gt` would otherwise qualify.
_STACK_TOOLS = frozenset({"auto", "git"})

# T-122: the whole recognized answer_fast_path value set -- fails closed
# (raises at config.load, naming the knob) on anything outside it, same
# posture as _BASE_DRIFT_POLICIES just above.
_ANSWER_FAST_PATH_MODES = frozenset({"off", "shadow", "on"})

# T-138: ready_fast_path's whole recognized value set -- fails closed at
# config.load, same posture as _ANSWER_FAST_PATH_MODES. No "shadow": the
# `ready` rules are deterministic, so there is no A/B signal to collect.
_READY_FAST_PATH_MODES = frozenset({"off", "on"})

# OC-4/T-54: [runner.opencode]'s whole recognized key set. Unlike every other
# [runner.<name>] table (free-form, riding cfg.provider_config with zero
# config.py awareness -- see the `provider_config` field's own docstring),
# opencode's is explicitly validated here, fail-closed like _REPO_TABLE_KEYS,
# per the spec's Notes ("that passthrough is not fail-closed the way
# _REPO_TABLE_KEYS is, so a typo is silent and silently means wrong model / no
# permission block"). `concurrency` is the per-runner concurrency cap
# (dispatcher._runner_concurrency_cap; default 1 -- see
# dispatcher._RUNNER_DEFAULT_CONCURRENCY for why). `phases` (T-54) is the
# eligible-phase list (dispatcher.runner_eligible_phases; default
# ["implementing"] -- see dispatcher._RUNNER_DEFAULT_PHASES) admitting
# opencode to a phase's spawn beyond just `implementing`. OC-6: `models` (list
# of bare ollama tags, e.g. ["qwen3-coder:30b"]) and `host` (optional
# `OLLAMA_HOST` override) are what `skills_install`'s generated opencode.jsonc
# registers its local "ollama" provider from
# (`skills_install._opencode_provider_block`) -- pinned, explicit config, not
# code scraping ticket specs for whatever model tag happens to be in use.
# `models` unset falls back to the board-wide `runner_model` default (see that
# function's own docstring).
# sorted-registry
_RUNNER_OPENCODE_KEYS = frozenset({
    "bin",
    "concurrency",
    "host",
    "models",
    "phases",
})


# T-56/T-60: [runner.pi]'s whole recognized key set. Same validation posture as
# _RUNNER_OPENCODE_KEYS (fail-closed at config.load -- see the unknown-key check
# below). `provider` is the name `store.generate_pi_models_json` registers the
# `providers.<name>` block under in the generated models.json (default "zai");
# `base_url`/`api`/`api_key`/`compat` are that provider's own fields (`api_key`
# a resolver expression -- `$ENV_VAR` or `!command ...` -- never a literal, see
# that function's docstring); `models` is a table of `<model id>` ->
# `{context_window, max_tokens, cost: {input, output, cache_read, cache_write}}`;
# `version` is the pinned `pi --version` string `health.check_pi_version` warns
# on drift from. PI-8: `concurrency` (dispatcher._runner_concurrency_cap;
# default 1 -- see dispatcher._RUNNER_DEFAULT_CONCURRENCY) and `phases`
# (dispatcher.runner_eligible_phases; default NONE -- see
# dispatcher._RUNNER_DEFAULT_PHASES's own PI-8 comment on why pi's default is
# deliberately narrower than opencode's) are the same two keys
# _RUNNER_OPENCODE_KEYS already carries. `headers` (T-105) is a table of
# string->string pairs threaded verbatim into the provider block by
# `store.generate_pi_models_json` -- confirmed against the installed pi
# 0.79.2's own `core/model-registry.js` (`ProviderConfigSchema.headers:
# Record<string,string>`) that `headers` is the exact key name pi's model
# registry expects at the provider level, the same posture as `api_key`
# (verbatim, never resolved -- see that function's own docstring).
# sorted-registry
_RUNNER_PI_KEYS = frozenset({
    "api",
    "api_key",
    "base_url",
    "bin",
    "compat",
    "concurrency",
    "headers",
    "models",
    "phases",
    "probe_host",
    "provider",
    "version",
})


def _validate_runner_bin(runner: str, value) -> None:
    """Fail closed on a malformed ``[runner.<name>] bin``, the same posture
    ``[repos.<name>] language`` takes: a typo must not reach a spawn.

    Deliberately checks SHAPE only -- a non-empty absolute path string -- and
    not whether the file exists or is executable. `config.load` runs for every
    verb, `maestro doctor` included, and doctor is precisely the tool you reach
    for when a runner binary has gone missing; raising here would make the
    diagnostic unavailable in exactly the situation it exists to diagnose.
    Existence and executability are a board-HEALTH fact, not a config-syntax
    one, so they surface in `health.check_runner_binary` as a warning and in
    the dispatcher's own preflight as `binary_missing`.

    Relative paths are refused rather than resolved: the value's whole job is
    to be meaningful to a launchd daemon whose cwd is not yours.
    """
    if value is None:
        return
    if not isinstance(value, str) or not value.strip():
        raise store.MaestroError(
            f"config.toml: [runner.{runner}] bin must be a non-empty string")
    if not value.startswith("/") and not value.startswith("~"):
        raise store.MaestroError(
            f"config.toml: [runner.{runner}] bin must be an absolute path "
            f"(got {value!r}) -- it has to resolve for the launchd dispatcher, "
            "whose working directory and PATH are not your shell's")
    # The mechanism contributes the DIRECTORY to PATH and leaves argv[0] as the
    # bare runner name, so a differently-named file would put its dir on PATH
    # and then never be found. Refuse it here rather than let the preflight
    # call the path fine while every spawn looks for a sibling that isn't there.
    if Path(value).name != runner:
        raise store.MaestroError(
            f"config.toml: [runner.{runner}] bin must be named {runner!r} "
            f"(got {Path(value).name!r}) -- its directory is what goes on PATH, "
            f"and the runner is still invoked as {runner!r}. Symlink it if your "
            "install uses a versioned filename.")
    # The path is substituted into the LaunchAgent plist through install.sh's
    # `sed -e "s#@PATH@#...#g"` and lands in XML, so `#` breaks the delimiter
    # and `&`/`<`/`>`/`"` corrupt the rendered plist.
    bad = [c for c in '#&<>"' if c in value]
    if bad:
        raise store.MaestroError(
            f"config.toml: [runner.{runner}] bin must not contain "
            f"{', '.join(repr(c) for c in bad)} -- the path is substituted into "
            "the LaunchAgent plist and would corrupt it")


def runner_bin(cfg: "Config", runner: str) -> str | None:
    """The absolute path configured for *runner*, or None when unset.

    Pure config read -- no subprocess, no filesystem -- so it is safe on
    `maestro env --key`'s hot path beside `resolve_runner`. Unset is the
    default and means "resolve the bare name on PATH", exactly as before this
    key existed.
    """
    table = (cfg.provider_config.get("runner") or {}).get(runner)
    if not isinstance(table, dict):
        return None
    raw = table.get("bin")
    if not isinstance(raw, str) or not raw.strip():
        return None
    return str(Path(raw.strip()).expanduser())


def runner_path_entries(cfg: "Config") -> list[str]:
    """The directories holding every configured runner binary, in stable
    config order, de-duplicated.

    This -- not substituting argv[0] -- is the lever that actually fixes a
    daemon that cannot see its runner. A runner resolves tools of its own from
    its inherited PATH: `[runner.pi] api_key` is a resolver expression pi
    executes ITSELF (see `store.generate_pi_models_json`), so pointing argv[0]
    at an absolute path leaves that child failing on the same minimal PATH.
    Extending PATH fixes the binary and everything it goes on to spawn, and
    keeps maestro's argv literals intact for the static guards that read them
    (`tests/test_runner_permissions.py` scopes its no-`--approve` sweep to
    argv lists whose first element is the literal runner name).
    """
    out: list[str] = []
    table = cfg.provider_config.get("runner") or {}
    if not isinstance(table, dict):
        return out
    for runner in table:
        resolved = runner_bin(cfg, runner)
        if not resolved:
            continue
        parent = str(Path(resolved).parent)
        if parent and parent not in out:
            out.append(parent)
    return out


def launchd_extra_path_entries(cfg: "Config") -> list[str]:
    """``[maestro] launchd_extra_path`` with ``~`` expanded, blanks and duplicates dropped."""
    out: list[str] = []
    for raw in cfg.launchd_extra_path:
        entry = str(Path(raw.strip()).expanduser()) if raw.strip() else ""
        if entry and entry not in out:
            out.append(entry)
    return out


def runner_path(cfg: "Config", base: str | None = None) -> str:
    """*base* (default: the ambient ``PATH``) with every configured runner's
    directory prepended. Returns *base* unchanged when nothing is configured,
    so a board that sets no ``bin`` is byte-identical to before."""
    import os as _os
    base = _os.environ.get("PATH", "") if base is None else base
    entries = runner_path_entries(cfg)
    if not entries:
        return base
    existing = base.split(_os.pathsep) if base else []
    return _os.pathsep.join(entries + [e for e in existing if e not in entries])


def _scrub_patterns(cfg: "Config") -> list[str]:
    """Every env var name/glob T-144 drops automatically: each `[repos.<name>]
    token_env`, the configured tracker's own token/key env var (`[tracker.jira]
    token_env`, default `JIRA_API_TOKEN`; `[tracker.linear] api_key_env`,
    default `LINEAR_API_KEY` -- read straight off raw config, never by
    constructing a `providers.py` adapter, so this stays a base-layer helper
    with no import-cycle risk), plus every `[maestro] scrub_env` entry. Never
    includes `GH_TOKEN` -- see `scrubbed_env`'s docstring."""
    patterns: list[str] = []
    for table in cfg.repos.values():
        token_env = table.get("token_env")
        if token_env:
            patterns.append(token_env)
    tracker_raw = cfg.providers.get("tracker", "none")
    tracker_names = tracker_raw if isinstance(tracker_raw, list) else [tracker_raw]
    tracker_settings = cfg.provider_config.get("tracker", {})
    if "jira" in tracker_names:
        patterns.append(tracker_settings.get("jira", {}).get("token_env") or "JIRA_API_TOKEN")
    if "linear" in tracker_names:
        patterns.append(tracker_settings.get("linear", {}).get("api_key_env") or "LINEAR_API_KEY")
    patterns.extend(cfg.scrub_env)
    return patterns


def scrubbed_env(cfg: "Config", base_env: dict | None = None) -> dict:
    """T-144: *base_env* (default: a fresh copy of ``os.environ``) with every
    secret maestro knows this board doesn't need for THIS purpose stripped --
    the one helper every spawn site (`sessions._spawn_env`) and every
    dispatcher-run subprocess (`ops.capture_tests`/`run_ac_checks`/`_run_shell`,
    `dispatcher._start_test_run`/`_start_restack`) builds its child env from,
    so a secret dropped in one never leaks back in through another. Matches
    against `_scrub_patterns` via `fnmatch` (an exact name is just a glob with
    no wildcard, so one pass covers both). Deliberately narrow: no blanket
    `*_TOKEN`/`*_KEY`/`*_SECRET` heuristic (that would catch
    `ANTHROPIC_API_KEY`, `CLAUDE_CODE_OAUTH_TOKEN`, an opencode provider key, or
    the variable a `[runner.pi] api_key = "$VAR"` line names -- runners
    authenticate through those). `GH_TOKEN` itself is NEVER dropped, even if a
    binding's `token_env` (or a `scrub_env` entry) literally names it --
    unbound repos and the post-QA spawn rely on it as their ambient `gh` auth
    (see credentials.py's own module docstring)."""
    import fnmatch
    import os as _os

    env = dict(base_env) if base_env is not None else dict(_os.environ)
    patterns = [p for p in _scrub_patterns(cfg) if p and p != "GH_TOKEN"]
    if not patterns:
        return env
    for name in list(env):
        if name == "GH_TOKEN":
            continue
        if any(fnmatch.fnmatchcase(name, p) for p in patterns):
            del env[name]
    return env


# T-115: the shape a `post_qa_skill`/`qa_skill` value must have -- a leading `/`,
# then a letter, then letters/digits/hyphens/underscores, e.g. "/my-pr-polish",
# optionally namespaced by a plugin, e.g. "/my-plugin:my-review". Same
# family of name every `.claude/commands/<name>.md` / `.opencode/command/
# <name>.md` skill file resolves from (`dispatcher.resolve_reconcile_command`/
# `skills_install`'s own `maestro-reconcile-<phase>` filenames), just not
# restricted to that one reserved prefix -- this is a human's own skill.
_SKILL_NAME_RE = re.compile(r"^/[A-Za-z][A-Za-z0-9_-]*(:[A-Za-z][A-Za-z0-9_-]*)?$")


SUGGEST_ACS_PLACEHOLDERS = frozenset({"spec"})


def _validate_suggest_acs_prompt(template) -> None:
    """T-118: fail `config.load()` closed on a `suggest_acs_prompt` that is
    malformed, names a placeholder outside `SUGGEST_ACS_PLACEHOLDERS`, or lacks
    `{spec}` -- same posture as `test_selector` above, so a typo never yields a
    silent prompt with no spec in it. Literal braces are written `{{`/`}}`."""
    if not isinstance(template, str):
        raise store.MaestroError("config.toml: [maestro] suggest_acs_prompt must be a string")
    try:
        fields = {name for _, name, _, _ in string.Formatter().parse(template)
                  if name is not None}
    except ValueError as exc:
        raise store.MaestroError(
            f"config.toml: [maestro] suggest_acs_prompt is malformed: {exc}") from exc
    unknown = sorted(fields - SUGGEST_ACS_PLACEHOLDERS)
    if unknown:
        raise store.MaestroError(
            f"config.toml: [maestro] suggest_acs_prompt has unrecognized placeholder(s): "
            f"{', '.join(unknown)} -- supported: {', '.join(sorted(SUGGEST_ACS_PLACEHOLDERS))}")
    if "spec" not in fields:
        raise store.MaestroError(
            "config.toml: [maestro] suggest_acs_prompt must contain the {spec} placeholder")


def _validate_review_noise_patterns(patterns) -> None:
    """T-125: fail `config.load()` closed on a malformed `review_noise_patterns` --
    same posture as `test_selector`/`language` above: a bad regex must be a loud
    config error, never a silent never-match discovered only later mid-poll."""
    if not isinstance(patterns, list):
        raise store.MaestroError(
            "config.toml: [maestro] review_noise_patterns must be a list of strings")
    for pat in patterns:
        if not isinstance(pat, str):
            raise store.MaestroError(
                f"config.toml: [maestro] review_noise_patterns entries must be "
                f"strings, got {pat!r}")
        try:
            re.compile(pat)
        except re.error as exc:
            raise store.MaestroError(
                f"config.toml: [maestro] review_noise_patterns has a malformed "
                f"regex {pat!r}: {exc}") from exc


def _validate_skill_name(value, *, where: str) -> None:
    """T-115: fail `config.load()` closed on a malformed `post_qa_skill` value --
    same posture as `language` (`testlang.SUPPORTED`) and `test_selector`
    (`testlang.validate_selector_template`) above: a human typo in a skill
    name should be a loud, immediate config error, never a silently-never-
    firing knob discovered only after a QA pass quietly didn't spawn anything."""
    if not isinstance(value, str) or not _SKILL_NAME_RE.match(value):
        raise store.MaestroError(
            f"config.toml: {where} must be a slash-command name like "
            f"\"/my-pr-polish\" or \"/my-plugin:my-pr-polish\" (a leading '/', then "
            f"a letter, then letters/digits/hyphens/underscores), got {value!r}")


# ---------------------------------------------------------------------------
# [maestro] knobs -- the ONE declaration of every board-wide key: its name, how
# a raw TOML value is coerced/validated, and whether a [repos.<name>] table may
# override it. The default is the `Config` field's own default; an absent key
# keeps it. Adding a knob = a `Config` field + one row here (+ a commented line
# in DEFAULT_CONFIG_TOML); `per_repo=True` also needs a `repos.RepoBinding`
# field of the same name, which `repos.py` resolves generically.
# ---------------------------------------------------------------------------

def _int(raw, where, default):
    try:
        return int(raw)
    except (TypeError, ValueError):
        raise store.MaestroError(f"config.toml: {where} must be an integer, got {raw!r}") from None


def _nonneg_int(raw, where, default):
    # A negative value is a typo worse than 0 (it would silently disable or
    # clamp with no feedback), so it is a loud config error; 0 is the
    # documented "disabled" value for every knob using this.
    value = _int(raw, where, default)
    if value < 0:
        raise store.MaestroError(f"config.toml: {where} must be >= 0, got {value}")
    return value


def _float(raw, where, default):
    return float(raw)


def _bool(raw, where, default):
    return bool(raw)


def _str(raw, where, default):
    return raw


def _opt_str(raw, where, default):
    return raw or None


def _list(raw, where, default):
    return raw if isinstance(raw, list) else default


def _choice(values: frozenset, *, optional: bool = False):
    def coerce(raw, where, default):
        value = (raw or None) if optional else raw
        if value is None and optional:
            return None
        if value not in values:
            unset = " (or unset)" if optional else ""
            raise store.MaestroError(
                f"config.toml: {where} must be one of {sorted(values)}{unset}, got {value!r}")
        return value
    return coerce


def _skill_name(raw, where, default):
    value = raw or None
    if value is not None:
        _validate_skill_name(value, where=where)
    return value


def _suggest_acs_prompt(raw, where, default):
    value = raw or None
    if value is not None:
        _validate_suggest_acs_prompt(value)
    return value


def _review_noise_patterns(raw, where, default):
    _validate_review_noise_patterns(raw)
    return raw


def _string_list(raw, where, default):
    if not isinstance(raw, list) or not all(isinstance(a, str) for a in raw):
        raise store.MaestroError(f"config.toml: {where} must be a list of strings")
    return raw


def _allowed_paths(raw, where, default):
    if raw is None:
        return []
    return _string_list(raw, where, default)


def _active_hours(raw, where, default):
    value = _str(raw, where, default)
    from .slack_watcher import parse_active_hours
    try:
        parse_active_hours(value)
    except store.MaestroError as exc:
        raise store.MaestroError(f"config.toml: {where}: {exc}") from None
    return value


def _runner_enabled(raw, where, default):
    return _normalize_runner_enabled(raw, default)


@dataclass(frozen=True)
class Knob:
    name: str
    coerce: object  # (raw, where, default) -> value; raises store.MaestroError
    per_repo: bool = False


KNOBS: tuple[Knob, ...] = (
    # --- spawn & concurrency ---
    Knob("backoff_base", _int),
    Knob("backoff_cap", _int),
    Knob("burn_repeat_threshold", _int),
    Knob("daily_spend_ceiling_usd", _float),
    Knob("max_concurrency", _int),
    Knob("max_failures", _int),
    Knob("max_impl_turns", _int),
    Knob("max_spawn_attempts", _int),
    Knob("min_spawn_interval", _nonneg_int),
    Knob("ratelimit_fallback_pause", _int),
    Knob("ratelimit_grace", _int),
    Knob("ratelimit_max_pause", _int),
    Knob("reconcile_steady_interval", _int),
    Knob("runaway_pause_cooldown", _int),
    Knob("runaway_spawns_per_hour", _int),
    # --- timeouts & watchdog ---
    Knob("bash_max_timeout", _int),
    Knob("max_session_seconds", _int),
    Knob("max_session_turns", _int),
    Knob("max_turn_wallclock_seconds", _int),
    Knob("no_output_timeout", _int),
    Knob("prime_timeout", _int, per_repo=True),
    Knob("provider_probe_interval_s", _int),
    Knob("unverified_claim_max_age", _int),
    Knob("worktree_fetch_timeout", _int, per_repo=True),
    Knob("worktree_timeout", _int, per_repo=True),
    # --- CI & review ---
    Knob("base_ci_watch", _bool, per_repo=True),
    Knob("base_drift_policy", _choice(_BASE_DRIFT_POLICIES), per_repo=True),
    Knob("ci_auto_rerun", _bool, per_repo=True),
    Knob("ci_failure_excerpt", _bool, per_repo=True),
    Knob("ci_rerun_grace", _int, per_repo=True),
    Knob("lint_command", _opt_str, per_repo=True),
    Knob("pr_split_threshold", _nonneg_int, per_repo=True),
    Knob("review_noise_authors", _string_list),
    Knob("review_noise_patterns", _review_noise_patterns),
    # --- QA/AC gates ---
    Knob("allowed_paths", _allowed_paths, per_repo=True),
    Knob("awaiting_ci_qa_gate", _bool),
    Knob("language", _choice(testlang.SUPPORTED, optional=True), per_repo=True),
    Knob("post_qa_skill", _skill_name, per_repo=True),
    Knob("post_qa_skill_runner", _opt_str, per_repo=True),
    Knob("post_qa_skill_runner_model", _opt_str, per_repo=True),
    Knob("qa_phase_gate", _bool),
    Knob("qa_skill", _skill_name, per_repo=True),
    Knob("qa_standards_axis", _bool),
    Knob("test_command", _opt_str, per_repo=True),
    Knob("test_deletion_gate", _bool),
    # --- fast paths ---
    Knob("answer_fast_path", _choice(_ANSWER_FAST_PATH_MODES)),
    Knob("nudge_on_human_input", _bool),
    Knob("ready_fast_path", _choice(_READY_FAST_PATH_MODES)),
    # --- runners & models ---
    Knob("auto_suggest_acs", _bool),
    Knob("default_effort", _opt_str),
    Knob("permission_mode", _str),
    Knob("reconcile_allowed_tools", _list),
    Knob("reconcile_command", _str),
    Knob("reconcile_model", _str),
    Knob("reconcile_strict_mcp", _bool),
    Knob("reconcile_web_tools", _bool),
    Knob("research_effort", _str),
    Knob("research_model", _str),
    Knob("runner", _str, per_repo=True),
    Knob("runner_enabled", _runner_enabled),
    Knob("runner_model", _opt_str, per_repo=True),
    Knob("suggest_acs_model", _opt_str),
    Knob("suggest_acs_prompt", _suggest_acs_prompt),
    # --- housekeeping ---
    Knob("archive_after", _int),
    Knob("backup_dir", _str),
    Knob("backup_interval", _int),
    Knob("backup_retention", _int),
    Knob("capture_session_logs", _bool),
    Knob("compact_interval", _int),
    Knob("compact_min_events", _int),
    Knob("file_hints", _bool, per_repo=True),
    Knob("opencode_user_commands_dir", _str),
    Knob("prune_interval", _int),
    Knob("session_log_format", _str),
    Knob("session_log_max_per_ticket", _int),
    Knob("session_log_retention_days", _int),
    Knob("user_commands_dir", _str),
    Knob("user_settings_path", _str),
    # --- env & security ---
    Knob("branch_prefix", _str),
    Knob("launchd_extra_path", _string_list),
    Knob("prime", _opt_str),
    Knob("repo_path", _str),
    Knob("repo_preflight", _bool),
    Knob("scrub_env", _string_list),
    # --- slack watcher ---
    Knob("slack_active_hours", _active_hours),
    Knob("slack_channel", _opt_str),
    Knob("slack_daily_cap", _nonneg_int),
    Knob("slack_idle_interval", _nonneg_int),
    Knob("slack_interval", _nonneg_int),
    Knob("slack_mcp_config", _opt_str),
    Knob("slack_model", _str),
    Knob("slack_read_tools", _string_list),
    Knob("slack_user_id", _opt_str),
    Knob("slack_workspace_url", _opt_str),
)

# `bash_max_timeout` is declared here too, but load() re-resolves it after the table,
# because its default depends on the already-loaded `no_output_timeout`.
MAESTRO_KEYS = frozenset({k.name for k in KNOBS})

# [repos.<name>] keys that override the board-wide knob of the same name:
# the table's value wins, unset inherits (resolved in `repos._binding_from_table`).
REPO_OVERRIDE_KEYS: tuple[str, ...] = tuple(k.name for k in KNOBS if k.per_repo)
_REPO_TABLE_KEYS = _REPO_ONLY_KEYS | frozenset(REPO_OVERRIDE_KEYS)


def _load_maestro_table(cfg: "Config", m: dict) -> None:
    unknown = set(m) - MAESTRO_KEYS
    if unknown:
        raise store.MaestroError(
            f"config.toml: [maestro] has unrecognized key(s): {', '.join(sorted(unknown))}")
    for knob in KNOBS:
        if knob.name in m:
            default = getattr(cfg, knob.name)
            setattr(cfg, knob.name, knob.coerce(m[knob.name], f"[maestro] {knob.name}", default))
    raw_bash = m.get("bash_max_timeout")
    if raw_bash is None and cfg.no_output_timeout and cfg.bash_max_timeout > cfg.no_output_timeout:
        # Unset ceiling on a board that deliberately reaps silence sooner than
        # the default ceiling: shrink the ceiling to fit rather than refuse a
        # config that was valid before this knob existed. Only an EXPLICIT
        # contradiction (both keys set) fails closed below.
        cfg.bash_max_timeout = cfg.no_output_timeout
    elif raw_bash is not None:
        cfg.bash_max_timeout = _int(raw_bash, "[maestro] bash_max_timeout", None)
    if cfg.bash_max_timeout < 0:
        raise store.MaestroError(
            f"config.toml: [maestro] bash_max_timeout must be >= 0 (got {cfg.bash_max_timeout})")
    if cfg.no_output_timeout and cfg.bash_max_timeout > cfg.no_output_timeout:
        # Fail closed: a session is legitimately SILENT for the whole of a
        # foreground Bash call, so the watchdog's silence budget must cover the
        # Bash ceiling or it kills a healthy session mid-test-suite.
        raise store.MaestroError(
            f"config.toml: [maestro] no_output_timeout ({cfg.no_output_timeout}s) is shorter "
            f"than bash_max_timeout ({cfg.bash_max_timeout}s) -- the watchdog would reap a "
            "reconciler mid-way through its foreground test run. Raise no_output_timeout "
            "(or set it to 0), or lower bash_max_timeout.")


def _load_repo_table(cfg: "Config", name: str, table: dict) -> dict:
    """Normalize one `[repos.<name>]` table. Override keys stay None when unset
    (meaning "inherit the board-wide knob"); a SET override is coerced and
    validated exactly like the board-wide knob of the same name."""
    raw_cap = table.get("max_spawns_per_sweep")
    raw_mode = table.get("mode", "git")
    raw_repo_tools = table.get("reconcile_allowed_tools", [])
    raw_test_selector = table.get("test_selector") or None
    if raw_test_selector is not None:
        try:
            testlang.validate_selector_template(raw_test_selector)
        except ValueError as exc:
            raise store.MaestroError(f"config.toml: [repos.{name}] {exc}") from exc
    # T-132: fail closed on a typo'd stack_tool too -- unset (None) is valid
    # (RepoBinding.stack_tool's own None-means-"auto" fallback), no board-wide
    # default to inherit (see _STACK_TOOLS), so this isn't a per_repo Knob.
    raw_stack_tool = table.get("stack_tool") or None
    if raw_stack_tool is not None and raw_stack_tool not in _STACK_TOOLS:
        raise store.MaestroError(
            f"config.toml: [repos.{name}] stack_tool must be one of "
            f"{sorted(_STACK_TOOLS)}, got {raw_stack_tool!r}")
    out = {
        "path": table["path"],
        "slug": table.get("slug"),
        "base_branch": table.get("base_branch", "main"),
        "branch_prefix": table.get("branch_prefix", cfg.branch_prefix),
        "default": bool(table.get("default", False)),
        "max_spawns_per_sweep": int(raw_cap) if raw_cap is not None else None,
        "mode": raw_mode if raw_mode in ("git", "local") else "git",
        # GA-10: unioned with the board-wide list, never a replacement -- []
        # means "nothing extra beyond board-wide", not "no tools at all".
        "reconcile_allowed_tools": raw_repo_tools if isinstance(raw_repo_tools, list) else [],
        # GA-17: this repo's gh credential (maestro/credentials.py); None = ambient gh.
        "gh_account": table.get("gh_account"),
        "token_env": table.get("token_env"),
        # GA-20: this repo's dependency-priming command -- see RepoBinding.prime.
        "prime": table.get("prime"),
        # T-98: None = the language profile's own format_selector.
        "test_selector": raw_test_selector,
        # T-132: this repo's stack_tool override -- validated above; None
        # (unset) means "auto" (see repos.RepoBinding.stack_tool /
        # repos.resolve_stack_tool).
        "stack_tool": raw_stack_tool,
    }
    for knob in KNOBS:
        if knob.per_repo:
            raw = table.get(knob.name)
            out[knob.name] = (None if raw is None
                              else knob.coerce(raw, f"[repos.{name}] {knob.name}", None))
    return out


def config_path(home: Path) -> Path:
    return home / "config.toml"


def _normalize_runner_enabled(raw, default: list) -> list:
    """OC-3: `[maestro] runner_enabled` accepts either a scalar (`"claude"`) or a
    list (`["claude", "opencode"]`) -- normalize both to a list of str. `None`
    (key absent) keeps *default*; anything else that isn't a str or a list of
    str is ignored (falls back to *default*) rather than wedging `load()` on a
    typo'd table or number."""
    if raw is None:
        return default
    if isinstance(raw, str):
        return [raw]
    if isinstance(raw, list) and all(isinstance(x, str) for x in raw):
        return raw
    return default


def load(home_arg: str | None = None) -> Config:
    home = store.resolve_home(home_arg)
    cfg = Config(home=home)
    path = config_path(home)
    if path.exists():
        data = tomllib.loads(path.read_text(encoding="utf-8"))
        _load_maestro_table(cfg, data.get("maestro", {}))
        raw_repos = data.get("repos", {})
        if isinstance(raw_repos, dict):
            for name, table in raw_repos.items():
                if not isinstance(table, dict):
                    continue
                # Checked before the `path`-less skip below so a path-less
                # table's typo is still caught.
                unknown = set(table) - _REPO_TABLE_KEYS
                if unknown:
                    raise store.MaestroError(
                        f"config.toml: [repos.{name}] has unrecognized key(s): "
                        f"{', '.join(sorted(unknown))}")
                if table.get("path"):
                    cfg.repos[name] = _load_repo_table(cfg, name, table)
        raw_scheduled = data.get("scheduled", [])
        cfg.scheduled = raw_scheduled if isinstance(raw_scheduled, list) else []
        n = data.get("notify", {})
        cfg.notify_command = n.get("notify_command", cfg.notify_command) or None
        raw_webhooks = n.get("webhook_urls", cfg.webhook_urls)
        cfg.webhook_urls = raw_webhooks if isinstance(raw_webhooks, list) else cfg.webhook_urls
        al = data.get("alarm", {})
        raw_fracs = al.get("spend_warn_fractions", cfg.alarm_spend_warn_fractions)
        cfg.alarm_spend_warn_fractions = (
            [float(x) for x in raw_fracs] if isinstance(raw_fracs, list)
            else cfg.alarm_spend_warn_fractions)
        cfg.alarm_cooldown_s = int(al.get("cooldown_s", cfg.alarm_cooldown_s))
        if "providers" in data:
            cfg.providers.update(data["providers"])
        # OC-4: [runner.opencode] is the one provider_config table this module
        # explicitly validates (fail-closed, same posture as _REPO_TABLE_KEYS) --
        # every other [runner.<name>]/[tracker.*]/[vcs.*]/etc table stays free-form,
        # opaque to config.py, per `provider_config`'s own docstring.
        raw_runner_table = data.get("runner", {})
        if isinstance(raw_runner_table, dict):
            raw_opencode_table = raw_runner_table.get("opencode")
            if isinstance(raw_opencode_table, dict):
                unknown = set(raw_opencode_table) - _RUNNER_OPENCODE_KEYS
                if unknown:
                    raise store.MaestroError(
                        f"config.toml: [runner.opencode] has unrecognized key(s): "
                        f"{', '.join(sorted(unknown))}")
            raw_pi_table = raw_runner_table.get("pi")
            if isinstance(raw_pi_table, dict):
                unknown = set(raw_pi_table) - _RUNNER_PI_KEYS
                if unknown:
                    raise store.MaestroError(
                        f"config.toml: [runner.pi] has unrecognized key(s): "
                        f"{', '.join(sorted(unknown))}")
                # T-105: [runner.pi.headers] must be a table of string->string
                # pairs -- fail closed the same way an unrecognized key does,
                # rather than let a malformed value silently reach
                # `store.generate_pi_models_json` and corrupt models.json.
                raw_headers = raw_pi_table.get("headers")
                if raw_headers is not None and (
                        not isinstance(raw_headers, dict)
                        or not all(isinstance(k, str) and isinstance(v, str)
                                   for k, v in raw_headers.items())):
                    raise store.MaestroError(
                        "config.toml: [runner.pi.headers] must be a table of "
                        "string->string pairs")
                raw_probe_host = raw_pi_table.get("probe_host")
                if raw_probe_host is not None and (
                        not isinstance(raw_probe_host, str) or not raw_probe_host.strip()):
                    raise store.MaestroError(
                        "config.toml: [runner.pi] probe_host must be a non-empty string")
            for _rname, _rtable in raw_runner_table.items():
                if isinstance(_rtable, dict):
                    _validate_runner_bin(_rname, _rtable.get("bin"))
        cfg.provider_config = {
            k: v for k, v in data.items()
            if k not in {"maestro", "providers"}
        }
        cfg.raw = data
    return cfg


DEFAULT_CONFIG_TOML = """\
# maestro configuration (project-agnostic). Fill in your providers.

[maestro]
# --- spawn & concurrency ---
backoff_base = 30
# backoff_cap = 3600            # ceiling (s) on the exponential backoff after a transient failure
# burn_repeat_threshold = 5       # RB-11: a PER-KEY rate cap, distinct from the fleet-wide
                                  # fleet-wide knobs -- catches sustained no-progress spend/spawns
                                  # on ONE ticket long before it could ever trip a fleet-wide
                                  # ceiling (measured: $1.40/hr per key, weeks from either).
                                  # `maestro doctor` WARNs once a key repeats byte-identical
                                  # failure text, or piles up spawns with observed_seq frozen,
                                  # this many times; the same threshold parks (dead-letters)
                                  # the key instead of respawning it once its failure text
                                  # repeats. 0 disables both the WARN and the park.
daily_spend_ceiling_usd = 150.0  # dispatch() spawns nothing once today's folded
                                  # session spend reaches this (enforced, not advisory;
                                  # surfaced by `maestro doctor` + the TUI fleet panel).
                                  # RB-8: a NEW home must not start uncapped -- an unset
                                  # ceiling silently disarms the fleet's one hard cost
                                  # guard (this exact knob sat unset on this project's own
                                  # dogfood board for the whole period since GA-11 added
                                  # it). 150.0 is this board's own value, set from real
                                  # spend data (~$58/day baseline as of 2026-08-08) --
                                  # generous headroom above a normal day, still an order
                                  # of magnitude below the 2026-07-19 runaway's $845.
                                  # Tune this to your own board's baseline; do not unset it.
max_concurrency = 12              # one COUNTED spawn: sizing the fleet at N concurrent
                                   # sessions can mean slightly more than N agents running
                                   # at once -- a `qa` session fans out ONE extra
                                   # `Agent`-tool Standards-axis sub-agent INSIDE that one
                                   # session when qa_standards_axis is on (see
                                   # health.spawn_rate/spawn_budget, denominated in
                                   # agent-equivalents, not sessions, for exactly this
                                   # reason). The Implementer<->QA loop itself is real,
                                   # separately-counted dispatcher spawns bouncing between
                                   # `implementing` and `qa` (RF-7), not in-session fan-out.
max_failures = 4                 # lifetime (never-reset) failure count -> dead-letter
                                  # (DEGRADED); a one-shot trip, not a per-attempt retry
                                  # budget -- see the field's docstring in this module.
max_impl_turns = 20
# max_spawn_attempts = 5          # fail instead of respawning after this many spawns with
                                  # zero progress (observed_seq unchanged)
# min_spawn_interval = 300        # hard floor between two spawns of the SAME key IN
                                  # THE SAME PHASE (default: reconcile_steady_interval).
                                  # Bounds the fleet even if the dispatcher is fired too
                                  # often. A phase hand-off since the last spawn bypasses
                                  # it -- only a same-phase respawn is held to this floor.
                                  # 0 disables the floor entirely for that key (a
                                  # legitimate debugging mode -- `maestro doctor` warns
                                  # when the effective value is 0). Negative is rejected
                                  # at load (exit 2), not silently clamped to 0.
# ratelimit_fallback_pause = 1800 # seconds to pause when resetsAt is missing/invalid/past
# ratelimit_grace = 60            # seconds added after resetsAt before resuming spawns
# ratelimit_max_pause = 21600     # cap on any single pause (0 disables the gate)
reconcile_steady_interval = 300
# runaway_pause_cooldown = 900    # seconds dispatch() auto-arms fleet.pause for on the
                                  # same runaway signal doctor reports (0 disables the
                                  # auto-brake; runaway_spawns_per_hour = 0 disables both)
# runaway_spawns_per_hour = 200   # `maestro doctor` trips runaway above this fleet-wide
                                  # spawns/hour (default: derived from the spawn floor
                                  # itself; 0 disables the check)

# --- timeouts & watchdog ---
# bash_max_timeout = 1800         # ceiling on ONE foreground Bash call inside a reconciler
                                  # (exported as BASH_MAX_TIMEOUT_MS and BASH_DEFAULT_TIMEOUT_MS
                                  # to the spawned runner; Claude Code's built-in ceiling is
                                  # 600s and its built-in bare-call default is 120s). This is
                                  # the budget the implementing skill's single foreground test
                                  # run must fit in -- raise it for a slower suite, and raise
                                  # no_output_timeout with it. 0 = don't export.
# max_session_seconds = 7200      # kill+fail a claim whose session ran longer than this
                                  # (0 disables). Generous default -- real implementation
                                  # sessions legitimately run 30-60+ min.
# max_session_turns = 250         # RB-15: raw model-turn cap per spawned session (0
                                  # disables), enforced natively at spawn where the runner
                                  # supports one (claude --max-turns; opencode's generated
                                  # --agent stub gets a `steps:` ceiling) -- NOT the same
                                  # counter as max_impl_turns (self-reported implementer/QA
                                  # rounds). pi has no native equivalent; relies entirely on
                                  # max_turn_wallclock_seconds.
# max_turn_wallclock_seconds = 900  # RB-15: dispatcher-side backstop for max_session_turns
                                  # (0 disables) -- a wall-clock approximation ("this session
                                  # has almost certainly blown its turn budget by now"),
                                  # deliberately shorter than max_session_seconds.
                                  # pi's ONLY protection (no native turn cap of its own);
                                  # defense-in-depth for claude/opencode too, in case the
                                  # native cap is ignored.
# no_output_timeout = 1800        # kill+fail a claim whose session LOG hasn't been written
                                  # to in this many seconds (0 disables); independent of
                                  # max_session_seconds. Exempt when the claim has no
                                  # log_path (capture_session_logs = false).
                                  # Must be >= bash_max_timeout when non-zero (a
                                  # foreground Bash call writes nothing to the log while it
                                  # runs) -- config.load refuses an explicit shorter value;
                                  # with bash_max_timeout unset, the ceiling shrinks to fit.
prime_timeout = 600              # T-90: bounds the `prime` command below/[repos.<name>] prime --
                                  # a SEPARATE budget from worktree_timeout; raising one has
                                  # no effect on the other. Raise this for a repo whose cold
                                  # dependency install (e.g. `yarn install` in a large web
                                  # checkout) legitimately exceeds 10 minutes. Per-[repos.<name>]
                                  # override wins (T-90).
# provider_probe_interval_s = 300  # reuse check_provider_availability's TCP probe result for this
                                  # many seconds per host instead of re-probing every sweep (0 disables caching)
# unverified_claim_max_age = 86400  # ceiling (s) for honoring an unverifiable ("unknown"
                                    # identity) claim by raw pid liveness before releasing it
# worktree_fetch_timeout = 240    # `worktree ensure`'s `git fetch origin <base>` timeout.
                                  # Per-[repos.<name>] override wins.
worktree_timeout = 600           # `git worktree add`/adopt's own timeout (MTO-1); raise this
                                  # for a monorepo whose checkout legitimately takes longer --
                                  # never scale it down, a killed-mid-checkout worktree looks
                                  # complete (dir present) but isn't. Per-[repos.<name>] override
                                  # wins (T-90).

# --- CI & review ---
# base_ci_watch = true             # T-315: poll the base branch's CI; on red, alarm and file one
                                  # fix ticket per episode, and keep a PR whose failing tests
                                  # already fail on base in awaiting-ci. False (default) makes
                                  # no base-branch CI call. Per-[repos.<name>] override wins.
# base_drift_policy = "on_conflict" # "always" | "daily" | "on_conflict" -- whether a worktree
                                  # merely BEHIND its base branch (not GitHub-CONFLICTING) alone
                                  # re-routes an awaiting-ci/in-review ticket back to implementing
                                  # (rebase + force-push, restarting CI). Default "on_conflict":
                                  # cannot livelock a fast-moving shared integration branch.
                                  # "always" = today's unconditional behavior; "daily" = at most
                                  # once/calendar-day/ticket. Per-[repos.<name>] override wins.
                                  # Unknown value fails config load closed (see _BASE_DRIFT_POLICIES).
# ci_auto_rerun = true             # T-123: on a failing PR poll, request one `gh run
                                  # rerun --failed` for the head SHA instead of
                                  # immediately routing to `implementing` -- measured:
                                  # 19/33 CI-failing episodes on this board went green
                                  # on a re-run with no code change. False (default) is
                                  # byte-identical. Per-[repos.<name>] override wins.
# ci_failure_excerpt = true        # T-123: capture <= 2KB of the failed job's log tail
                                  # into CiObserved.payload.failure_excerpt on the
                                  # observation that routes to `implementing` after a
                                  # rerun -- surfaced in the routing reason and
                                  # derived/context/<KEY>.md. False (default) is
                                  # byte-identical.
# ci_rerun_grace = 900             # T-123: seconds a still-failing poll withholds
                                  # routing after the one rerun request for a head SHA,
                                  # bridging the gap before GitHub's rollup reflects the
                                  # rerun -- past this window a still-failing poll is
                                  # trusted as the rerun's real outcome and routes.
# lint_command = ".venv/bin/python -m ruff check maestro tests"  # T-314: `maestro open-pr` and
                                  # `maestro handoff` refuse, printing its output, until it exits 0.
                                  # Unset runs nothing. Per-[repos.<name>] override wins.
# pr_split_threshold = 800        # T-126: lines changed (additions + deletions vs base) above
                                  # which `implementing` proposes a stack of smaller PRs
                                  # (`maestro ask`) instead of opening/growing one big one. 0
                                  # disables the check. Per-[repos.<name>] override wins.
# review_noise_authors = []       # T-125: exact review-author logins (e.g. "github-actions[bot]")
                                  # filtered the same way as review_noise_patterns.
# review_noise_patterns = []      # T-125: regexes (fullmatch); a matching COMMENTED/APPROVED/
                                  # INLINE_COMMENT review body still records ReviewFeedbackReceived
                                  # but routes nothing (CHANGES_REQUESTED is never filtered).
                                  # Empty by default -- ships dark. A malformed regex fails
                                  # config load closed.

# --- QA/AC gates ---
# allowed_paths = ["maestro/**", "tests/**"]  # T-149: globs (`**` crosses directories) a branch's
                                  # diff may touch. A diff touching anything outside routes to
                                  # awaiting-human with an approval question listing those files
                                  # (an answered approval for the same tree state passes). Empty
                                  # (default) means no restriction. Per-[repos.<name>] override wins.
# awaiting_ci_qa_gate = true       # T-85: default ON (shown here) refuses `set-phase awaiting-ci`
                                  # unless every current-hash AC has a PASSING spec-axis QA
                                  # verdict, not merely no failing one -- set false to revert to
                                  # pre-T-85's weaker check
# language = "go"                  # T-96: board-wide DEFAULT for [repos.<name>] language (below) --
                                  # same "table wins, unset inherits" precedence as test_command
                                  # (see test_command). Only needed for a single-repo home with no [repos.*]
                                  # table at all; a multi-repo home sets language per table
                                  # instead. Unset (default) means every repo binding with no
                                  # language of its own resolves to "python", unchanged. Setting
                                  # test_command on a non-python repo with language left unset
                                  # (here AND per-table) fails a test:-annotated AC closed, once,
                                  # legibly -- see [repos.<name>] language below.
# post_qa_skill = "/my-pr-polish"  # T-115: board-wide DEFAULT skill to fire, exactly once per QA
                                  # pass, at the qa -> awaiting-ci trigger point (once every
                                  # current-hash AC carries a passing spec-axis QA verdict) --
                                  # a slash-command name resolving to an installed skill file
                                  # (the human's own -- rewrite the PR description, post a
                                  # summary comment, notify a channel; that's the skill's
                                  # business, not maestro's). [repos.<name>] post_qa_skill below
                                  # overrides this per repo. Default unset -- fires nothing
                                  # (ships dark). Malformed value fails config load closed.
# post_qa_skill_runner = "pi"      # T-117: which runner spawns post_qa_skill -- unset means
                                  # "claude" (byte-identical to before this knob existed). A
                                  # non-claude value gets the same fail-closed preflight
                                  # (registered/enabled/binary/daemon/model/concurrency) a real
                                  # reconciler spawn gets; any failure silently retries next
                                  # sweep -- this hook never parks a ticket in awaiting-human.
# post_qa_skill_runner_model = "baseten/zai-org/GLM-5.3"  # T-117: unset falls back to the
                                  # board-wide `runner_model` default. Can't run without a
                                  # `post_qa_skill_runner` other than claude to pair with it.
                                  # `maestro trigger-post-qa <KEY>` (also bindable from the TUI)
                                  # fires post_qa_skill on demand, bypassing the QA-pass gate and
                                  # its once-per-pass dedup -- useful to re-run the skill, or to
                                  # try it before a real QA pass reaches awaiting-ci.
# qa_phase_gate = true             # T-85: default ON (shown here) refuses `maestro qa-verdict`
                                  # (no event appended) unless the ticket's folded phase is `qa`
                                  # -- set false to revert to pre-T-85 behavior (a verdict
                                  # honored from any phase)
# qa_skill = "/my-review"          # review skill the `qa` step runs on the diff before judging
                                  # the ACs (claude runner only): a blocking finding fails the AC
                                  # it touches, or routes back to implementing if it touches none;
                                  # the rest land as a Note. [repos.<name>] qa_skill overrides
                                  # this per repo. Default unset -- runs nothing.
# qa_standards_axis = true         # spawn a second, parallel QA sub-agent in `qa` that
                                  # checks CLAUDE.md conventions + a Fowler-smell baseline; advisory
                                  # only (does not block awaiting-ci), roughly doubles QA spend
# test_command = ".venv/bin/python -m pytest -q"   # RB-12: this is the BOARD-WIDE DEFAULT --
                                  # unset (default) leaves every existing home behaving exactly
                                  # as today. [repos.<name>] test_command below overrides this
                                  # per repo, and a repo-level command arms the gate even while
                                  # this board-wide key stays unset. Once armed (by either key)
                                  # for a repo, `implementing -> qa` refuses (`maestro set-phase
                                  # ... qa`, non-zero exit, no event) unless `maestro
                                  # capture-tests <key>` has a passing record captured by MAESTRO
                                  # ITSELF (a real subprocess, its own exit code) at the CURRENT
                                  # tree state (commit sha + a hash of the dirty tree) -- a
                                  # self-reported "tests pass" note never satisfies this. A
                                  # matching record is reused, never re-run, so a 60s sweep never
                                  # re-runs a 115s suite for nothing. `--force` on `set-phase`
                                  # overrides, same as the unverified-ACs gate. No-ops for a
                                  # `mode = "local"` binding (no suite to run).
# test_deletion_gate = true        # T-84 (H4): a green suite is a weak oracle for REMOVAL. The
                                  # verifying stage diffs test names (per-language, see
                                  # [repos.<name>] language below) against base; net deletions
                                  # route to awaiting-human for sign-off instead of QA (renames
                                  # never count; an answered sign-off for the same tree state
                                  # passes). false disables.

# --- fast paths ---
# answer_fast_path = "off"         # T-122: "off" | "shadow" | "on" -- whether the dispatcher's
                                  # due loop routes an exact-literal human approval ("ok"/"yes"/
                                  # "approve"/etc, paired with an ops.ask content-hash qid, on a
                                  # non-research ticket) straight to `ready` itself, in the same
                                  # sweep, instead of spawning a full awaiting-human reconciler.
                                  # Default "off": byte-identical to today. "shadow" records a
                                  # would_route_answer decision but still spawns the reconciler --
                                  # the go/no-go signal for "on". "on" folds the inbox, sets phase
                                  # ready with reason "approved: <verbatim answer>" by actor
                                  # "dispatcher", acks, and records answer_routed; every other
                                  # answer shape keeps today's spawn. Unknown value fails config
                                  # load closed (see _ANSWER_FAST_PATH_MODES).
# nudge_on_human_input = true   # run an in-process dispatch right after `ans`/`cmd`/`create`
# ready_fast_path = "off"          # T-138: "off" | "on" -- whether the dispatcher's own sweep
                                  # applies the `ready` phase's fully-scripted rules inline
                                  # (dependsOn, kind/mode, worktree_ensure, set-phase) instead of
                                  # spawning a claude -p reconciler for it. Default "off":
                                  # byte-identical to today. "on" falls back to today's spawn only
                                  # for a free-text inbox command, a prime/node_modules-heavy
                                  # binding, or a worktree_ensure failure other than the T-81
                                  # witnessed-worktree refusal (which parks awaiting-human
                                  # instead). Unknown value fails config load closed (see
                                  # _READY_FAST_PATH_MODES).

# --- runners & models ---
# auto_suggest_acs = true       # draft 3-6 ACs (via `ops.suggest_acs`) into a human-created ticket with none
# default_effort = "high"      # global --effort default for spawned sessions (unset = omit --effort)
# permission_mode = "acceptEdits"   # claude --permission-mode for spawned reconcilers
# reconcile_allowed_tools = ["Bash(npm test:*)"]   # board-wide --allowedTools additions, unioned
                                  # with the resolved repo's own [repos.<name>]
                                  # reconcile_allowed_tools (default [] -- no extra grant)
# reconcile_command = "/maestro-reconcile"   # slash command a spawned reconciler runs
# reconcile_model = "sonnet"      # model for spawned reconciler sessions
# reconcile_strict_mcp = false    # claude spawns pass --strict-mcp-config, so a session loads no MCP
                                  # server from the operator's user/project config or plugins
# reconcile_web_tools = true      # grant spawned reconcilers WebSearch/WebFetch via --allowedTools
# research_effort = "high"       # --effort for kind=research tickets
# research_model = "opus"         # model for kind=research tickets
# runner = "claude"               # board-wide fallback runner for implementation spawns when a spec
                                  # carries no `runner:` override ("claude" | "opencode" | "pi")
# runner_enabled = ["claude"]     # board-wide kill switch: dispatch() only ever spawns a
                                  # runner named here (default: claude only). A scalar
                                  # ("claude") works too. Consulted before OC-2's own
                                  # preflight (binary probe, daemon probe) -- flipping this
                                  # is the only lever needed to arm/disarm a non-claude
                                  # runner fleet-wide, no spec edits required.
# runner_model = "qwen3-coder:30b"   # board-wide fallback model for that runner (unset = runner default)
# suggest_acs_model = "opus"      # T-118: model `ops.suggest_acs` (the TUI's suggest-ACs
                                  # action) passes to `claude -p` -- default: unset, falls
                                  # back to reconcile_model.
# suggest_acs_prompt = "Draft 3-6 ACs as a JSON array of strings:\\n\\n{spec}"
                                  # T-118: prompt template over the {spec} placeholder (the
                                  # ticket's spec.md text; write a literal brace as {{ }}) --
                                  # default: unset, uses the built-in prompt in
                                  # ops.SUGGEST_ACS_PROMPT. A template lacking {spec}, or
                                  # naming another placeholder, fails config load closed.

# --- housekeeping ---
# archive_after = 259200          # seconds a DONE ticket stays visible before being moved out of
                                  # list_keys/dashboards (None disables; 0 = archive next sweep)
# backup_dir = "~/.maestro/myhome-backups"   # default: a sibling dir of the home
# backup_interval = 3600          # auto-snapshot events/tickets/inbox/config on this cadence (0 disables)
# backup_retention = 24           # keep this many most-recent snapshots (0 = keep all)
# capture_session_logs = true   # write each spawned session's output under agent-logs/<KEY>/
# compact_interval = 21600        # fold pre-snapshot events into the archive on this cadence
                                  # (0 disables; a manual `maestro compact <key>` always works)
# compact_min_events = 200        # skip compacting a key until its folded log reaches this size
# file_hints = true                # T-124: board-wide DEFAULT for [repos.<name>] file_hints
                                  # (below) -- same "table wins, unset inherits" precedence as
                                  # test_command. false (default) ships dark: the context
                                  # dossier is byte-identical to before this knob existed. true
                                  # adds "## Suggested starting points"/"## Symbol map"/"## Files
                                  # edited in prior sessions" sections computed by
                                  # maestro/locate.py -- run `maestro locate --eval` first and
                                  # confirm its merged-list recall@5 at least matches the
                                  # MENTION-only baseline before turning this on for real.
# opencode_user_commands_dir = "~/.config/opencode/command"   # override for `install-commands`'s
                                  # opencode target (MAESTRO_OPENCODE_COMMANDS_DIR wins when set)
# prune_interval = 3600           # auto-prune stale session logs on this cadence (0 disables)
# session_log_format = "stream-json"   # "stream-json" | "text"
# session_log_max_per_ticket = 200 # keep at most N session logs per ticket (0/None = unlimited)
# session_log_retention_days = 14 # delete session logs older than N days (0/None = keep all)
# user_commands_dir = "~/.claude/commands"   # override for `install-commands --user` (MAESTRO_USER_COMMANDS_DIR
                                  # wins when set)
# user_settings_path = "~/.claude/settings.json"   # user-scope settings layer for the doctor
                                  # permission-surface check (MAESTRO_USER_SETTINGS_PATH wins when set)

# --- env & security ---
# branch_prefix = "maestro/"   # branch name prefix for ticket worktrees
# launchd_extra_path = ["~/.volta/bin"]   # T-205: extra dirs on the LaunchAgent PATH (node, rg, ...);
                                  # re-applied on every `maestro fleet up`
# prime = "python3 -m venv .venv && .venv/bin/pip install -q -e '.[dev,tui]'"
                                  # dependency-install command for the implicit default binding
                                  # (no [repos.*] table at all -- see [repos.<name>] prime below
                                  # for the multi-repo equivalent). Run ONCE per fresh worktree by
                                  # `maestro worktree ensure`, cwd=worktree, with $WT/$REPO/$KEY
                                  # in its environment -- never by the dispatcher.
# repo_path = "/abs/path/to/repo"   # primary repo the reconciler builds in (single-repo homes)
# repo_preflight = true            # refuse to spawn/sync into a mid-merge or conflict-marked repo_path
# scrub_env = ["GH_TOKEN_*"]      # T-144: exact names or fnmatch globs dropped from every
                                  # spawned reconciler's env and every dispatcher-run test/check
                                  # subprocess -- for a human shell's own secrets. Board-wide
                                  # only. Each [repos.<name>] token_env and the configured
                                  # tracker's token/key env var are always dropped too, with no
                                  # listing needed here. Empty by default (ships dark). GH_TOKEN
                                  # itself is never dropped.

# --- slack watcher ---
# slack_active_hours = "09:00-19:00"   # T-255: local window the fast slack_interval applies in
                                  # ("" = always); outside it slack_idle_interval applies
# slack_channel = "C0123456789"   # the one channel the watcher reads; unset keeps the watcher dark
# slack_daily_cap = 900           # watcher sessions per UTC day (0 = uncapped)
# slack_idle_interval = 1800      # seconds between polls outside the active hours
# slack_interval = 60             # seconds between polls inside the active hours
# slack_mcp_config = '{"mcpServers": {"slack": {"type": "http", "url": "https://..."}}}'
                                  # the watcher's own `claude --mcp-config` (a JSON file path or
                                  # string); required while reconcile_strict_mcp strips every
                                  # other MCP server from claude spawns
# slack_model = "haiku"           # the cheapest configured model
# slack_read_tools = ["mcp__slack__read_channel"]   # the Slack read tools the session is granted
# slack_user_id = "U0123456789"   # only messages that directly @mention this user become reviews
# slack_workspace_url = "https://acme.slack.com"   # builds each review's link back to its message

[providers]
tracker = "none"          # "none" | "jira" | "jira_cli" | "linear" | "github_issues" | custom
                          # may also be a list, e.g. ["jira", "linear"], to run more than one
                          # tracker concurrently -- each ticket refreshes against the one it
                          # came from (`external_source`), on its own `sync_interval` cursor
vcs = "none"              # "none" | "github_cli" | custom
fetcher = "none"          # "none" | "command" (runs a shell command to import tickets)
implementer = "claude_skill"

# Example provider settings (uncomment + edit):
# [tracker.jira_cli]
# project_key = "PROJ"
# user = "you@example.com"
#
# [tracker.jira]              # REST adapter; opt-in ticket import + tracking sync
# base_url = "https://acme.atlassian.net"
# email = "you@acme.com"
# token_env = "JIRA_API_TOKEN"   # token read from env, never stored in config
# import_jql = "(reporter = currentUser() OR assignee = currentUser()) AND statusCategory = 'To Do'"
# import_fields = ["summary", "description", "status", "issuetype"]
# sync_interval = 900            # seconds between dispatcher sync ticks
# auto_import = false            # T-110: default false -- a dispatcher sweep never bulk-imports
                                  # on its own; run `maestro sync-tracker --name jira` by hand
                                  # (or set true to restore the old polled-import behavior).
                                  # Per-ticket refresh of already-imported tickets is unaffected.
#
# [tracker.linear]             # GraphQL adapter; opt-in ticket import + tracking sync
# api_key_env = "LINEAR_API_KEY"   # personal API key read from env, never stored in config
# import_filter = { assignee = { isMe = { eq = true } }, state = { type = { nin = ["completed", "canceled"] } } }
# sync_interval = 900            # seconds between dispatcher sync ticks
# auto_import = false            # T-110: same knob as [tracker.jira] above (default false)
#
# [vcs.github_cli]
# repos = ["owner/repo"]
# branch_prefix = "you/"
# sync_interval = 120            # seconds between dispatcher PR/CI/review polls
#
# [fetcher.command]
# cmd = "~/bin/import-tickets.sh"   # writes create-requests to the _new inbox

# [repos.<name>]                    # optional multi-repo bindings; `maestro create --repo <name>`
# path = "/abs/path/to/repo"        # required
# slug = "owner/repo"               # for the vcs provider (gh, etc.) -- git mode only
# base_branch = "main"              # default: "main" -- git mode only
# branch_prefix = "you/"            # default: [maestro] branch_prefix -- git mode only
# default = true                    # this binding is the implicit default (optional)
# max_spawns_per_sweep = 5          # cap this repo's spawns in ONE dispatcher sweep (optional;
                                     # default: uncapped). Composes with, never replaces,
                                     # min_spawn_interval/max_spawn_attempts/the fleet-wide rate gate.
# mode = "local"                    # "git" (default: worktree/branch/PR) or "local" -- a plain
                                     # directory (a notes vault, `~/.claude` for self-editing
                                     # skills) with no branch/PR path; the reconciler writes in
                                     # place, backing up the target first (`maestro local-backup`).
# reconcile_allowed_tools = ["Bash(npm test:*)"]   # this repo's own git/gh/test --allowedTools
                                     # surface; unset inherits just the board-wide list (unioned,
                                     # never replaces it)
# base_ci_watch = true               # T-315: this repo's override of [maestro] base_ci_watch --
                                     # unset inherits the board-wide default.
# base_drift_policy = "on_conflict" # this repo's base_drift_policy override -- default: unset,
                                     # inherits [maestro] base_drift_policy. e.g. a fast-moving
                                     # shared integration branch wants "on_conflict" even if the
                                     # board-wide default is "always" for its other, quieter repos.
# test_command = "go test ./..."    # T-83: this repo's own test_command override -- default:
                                     # unset, inherits [maestro] test_command. Lets a home
                                     # spanning more than one repo/language (a Go repo here, a
                                     # yarn repo elsewhere) give each its own correct suite
                                     # command instead of leaving the whole verification tier
                                     # (RB-12/RB-14, and T-79's `check:` annotation) dark.
# language = "go"                   # T-84: this repo's test surface language -- "python"
                                     # (default: unset, inherits board-wide [maestro] language
                                     # above; unset there too means "python"), "go", or
                                     # "typescript". Selects the added/deleted test-name extractor
                                     # and the `test:` annotation's DEFAULT selector syntax (pytest
                                     # `path::id`, `go test -run`, jest `-t`) and the H4
                                     # test-deletion gate's test-file scope (see
                                     # maestro/testlang.py) -- unset keeps every existing
                                     # pytest-only home byte-identical. An unrecognized value
                                     # fails config load closed (see testlang.SUPPORTED); T-96:
                                     # leaving this unset while test_command is set on a
                                     # non-python repo fails a test:-annotated AC closed too, once,
                                     # legibly, instead of bouncing implementing<->verifying
                                     # forever -- set this key to fix.
# test_selector = "bzl test //{dir}/... --test_filter='^({names})$'"
                                     # T-98: this repo's test-INVOCATION template, orthogonal to
                                     # `language` above (which stays the extraction axis --
                                     # where a test name lives in a diff, and H4's file scope).
                                     # Overrides ONLY how a named test is run, e.g. "extract like
                                     # go, invoke like Bazel" for a Go package wrapped in a Bazel
                                     # build. A format string over {test_command}, {path}, {dir},
                                     # {name}, {names} (testlang.SELECTOR_PLACEHOLDERS) -- default:
                                     # unset, keeps the language profile's own format_selector
                                     # byte-identical. An unknown placeholder or malformed braces
                                     # fails config load closed, same posture as `language`.
# gh_account = "work-login"         # resolve this repo's gh credential via
                                     # `gh auth token --user <login>` at spawn/poll time
                                     # (needs `gh` + an unlocked keychain on the dispatcher
                                     # host). token_env below wins when both are set.
# token_env = "GH_TOKEN_DDOG"       # resolve this repo's gh credential from this env var
                                     # instead (deterministic under launchd, no keyring --
                                     # get the var into the LaunchAgent's own environment,
                                     # see maestro/fleet.py). Neither set = ambient gh
                                     # account (today's behavior). Fails closed: a
                                     # configured credential that can't be resolved blocks
                                     # this repo's spawns/polls rather than falling back to
                                     # ambient -- see maestro/credentials.py. Covers `gh`
                                     # API calls only, not `git push` over ssh/osxkeychain.
# prime = "npm ci"                  # dependency-install command run ONCE per fresh worktree
                                     # by `maestro worktree ensure`, cwd=worktree, with
                                     # $WT/$REPO/$KEY in its environment. Read ONLY from this
                                     # file (never a spec/payload field) and run ONLY by the
                                     # reconciler session -- never by the dispatcher. Unset =
                                     # nothing runs (today's behavior). A non-zero exit or a
                                     # timeout fails `worktree ensure` loudly, never silently.
# prime_timeout = 900               # T-90: this repo's override of [maestro] prime_timeout
                                     # above -- unset inherits the board-wide default. Bounds
                                     # ONLY the `prime` command; has no effect on
                                     # worktree_timeout below.
# worktree_timeout = 1800           # T-90: this repo's override of [maestro] worktree_timeout
                                     # above -- unset inherits the board-wide default. Bounds
                                     # ONLY `git worktree add`/adopt; has no effect on
                                     # prime_timeout above.
# worktree_fetch_timeout = 300      # this repo's override of [maestro] worktree_fetch_timeout
                                     # above -- unset inherits the board-wide default.
# post_qa_skill = "/my-pr-polish"   # T-115: this repo's override of [maestro] post_qa_skill
                                     # above -- unset inherits the board-wide default. See that
                                     # key's own comment for the trigger point and shape.
# post_qa_skill_runner = "pi"        # T-117: this repo's override of [maestro]
                                     # post_qa_skill_runner -- unset inherits the board-wide default.
# post_qa_skill_runner_model = "baseten/zai-org/GLM-5.3"  # T-117: ditto, for
                                     # post_qa_skill_runner_model.
# qa_skill = "/my-review"            # this repo's override of [maestro] qa_skill above --
                                     # unset inherits the board-wide default.
# ci_auto_rerun = true              # T-123: this repo's override of [maestro]
                                     # ci_auto_rerun above -- unset inherits the
                                     # board-wide default.
# ci_rerun_grace = 900               # T-123: this repo's override of [maestro]
                                     # ci_rerun_grace above -- unset inherits the
                                     # board-wide default.
# ci_failure_excerpt = true          # T-123: this repo's override of [maestro]
                                     # ci_failure_excerpt above -- unset inherits the
                                     # board-wide default.
# lint_command = "ruff check ."      # T-314: this repo's override of [maestro] lint_command
                                     # above -- unset inherits the board-wide default.
# runner = "opencode"               # this repo's default runner -- a spec `runner:` line wins,
                                     # unset inherits [maestro] runner.
# runner_model = "qwen3-coder:30b"   # ditto, for [maestro] runner_model (falls through
                                     # independently of `runner`).
# file_hints = true                 # T-124: this repo's override of [maestro] file_hints
                                     # above -- unset inherits the board-wide default.
# pr_split_threshold = 1500         # T-126: this repo's override of [maestro]
                                     # pr_split_threshold above -- unset inherits the
                                     # board-wide default.
# allowed_paths = ["src/**"]         # T-149: this repo's override of [maestro] allowed_paths
                                     # above -- unset inherits the board-wide default.

# [runner.opencode]                 # OC-4: opencode's own runner-scoped settings; unknown
                                     # keys here fail config.load (fail-closed, see
                                     # config._RUNNER_OPENCODE_KEYS)
# concurrency = 1                   # cap on concurrently-running opencode reconcilers,
                                     # independent of (and typically tighter than) the
                                     # fleet-wide max_concurrency above -- default 1 until
                                     # measured: opencode wedges intermittently at `init`
                                     # and every process shares one on-disk sqlite db
# phases = ["implementing"]         # T-54: which phase(s) a ticket's `runner: opencode`
                                     # (or this board's own `runner` default) may actually
                                     # spawn under -- default ["implementing"] (unchanged
                                     # from before this key existed); admitting a read-mostly
                                     # phase (e.g. "qa", "triaging", "researching") too is a
                                     # deliberate, reviewable edit here, never a code change
# models = ["qwen3-coder:30b"]      # OC-6: ollama tags to register in the generated
                                     # opencode.jsonc's local "ollama" provider (each pinned
                                     # tool_call = true); unset falls back to [maestro]
                                     # runner_model. `maestro install-commands` is what writes
                                     # the file this actually feeds.
# host = "127.0.0.1:11434"          # OC-6: optional OLLAMA_HOST override for that same
                                     # provider's baseURL; unset resolves the ambient
                                     # OLLAMA_HOST env var same as `maestro runners` does
# bin = "~/.volta/bin/pi"           # absolute path to the runner binary. Its DIRECTORY is
                                     # prepended to the PATH of every spawned reconciler, of
                                     # the spawn preflight's own probe, and of the LaunchAgent
                                     # plist `maestro fleet up` writes -- which is the point:
                                     # launchd runs with a minimal PATH, so a runner installed
                                     # under $HOME (a volta/asdf shim) resolves in your shell
                                     # and is invisible to the daemon, which then skips those
                                     # tickets silently, forever. Extending PATH rather than
                                     # just pinning argv[0] also covers the tools the runner
                                     # itself shells out for -- `api_key` below is a resolver
                                     # expression pi executes on its own. Only the SHAPE is
                                     # validated at load (non-empty, absolute); whether it
                                     # exists is a health fact, so `maestro doctor` reports it
                                     # rather than config.load refusing to run the diagnostic.
                                     # The FILENAME must match the runner name -- only the
                                     # directory goes on PATH, and the runner is still invoked
                                     # by bare name -- so symlink a versioned install.
                                     # Unset = resolve the bare name on PATH, exactly as before.

# [runner.pi]                       # T-56 (PI-4): pi's own maestro-owned agent home --
                                     # unknown keys here fail config.load (fail-closed, see
                                     # config._RUNNER_PI_KEYS). `store.generate_pi_models_json`
                                     # regenerates $PI_CODING_AGENT_DIR/models.json from this
                                     # table before every spawn (sessions.RoutingSessions.spawn,
                                     # its one call site), so no developer's real ~/.pi config
                                     # can ever shadow what a reconciler resolves.
# bin = "~/.volta/bin/pi"           # absolute path to the runner binary. Its DIRECTORY is
                                     # prepended to the PATH of every spawned reconciler, of
                                     # the spawn preflight's own probe, and of the LaunchAgent
                                     # plist `maestro fleet up` writes -- which is the point:
                                     # launchd runs with a minimal PATH, so a runner installed
                                     # under $HOME (a volta/asdf shim) resolves in your shell
                                     # and is invisible to the daemon, which then skips those
                                     # tickets silently, forever. Extending PATH rather than
                                     # just pinning argv[0] also covers the tools the runner
                                     # itself shells out for -- `api_key` below is a resolver
                                     # expression pi executes on its own. Only the SHAPE is
                                     # validated at load (non-empty, absolute); whether it
                                     # exists is a health fact, so `maestro doctor` reports it
                                     # rather than config.load refusing to run the diagnostic.
                                     # The FILENAME must match the runner name -- only the
                                     # directory goes on PATH, and the runner is still invoked
                                     # by bare name -- so symlink a versioned install.
                                     # Unset = resolve the bare name on PATH, exactly as before.
# provider = "zai"                  # the `providers.<name>` key models.json registers under
                                     # (default "zai" -- the vendor whose bundled catalogue this
                                     # ticket's models table extends)
# base_url = "https://api.z.ai/api/coding/paas/v4"
                                     # the Coding-Plan SUBSCRIPTION endpoint -- NOT
                                     # "https://api.z.ai/api/paas/v4" (metered pay-as-you-go);
                                     # the vendor warns the wrong one silently fails to consume
                                     # subscription quota. A config value, never hardcoded.
# api = "openai-completions"        # pi's own wire-protocol name for this provider
# api_key = "$ZAI_API_KEY"          # a RESOLVER EXPRESSION only -- "$ENV_VAR" (interpolated)
                                     # or "!command" (executed, stdout used) -- written through
                                     # verbatim. maestro never reads or holds the secret value.
#
# [runner.pi.headers]               # T-105: custom HTTP headers a gateway requires beyond the
                                     # bearer api_key (e.g. an internal auth proxy rejecting
                                     # requests missing a `source`/`org-id` header) -- string ->
                                     # string, written through VERBATIM into models.json under
                                     # pi's own `headers` provider field (same posture as
                                     # api_key: never read/resolved here). Unset produces a
                                     # byte-identical models.json to before this table existed.
# source = "maestro"
# org-id = "your-org-id"
#
# probe_host = "llm-gateway.example.com"  # host `maestro doctor`'s provider-availability probe
                                     # connects to for pi sessions; unset = the provider's built-in
                                     # host, and an unmapped provider is reported unprobed
# version = "0.79.2"                # pinned installed `pi --version`; health.check_pi_version
                                     # WARNs when the real binary drifts from this
# concurrency = 1                   # PI-8: cap on concurrently-running pi reconcilers -- default
                                     # 1: the likely provider's usage policy scopes a subscription
                                     # to 1-2 concurrent projects, with documented account-level
                                     # fair-use enforcement against exactly maestro's fan-out
# phases = ["qa"]                   # PI-8: which phase(s) a ticket's `runner: pi` (or this
                                     # board's own `runner` default) may actually spawn under --
                                     # default is NONE (unlike opencode's ["implementing"]):
                                     # admitting pi to `implementing` is a separate, reviewable
                                     # edit here, made only once the guard has been proven live
#
# [runner.pi.compat]                # the provider-level compat block (pi's own schema);
                                     # mirrors the bundled "zai" entries' own compat so the
                                     # newer model behaves identically to its bundled siblings
# supportsDeveloperRole = false
# thinkingFormat = "zai"
# zaiToolStream = true
#
# [runner.pi.models."glm-5.2"]      # one table per model id this provider registers; context
                                     # window and pricing are the vendor's OWN published figures
                                     # (docs.z.ai/guides/llm/glm-5.2 and
                                     # docs.z.ai/guides/overview/pricing, read 2026-08-15) --
                                     # never copied from this file's comments elsewhere.
                                     # cache_write is NOT pinned to 0 here even though the
                                     # vendor currently lists cache-write/storage as
                                     # "limited-time free": on the measured board, cache writes
                                     # were ~40% of the real bill, and a 0 here would zero the
                                     # spend meter the moment that promo ends. Absent an explicit
                                     # vendor cache-write price, this pins it equal to the input
                                     # rate (the standard assumption when a vendor doesn't
                                     # special-price cache writes) -- revisit if the vendor
                                     # publishes a distinct figure.
# context_window = 1048576          # 1M tokens (docs.z.ai/guides/llm/glm-5.2)
# max_tokens = 128000                # docs.z.ai/guides/llm/glm-5.2's own max-output figure
# reasoning = true                   # GLM-5.2 reasons by default (docs.z.ai/guides/llm/glm-5.2)
                                     # -- omitting this silently drops thinking support, unlike
                                     # every bundled sibling zai model (verified: real
                                     # `pi --list-models` shows "thinking" go from "no" to "yes")
# [runner.pi.models."glm-5.2".cost] # USD per MILLION tokens -- pi's own unit (it divides by
                                     # 1e6 itself, models.js:calculateCost), matching the
                                     # bundled built-in zai entries' units; write the vendor's
                                     # per-million figures here verbatim, no conversion needed
# input = 1.4                       # $1.40 / 1M input tokens (docs.z.ai/guides/overview/pricing)
# output = 4.4                      # $4.40 / 1M output tokens
# cache_read = 0.26                 # $0.26 / 1M cached-input (read) tokens
# cache_write = 1.4                 # not separately published -- pinned to the input rate,
                                     # see the table's own comment above

# [notify]                          # outbound push on awaiting-human/degraded/done (optional)
# notify_command = "terminal-notifier -title maestro -message \"$KEY $PHASE: $QUESTION\""
# webhook_urls = ["https://ntfy.sh/my-maestro-topic"]   # JSON {key,phase,question,title} POSTed

# [alarm]                           # detection-channel alarm (RB-12); reuses [notify]'s
                                     # own notify_command/webhook_urls transport above --
                                     # no [notify] configured means no alarm either
# spend_warn_fractions = [0.5, 0.8] # fire once per UTC date per fraction of
                                     # daily_spend_ceiling_usd crossed
# cooldown_s = 3600                 # re-announce a still-active brake/spend-hard/spawn-rate
                                     # condition after this many seconds (spend-warn is the
                                     # one exception -- always once/day, see above)

# [[scheduled]]                    # recurring, prompt-defined triggers (optional, repeatable)
# name = "morning-pr-digest"       # stable id -> cursor key + dedup token
# prompt = "Summarize PRs merged to main in the last 24h and open a note ticket."
# every = "24h"                    # "30m" | "6h" | "24h" | a bare integer of seconds --
                                    # exactly one of every/cron is required, never both
# cron = "0 9 * * 1"               # 5-field cron (minute hour dom month dow); wall-clock
                                    # cadence instead of an elapsed-seconds interval, e.g.
                                    # "Monday 09:00" rather than "604800 seconds from
                                    # whenever it last fired"
# tz = "America/New_York"          # IANA zone the cron fields are evaluated in; default
                                    # "UTC" -- UTC never has a DST transition and never
                                    # depends on the host, so a task that never sets this
                                    # can't hit either DST edge below. Resolved via
                                    # datetime.fromtimestamp(now, ZoneInfo(tz)), never the
                                    # machine's local wall clock (that would make a laptop
                                    # crossing timezones, or a launchd job whose TZ differs
                                    # from your shell, silently move the schedule). An
                                    # unknown/unloadable zone is rejected at add/edit time,
                                    # never falls back to UTC silently at fire time.
                                    # Spring-forward (a local instant that doesn't exist)
                                    # fires at the next valid instant; fall-back (a local
                                    # instant that occurs twice) fires exactly once.
# kind = "implementation"          # or "research"
# priority = 3
# prefix = "S"                     # minted keys become S-1, S-2, ...
# enabled = true
# title = "Morning PR digest"      # optional; falls back to `name` when unset
# repo = "alpha"                   # optional; unconfigured names still mint (WARNed by `doctor`)
# model = "sonnet"                 # optional; passed through to the minted ticket
# effort = "high"                  # optional; passed through to the minted ticket
# notes = "Skip weekends."         # optional; passed through to the minted ticket's ## Notes
# depends_on = ["T-1"]             # optional; passed through to the minted ticket's dependsOn
# runner = "opencode"              # optional; passed through to the minted ticket's runner
# runner_model = "qwen3-coder:30b" # optional; passed through with `runner`
# max_open = 1                     # open tickets this task may hold; a due slot at the cap is skipped (0 = no cap)
# acs = ["Suite green"]            # optional; acceptance criteria written into each minted spec
"""

# Field order used when serializing a task back to config.toml (see write_scheduled).
# `title`/`repo` plus every ``schedule.OPTIONAL_MINT_FIELDS`` entry, so the round-trip
# allowlist here can never drift from the mint-args allowlist in dispatcher.py.
# `cron`/`tz` (GA-19) round-trip too but are NOT mint fields -- they configure the
# cadence itself, so they live in the base tuple, not OPTIONAL_MINT_FIELDS.
_SCHEDULED_FIELDS = ("name", "prompt", "every", "cron", "tz", "kind",
                     "priority", "prefix", "enabled", "title", "max_open", "acs") + schedule.OPTIONAL_MINT_FIELDS
# Matches a `[[scheduled]]` header plus ONLY its immediately-following contiguous
# `key = value` lines -- never blank lines, comments, or another table header.
# `_serialize_task` never emits a blank line or comment inside one task's block,
# so this always swallows a machine-written block whole, but stops the instant it
# hits anything a human added around/between blocks (GA-13 Part C: the old
# `(?:(?!^\[).)*` body ran all the way to the next `[`-prefixed line, eating any
# comment written inside or after a trailing scheduled block).
_SCHEDULED_BLOCK_RE = re.compile(
    r"(?m)^\[\[scheduled\]\]\n(?:^[A-Za-z_][A-Za-z0-9_]*[ \t]*=[^\n]*\n?)*")


def _toml_scalar(v) -> str | None:
    if v is None:
        return None
    if isinstance(v, bool):
        return "true" if v else "false"
    if isinstance(v, int):
        return str(v)
    if isinstance(v, list):
        # depends_on is the only list-valued field today. Round-trip it as a real
        # TOML array of strings -- never fall through to str(v), which would
        # serialize a Python list repr as a quoted string and silently corrupt it
        # on the next TUI write (see the correction in GA-9's spec).
        if not v:
            return None
        return "[" + ", ".join(_toml_scalar(x) for x in v) + "]"
    s = str(v).replace("\\", "\\\\").replace('"', '\\"').replace("\n", "\\n")
    s = s.replace("\r", "\\r").replace("\t", "\\t")
    return f'"{s}"'


def _serialize_task(task: dict) -> str:
    lines = ["[[scheduled]]"]
    for f in _SCHEDULED_FIELDS:
        val = _toml_scalar(task.get(f))
        if val is None:
            continue
        lines.append(f"{f} = {val}")
    return "\n".join(lines) + "\n"


def write_scheduled(home: Path, tasks: list[dict]) -> None:
    """Rewrite the `[[scheduled]]` array-of-tables in config.toml, leaving every
    other section — and every comment outside a scheduled block's key/value
    lines (GA-13 Part C) — untouched. The single write path behind
    `ops.schedule_*`, used by both the CLI `schedule` verbs and the TUI schedule
    panel; humans editing config.toml by hand still works, this just re-derives
    the same blocks.

    Symlink-safe (GA-13 Part B): writes via `store.atomic_write(...,
    follow_symlinks=True)`, an opt-in kept scoped to this one call site rather
    than made the default for `atomic_write`'s ~26 other callers — see that
    function's docstring for the full rationale. A symlinked config.toml keeps
    its symlink; the write lands in the target file.
    """
    path = config_path(home)
    text = path.read_text(encoding="utf-8") if path.exists() else DEFAULT_CONFIG_TOML
    text = _SCHEDULED_BLOCK_RE.sub("", text)
    text = text.rstrip("\n") + "\n"
    if tasks:
        text += "\n" + "\n".join(_serialize_task(t) for t in tasks)
    store.atomic_write(path, text if text.endswith("\n") else text + "\n",
                        follow_symlinks=True)


_TABLE_HEADER_RE = re.compile(
    r'^\s*\[\[?\s*[A-Za-z0-9_-]+(?:\.(?:[A-Za-z0-9_-]+|"[^"]*"))*\s*\]\]?\s*(?:#.*)?$')


def _toml_list(items: list[str]) -> str:
    return "[" + ", ".join(json.dumps(i) for i in items) + "]"


def _section_bounds(lines: list[str], repo: str | None) -> tuple[int, int] | None:
    """``(header_index, end_index)`` of the ``[maestro]`` / ``[repos.<repo>]``
    table in *lines*, or None when it is absent."""
    names = {"maestro"} if repo is None else {f"repos.{repo}", f'repos."{repo}"'}
    start = None
    for i, line in enumerate(lines):
        if _TABLE_HEADER_RE.match(line):
            if start is not None:
                return start, i
            inner = line.split("#", 1)[0].strip().strip("[]").strip()
            if inner in names and not line.lstrip().startswith("[["):
                start = i
    return (start, len(lines)) if start is not None else None


def add_allowed_paths(home: Path, repo: str | None, new: list[str], base: list[str]) -> list[str]:
    """Add *new* to the ``allowed_paths`` of ``[repos.<repo>]`` (or ``[maestro]``
    when *repo* is None) in config.toml and return the entries actually added.

    *base* is the list currently in force for that scope; an absent key is
    created holding *base* plus *new*, so a ``[repos.<name>]`` list (which
    overrides the board-wide one) starts with the inherited entries. Only the
    ``allowed_paths`` line(s) change -- every other byte, comments included,
    stays. Writes via ``store.atomic_write(..., follow_symlinks=True)`` like
    `write_scheduled`, and refuses (writing nothing) if the result would not
    parse back to the expected list.
    """
    path = config_path(home)
    text = path.read_text(encoding="utf-8") if path.exists() else DEFAULT_CONFIG_TOML
    present = list(base)
    added = [p for p in dict.fromkeys(new) if p not in present]
    if not added:
        return []
    final = present + added
    lines = text.splitlines(keepends=True)
    bounds = _section_bounds(lines, repo)
    new_line = f"allowed_paths = {_toml_list(final)}\n"
    if bounds is None:
        header = "[maestro]" if repo is None else f"[repos.{repo}]"
        if lines and not lines[-1].endswith("\n"):
            lines[-1] += "\n"
        lines += ["\n", header + "\n", new_line]
    else:
        start, end = bounds
        for i in range(start + 1, end):
            if re.match(r"\s*allowed_paths\s*=", lines[i]):
                last = i
                value = lines[i].split("=", 1)[1]
                while True:
                    try:
                        tomllib.loads("x = " + value)
                        break
                    except tomllib.TOMLDecodeError:
                        last += 1
                        if last >= end:
                            raise store.MaestroError("config.toml: unterminated allowed_paths array")
                        value += lines[last]
                tail = lines[last]
                comment = ""
                if "]" in tail and "#" in tail.rsplit("]", 1)[1]:
                    comment = "  " + tail.rsplit("]", 1)[1].strip()
                lines[i:last + 1] = [new_line.rstrip("\n") + comment + "\n"]
                break
        else:
            if not lines[start].endswith("\n"):
                lines[start] += "\n"
            lines.insert(start + 1, new_line)
    out = "".join(lines)
    parsed = tomllib.loads(out)
    got = (parsed.get("maestro", {}) if repo is None
           else parsed.get("repos", {}).get(repo, {})).get("allowed_paths")
    if got != final:
        raise store.MaestroError(
            f"config.toml: cannot safely edit allowed_paths for {repo or '[maestro]'}; "
            f"add {added} by hand")
    store.atomic_write(path, out, follow_symlinks=True)
    return added
