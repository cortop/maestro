"""T-303: the TUI event payload view leaves the recorded spec body out."""
from __future__ import annotations

import asyncio

from textual.widgets import DataTable, Static

from conftest import seed_ticket
from maestro import ops, store
from maestro.config import Config
from maestro.tui import DetailScreen, _EventPayloadModal
from tui_support import _make_app


def test_spec_observed_payload_modal_leaves_the_body_out(home):
    seed_ticket(home, "T-1", "t")
    path = store.spec_path(home, "T-1")
    path.write_text("SPEC-BODY-MARKER\n" + path.read_text(encoding="utf-8"), encoding="utf-8")
    ops.observe_spec(Config(home=home), "T-1")

    async def _inner():
        app = _make_app(home)
        async with app.run_test(size=(140, 40)) as pilot:
            await pilot.pause()
            app.push_screen(DetailScreen(home, "T-1"))
            await pilot.pause()
            table = app.screen.query_one("#ds-events", DataTable)
            table.focus()
            table.move_cursor(row=table.row_count - 1)
            await pilot.pause()
            await pilot.press("enter")
            await pilot.pause()
            assert isinstance(app.screen, _EventPayloadModal)
            shown = str(app.screen.query_one("#payload-json", Static).render())
            assert "spec_hash" in shown and "SPEC-BODY-MARKER" not in shown
            await pilot.press("c")
            await pilot.pause()
            assert "SPEC-BODY-MARKER" not in app.clipboard
            assert app._exception is None

    asyncio.run(_inner())
