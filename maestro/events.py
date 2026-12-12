"""Event types — the vocabulary of the append-only log.

The event log (``events/<KEY>.jsonl``) is the *sole source of truth* for a ticket.
Everything else (snapshots, dashboards) is a disposable projection folded from it.
"""
from __future__ import annotations

# Lifecycle
TICKET_CREATED = "TicketCreated"        # {title, source, spec_hash, repo}
SPEC_OBSERVED = "SpecObserved"          # {spec_hash, spec_text?}  reconciler folded the current spec
                                         # spec_text: the whole spec.md that hashes to spec_hash;
                                         # print events through `without_bodies`
PHASE_CHANGED = "PhaseChanged"          # {phase, reason, forced_by?}  forced_by: actor who used --force past the AC gate
FINALIZED = "Finalized"                 # {}  tombstone -> swept to archive

# T-304: the commit a ticket's branch was created from, appended by `ops.worktree_ensure` when it
# creates the branch (never when it adopts one). Folds to nothing (see snapshot._UNFOLDED).
WORKTREE_BASE_RECORDED = "WorktreeBaseRecorded"  # {base_sha, base_ref, branch}  idempotent per branch+base_sha

# Human-in-the-loop
QUESTION_ASKED = "QuestionAsked"        # {qid, text, recommend_kind?}
                                         # recommend_kind (T-140): "proceed"|"other",
                                         # only when `text` carries a recommendation --
                                         # see ops.ask_round / ops._RECOMMEND_KINDS
QUESTION_ANSWERED = "QuestionAnswered"  # {qid, answer, accepted_recommendation?}
                                         # accepted_recommendation (T-140): True when the
                                         # TUI's Ctrl+R/Ctrl+G queued this answer as a
                                         # verbatim accept -- see ops.fold_inbox
COMMAND_RECEIVED = "CommandReceived"    # {command, args}  folded from the inbox

# Implementation / VCS
PR_OPENED = "PrOpened"                  # {number, url, draft}
PR_UPDATED = "PrUpdated"                # {number, draft, merged}
CI_OBSERVED = "CiObserved"              # {state, failing_checks, detail, head_sha, error?, failure_excerpt?}  state:
                                         # "passing"|"failing"|"pending"|"unknown"
                                         # error (optional): "auth"|"not_found"|"unknown" -- WHY a poll couldn't read
                                         # the PR (state stays "unknown"); a "transient" classification is a free
                                         # retry and appends no event at all. See providers/base.py VCS.pr_status.
                                         # failure_excerpt (T-123, optional): <= 2KB tail of the failed job's log
                                         # (ci_failure_excerpt=true), present only on the observation that actually
                                         # routes to `implementing` after a ci_auto_rerun rerun -- see
                                         # dispatcher._observe_ci and CiRerunRequested below.
# T-250: one inbound-review round on a `review`-kind ticket (someone else's PR).
# T-293: one request for a review (who, when, where) and the PR's title/state/size as last read.
REVIEW_REQUESTED = "ReviewRequested"  # {via, requested_ts, requester, where, pr, head_sha?, previous_key?}  idempotent per Slack ts, else via+head
REVIEW_PR_OBSERVED = "ReviewPrObserved"  # {title, author, state, draft, head_sha, base_ref, additions, deletions, changed_files}  per content
REVIEW_CLOSED = "ReviewClosed"  # {outcome: submitted|pr-merged|pr-closed|dismissed, review_state?}  once per review, just before done
REVIEW_ROUND_STARTED = "ReviewRoundStarted"  # {round, head_sha, url, source?, author?, repo?}  idempotent per head_sha
# T-251: one drafted review comment (a finding) and the round's brief, both recorded
# through `maestro review-finding` / `maestro review-brief` -- never per-session events.
REVIEW_FINDING_RECORDED = "ReviewFindingRecorded"  # {head_sha, file, line, severity, comment}  idempotent per content
REVIEW_BRIEF_WRITTEN = "ReviewBriefWritten"  # {head_sha, summary, checked, decisions, verdict, reading_order, path}
# T-253: `human_actions.create_pending_review` posted the round's approved findings to GitHub as a
# PENDING review (never submitted); the dispatcher polls it until it is submitted or the PR ends.
REVIEW_PENDING_CREATED = "ReviewPendingCreated"  # {review_id, pr_number, head_sha, inline, in_body}  idempotent per head_sha
REVIEW_FEEDBACK_RECEIVED = "ReviewFeedbackReceived"  # {comment_id, state, body, author}  one PR review; idempotent per comment_id
# T-128: `ops.reply_review`'s own record that it posted a reply through the VCS
# provider -- to the `/replies` thread endpoint for an `inline-<id>` comment_id,
# or one quoting PR comment for a review-body/plain id (see providers.base.VCS.
# reply_to_review_comment/comment_pr). `tree_sha` is the worker cwd's HEAD sha
# at post time -- both the idempotency key half (snapshot.Snapshot.
# review_replies: comment_id -> [tree_sha, ...]) and the commit the reply body
# itself cites, so a re-run at the SAME tree never posts twice, while a further
# commit is a fresh reply.
REVIEW_REPLY_POSTED = "ReviewReplyPosted"  # {comment_id, tree_sha, kind, body, posted_id?}  kind: "inline"|"review"
IMPL_TURN = "ImplTurnRecorded"          # {turn, role}  one Implementer/QA hand-off
IMPL_STEP = "ImplStepRecorded"          # {turn, role, kind, tool, summary}  one notable stream step

