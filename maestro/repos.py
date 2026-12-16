"""Per-ticket repo binding: which [repos.<name>] a ticket's reconciler builds in.

Zero consumer behavior change (yet) -- nothing reads RepoBinding.resolve() output
to pick a worktree/cwd/slug; that's MR-3/4/5/6. This module only defines the data
model and its precedence so `maestro create --repo` / `maestro env --key` can land
independently. resolve() never raises: an unconfigured name always falls back to
the implicit default so the dispatcher can never wedge on a bad spec edit.
"""
from __future__ import annotations

import re
import shutil
from dataclasses import dataclass, field, replace
from pathlib import Path

from . import snapshot as snap_mod
from . import store
from .config import REPO_OVERRIDE_KEYS, Config
from .dispatcher import parse_spec_overrides
from .statemachine import Phase

_PR_URL_RE = re.compile(r"^https?://github\.com/([^/]+)/([^/]+)/pull/\d+")


_MODES = frozenset({"git", "local"})


@dataclass
class RepoBinding:
    name: str
    path: str | None
    slug: str | None
    base_branch: str
    branch_prefix: str
    # --- repo-only (no board-wide knob) ---
    # GA-17: this repo's gh credential -- see maestro/credentials.py. token_env
    # wins when both are set. Neither set (both None, today's default) means
    # "use the ambient gh account", unchanged from before this ticket.
    gh_account: str | None = None
    # MR-5 safety rail: caps how many keys THIS repo may spawn in one dispatcher
    # sweep, independent of max_concurrency/min_spawn_interval/max_spawn_attempts
    # (all still apply on top). None = uncapped -- today's behavior.
    max_spawns_per_sweep: int | None = None
    # AD-6: "git" (default -- worktree/branch/PR, today's behavior) or "local"
    # (a plain directory -- a notes vault, `~/.claude` for self-editing skills --
    # that has no branch/PR path; the reconciler writes in place instead, with
    # backup-on-write as the compensating control for skipping PR review). An
    # unrecognized value falls back to "git" -- never silently write in place
    # from a typo'd config.
    mode: str = "git"
    # GA-20: shell command `maestro worktree ensure` runs, cwd=worktree, with
    # $WT/$REPO/$KEY in its environment, once per fresh worktree -- installs
    # this repo's dependency tree (venv/npm/etc.) so the implementing step
    # doesn't have to hardcode one ecosystem. Read ONLY from config.toml
    # (never a spec/payload field -- see repos.resolve/bound_repo_name, which
    # this field never flows through) and run ONLY by the reconciler session,
    # never by dispatch() (see maestro/ops.py:worktree_ensure). None (default)
    # runs nothing -- unchanged behavior for every repo that doesn't set it.
    prime: str | None = None
    # GA-10: this repo's own --allowedTools additions (e.g. its git/gh/test surface),
    # unioned with the board-wide Config.reconcile_allowed_tools list -- never a
    # replacement, so [] means "nothing extra beyond board-wide", not "no tools at all".
    reconcile_allowed_tools: list = field(default_factory=list)
    # T-132: "auto" (default -- see resolve_stack_tool, the sole reader) or
    # "git" (forces the legacy git/gh flow, never probes for `gt`). No
    # board-wide [maestro] default to inherit -- unlike base_drift_policy/
    # test_command, this is per-repo only (see config._STACK_TOOLS).
    stack_tool: str = "auto"
    # T-98: this repo's test-INVOCATION template, orthogonal to `language`'s
    # extraction axis -- see `testlang.render_selector`/`selector_for`, the
    # sole readers. None (unset -- no [maestro]-level default, same posture
    # as `language`) keeps `testlang.resolve(language).format_selector`
    # verbatim (ships dark). A format string over `testlang.
    # SELECTOR_PLACEHOLDERS`, validated fail-closed at `config.load()` the
    # same way `language` is -- see `testlang.validate_selector_template`.
    test_selector: str | None = None
    token_env: str | None = None

    # --- timeouts & watchdog ---
    # T-90: this repo's timeout overrides, already resolved against the board-wide
    # [maestro] prime_timeout/worktree_timeout defaults -- same resolution shape as
    # base_drift_policy (table value wins, unset inherits the board-wide one).
    prime_timeout: int = 600
    worktree_fetch_timeout: int = 240
    worktree_timeout: int = 600

    # --- CI & review ---
    # MTO-2: this repo's base_drift_policy, already resolved against the
    # board-wide [maestro] base_drift_policy default -- see
    # dispatcher.sync_worktrees, the sole reader. "always" | "daily" |
    # "on_conflict"; both values are validated at config.load (fail closed),
    # so by the time a RepoBinding exists this is always one of the three.
    base_ci_watch: bool = False
    base_drift_policy: str = "on_conflict"
    # T-123: this repo's CI auto-rerun-once-per-head overrides, already
    # resolved against the board-wide [maestro] defaults -- see resolve(),
    # the sole reader `dispatcher._observe_ci` goes through. Same "table
    # wins, unset inherits" precedence as prime_timeout/worktree_timeout.
    ci_auto_rerun: bool = False
    ci_failure_excerpt: bool = False
    ci_rerun_grace: int = 900
    lint_command: str | None = None
    # T-126: this repo's pr_split_threshold override, already resolved against
    # the board-wide [maestro] pr_split_threshold default -- see resolve(),
    # the sole reader `ops.pr_size` goes through. 0 disables the check for
    # this key.
    pr_split_threshold: int = 800

    # --- QA/AC gates ---
    # T-149: this repo's allowed_paths override, already resolved against the
    # board-wide [maestro] allowed_paths default -- see resolve(), the sole
    # reader `dispatcher._route_test_run` goes through. Empty means no
    # restriction.
    allowed_paths: list = field(default_factory=list)
    # T-84: this repo's test surface language, selecting the added/deleted
    # test-name extractor + selector formatter every T-79 `test:` annotation
    # and the H4 test-deletion gate resolve through (`testlang.resolve`).
    # T-96: unset now inherits the board-wide `[maestro] language` default
    # (Config.language), same precedence as test_command/base_drift_policy --
    # None (neither set) still resolves to "python", byte-identical to
    # before this field existed (ships dark). Any other value must be one of
    # `testlang.SUPPORTED` -- config.load fails closed on anything else, the
    # same posture as base_drift_policy.
    language: str | None = None
    # T-115: this repo's post_qa_skill override, already resolved against the
    # board-wide [maestro] post_qa_skill default -- see resolve(), the sole
    # reader `dispatcher.sync_post_qa_skill` goes through. None means the
    # post-QA notification hook is fully disabled for this key (ships dark).
    post_qa_skill: str | None = None
    # T-117: post_qa_skill's own runner/runner_model override, already resolved
    # against the board-wide [maestro] defaults -- see resolve(). None means
    # "claude" (post_qa_skill_runner) / cfg.runner_model (post_qa_skill_runner_model),
    # same fallback shape `dispatcher.resolve_runner` gives a real reconciler
    # spawn with no spec override.
    post_qa_skill_runner: str | None = None
    post_qa_skill_runner_model: str | None = None
    # This repo's qa_skill override, already resolved against the board-wide
    # [maestro] qa_skill default. None means the `qa` step runs no review skill.
    qa_skill: str | None = None
    # T-83: this repo's test_command override, already resolved against the
    # board-wide [maestro] test_command default -- see resolve(),
    # the sole reader every RB-12/RB-14/T-79 test-verification gate goes
    # through instead of Config.test_command directly. None means the gate is
    # fully disabled for this key (ships dark).
    test_command: str | None = None

    # --- runners & models ---
    # This repo's default runner/runner_model, already resolved against the
    # board-wide [maestro] defaults -- see resolve(), the sole reader
    # `dispatcher.resolve_runner` goes through. A spec `runner:` line still wins.
    runner: str = "claude"
    runner_model: str | None = None

    # --- housekeeping ---
    # T-124: this repo's file_hints override, already resolved against the
    # board-wide [maestro] file_hints default -- see resolve(), the sole
    # reader `maestro/locate.py`/`context.regenerate` go through. False
    # (default) means `maestro/locate.py` computes nothing (ships dark).
    file_hints: bool = False


