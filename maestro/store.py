"""Filesystem primitives: home resolution, atomic writes, advisory locks.

Everything that must be *correct by construction* lives here. Agents never write
files directly — they go through the CLI, which goes through these helpers. That
is what makes "edit markdown while the orchestrator works" safe: humans append to
their own files; machines atomically replace their own files; the two never share
a read-modify-write window.
"""
from __future__ import annotations

import json
import os
import re
import fcntl
import tempfile
from contextlib import contextmanager
from datetime import datetime, timezone
from pathlib import Path
from typing import Iterator

# A ticket key is used in file paths, so it must be path-safe.
_KEY_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,127}$")


# A commit subject that opens with a ticket key: `<PREFIX>-<number>` then `:` or a space.
_SUBJECT_KEY_RE = re.compile(r"^([A-Za-z][A-Za-z0-9._]{0,100}-\d{1,20})(?=:|\s|$)")


def subject_key(subject: str) -> str | None:
    """The ticket key a commit subject starts with, or None."""
    m = _SUBJECT_KEY_RE.match(subject)
    return m.group(1) if m else None


class MaestroError(Exception):
    """Base class for all maestro errors."""


class WorktreeHealthRefused(MaestroError):
    """T-138: raised ONLY by `ops.worktree_ensure`'s T-81 branch -- a witnessed
    worktree that completed creation but now fails its own health check.
    A distinct subclass (not just `MaestroError`) so a caller that must treat
    this one failure differently from every other `worktree_ensure` failure
    (fetch error, timeout, the T-44 stale-branch refusal) can `except` on
    type rather than parsing the message text."""


def validate_key(key: str) -> str:
    if not isinstance(key, str) or not _KEY_RE.match(key) or key in {".", ".."}:
        raise MaestroError(f"invalid ticket key: {key!r}")
    if key.endswith(".archive"):
        # events_path(home, "X.archive") == events_archive_path(home, "X") -- a
        # key ending in ".archive" silently aliases another key's compaction
        # archive file (RB-3). A pure suffix check, no filesystem access, so this
        # stays O(1) on the hot path (validate_key runs on every path construction).
        raise MaestroError(
            f"invalid ticket key: {key!r} (a trailing '.archive' would collide with "
            "another key's compaction-archive path)"
        )
    return key


def iso_now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def now_epoch() -> float:
    return datetime.now(timezone.utc).timestamp()


def epoch_to_iso(epoch: float) -> str:
    return datetime.fromtimestamp(epoch, tz=timezone.utc).isoformat(timespec="seconds")


def iso_to_epoch(value) -> float | None:
    """Parse an ISO-8601 timestamp (as `iso_now` writes) to an epoch; None if
    *value* is missing or unparseable -- callers decide what that means."""
    try:
        return datetime.fromisoformat(value).timestamp()
    except (TypeError, ValueError):
        return None


def utc_date(epoch: float) -> str:
    """The UTC calendar day of *epoch*, ``YYYY-MM-DD``."""
    return datetime.fromtimestamp(epoch, tz=timezone.utc).strftime("%Y-%m-%d")


def resolve_home(explicit: str | os.PathLike | None = None) -> Path:
    """Resolve MAESTRO_HOME: explicit arg > env > ~/.maestro."""
    raw = explicit or os.environ.get("MAESTRO_HOME") or "~/.maestro"
    return Path(raw).expanduser().resolve()


# ---------------------------------------------------------------------------
# Board-state classifier (T-99)
# ---------------------------------------------------------------------------
# The structural fingerprint `cli.cmd_init` already writes, narrowed to the
# subset `backup.restore_backup` also mkdirs+extracts (see its own docstring)
# -- an all-of-`cli.HOME_DIRS` rule would flag every restored board as merely
# "partial", since restore never recreates `worktrees/`, `agent-logs/`, etc.
CORE_HOME_PATHS: tuple[str, ...] = ("events", "tickets", "inbox", "config.toml")


def _core_display(name: str) -> str:
    return name if name == "config.toml" else f"{name}/"


