"""T-306: `maestro scorecard reward` -- one score per ticket and per session."""
import json
from datetime import datetime, timedelta, timezone

from maestro import cli, dispatcher, outcomes, reward, store

T0 = datetime(2026, 11, 10, tzinfo=timezone.utc)


def _at(minutes):
    return (T0 + timedelta(minutes=minutes)).isoformat()


def _write(home, key, rows):
    """Write raw events at fixed minute offsets (rows: (minute, type, payload[, actor]))."""
    store.atomic_write(store.spec_path(home, key), f"# {key}\n\n## Acceptance criteria\n- [ ] ok\n")
    lines = [json.dumps({"seq": i, "ts": _at(r[0]), "key": key, "actor": r[3] if len(r) > 3 else "dispatcher",
                         "type": r[1], "step_id": None, "fencing_token": i, "payload": r[2]})
             for i, r in enumerate(rows, 1)]
    path = store.events_path(home, key)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("\n".join(lines) + "\n")


def _session(home, key, minute, cost=1.0, duration_ms=60000):
    """A Claude stream log starting at *minute*; no `result` record when *cost* is None."""
    sid = f"reconcile-{key}-{(T0 + timedelta(minutes=minute)).timestamp():.6f}"
    path = home / "agent-logs" / key / f"{sid}.stream.jsonl"
    path.parent.mkdir(parents=True, exist_ok=True)
    records = [{"type": "system"}]
    if cost is not None:
        records.append({"type": "result", "total_cost_usd": cost, "num_turns": 3,
                        "duration_ms": duration_ms})
    path.write_text("".join(json.dumps(r) + "\n" for r in records))
    return sid


def _ph(minute, phase, reason=""):
    return (minute, "PhaseChanged", {"phase": phase, "reason": reason})


def _verdict(minute, verdict, ac="h"):
    return (minute, "AcQaVerdict", {"ac_hash": ac, "verdict": verdict}, "reconciler-qa")


def _start():
    return [(0, "TicketCreated", {"title": "t"}), _ph(1, "ready"), _ph(2, "implementing", "worktree ready")]


def _merge(minute):
    return [(minute, "PrUpdated", {"merged": True}), _ph(minute + 1, "done")]


def _clean():
    return _start() + [_ph(20, "qa"), _verdict(21, "pass"), _ph(22, "awaiting-ci")] + _merge(60)


def _qa_round():
    return _start() + [_ph(20, "qa"), _verdict(21, "fail"), _ph(22, "implementing", "qa failed AC 1"),
                       _ph(30, "qa"), _verdict(31, "pass"), _ph(32, "awaiting-ci")] + _merge(60)


def _question():
    return _start() + [(10, "QuestionAsked", {"qid": "q", "text": "?"}, "reconciler"),
                       _ph(11, "awaiting-human"), _ph(15, "implementing", "approved: yes"),
                       _ph(20, "qa"), _verdict(21, "pass"), _ph(22, "awaiting-ci")] + _merge(60)


def _unmerged():
    return _start() + [_ph(20, "qa"), _verdict(21, "pass"), _ph(60, "done")]


def _degraded():
    return _start() + [(20, "Failed", {"error": "x"}, "reconciler"), (21, "Stalled", {"reason": "x"})]


def _run(home, capsys):
    capsys.readouterr()
    assert cli.main(["--home", str(home), "scorecard", "reward"]) == 0
    return json.loads(capsys.readouterr().out)


def _by_key(rows):
    return {r["key"]: r for r in rows}


def _files(home):
    return {str(p.relative_to(home)): (p.read_bytes(), p.stat().st_mtime_ns)
            for p in home.rglob("*") if p.is_file()}


def test_empty_and_seeded_home_print_json_and_change_nothing(home, capsys):
    before = _files(home)
    out = _run(home, capsys)
    assert out["tickets"] == [] and out["sessions"] == []
    assert out["aggregates"]["tickets"]["merged"]["wilson95"] is None
    assert _files(home) == before

    _write(home, "T-1", _clean())
    _session(home, "T-1", 1.5)
    before = _files(home)
    out = _run(home, capsys)
    assert len(out["tickets"]) == 1 and len(out["sessions"]) == 1
    assert _files(home) == before