def _glob_regex(pattern: str) -> re.Pattern:
    """T-149: `**/` spans zero or more directories, `**` anything, `*`/`?` stay
    within one path segment."""
    out, i = [], 0
    while i < len(pattern):
        if pattern.startswith("**/", i):
            out.append("(?:.*/)?")
            i += 3
        elif pattern.startswith("**", i):
            out.append(".*")
            i += 2
        elif pattern[i] == "*":
            out.append("[^/]*")
            i += 1
        elif pattern[i] == "?":
            out.append("[^/]")
            i += 1
        else:
            out.append(re.escape(pattern[i]))
            i += 1
    return re.compile("".join(out) + r"\Z")


def outside_allowed_paths(paths, allowed) -> list[str]:
    """T-149: the *paths* matching none of the *allowed* globs, in input order.
    An empty *allowed* means no restriction."""
    if not allowed:
        return []
    regexes = [_glob_regex(g[2:] if g.startswith("./") else g) for g in allowed]
    return [p for p in paths if not any(r.match(p) for r in regexes)]


_FILES_MARKER_RE = re.compile(r"\[files: ([^\]]*)\]")
_MATCH_ALL_GLOBS = frozenset({"*", "**", "**/*", "./**", "./*"})


def files_marker(paths) -> str:
    """The machine-readable ``[files: a, b]`` tail an out-of-scope question
    carries, which `question_files` reads back when the human answers `allow`."""
    return "[files: " + ", ".join(paths) + "]"