def board_state(home: Path) -> dict:
    """Classify *home* on the structural fingerprint alone -- NEVER a ticket
    count, so a fresh `init` with zero tickets still classifies "ok" and a
    board with 153 real tickets is never mistaken for empty (T-99's incident:
    an auditing agent read a bare `~/.maestro` -- 2 phantom `triaging`
    tickets, no `tickets/` dir -- as authoritative and wrote into a human's
    notes that a live 153-ticket board "has never existed").

    Returns ``{"state": ..., "missing_paths": [...]}``:
      - "missing" -- *home* itself does not exist on disk.
      - "uninitialized" -- *home* exists but NONE of `CORE_HOME_PATHS` do
        (an empty directory, or one that was never `init`ed).
      - "partial" -- *home* exists and SOME but not all of `CORE_HOME_PATHS`
        exist (e.g. `events/` with no `tickets/` -- RB-17's phantom-ticket
        shape).
      - "ok" -- every `CORE_HOME_PATHS` entry exists.
    ``missing_paths`` names exactly which core paths are absent (empty for
    "ok"), display-formatted (`"events/"`, `"config.toml"`).
    """
    if not home.exists():
        return {"state": "missing",
                "missing_paths": [_core_display(p) for p in CORE_HOME_PATHS]}
    missing = [_core_display(p) for p in CORE_HOME_PATHS if not (home / p).exists()]
    if not missing:
        state = "ok"
    elif len(missing) == len(CORE_HOME_PATHS):
        state = "uninitialized"
    else:
        state = "partial"
    return {"state": state, "missing_paths": missing}


def find_did_you_mean(home: Path) -> Path | None:
    """When *home* is missing/uninitialized/partial, look one level down
    (children of *home*, if it exists at all) and one level over (siblings --
    children of *home*'s parent) for a directory that itself classifies "ok"
    -- the `~/.maestro` vs `~/.maestro/maestro-dev` trap (T-99): the real
    board sits one directory below the default home. Depth-1 only, never a
    recursive crawl -- this is a hint for a stderr message, not a filesystem
    search. Children are preferred over siblings, each in alphabetical order,
    so the same broken *home* always suggests the same path.
    """
    candidates: list[Path] = []
    if home.exists() and home.is_dir():
        candidates.extend(sorted(p for p in home.iterdir()
                                  if p.is_dir() and not p.name.startswith(".")))
    parent = home.parent
    if parent.exists() and parent.is_dir():
        candidates.extend(sorted(p for p in parent.iterdir()
                                  if p.is_dir() and not p.name.startswith(".") and p != home))
    for cand in candidates:
        if board_state(cand)["state"] == "ok":
            return cand
    return None


# ---------------------------------------------------------------------------
# Path layout (the whole state model lives under home)
# ---------------------------------------------------------------------------
def events_path(home: Path, key: str) -> Path:
    return home / "events" / f"{validate_key(key)}.jsonl"


def events_archive_path(home: Path, key: str) -> Path:
    return home / "events" / f"{validate_key(key)}.archive.jsonl"


def snapshot_path(home: Path, key: str) -> Path:
    return home / "derived" / "snapshots" / f"{validate_key(key)}.json"


def archived_snapshot_path(home: Path, key: str) -> Path:
    return home / "derived" / "snapshots" / "_archive" / f"{validate_key(key)}.json"


def archived_events_path(home: Path, key: str) -> Path:
    return home / "events" / "_archive" / f"{validate_key(key)}.jsonl"


def archived_events_archive_path(home: Path, key: str) -> Path:
    return home / "events" / "_archive" / f"{validate_key(key)}.archive.jsonl"


def cursor_path(home: Path, key: str) -> Path:
    return home / "derived" / "cursors" / f"{validate_key(key)}.json"


def inbox_path(home: Path, key: str) -> Path:
    return home / "inbox" / f"{validate_key(key)}.jsonl"


def new_inbox_path(home: Path) -> Path:
    return home / "inbox" / "_new.jsonl"


def new_cursor_path(home: Path) -> Path:
    return home / "derived" / "cursors" / "_new.json"


def spec_path(home: Path, key: str) -> Path:
    return home / "tickets" / validate_key(key) / "spec.md"


