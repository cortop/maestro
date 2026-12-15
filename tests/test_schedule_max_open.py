"""T-317: a scheduled task's `max_open` cap and `acs`, through the real CLI and real sweeps."""
from __future__ import annotations

import json
import re
import shlex
from datetime import datetime, timezone
from pathlib import Path

import pytest

from maestro import config as config_mod, dispatcher as disp, event_log, inbox
from maestro import snapshot as snap_mod, store
from maestro.cli import main as cli_main
from maestro.sessions import DryRunSessions

H = 3600
DAY = 86400
T0 = int(datetime(2026, 3, 2, 6, 30, tzinfo=timezone.utc).timestamp())  # a Monday, 06:30 UTC


def _add(home, *extra, name="job", every="1h"):
    cadence = ["--every", every] if every else []
    assert cli_main(["--home", str(home), "schedule", "add", name, "--prompt", "Do it",
                     *cadence, *extra]) == 0


def _sweep(home, now):
    cfg = config_mod.load(str(home))
    disp.dispatch(cfg, DryRunSessions(), now=now)   # fires the task into `_new`
    disp.dispatch(cfg, DryRunSessions(), now=now)   # mints it
    return cfg


def _keys(home):
    return sorted(disp.list_keys(home))


def _close(home, key):
    event_log.append(home, key, "PhaseChanged", {"phase": "done"}, actor="t")
    snap_mod.rebuild(home, key)


def _list(home, capsys):
    capsys.readouterr()
    assert cli_main(["--home", str(home), "schedule", "list"]) == 0
    return json.loads(capsys.readouterr().out)["scheduled"]


def test_open_ticket_blocks_mint_then_terminal_ticket_allows_next_slot(home):
    _add(home)
    _sweep(home, T0)
    first = _keys(home)
    assert len(first) == 1
    _sweep(home, T0 + 2 * H)            # due again, previous ticket still open
    assert _keys(home) == first
    _close(home, first[0])
    _sweep(home, T0 + 2 * H + 60)       # same slot as the skipped one: nothing
    assert _keys(home) == first
    _sweep(home, T0 + 3 * H)
    assert len(_keys(home)) == 2


def test_pending_new_request_counts_and_cap_values(home):
    _add(home, "--max-open", "2")
    cfg = config_mod.load(str(home))
    inbox.append_new(home, title="x", args={"scheduled_by": "job"})
    disp.run_scheduled_tasks(cfg, T0)                       # 1 pending -> room for 2nd
    assert len(inbox.pending_new(home)) == 2
    disp.run_scheduled_tasks(cfg, T0 + 2 * H)               # 2 pending -> capped
    assert len(inbox.pending_new(home)) == 2

    cli_main(["--home", str(home), "schedule", "add", "free", "--prompt", "p",
              "--every", "1h", "--max-open", "0"])
    cfg = config_mod.load(str(home))
    for i in range(3):
        disp.run_scheduled_tasks(cfg, T0 + i * 2 * H)
    free = [e for _, e in inbox.pending_new(home) if e["args"]["scheduled_by"] == "free"]
    assert len(free) == 3


def test_pending_request_blocks_default_cap(home):
    _add(home)
    cfg = config_mod.load(str(home))
    inbox.append_new(home, title="x", args={"scheduled_by": "job"})
    disp.run_scheduled_tasks(cfg, T0)
    assert len(inbox.pending_new(home)) == 1


def test_skipped_slot_advances_cursor_every(home):
    _add(home)
    _sweep(home, T0)
    (key,) = _keys(home)
    res = disp.run_scheduled_tasks(config_mod.load(str(home)), T0 + H + 5)
    assert res == {"fired": [], "skipped": ["job"]}
    _close(home, key)
    _sweep(home, T0 + H + 600)          # same slot, ticket now closed: no mint
    assert _keys(home) == [key]
    _sweep(home, T0 + 2 * H + 5)        # next slot mints
    assert len(_keys(home)) == 2


def test_skipped_slot_advances_cursor_cron(home):
    assert cli_main(["--home", str(home), "schedule", "add", "job", "--prompt", "p",
                     "--cron", "0 6 * * *"]) == 0
    _sweep(home, T0)
    (key,) = _keys(home)
    res = disp.run_scheduled_tasks(config_mod.load(str(home)), T0 + DAY)
    assert res["skipped"] == ["job"]
    _close(home, key)
    _sweep(home, T0 + DAY + 3 * H)      # between slots: nothing
    assert _keys(home) == [key]
    _sweep(home, T0 + 2 * DAY)          # next slot
    assert len(_keys(home)) == 2


def test_schedule_list_shows_cap_and_holders(home, capsys):
    _add(home)
    _sweep(home, T0)
    (key,) = _keys(home)
    (row,) = _list(home, capsys)
    assert row["max_open"] == 1 and row["holding"] == [key]
    _close(home, key)
    (row,) = _list(home, capsys)
    assert row["max_open"] == 1 and row["holding"] == []