def question_files(text: str) -> list[str]:
    """The paths listed in a question's `files_marker`, or [] if it has none."""
    m = _FILES_MARKER_RE.search(text or "")
    return [p.strip() for p in m.group(1).split(",") if p.strip()] if m else []


def glob_problem(glob: str) -> str | None:
    """Why *glob* is not a usable ``allowed_paths`` entry, or None if it is."""
    if not glob:
        return "empty"
    if re.search(r"[\s\\\x00-\x1f]", glob):
        return "contains whitespace, a backslash or a control character"
    if glob.startswith(("/", "~")):
        return "must be relative to the repo root"
    if ".." in glob.split("/"):
        return "must not contain a '..' segment"
    if "***" in glob:
        return "contains '***'"
    if glob in _MATCH_ALL_GLOBS:
        return "matches every file, which would disable the allowlist"
    return None


def parse_allow_answer(answer: str) -> tuple[str, str | None] | None:
    """Classify a human answer to an out-of-scope-paths question: ``("files",
    None)`` for `allow`, ``("glob", <glob>)`` for `allow: <glob>`, or None for
    any other answer (a plain approval or a revert request)."""
    text = (answer or "").strip()
    if re.fullmatch(r"allow[\s.!]*", text, re.IGNORECASE):
        return "files", None
    m = re.match(r"allow:(.*)\Z", text, re.IGNORECASE | re.DOTALL)
    if m:
        return "glob", m.group(1).strip()
    return None


def _inherited(cfg: Config, table: dict) -> dict:
    """Every `config.REPO_OVERRIDE_KEYS` field: the table's own value wins, an
    unset one (absent, None, or "") inherits the board-wide [maestro] knob. A
    configured 0/False is a real value, never "unset"."""
    out = {}
    for key in REPO_OVERRIDE_KEYS:
        value = table.get(key)
        out[key] = getattr(cfg, key) if value is None or value == "" else value
    return out