def archived_spec_path(home: Path, key: str) -> Path:
    return home / "tickets" / "_archive" / validate_key(key) / "spec.md"


def ticket_dir(home: Path, key: str) -> Path:
    return home / "tickets" / validate_key(key)


def session_log_path(home: Path, key: str, session_id: str) -> Path:
    return home / "agent-logs" / validate_key(key) / f"{session_id}.log"


def session_stream_path(home: Path, key: str, session_id: str) -> Path:
    return home / "agent-logs" / validate_key(key) / f"{session_id}.stream.jsonl"


def session_opencode_path(home: Path, key: str, session_id: str) -> Path:
    """RF-3: third session-log format slot, for a non-Claude (e.g. opencode) runner's
    own log grammar -- distinct from both ``.log`` (plain text) and ``.stream.jsonl``
    (Claude's stream-json grammar), so consumers never mistake one for the other."""
    return home / "agent-logs" / validate_key(key) / f"{session_id}.opencode.jsonl"


def session_pi_path(home: Path, key: str, session_id: str) -> Path:
    """T-58: fourth session-log format slot, for the ``pi`` coding-agent CLI's own
    ``--mode json`` grammar (verified against a real captured stream -- see
    ``docs/json.md`` in ``@earendil-works/pi-coding-agent`` and
    ``tests/fixtures/*.pi.jsonl``) -- distinct from ``.stream.jsonl`` (Claude) and
    ``.opencode.jsonl`` (opencode) so consumers never mistake one grammar for
    another. Deliberately not named ``.stream-json.jsonl`` or anything else that
    could collide with the literal ``"stream-json"`` string ``ratelimit.probe`` /
    ``spend.probe`` gate on to skip logs they cannot parse."""
    return home / "agent-logs" / validate_key(key) / f"{session_id}.pi.jsonl"


def heartbeat_path(home: Path) -> Path:
    """The dispatcher's last-sweep verdict. Deliberately a helper like every
    other derived artifact here -- four modules hardcoded this path before
    anything else needed to read it."""
    return home / "derived" / ".heartbeat.json"


def deadletter_path(home: Path, key: str) -> Path:
    return home / "tickets" / "_deadletter" / f"{validate_key(key)}.md"


def worktree_path(home: Path, key: str) -> Path:
    """Where *key*'s reconciler worktree lives. Flat under ``home/worktrees``
    (keys are home-unique) regardless of which repo the ticket is bound to --
    the git metadata inside the worktree already records its owning repo."""
    return home / "worktrees" / validate_key(key)


def scratch_path(home: Path, key: str) -> Path:
    """Per-key, non-git scratch cwd for a ``git``-mode reconciler before its
    worktree exists (QW-7): a plain directory, never the human's own shared
    checkout (``[repos.*].path``). Flat under ``home/scratch``, same layout
    rationale as ``worktree_path``."""
    return home / "scratch" / validate_key(key)


def pi_agent_dir(home: Path) -> Path:
    """The maestro-owned pi agent home for *home* -- ``$PI_CODING_AGENT_DIR``
    points here (``sessions.RoutingSessions.spawn``, the one call site), which
    the installed pi CLI (``@earendil-works/pi-coding-agent``) treats as its
    ENTIRE agent dir (not a parent of one -- see ``getAgentDir()`` in its own
    ``config.js``: an env override is returned as-is, never joined with
    anything). That isolates every scrap of pi state -- extensions, sessions,
    the generated ``models.json`` below -- from a developer's real ``~/.pi``,
    which on a real machine carries extensions that reproducibly hang a run
    (T-56 spec). Regenerable, so it is excluded from ``maestro backup`` (see
    ``backup.py``) and never needs to pre-exist: ``generate_pi_models_json``
    creates it lazily via ``atomic_write``.
    """
    return home / ".pi-agent"


def claude_agent_dir(home: Path) -> Path:
    """The maestro-owned dir holding the claude guard's ``--settings`` file and
    hook scripts (``claude_guard.install``). Regenerated on every claude spawn,
    so it is excluded from ``maestro backup``."""
    return home / ".claude-agent"