def test_ticket_record_fields(home, capsys):
    rows = _qa_round() + [(70, "QuestionAsked", {"qid": "q", "text": "?"}),
                          (71, "Failed", {"error": "x"}), (72, "Stalled", {"reason": "x"})]
    _write(home, "T-1", rows)
    _session(home, "T-1", 1.5, cost=2.0)
    _session(home, "T-1", 25, cost=0.5)
    [t] = _run(home, capsys)["tickets"]
    facts = outcomes.fold_ticket(None, home, "T-1", None)
    assert t["rounds_by_cause"] == {c: sum(r["cause"] == c for r in facts["rounds"])
                                    for c in outcomes.ROUND_CAUSES}
    assert t["rounds_by_cause"]["qa"] == 1 and t["rounds_by_cause"]["other"] == 1
    assert t["merged"] is True and t["first_pass_qa"] is False
    assert t["cycle_hours"] == 1.0
    assert (t["questions"], t["failed"], t["stalled"], t["cost"]) == (1, 1, 1, 2.5)
    assert set(t["components"]) >= {"merged", "rounds", "questions", "failed", "stalled", "latency", "usd"}
    assert t["reward"] == round(sum(v for v in t["components"].values() if v is not None), 4)


def test_sessions_get_their_own_window(home, capsys):
    _write(home, "T-1", [
        *_start(),
        (10, "QuestionAsked", {"qid": "q", "text": "?"}, "reconciler"),
        _ph(11, "awaiting-human"),
        _ph(20, "implementing", "approved: yes"),
        (31, "Failed", {"error": "x"}, "reconciler"),
        _ph(41, "qa"),
        _verdict(51, "pass", "a"),
        _verdict(52, "pass", "b"),
        _verdict(61, "pass", "a"),  # already passing: not new
    ])
    ids = [_session(home, "T-1", 5, cost=1.5, duration_ms=90000),
           _session(home, "T-1", 30, cost=None),
           _session(home, "T-1", 40),
           _session(home, "T-1", 50),
           _session(home, "T-1", 60)]
    sess = _run(home, capsys)["sessions"]
    assert [s["session_id"] for s in sess] == ids
    first, failed, advanced, qa, again = sess
    assert first["phase_at_start"] == "implementing"
    # its window holds a move to awaiting-human, then one back to implementing
    assert first["advanced"] is True and first["question_asked"] is True
    assert (first["cost"], first["wall_seconds"]) == (1.5, 90.0)
    assert (failed["failures"], failed["advanced"], failed["question_asked"]) == (1, False, False)
    assert failed["cost"] is None and failed["wall_seconds"] is None
    assert failed["components"]["usd"] is None
    assert advanced["advanced"] is True and advanced["failures"] == 0
    assert qa["phase_at_start"] == "qa" and qa["new_qa_passes"] == 2
    assert again["new_qa_passes"] == 0
    for s in sess:
        assert s["reward"] == round(sum(v for v in s["components"].values() if v is not None), 4)


def test_awaiting_human_or_degraded_alone_is_not_advancing(home, capsys):
    _write(home, "T-1", _start() + [_ph(10, "awaiting-human"), _ph(20, "degraded")])
    _session(home, "T-1", 5)
    [s] = _run(home, capsys)["sessions"]
    assert s["advanced"] is False


def test_default_ranking(home, capsys):
    boards = {"T-1": _clean(), "T-2": _qa_round(), "T-3": _question(),
              "T-4": _unmerged(), "T-5": _degraded()}
    for key, rows in boards.items():
        _write(home, key, rows)
        _session(home, key, 1.5)
    tickets = _run(home, capsys)["tickets"]
    assert [t["key"] for t in sorted(tickets, key=lambda t: -t["reward"])] == list(boards)
    assert len({t["reward"] for t in tickets}) == len(boards)