def _binding_from_table(cfg: Config, name: str, table: dict) -> RepoBinding:
    mode = table.get("mode", "git")
    if mode not in _MODES:
        mode = "git"
    raw_tools = table.get("reconcile_allowed_tools", [])
    return RepoBinding(
        name=name,
        path=table.get("path"),
        slug=table.get("slug"),
        base_branch=table.get("base_branch", "main"),
        branch_prefix=table.get("branch_prefix", "maestro/"),
        max_spawns_per_sweep=table.get("max_spawns_per_sweep"),
        mode=mode,
        reconcile_allowed_tools=raw_tools if isinstance(raw_tools, list) else [],
        gh_account=table.get("gh_account"),
        token_env=table.get("token_env"),
        prime=table.get("prime"),
        # T-98: no board-wide fallback -- unset means the language profile's
        # own format_selector (see RepoBinding.test_selector).
        test_selector=table.get("test_selector") or None,
        # T-132: no board-wide default -- unset means "auto" (see
        # RepoBinding.stack_tool), so this isn't in REPO_OVERRIDE_KEYS /
        # _inherited() below.
        stack_tool=table.get("stack_tool") or "auto",
        **_inherited(cfg, table),
    )


def implicit_default(cfg: Config) -> RepoBinding:
    """The binding used when no spec/payload names a configured repo.

    Prefers a [repos.<name>] table with `default = true`; otherwise synthesizes
    one from cfg.repo_path/branch_prefix (today's single-repo behavior), with the
    slug taken from the same [vcs.github_cli] repos[0] value providers/cli.py reads.

    GA-20: the synthesized binding carries `cfg.prime` (the `[maestro] prime`
    fallback) so a single-repo home with no `[repos.*]` table at all -- the
    dogfood shape, `[maestro] repo_path = ...` only -- can still declare a
    `prime` command. A `[repos.<name>] default = true` table's own `prime` (or
    its absence) wins over this fallback, same as every other field.
    """
    for name, table in cfg.repos.items():
        if table.get("default"):
            return _binding_from_table(cfg, name, table)
    slug = None
    gh = cfg.provider_config.get("vcs", {}).get("github_cli", {})
    repos_list = gh.get("repos") or []
    if repos_list:
        slug = repos_list[0]
    return RepoBinding(
        name="default",
        path=cfg.repo_path,
        slug=slug,
        base_branch="main",
        branch_prefix=cfg.branch_prefix,
        prime=cfg.prime,
        **{key: getattr(cfg, key) for key in REPO_OVERRIDE_KEYS},
    )


def binding_named(cfg: Config, name: str | None) -> RepoBinding:
    """The binding of the ``[repos.<name>]`` table *name*, else the implicit default."""
    table = cfg.repos.get(name) if name else None
    return _binding_from_table(cfg, name, table) if table else implicit_default(cfg)


def binding_for_path(cfg: Config, path: Path) -> RepoBinding | None:
    """The binding whose repo directory is *path*, or None when no configured repo is there."""
    candidates = [_binding_from_table(cfg, name, table) for name, table in cfg.repos.items()]
    candidates.append(implicit_default(cfg))
    target = path.resolve()
    return next((b for b in candidates
                 if b.path and Path(b.path).expanduser().resolve() == target), None)


def bound_repo_name(home: Path, key: str) -> str | None:
    """The raw [repos.<name>] name *key* is bound to, before falling back to the
    implicit default: spec frontmatter `repo:` line, else the TicketCreated
    payload's repo (survives a human deleting the frontmatter line, via
    snapshot.repo). None if neither is set. Does not validate the name against
    cfg.repos -- callers that need to distinguish "unbound" from "bound to an
    unconfigured name" (e.g. `maestro env --key`) check that themselves.
    """
    spec_file = store.spec_path(home, key)
    if spec_file.exists():
        overrides = parse_spec_overrides(spec_file.read_text(encoding="utf-8"))
        if overrides.get("repo"):
            return overrides["repo"]
    return snap_mod.load(home, key).repo