def pi_agent_key_dir(pi_agent_dir: Path, key: str) -> Path:
    """RB-16 fix round: per-KEY isolation for the pi guard's OWN installed
    files (``pi_guard.install``'s ``extensions/`` dir), so a phase-narrowed
    ``pi_guard_data.json`` (one key's own `maestro` verb allowlist) can never
    be overwritten mid-run by a DIFFERENT key's spawn while the first key's
    pi process is still alive -- ``pi_guard_check.py`` re-reads that file
    fresh on every single tool call, not just at process start, so sharing
    one file across concurrently-running, differently-phased pi reconcilers
    (``max_concurrency`` allows more than one at once) would let one key's
    session silently run under another key's verb grant.

    Deliberately NOT a change to ``pi_agent_dir`` itself (``$PI_CODING_AGENT_
    DIR``, pi's own ENTIRE agent home -- see that function's docstring):
    ``models.json``/``sessions/`` stay board-wide and shared exactly as
    before. Only the guard's own tiny install tree moves under this per-key
    subdirectory -- safe because pi's ``--extension <path>``/``-e`` flag
    loads an explicit file path with no requirement it live anywhere under
    ``PI_CODING_AGENT_DIR`` (verified via ``pi --help``: "Load an extension
    file", no such constraint documented or observed).
    """
    return pi_agent_dir / "by-key" / validate_key(key)


# T-56: the `providers.<name>` key `generate_pi_models_json` registers the
# `[runner.pi]` table under when the config doesn't set `provider` itself --
# "zai" because that is the one vendor this ticket's own config comments and
# spec are about; a board wiring a different vendor sets `provider` to name it.
_PI_DEFAULT_PROVIDER = "zai"


def pi_model_provider(pi_config: dict | None) -> str:
    """The provider name pi's ``--model`` flag's ``<provider>/`` prefix (T-60,
    ``sessions.PiCliSessions.spawn``) composes against -- ``pi_config.get
    ("provider")`` if set, else the same default ``generate_pi_models_json``
    bakes into ``models.json`` (``_PI_DEFAULT_PROVIDER``). ONE definition, so a
    spawn's ``--model`` flag and the generated ``models.json``'s own provider
    key can never disagree about which provider a bare ``runner_model`` tag
    resolves under."""
    return (pi_config or {}).get("provider") or _PI_DEFAULT_PROVIDER


