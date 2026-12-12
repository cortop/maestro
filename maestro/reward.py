"""Read-only reward fold: one score per ticket and per session (`maestro scorecard reward`).

Scores come from the event logs and the session records. Each scalar is the sum of
the components reported beside it. A component whose input is unknown is None and
adds nothing, and cost aggregates exclude and count the record. The module never
appends an event, writes a snapshot or touches a derived file.
"""
from __future__ import annotations

import math
import statistics
from datetime import datetime, timezone
from pathlib import Path

from . import event_log, outcomes, review
from . import events as E
from . import sessions as sessions_mod
from . import snapshot as snap_mod
from .config import Config
from .dispatcher import list_keys
from .statemachine import Phase

# Every weight of both scalars. Latency and USD scale with log2(1 + amount), so doubling
# an amount moves the reward by less than that weight's magnitude: USD stays below one
# implementing round and below latency however large the figures are.
WEIGHTS: dict[str, float] = {
    # ticket
    "merged": 20.0,
    "done_unmerged": 2.0,
    "degraded": -5.0,
    "first_pass_qa": 1.0,
    "round": -1.0,            # per implementing round, the first included
    "question": -3.0,         # per question asked
    "failed": -0.5,           # per Failed event
    "stalled": -1.0,          # per Stalled event
    "cycle_hours": -0.5,      # x log2(1 + hours from creation to merge)
    # session
    "session_advanced": 2.0,
    "session_qa_pass": 0.5,   # per newly passing AC
    "session_failed": -1.0,   # per Failed event
    "session_question": -1.0,
    "session_wall": -0.5,     # x log2(1 + wall minutes)
    # both
    "usd": -0.25,             # x log2(1 + USD)
}

_SESSION_ACTORS = frozenset({"reconciler", "reconciler-qa"})
_NOT_ADVANCING = frozenset({Phase.AWAITING_HUMAN.value, Phase.DEGRADED.value})


def _epoch(ev: dict) -> float:
    return datetime.fromisoformat(ev["ts"]).astimezone(timezone.utc).timestamp()


def _log_scaled(weight: str, amount: float | None) -> float | None:
    return None if amount is None else WEIGHTS[weight] * math.log2(1 + max(0.0, amount))


def _score(components: dict[str, float | None]) -> dict:
    rounded = {k: (None if v is None else round(v, 4) + 0.0) for k, v in components.items()}
    return {"reward": round(sum(v for v in rounded.values() if v is not None), 4),
            "components": rounded}


def _session_records_on_disk(home: Path, key: str) -> list[dict]:
    """One entry per session with a log or a sidecar, oldest first, figures included."""
    found: dict[str, dict] = {}
    for s in sessions_mod.list_sessions(home, key):
        if s["session_id"] not in found:
            figures = sessions_mod.session_figures(home, key, s["session_id"])
            found[s["session_id"]] = {**s, **(figures or dict.fromkeys(sessions_mod.FIGURES))}
    for s in sessions_mod.list_pruned(home, key):
        found.setdefault(s["session_id"], s)
    return sorted(found.values(), key=lambda s: s["epoch"])


def score_window(key: str, before: list[dict], window: list[dict], rec: dict) -> dict:
    """Score the session *rec* that appended *window* to a ticket whose log held *before*."""
    verdicts: dict[str, str] = {}

    def consume(ev: dict) -> bool:
        """Track the latest spec verdict per AC; True when *ev* turns one to passing."""
        pl = ev.get("payload") or {}
        if ev["type"] != E.AC_QA_VERDICT or pl.get("axis", "spec") != "spec":
            return False
        ac, verdict = pl.get("ac_hash", ""), pl.get("verdict", "")
        newly = verdict == "pass" and verdicts.get(ac) != "pass"
        verdicts[ac] = verdict
        return newly

    for ev in before:
        consume(ev)
    phase = snap_mod.fold(key, before).phase if before else None
    advanced = asked = False
    passes = failures = 0
    for ev in window:
        pl = ev.get("payload") or {}
        if ev["type"] == E.PHASE_CHANGED and pl.get("phase") not in _NOT_ADVANCING:
            advanced = True
        elif ev["type"] == E.QUESTION_ASKED:
            asked = True
        elif ev["type"] == E.FAILED:
            failures += 1
        passes += consume(ev)
    wall = None if rec.get("duration_ms") is None else rec["duration_ms"] / 1000
    cost = rec.get("cost")
    return {
        "key": key, "session_id": rec["session_id"], "started": rec["ts"],
        "phase_at_start": phase, "advanced": advanced, "new_qa_passes": passes,
        "failures": failures, "question_asked": asked, "cost": cost,
        "turns": rec.get("turns"), "wall_seconds": wall,
        **_score({
            "advanced": WEIGHTS["session_advanced"] * advanced,
            "qa_passes": WEIGHTS["session_qa_pass"] * passes,
            "failures": WEIGHTS["session_failed"] * failures,
            "question": WEIGHTS["session_question"] * asked,
            "latency": _log_scaled("session_wall", None if wall is None else wall / 60),
            "usd": _log_scaled("usd", cost),
        }),
    }