# T-123: opt-in CI auto-rerun-once-per-head. Recorded the moment
# `dispatcher._observe_ci` calls the VCS's `rerun_failed` successfully --
# idempotent per head SHA, ever (step_id `cirerun-<key>-<head_sha>`), so a
# re-spawned dispatcher sweep never requests a second rerun for the same head.
# `at` (epoch seconds) is what `Snapshot.ci_reruns`'s grace-window math
# (`ci_rerun_grace`) anchors on -- a still-failing poll for this head SHA
# withholds routing until `at` is more than `ci_rerun_grace` seconds in the
# past, at which point the next failing observation is trusted as the
# rerun's real outcome.
CI_RERUN_REQUESTED = "CiRerunRequested"  # {head_sha, run_ids, at}

# Stack restack (T-132): once a gt-managed stack's currently-tracked entry
# merges, `ops.check_merged` queues a restack instead of leaving the
# remaining entries based on a now-merged branch. `RESTACK_QUEUED` records
# which now-merged stack index triggered it; `dispatcher.sync_restacks` then
# runs `gt sync`/`gt restack`/`gt submit` as a detached, tracked subprocess
# (the `sync_test_runs` shape -- the dispatcher process itself never touches
# a worktree directly) and, once it exits cleanly, retargets every remaining
# PR's GitHub base via the VCS provider and records `RESTACK_COMPLETED`.
RESTACK_QUEUED = "RestackQueued"        # {stack_index}
RESTACK_COMPLETED = "RestackCompleted"  # {stack_index, retargeted: [{number, base}, ...]}

# Cross-ticket stacking: `maestro stack` records that a ticket starts on its single
# unfinished dependency's branch; `dispatcher.sync_stacks` records the resolution once
# that dependency is done (merged -> retarget + sync, otherwise -> ask a human).
TICKET_STACKED = "TicketStacked"        # {dep}
STACK_RESOLVED = "StackResolved"        # {dep, outcome: "merged"|"unmerged", retargeted?}

# Self-review
AC_VERIFIED = "AcVerified"              # {ac_hash, ac_index, ac_text, evidence}  evidence: {what, where, result}; content-hash keyed

# Test-run gate (RB-12/RB-14): maestro's OWN captured proof the suite passes at
# a given tree state -- produced only by a real subprocess call (ops.capture_tests,
# or RB-14's dispatcher-owned async equivalent, dispatcher.sync_test_runs), never
# an agent's self-attestation. See ops._tests_stale_reason (whether the current
# tree state already has a satisfying record) and snapshot.Snapshot.test_runs
# (keyed by tree_key: HEAD sha + a hash of the dirty tree, so a stale pass never
# satisfies a changed tree).
TEST_RUN_CAPTURED = "TestRunCaptured"   # {tree_key, command, exit_code, passed, failure_excerpt?}
                                         # failure_excerpt (RB-14): a bounded tail of the
                                         # run's combined stdout+stderr, present only when
                                         # exit_code != 0 -- what a red VERIFYING routes back
                                         # to `implementing` with, so the next reconciler
                                         # starts from the actual failure, never re-derives it.

# Per-AC machine-checkable annotation gate (T-79): the AcVerified-analogue for an
# ANNOTATED AC -- maestro's own captured proof that AC's `test:`/`check:` check
# passes, never an agent's self-attestation. Appended only by the `verifying`
# stage (dispatcher.sync_test_runs -> ops.run_ac_checks), once per (tree_key,
# ac_hash), after the whole suite (TestRunCaptured above) has already passed.
AC_CHECK_CAPTURED = "AcCheckCaptured"   # {tree_key, ac_hash, ac_index, ac_text, kind,
                                         # command, exit_code, passed, failure_excerpt?}
                                         # kind: "test"|"check"; failure_excerpt present only
                                         # when passed is False (same shape as TestRunCaptured's).

# Approval
# AD-7: historical-only -- `maestro approve` and the tier-2 implementing gate it
# cleared are gone (30 existing event logs carry a real Approved event, and the
# log is append-only, so `snapshot.fold` must keep parsing this forever even
# though nothing emits it anymore).
APPROVED = "Approved"                   # {}

# Independent QA (a separate agent that did not write the code re-checks the diff)
AC_QA_VERDICT = "AcQaVerdict"           # {ac_hash, ac_index, ac_text, verdict, evidence, axis, head_sha?, tree_sha?}
                                         # verdict: "pass"|"fail"; axis: "spec"|"standards" (T-23),
                                         # default "spec" when omitted (pre-T-23 events). The two
                                         # axes are folded into separate snapshot buckets and never
                                         # reranked against each other -- only the "spec" axis gates
                                         # `implementing -> awaiting-ci` (see ops._refuse_if_qa_failing);
                                         # a "standards" verdict is advisory and recorded only.