def generate_pi_models_json(home: Path, pi_config: dict) -> bool:
    """Regenerate ``<pi_agent_dir(home)>/models.json`` from ``[runner.pi]``
    config (``config.load(home).provider_config["runner"]["pi"]``) --
    write-if-changed via ``atomic_write``, so calling this twice with the same
    config produces a byte-identical file and a no-op second write. Returns
    whether it actually wrote (``False`` on the no-op case). The ONE
    production call site is ``sessions.RoutingSessions.spawn`` (see its
    docstring), run before every spawn.

    Schema verified against the installed pi 0.79.2's own
    ``core/model-registry.js`` (there is no public schema doc for this file):
    ``{"providers": {<name>: {baseUrl, api, apiKey, headers, compat, models:
    [{id, contextWindow, maxTokens, reasoning, cost: {input, output,
    cacheRead, cacheWrite}}, ...]}}}``. ``pi_config``'s own keys are this
    codebase's usual TOML ``snake_case`` (matching every other
    ``[runner.<name>]`` table); ``base_url``/``api``/``api_key``/``compat``
    map onto that provider block 1:1 (``api_key`` -> ``apiKey`` is a resolver
    expression -- ``$ENV_VAR`` or ``!command ...`` -- written through
    VERBATIM; nothing in this function reads or resolves a secret value), and
    ``models`` (a table of ``<model id>`` -> ``{context_window, max_tokens,
    reasoning, cost: {input, output, cache_read, cache_write}}``) becomes that
    provider's own ``models`` array, one entry per configured id. ``reasoning``
    (bool) is a straight pass-through -- omitted pi defaults it to ``false``,
    which silently drops thinking support pi's OWN bundled sibling models of
    the same family carry (verified against a real ``pi --list-models``); set
    it explicitly for a reasoning model. ``headers`` (T-105, a table of
    string -> string) maps 1:1 onto that same provider block's own ``headers``
    field (confirmed against ``model-registry.js``'s
    ``ProviderConfigSchema.headers: Record<string,string>``) -- written
    through VERBATIM, same posture as ``api_key``, for a gateway that requires
    custom auth headers beyond the bearer key.
    """
    provider = pi_model_provider(pi_config)
    provider_block: dict = {}
    for src, dst in (("base_url", "baseUrl"), ("api", "api"), ("api_key", "apiKey")):
        if pi_config.get(src):
            provider_block[dst] = pi_config[src]
    if pi_config.get("compat"):
        provider_block["compat"] = pi_config["compat"]
    if pi_config.get("headers"):
        provider_block["headers"] = pi_config["headers"]

    models = []
    for model_id, model_cfg in (pi_config.get("models") or {}).items():
        entry: dict = {"id": model_id}
        if "context_window" in model_cfg:
            entry["contextWindow"] = model_cfg["context_window"]
        if "max_tokens" in model_cfg:
            entry["maxTokens"] = model_cfg["max_tokens"]
        if "reasoning" in model_cfg:
            entry["reasoning"] = model_cfg["reasoning"]
        cost = model_cfg.get("cost")
        if isinstance(cost, dict):
            entry["cost"] = {
                "input": cost.get("input", 0),
                "output": cost.get("output", 0),
                "cacheRead": cost.get("cache_read", 0),
                "cacheWrite": cost.get("cache_write", 0),
            }
        models.append(entry)
    if models:
        provider_block["models"] = models

    content = json.dumps({"providers": {provider: provider_block}}, indent=2, sort_keys=True) + "\n"
    path = pi_agent_dir(home) / "models.json"
    if path.exists() and path.read_text(encoding="utf-8") == content:
        return False
    atomic_write(path, content)
    return True


def _lock_file(target: Path) -> Path:
    return target.parent / f".{target.name}.lock"


# ---------------------------------------------------------------------------
# Locking + atomic writes
# ---------------------------------------------------------------------------
@contextmanager
def file_lock(target: Path) -> Iterator[None]:
    """Exclusive advisory lock keyed to ``target`` (held on a sidecar .lock file).

    Single-writer-per-stream: only one process appends to a given event log at a
    time. Different keys use different lock files, so distinct tickets never block
    each other.
    """
    target.parent.mkdir(parents=True, exist_ok=True)
    lock = _lock_file(target)
    fd = os.open(str(lock), os.O_CREAT | os.O_RDWR, 0o644)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX)
        yield
    finally:
        try:
            fcntl.flock(fd, fcntl.LOCK_UN)
        finally:
            os.close(fd)