def score_sessions(key: str, events: list[dict], records: list[dict]) -> list[dict]:
    """Score each of *records* over its window: its start up to the next start on *key*."""
    times = [_epoch(ev) for ev in events]
    cursor = 0
    out = []
    for i, rec in enumerate(records):
        end = records[i + 1]["epoch"] if i + 1 < len(records) else math.inf
        while cursor < len(events) and times[cursor] < rec["epoch"]:
            cursor += 1
        first = cursor
        while cursor < len(events) and times[cursor] < end:
            cursor += 1
        out.append(score_window(key, events[:first], events[first:cursor], rec))
    return out


def _ticket_cost(events: list[dict], records: list[dict]) -> float | None:
    """Total USD of a ticket's sessions; None when any part of it is unknown.

    A reconciler event older than the oldest session record belongs to a session that
    left no record, so the recorded total would undercount.
    """
    if not records or any(r.get("cost") is None for r in records):
        return None
    if any(ev.get("actor") in _SESSION_ACTORS and _epoch(ev) < records[0]["epoch"] for ev in events):
        return None
    return round(sum(r["cost"] for r in records), 6)


def score_ticket(facts: dict, events: list[dict], records: list[dict]) -> dict:
    """The ticket record for *facts* (an `outcomes.fold_ticket` result)."""
    count = {typ: sum(1 for ev in events if ev["type"] == typ)
             for typ in (E.QUESTION_ASKED, E.FAILED, E.STALLED)}
    by_cause = {c: sum(1 for r in facts["rounds"] if r["cause"] == c) for c in outcomes.ROUND_CAUSES}
    terminal = facts["terminal"]
    cost = _ticket_cost(events, records)
    return {
        "key": facts["key"], "repo": facts["repo"], "month": facts["month"], "terminal": terminal,
        "merged": terminal == "merged", "first_pass_qa": facts["first_pass_qa"],
        "rounds_by_cause": by_cause, "cycle_hours": facts["cycle_hours"],
        "questions": count[E.QUESTION_ASKED], "failed": count[E.FAILED],
        "stalled": count[E.STALLED], "cost": cost,
        **_score({
            "merged": WEIGHTS["merged"] * (terminal == "merged"),
            "done_unmerged": WEIGHTS["done_unmerged"] * (terminal == "done-unmerged"),
            "degraded": WEIGHTS["degraded"] * (terminal == "degraded"),
            "first_pass_qa": WEIGHTS["first_pass_qa"] * (facts["first_pass_qa"] is True),
            "rounds": WEIGHTS["round"] * len(facts["rounds"]),
            "questions": WEIGHTS["question"] * count[E.QUESTION_ASKED],
            "failed": WEIGHTS["failed"] * count[E.FAILED],
            "stalled": WEIGHTS["stalled"] * count[E.STALLED],
            "latency": _log_scaled("cycle_hours", facts["cycle_hours"]),
            "usd": _log_scaled("usd", cost),
        }),
    }


def _binary(values: list[bool | None]) -> dict:
    """Share of True among *values*; None entries are excluded and counted."""
    known = [v for v in values if v is not None]
    k = sum(1 for v in known if v)
    n = len(known)
    return {"k": k, "n": n, "excluded": len(values) - n,
            "rate": round(k / n, 4) if n else None, "wilson95": outcomes.wilson(k, n)}


def _numeric(values: list[float | None]) -> dict:
    """Spread of the known *values*; None entries are excluded and counted."""
    known = [v for v in values if v is not None]
    return {"n": len(known), "excluded": len(values) - len(known),
            "total": round(sum(known), 4) if known else None,
            "mean": round(statistics.mean(known), 4) if known else None,
            "median": round(statistics.median(known), 4) if known else None}


def _aggregates(tickets: list[dict], sessions: list[dict]) -> dict:
    return {
        "tickets": {
            "merged": _binary([None if t["terminal"] is None else t["merged"] for t in tickets]),
            "first_pass_qa": _binary([t["first_pass_qa"] for t in tickets]),
            "question_asked": _binary([t["questions"] > 0 for t in tickets]),
            "cost": _numeric([t["cost"] for t in tickets]),
            # An open ticket's score is provisional, so it stays out of the mean.
            "reward": _numeric([None if t["terminal"] is None else t["reward"] for t in tickets]),
        },
        "sessions": {
            "advanced": _binary([s["advanced"] for s in sessions]),
            "question_asked": _binary([s["question_asked"] for s in sessions]),
            "failed": _binary([s["failures"] > 0 for s in sessions]),
            "cost": _numeric([s["cost"] for s in sessions]),
            "reward": _numeric([s["reward"] for s in sessions]),
        },
    }


def scorecard(cfg: Config) -> dict:
    """Every implementation ticket's and session's score. Review tickets are only counted."""
    tickets: list[dict] = []
    sessions: list[dict] = []
    reviews = 0
    for key in list_keys(cfg.home):
        if review.is_review(snap_mod.load(cfg.home, key)):
            reviews += 1
            continue
        facts = outcomes.fold_ticket(cfg, cfg.home, key, None)
        if facts is None:
            continue
        events = event_log.read(cfg.home, key)
        records = _session_records_on_disk(cfg.home, key)
        tickets.append(score_ticket(facts, events, records))
        sessions.extend(score_sessions(key, events, records))
    return {"tickets": tickets, "sessions": sessions, "excluded_reviews": reviews,
            "aggregates": _aggregates(tickets, sessions)}