# Post-QA notification (T-115): the dispatcher's own record that it fired the
# config-referenced `post_qa_skill` for one QA pass -- appended FIRST, keyed by
# a step-id folding in a fingerprint of that pass's QA verdicts (dispatcher.
# _post_qa_tree_key), so the append itself is the idempotency reservation: a
# re-sweep after an already-recorded fire is a duplicate-step_id no-op, never a
# second spawn (see dispatcher.sync_post_qa_skill).
POST_QA_SKILL_SPAWNED = "PostQaSkillSpawned"  # {skill, tree_key}

# Research
RESEARCH_PROPOSED = "ResearchProposed"  # {proposal_path, alternatives}  not side-effecting; file write is content-idempotent

# External sync (opt-in trackers, e.g. Jira, Linear)
JIRA_SYNCED = "JiraSynced"              # {jira_updated_ts, status, last_comment_id}
LINEAR_SYNCED = "LinearSynced"          # {linear_updated_ts, status, last_comment_id}

# External push (T-104): the OTHER direction -- maestro's own phase change
# mutating the linked issue's status in the tracker. LinearStatusPushed is
# what providers.linear.LinearTracker.push_phase_status's idempotency check
# (_last_pushed_status) compares its target against, so a phase re-entered
# (or a different phase mapped to the same status) doesn't re-mutate.
LINEAR_STATUS_PUSHED = "LinearStatusPushed"  # {phase, status}

# T-218: a human's `allow` / `allow: <glob>` answer to an out-of-scope-paths
# question, applied to config.toml by the dispatcher (`ops.add_allowed_paths`).
# Folds to nothing (see snapshot._UNFOLDED).
ALLOWED_PATHS_ADDED = "AllowedPathsAdded"   # {qid, table, paths}

# T-139: durable record of one T-122 answer_fast_path decision (shadow OR on),
# appended by the dispatcher itself (dispatcher._record_fast_path_decision) so
# `decision_labels.agreement()` can join a route's guess against the answer's
# real label long after `derived/dispatch.jsonl`'s 500-line sweep ledger has
# trimmed (or lost) the sweep that made it. `step_id` is content-keyed on
# (qid(s), verbatim answer, route) -- shadow re-evaluates the same open round
# every sweep until it's answered away, so a repeat decision is a no-op,
# never a second event. Folds to nothing (see snapshot._UNFOLDED);
# decision_labels reads the raw log itself, across every key.
FAST_PATH_DECIDED = "FastPathDecided"   # {qid, route, outcome, reason, rules}
                                         # qid: [str, ...]; route: a label value
                                         # (e.g. "approve"); outcome:
                                         # "would_route_answer"|"answer_routed";
                                         # rules (T-140): {qid: "marker"|"echo"|
                                         # "literal"|"prefix"}, the matched rule
                                         # per qid -- see dispatcher._fast_path_match_rule

# Control
REQUEUE_SCHEDULED = "RequeueScheduled"  # {at}  epoch seconds to re-wake a sleeping ticket
FAILED = "Failed"                       # {error, kind?, state?}  increments failure_count
STALLED = "Stalled"                     # {reason, kind?, state?}  -> DEGRADED / dead-letter
                                         # kind="burn" (RB-11): parked by burn.should_park,
                                         # not a generic failure -- see snapshot.Snapshot.burning
                                         # kind="provider" + state=<check state> (T-89): the fleet's
                                         # provider_availability check was non-ok when this fired --
                                         # see snapshot.Snapshot.last_error_kind/last_error_state
NOTE = "Note"                           # {text, review_skill?, status?}  free-form audit breadcrumb;
                                         # review_skill+status (ran|skipped|error) mark the QA
                                         # review-skill result, text = one finding per line
CHECKED = "Checked"                     # {}  reconciler ran to completion, correctly found
                                         # nothing due -- advances observed_seq so the
                                         # no-progress watchdog (`_allow_spawn`) can tell this
                                         # apart from a crash (RB-10). Cheapest possible payload
                                         # by design; see ops.checked for the cost accounting.

# Side-effecting events whose presence (by step_id) means the external action
# already happened — used to make re-spawn after a crash idempotent.
SIDE_EFFECTING = frozenset({PR_OPENED, PR_UPDATED, FINALIZED, QUESTION_ASKED, RESTACK_COMPLETED,
                            STACK_RESOLVED})


def without_bodies(ev: dict) -> dict:
    """*ev* with its ``spec_text`` body replaced by a size marker, for surfaces that print payloads."""
    payload = ev.get("payload")
    if ev.get("type") != SPEC_OBSERVED or not isinstance(payload, dict) or "spec_text" not in payload:
        return ev
    marker = f"<{len(str(payload['spec_text']))} chars elided>"
    return {**ev, "payload": {**payload, "spec_text": marker}}