def atomic_write(target: Path, data: str, *, follow_symlinks: bool = False) -> None:
    """Write whole-file atomically: temp -> fsync -> rename -> fsync(dir).

    A reader (Obsidian, the dispatcher, another agent) always observes either the
    complete old file or the complete new one, never a torn write. See
    https://calvin.loncaric.us/articles/CreateFile.html

    ``follow_symlinks=True`` is opt-in, used only by ``config.write_scheduled``
    (GA-13 Part B). It resolves a symlinked ``target`` to its real file first, so
    the temp file lands beside -- and the rename replaces -- the symlink's TARGET,
    leaving the symlink itself intact. The default (False) is unchanged for every
    other caller: plain ``os.replace`` unlinks a destination symlink and replaces
    it with a real file in the symlink's own directory, which is what every other
    write site (derived/*, cursors, snapshots, claims, dashboards, the
    deadletter) wants -- resolving symlinks there would move the temp file into
    someone else's directory and turn a same-filesystem rename into a
    potentially cross-filesystem one. A failed replace (e.g. EXDEV from a
    cross-filesystem target, or ENOENT racing a concurrent unlink) is re-raised
    as a `MaestroError` with a clear message instead of a bare `OSError`, on
    every caller regardless of `follow_symlinks`, so it can't escape uncaught
    into a TUI callback (RB-5).

    The temp name comes from `tempfile.mkstemp`, not `f"...{os.getpid()}"` --
    the pid alone is unique across processes but not across threads of one
    process, and the TUI runs several `atomic_write` callers (`ops.compact`,
    the projection rebuild, fleet status) on Textual worker threads inside a
    single process. `mkstemp` guarantees each call gets its own name, so two
    threads racing on the same target can no longer compute the same temp
    path and step on each other's write (RB-5). It still lands in
    `target.parent` -- same-directory rename is what makes the atomicity
    argument hold, see the TRAPS note in RB-5's spec -- and its fd is closed
    immediately; the write below reopens that (already-unique, already ours)
    path so the rest of the write/fsync/replace sequence, and its
    failure-injection seam (`tests/fault_injection.py` patches `Path.open`),
    stays exactly as it was.
    """
    if follow_symlinks and target.is_symlink():
        target = target.resolve()
    target.parent.mkdir(parents=True, exist_ok=True)
    tmp_fd, tmp_name = tempfile.mkstemp(dir=target.parent, prefix=f".{target.name}.tmp.")
    os.close(tmp_fd)
    tmp = Path(tmp_name)
    with tmp.open("w", encoding="utf-8") as f:
        f.write(data)
        f.flush()
        os.fsync(f.fileno())
    try:
        os.replace(tmp, target)
    except OSError as e:
        tmp.unlink(missing_ok=True)
        raise MaestroError(f"atomic_write: could not replace {target}: {e}") from e
    dfd = os.open(str(target.parent), os.O_RDONLY)
    try:
        os.fsync(dfd)
    finally:
        os.close(dfd)


def append_line(target: Path, line: str) -> None:
    """Durably append a single line (must hold ``file_lock`` for the stream).

    A previous writer may have died mid-line, leaving the file's last byte not a
    ``\\n``. Appending straight onto that (the old bug) concatenates our bytes onto
    the torn line instead of forming a new record -- silently swallowing this
    append and reusing its seq. So before writing, check (via a seek-to-end + a
    single 1-byte read -- O(1) in file size, never the whole file) whether the
    target is non-empty and its last byte isn't a newline; if so, prepend one. This
    is additive-only: the torn fragment is left in place for ``read_jsonl`` to skip
    as unparseable, never rewritten (rewriting would turn an append into a
    read-modify-write on the sole source of truth).
    """
    target.parent.mkdir(parents=True, exist_ok=True)
    needs_leading_newline = False
    try:
        size = target.stat().st_size
    except FileNotFoundError:
        size = 0
    if size > 0:
        with target.open("rb") as f:
            f.seek(-1, os.SEEK_END)
            needs_leading_newline = f.read(1) != b"\n"
    text = line if line.endswith("\n") else line + "\n"
    if needs_leading_newline:
        text = "\n" + text
    with target.open("a", encoding="utf-8") as f:
        f.write(text)
        f.flush()
        os.fsync(f.fileno())


def iter_jsonl(target: Path, *, errors: str = "strict") -> Iterator:
    """Yield each JSON value in a JSONL file, skipping blank lines and any line
    that doesn't parse -- a half-written final line from a crashed writer, or
    a ``#`` comment. A missing file yields nothing. *errors* is the text
    decoding policy: keep "strict" for maestro's own logs (a corrupt byte
    should fail loudly), "replace" for a third-party runner's session log."""
    if not target.exists():
        return
    with target.open("r", encoding="utf-8", errors=errors) as f:
        for raw in f:
            raw = raw.strip()
            if not raw:
                continue
            try:
                yield json.loads(raw)
            except json.JSONDecodeError:
                continue


def read_jsonl(target: Path) -> list[dict]:
    return list(iter_jsonl(target))


def write_json(target: Path, obj) -> None:
    atomic_write(target, json.dumps(obj, indent=2, sort_keys=True))


def read_json(target: Path, default=None):
    if not target.exists():
        return default
    try:
        return json.loads(target.read_text(encoding="utf-8"))
    except (json.JSONDecodeError, OSError):
        return default