def test_add_edit_flags_roundtrip_and_negative_refused(home, capsys):
    tricky = 'say "hi" \\ back\\slash'
    _add(home, "--max-open", "3", "--ac", tricky, "--ac", "second")
    task = config_mod.load(str(home)).scheduled[0]
    assert task["max_open"] == 3 and task["acs"] == [tricky, "second"]
    assert cli_main(["--home", str(home), "schedule", "edit", "job", "--max-open", "0",
                     "--ac", "only"]) == 0
    task = config_mod.load(str(home)).scheduled[0]
    assert task["max_open"] == 0 and task["acs"] == ["only"]
    assert cli_main(["--home", str(home), "schedule", "disable", "job"]) == 0
    assert config_mod.load(str(home)).scheduled[0]["acs"] == ["only"]   # rewrite keeps both
    assert cli_main(["--home", str(home), "schedule", "add", "bad", "--prompt", "p",
                     "--every", "1h", "--max-open", "-1"]) == 1
    assert cli_main(["--home", str(home), "schedule", "edit", "job", "--max-open", "-2"]) == 1
    assert [t["name"] for t in config_mod.load(str(home)).scheduled] == ["job"]
    assert config_mod.load(str(home)).scheduled[0]["max_open"] == 0


def test_web_form_edit_keeps_max_open_and_acs(home):
    pytest.importorskip("fastapi")
    from fastapi.testclient import TestClient
    from maestro.web.app import create_app
    from maestro.web.guard import TOKEN_HEADER
    _add(home, "--max-open", "2", "--ac", "keep me")
    app = create_app(home)
    with TestClient(app) as c:
        r = c.post("/fleet/schedule/edit",
                   data={"name": "job", "prompt": "new", "every": "2h"},
                   headers={TOKEN_HEADER: app.state.guard.token})
        assert r.status_code == 200
    t = config_mod.load(str(home)).scheduled[0]
    assert t["prompt"] == "new" and t["max_open"] == 2 and t["acs"] == ["keep me"]


def test_tui_form_edit_keeps_max_open_and_acs(seeded_home):
    pytest.importorskip("textual")
    import asyncio
    from textual.widgets import DataTable, Input
    from maestro.tui import _ScheduleModal
    from tui_support import _make_app
    _add(seeded_home, "--max-open", "2", "--ac", "keep me")

    async def _inner():
        app = _make_app(seeded_home)
        async with app.run_test(size=(120, 40)) as pilot:
            await pilot.pause()
            await pilot.press("S")
            await pilot.pause()
            table = app.screen_stack[-1].query_one("#schedule-table", DataTable)
            table.move_cursor(row=0)
            await pilot.pause()
            await pilot.press("e")
            await pilot.pause()
            modal = app.screen_stack[-1]
            assert isinstance(modal, _ScheduleModal)
            modal.query_one("#sched-title", Input).value = "edited"
            await pilot.press("ctrl+enter")
            await pilot.pause()
            assert app._exception is None

    asyncio.run(_inner())
    t = config_mod.load(str(seeded_home)).scheduled[0]
    assert t["title"] == "edited" and t["max_open"] == 2 and t["acs"] == ["keep me"]


def test_acs_become_checkboxes_and_ticket_is_not_parked(home):
    _add(home, "--ac", "first criterion", "--ac", "second one")
    _sweep(home, T0)
    (key,) = _keys(home)
    spec = store.spec_path(home, key).read_text()
    assert "- [ ] first criterion" in spec and "- [ ] second one" in spec
    assert not disp._missing_acs(home, key)
    _sweep(home, T0 + 60)
    snap = snap_mod.load(home, key)
    assert "missing-acs" not in json.dumps(snap.open_questions)


def test_task_without_acs_still_has_no_acs(home):
    _add(home)
    _sweep(home, T0)
    (key,) = _keys(home)
    assert disp._missing_acs(home, key)


def test_dogfood_cleanup_command_mints_a_net_negative_ticket(home):
    text = (Path(__file__).resolve().parents[1] / "DOGFOOD.md").read_text()
    block = next(b for b in re.findall(r"```bash\n(.*?)```", text, re.S)
                 if "maestro schedule add weekly-cleanup" in b)
    argv = shlex.split(block.replace("\\\n", " "))
    assert argv[:3] == ["maestro", "schedule", "add"]
    assert cli_main(["--home", str(home), *argv[1:]]) == 0
    task = config_mod.load(str(home)).scheduled[0]
    assert task["name"] == "weekly-cleanup" and task["cron"]
    cfg = config_mod.load(str(home))
    # land on the cron slot so the sweep mints
    now = next(t for t in range(T0, T0 + 8 * DAY, 60)
               if disp.schedule.is_due(task, 0, t))
    disp.dispatch(cfg, DryRunSessions(), now=now)
    disp.dispatch(cfg, DryRunSessions(), now=now)
    (key,) = _keys(home)
    spec = store.spec_path(home, key).read_text()
    acs = [l for l in spec.splitlines() if l.startswith("- [ ] ")]
    assert len(acs) == 3
    joined = "\n".join(acs).lower()
    assert "net-negative" in joined
    assert "suite is green" in joined
    assert "no test is removed" in joined and "behaviour that stays" in joined
    assert not disp._missing_acs(home, key)