def test_doubling_usd_costs_less_than_one_round(home, capsys):
    extra_round = _start() + [_ph(10, "awaiting-ci"), _ph(12, "implementing", "CI failing: lint"),
                              _ph(20, "qa"), _verdict(21, "pass"), _ph(22, "awaiting-ci")] + _merge(60)
    for usd, base in ((0.5, 1), (50.0, 4), (100000.0, 7)):
        k1, k2, k3 = (f"T-{base + i}" for i in range(3))
        for key, rows, cost in ((k1, _clean(), usd), (k2, _clean(), 2 * usd), (k3, extra_round, usd)):
            _write(home, key, rows)
            _session(home, key, 1.5, cost=cost)
        t = _by_key(_run(home, capsys)["tickets"])
        usd_drop = t[k1]["reward"] - t[k2]["reward"]
        round_drop = t[k1]["reward"] - t[k3]["reward"]
        assert 0 < usd_drop < round_drop


def test_unknown_cost_is_excluded_and_binaries_carry_wilson(home, capsys):
    _write(home, "T-1", _clean())
    _session(home, "T-1", 1.5, cost=2.0)
    _write(home, "T-2", _clean())  # a session with no result record
    _session(home, "T-2", 1.5, cost=1.0)
    _session(home, "T-2", 25, cost=None)
    _write(home, "T-3", _clean())  # no session record at all
    _write(home, "T-4", _question())  # a reconciler step older than the oldest record
    _session(home, "T-4", 25, cost=1.0)
    out = _run(home, capsys)
    t = _by_key(out["tickets"])
    assert [t[k]["cost"] for k in ("T-1", "T-2", "T-3", "T-4")] == [2.0, None, None, None]
    assert t["T-3"]["components"]["usd"] is None and t["T-3"]["reward"] > 0

    agg = out["aggregates"]
    assert agg["tickets"]["cost"] == {"n": 1, "excluded": 3, "total": 2.0, "mean": 2.0, "median": 2.0}
    assert (agg["sessions"]["cost"]["n"], agg["sessions"]["cost"]["excluded"],
            agg["sessions"]["cost"]["total"]) == (3, 1, 4.0)
    binaries = [v for group in agg.values() for v in group.values() if "k" in v]
    assert len(binaries) == 6
    for fig in binaries:
        assert {"n", "excluded"} <= set(fig)
        assert fig["wilson95"] == outcomes.wilson(fig["k"], fig["n"])
    assert agg["tickets"]["merged"]["n"] == 4


def test_open_ticket_is_excluded_from_merged(home, capsys):
    _write(home, "T-1", _start())
    agg = _run(home, capsys)["aggregates"]["tickets"]
    assert (agg["merged"]["n"], agg["merged"]["excluded"]) == (0, 1)
    assert (agg["reward"]["n"], agg["reward"]["excluded"]) == (0, 1)


def test_pruned_session_still_scores(home, capsys):
    (home / "config.toml").write_text(
        "[maestro]\nsession_log_retention_days = 0\nsession_log_max_per_ticket = 1\n")
    _write(home, "T-1", _clean())
    old = _session(home, "T-1", 1.5, cost=2.0)
    _session(home, "T-1", 25, cost=1.0)
    assert cli.main(["--home", str(home), "prune-logs", "T-1"]) == 0
    assert not (home / "agent-logs" / "T-1" / f"{old}.stream.jsonl").exists()
    out = _run(home, capsys)
    assert [s["cost"] for s in out["sessions"]] == [2.0, 1.0]
    assert out["tickets"][0]["cost"] == 3.0


def test_weights_are_one_table_and_scorecard_is_not_an_agent_verb(home, capsys, monkeypatch):
    assert "scorecard" not in dispatcher.AGENT_TOOL_VERBS
    _write(home, "T-1", _qa_round() + [(70, "Failed", {"error": "x"})])
    _session(home, "T-1", 1.5)
    # zeroing the table zeroes every score: no weight lives outside it
    monkeypatch.setattr(reward, "WEIGHTS", dict.fromkeys(reward.WEIGHTS, 0.0))
    out = _run(home, capsys)
    assert [r["reward"] for r in out["tickets"] + out["sessions"]] == [0, 0]
