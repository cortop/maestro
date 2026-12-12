"""Per-session cost, turns, duration, tokens and denials survive `prune-logs`."""
from __future__ import annotations

import json
import os
import time

from conftest import seed_ticket

from maestro import cli, sessions, steplog

KEY = "T-951"

ASSISTANT = {"type": "assistant", "message": {
    "id": "m0", "role": "assistant", "usage": {"input_tokens": 100, "output_tokens": 20},
    "content": [{"type": "text", "text": "hi"}]}}


def _result(cost, turns):
    return {"type": "result", "subtype": "success", "is_error": False, "total_cost_usd": cost,
            "num_turns": turns, "duration_ms": 4200, "permission_denials": [{"tool_name": "Bash"}]}


def _setup(home, records, ext="stream.jsonl"):
    cli.main(["--home", str(home), "init"])
    (home / "config.toml").write_text(
        "[maestro]\nsession_log_retention_days = 5\nsession_log_max_per_ticket = 0\n",
        encoding="utf-8")
    seed_ticket(home, KEY, "Synthetic", phase="implementing")
    epoch = f"{time.time() - 10 * 86400:.1f}"
    sid = f"reconcile-{KEY}-{epoch}"
    log = home / "agent-logs" / KEY / f"{sid}.{ext}"
    log.parent.mkdir(parents=True, exist_ok=True)
    log.write_text("".join(json.dumps(r) + "\n" for r in records), encoding="utf-8")
    os.utime(log, (float(epoch) + 30, float(epoch) + 30))
    return log, sid


def _prune(home, log, sid):
    assert cli.main(["--home", str(home), "prune-logs", KEY]) == 0
    assert not log.exists()
    return sessions.sidecar_path(home, KEY, sid)


def test_prune_sidecar_figures_equal_result_summary(home):
    log, sid = _setup(home, [ASSISTANT, _result(0.5, 3), ASSISTANT, _result(1.25, 7)])
    summary = steplog.result_summary(o for _, o in steplog.iter_records(log))
    expected = {name: summary[name] for name in sessions.FIGURES}
    # the last result's running total, never the sum
    assert expected == {"cost": 1.25, "turns": 7, "duration_ms": 4200, "tokens": 120, "denials": 1}
    side = _prune(home, log, sid)
    assert json.loads(side.read_text())["figures"] == expected


def test_version_1_sidecar_lists_with_none_figures(home):
    log, sid = _setup(home, [ASSISTANT, _result(1.25, 7)])
    side = _prune(home, log, sid)
    data = json.loads(side.read_text())
    del data["figures"]
    data["version"] = 1
    side.write_text(json.dumps(data), encoding="utf-8")
    [entry] = sessions.list_pruned(home, KEY)
    assert entry["session_id"] == sid
    assert {name: entry[name] for name in sessions.FIGURES} == dict.fromkeys(sessions.FIGURES)
    assert sessions.session_figures(home, KEY, sid) == dict.fromkeys(sessions.FIGURES)


def test_accessor_is_stable_across_prune(home):
    log, sid = _setup(home, [ASSISTANT, _result(1.25, 7)])
    # a plain-text sibling must not shadow the structured log
    text = log.parent / f"{sid}.log"
    text.write_text("stderr\n", encoding="utf-8")
    os.utime(text, (log.stat().st_mtime,) * 2)
    before = sessions.session_figures(home, KEY, sid)
    assert before == {"cost": 1.25, "turns": 7, "duration_ms": 4200, "tokens": 120, "denials": 1}
    _prune(home, log, sid)
    assert not text.exists()
    assert sessions.session_figures(home, KEY, sid) == before
    assert sessions.session_figures(home, KEY, f"reconcile-{KEY}-1.0") is None


def test_no_result_record_is_none_live_and_pruned(home):
    log, sid = _setup(home, [ASSISTANT])
    unknown = dict.fromkeys(sessions.FIGURES)
    assert sessions.session_figures(home, KEY, sid) == unknown
    _prune(home, log, sid)
    assert sessions.session_figures(home, KEY, sid) == unknown


def test_result_without_usage_leaves_tokens_unknown(home):
    log, sid = _setup(home, [_result(1.25, 7)])
    assert sessions.session_figures(home, KEY, sid)["tokens"] is None
    _prune(home, log, sid)
    assert sessions.session_figures(home, KEY, sid)["tokens"] is None


def test_non_claude_log_has_no_figures(home):
    log, sid = _setup(home, [{"type": "turn_start"}, {"type": "agent_end"}], ext="pi.jsonl")
    assert sessions.session_figures(home, KEY, sid) == dict.fromkeys(sessions.FIGURES)
    _prune(home, log, sid)
    assert sessions.session_figures(home, KEY, sid) == dict.fromkeys(sessions.FIGURES)