def slug_from_pr_url(pr_url: str | None) -> str | None:
    """Parse "owner/repo" out of a GitHub PR URL (e.g.
    "https://github.com/acme/beta/pull/9" -> "acme/beta"). Migration shim: for a
    ticket minted before per-ticket repo binding existed (snapshot.repo unset),
    ``pr_url`` (snapshot.py:44) is the only per-ticket artifact that already
    identifies which repo its PR lives in. Returns None if unset or unparseable.
    """
    if not pr_url:
        return None
    m = _PR_URL_RE.match(pr_url)
    if not m:
        return None
    return f"{m.group(1)}/{m.group(2)}"


def resolve_vcs_slug(cfg: Config, snap: snap_mod.Snapshot) -> str | None:
    """The ``owner/repo`` slug ``dispatcher.sync_vcs``/``_observe_reviews`` should
    pass to the VCS provider for *snap*'s PR: ``[repos.<snap.repo>].slug`` if
    bound to a configured table, else the ``pr_url``-parse shim for pre-binding
    tickets. None means "let the VCS provider fall back to its own default"
    (today's ``repos[0]``/iterate-all behavior), so single-repo boards and
    unbound tickets with no parseable ``pr_url`` are unaffected.
    """
    if snap.repo:
        table = cfg.repos.get(snap.repo)
        if table and table.get("slug"):
            return table["slug"]
    return slug_from_pr_url(snap.pr_url)


def resolve(cfg: Config, home: Path, key: str) -> RepoBinding:
    """Resolve *key*'s repo binding: spec frontmatter > TicketCreated payload > implicit default.

    Never raises -- a name that isn't a configured [repos.<name>] table (e.g. a
    human spec edit naming a typo'd repo) falls back to the implicit default so
    the dispatcher can never wedge.
    """
    return _with_stacked_base(cfg, home, key, _resolve_unstacked(cfg, home, key))


def _resolve_unstacked(cfg: Config, home: Path, key: str) -> RepoBinding:
    return binding_named(cfg, bound_repo_name(home, key))


def stacked_dep(home: Path, key: str) -> str | None:
    """The dependency *key* is stacked on while that stack is live, else None.

    Live means `maestro stack` recorded it, the dependency has not reached `done`, and
    `dispatcher.sync_stacks` has not yet resolved it.
    """
    snap = snap_mod.load(home, key)
    if not snap.stacked_on or snap.stack_outcome:
        return None
    if snap_mod.load(home, snap.stacked_on).phase == Phase.DONE.value:
        return None
    return snap.stacked_on


def dep_branch(cfg: Config, home: Path, dep: str) -> str:
    """The branch *dep*'s own PR is built on (its repo's branch prefix + key)."""
    return f"{_resolve_unstacked(cfg, home, dep).branch_prefix}{dep}"


def _with_stacked_base(cfg: Config, home: Path, key: str, binding: RepoBinding) -> RepoBinding:
    """*binding* with its base branch swapped for the dependency's branch while stacked."""
    dep = stacked_dep(home, key)
    if dep is None:
        return binding
    return replace(binding, base_branch=dep_branch(cfg, home, dep))


def resolve_stack_tool(binding: RepoBinding) -> str:
    """T-132: "gt" iff the Graphite CLI is on PATH AND this repo has it
    initialized, "git" otherwise -- or always "git" when
    `[repos.<name>] stack_tool = "git"` forces the legacy flow.

    Deterministic and side-effect free: a PATH lookup plus one marker-file
    read, never a `gt` subprocess call of its own (the ticket's own Notes:
    "The check is deterministic, in Python"). `gt init` writes
    `.git/.graphite_repo_config` into the repo root the moment a repo is
    Graphite-initialized -- that file's presence is the on-disk signal this
    reads instead of shelling out to ask `gt` itself, so the check stays
    cheap enough for `maestro env --key`'s hot path (every reconciler phase
    preamble calls it).
    """
    if binding.stack_tool == "git":
        return "git"
    if shutil.which("gt") is None:
        return "git"
    if not binding.path:
        return "git"
    if not (Path(binding.path) / ".git" / ".graphite_repo_config").exists():
        return "git"
    return "gt"
