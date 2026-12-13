"""Roll out a manifest split under hard caps, with a resumable ledger, into a pass rate."""
from __future__ import annotations

import json
import os
from pathlib import Path

from .. import outcomes, store
from ..config import Config
from . import episode

LEDGER = "ledger.jsonl"
SPLITS = {"held-out": "heldout", "heldout": "heldout", "train": "train"}


def load_manifest(path: str) -> list[dict]:
    """The rows of the manifest at *path*, as `rl.tasks.build` writes them."""
    manifest = Path(path).expanduser()
    if not manifest.is_file():
        raise store.MaestroError(f"no manifest at {manifest}")
    rows = store.read_jsonl(manifest)
    for row in rows:
        missing = {"key", "commit", "parent", "tests", "spec"} - set(row)
        if missing:
            raise store.MaestroError(f"{manifest}: a row lacks {', '.join(sorted(missing))}")
    return rows


def find_task(rows: list[dict], key: str) -> dict:
    """The newest row for *key*: a ticket with several commits has several."""
    found = [r for r in rows if r["key"] == key]
    if not found:
        raise store.MaestroError(f"no task {key!r} in the manifest")
    return found[-1]


def split_tasks(manifest: str, split: str) -> dict[str, dict]:
    """``key -> row`` of the usable tasks of *split*, one per key, in manifest order."""
    wanted = SPLITS[split]
    by_key = {r["key"]: r for r in load_manifest(manifest)
              if r.get("split") == wanted and r.get("valid") is not False}
    if not by_key:
        raise store.MaestroError(f"{manifest}: no usable task in split {split!r}")
    return by_key


def check_run_dir(cfg: Config, out: Path) -> Path:
    """*out* resolved, refused when it lies inside the source home."""
    out = out.resolve()
    home = cfg.home.resolve()
    if out == home or home in out.parents:
        raise store.MaestroError(f"--run-dir {out} is inside the source home {home}")
    return out


def run(cfg: Config, manifest: str, split: str, *, max_usd: float, max_rollouts: int,
        run_dir: str | None = None, repeats: int = 1, repo: str | None = None,
        max_steps: int = episode.DEFAULT_MAX_STEPS,
        timeout: float = episode.DEFAULT_TIMEOUT) -> dict:
    """Roll out every task of *split* *repeats* times, round-robin, and report the pass rate.

    Both caps cover everything in the run directory's ledger, so a re-run cannot spend
    past them. A rollout the rate limit cut short costs money, counts neither as a
    rollout nor in the rate, stops the run and is retried by the next one.
    """
    if not max_usd > 0:
        raise store.MaestroError("--max-usd must be positive")
    if max_rollouts < 1:
        raise store.MaestroError("--max-rollouts must be at least 1")
    if repeats < 1:
        raise store.MaestroError("--repeats must be at least 1")
    episode.check_limits(max_steps, timeout)
    wanted = SPLITS[split]
    # One rollout per task key: the ledger identifies a rollout by (task, repeat).
    by_key = split_tasks(manifest, split)

    default = Path(manifest).expanduser()
    out = Path(run_dir).expanduser() if run_dir else default.with_name(f"{default.name}.{wanted}.run")
    out = check_run_dir(cfg, out)
    out.mkdir(parents=True, exist_ok=True)

    with store.file_lock(out / LEDGER):
        entries = store.read_jsonl(out / LEDGER)
        source = None
        stopped_by = "complete"
        for repeat, key in ((n, k) for n in range(1, repeats + 1) for k in by_key):
            if any(e["task"] == key and e["repeat"] == repeat and not e["interrupted"]
                   for e in entries):
                continue
            if _spent(entries) >= max_usd:
                stopped_by = "max-usd"
                break
            if len(_finished(entries)) >= max_rollouts:
                stopped_by = "max-rollouts"
                break
            source = source or episode.source_for(cfg, repo)
            record = episode.run(source, by_key[key], _fresh_home(out, key, repeat),
                                 max_steps=max_steps, timeout=timeout)
            entry = {"task": key, "repeat": repeat, "split": wanted,
                     "interrupted": record["ended_by"] == "rate-limit", "record": record}
            _append(out / LEDGER, entry)
            entries.append(entry)
            if entry["interrupted"]:
                stopped_by = "rate-limit"
                break
    return _report(out, wanted, entries, stopped_by)


def _finished(entries: list[dict]) -> list[dict]:
    return [e for e in entries if not e["interrupted"]]


def _spent(entries: list[dict]) -> float:
    return sum(e["record"]["cost_known"] for e in entries)


def _fresh_home(run_dir: Path, key: str, repeat: int) -> Path:
    """A home no earlier attempt has used: an interrupted one is left for inspection."""
    attempt = 1
    while (path := run_dir / "episodes" / f"{key}-{repeat}-{attempt}").exists():
        attempt += 1
    return path


def _append(ledger: Path, entry: dict) -> None:
    """Durably add one line, first closing a line a crashed writer left half-written."""
    with ledger.open("a+b") as fh:
        if fh.seek(0, os.SEEK_END):
            fh.seek(-1, os.SEEK_END)
            if fh.read(1) != b"\n":
                fh.write(b"\n")
        fh.write((json.dumps(entry, sort_keys=True) + "\n").encode("utf-8"))
        fh.flush()
        os.fsync(fh.fileno())


def _report(run_dir: Path, split: str, entries: list[dict], stopped_by: str) -> dict:
    done = [e for e in _finished(entries) if e["split"] == split]
    passed = sum(1 for e in done if e["record"]["hidden_test_fraction"] == 1.0)
    n = len(done)
    return {
        "split": split, "run_dir": str(run_dir), "stopped_by": stopped_by,
        "n": n, "passed": passed, "pass_rate": round(passed / n, 4) if n else None,
        "wilson95": outcomes.wilson(passed, n),
        "spent_usd": round(_spent(entries), 6),
        # A killed session logs no cost, so `spent_usd` is short by these rollouts' share.
        "rollouts_with_unknown_cost": sum(1 for e in entries if e["record"]["cost"] is None),
        "interrupted": len(entries) - len(_finished(entries)),
    }
