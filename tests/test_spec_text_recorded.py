"""T-303: SpecObserved events carry the spec text, and printing surfaces leave the body out."""
from __future__ import annotations

import json

from maestro import cli, context, event_log, ops, snapshot as snap_mod, store
from maestro import events as E
from maestro.idempotency import content_hash
from maestro.view.events import event_summary

KEY = "T-1"
MARKER = "SPEC-BODY-MARKER"


def _spec(extra: str = "") -> str:
    # The body is the first line, so a one-line summary of the payload would leak it.
    return f"{MARKER} first line\n# {KEY}\n\nbody {MARKER} é [x]\n{extra}\n## Acceptance criteria\n- [ ] ok\n"


def _write(home, data: str) -> None:
    path = store.spec_path(home, KEY)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(data.encode("utf-8"))


def _seed(home, text: str) -> None:
    _write(home, text)
    event_log.append(home, KEY, E.TICKET_CREATED, {"title": "t", "source": "test"}, actor="d")


def _run(home, capsys, *argv) -> str:
    capsys.readouterr()
    assert cli.main(["--home", str(home), *argv]) == 0
    return capsys.readouterr().out


def _observed(home) -> list[dict]:
    return [e for e in event_log.read(home, KEY) if e["type"] == E.SPEC_OBSERVED]


def test_observe_spec_records_the_exact_text_and_its_hash(home, capsys):
    for i, text in enumerate((_spec(), _spec("crlf\r\nline\r\n"), _spec("x" * 40_000))):
        _seed(home, text) if i == 0 else _write(home, text)
        out = json.loads(_run(home, capsys, "observe-spec", KEY))
        payload = _observed(home)[-1]["payload"]
        assert payload["spec_text"].encode("utf-8") == store.spec_path(home, KEY).read_bytes()
        assert payload["spec_hash"] == content_hash(payload["spec_text"]) == ops.spec_hash_on_disk(home, KEY)
        assert out["spec_hash"] == payload["spec_hash"]


def test_unchanged_spec_appends_nothing_and_each_edit_appends_one(home, capsys):
    _seed(home, _spec())
    _run(home, capsys, "observe-spec", KEY)
    _run(home, capsys, "observe-spec", KEY)
    assert len(_observed(home)) == 1

    _write(home, _spec("edited"))
    before = len(event_log.read(home, KEY))
    _run(home, capsys, "observe-spec", KEY)
    _run(home, capsys, "observe-spec", KEY)
    assert len(event_log.read(home, KEY)) == before + 1
    assert _observed(home)[-1]["payload"]["spec_text"] == _spec("edited")


def test_reverting_to_an_earlier_text_is_recorded_again(home, cfg, capsys):
    _seed(home, _spec())
    for text in (_spec(), _spec("b"), _spec(), _spec("b")):
        _write(home, text)
        _run(home, capsys, "observe-spec", KEY)
        _run(home, capsys, "observe-spec", KEY)
        seq = event_log.last_seq(home, KEY)
        assert ops.spec_text_at(cfg, KEY, seq) == text
        assert snap_mod.rebuild(home, KEY).spec_hash == content_hash(text)
    assert len(_observed(home)) == 4


def test_log_without_spec_text_folds_as_before_and_is_not_backfilled(home, capsys):
    _seed(home, _spec())
    h = ops.spec_hash_on_disk(home, KEY)
    event_log.append(home, KEY, E.SPEC_OBSERVED, {"spec_hash": h}, actor="r", step_id=f"spec-{KEY}-{h}")
    old = snap_mod.rebuild(home, KEY).to_dict()
    assert old["spec_hash"] == h
    assert old["fold_warnings"] == []

    _run(home, capsys, "observe-spec", KEY)
    assert len(_observed(home)) == 1

    events = event_log.read(home, KEY)
    with_text = [{**e, "payload": {**e["payload"], "spec_text": _spec()}} if e["type"] == E.SPEC_OBSERVED else e
                 for e in events]
    assert snap_mod.fold(KEY, with_text).to_dict() == snap_mod.fold(KEY, events).to_dict() == old


def test_spec_text_at_returns_the_text_in_force(home, cfg, capsys):
    _seed(home, _spec())                                                          # seq 1
    event_log.append(home, KEY, E.SPEC_OBSERVED, {"spec_hash": "old"}, actor="r")  # seq 2, no text
    _run(home, capsys, "observe-spec", KEY)                                        # seq 3
    event_log.append(home, KEY, E.NOTE, {"text": "n"}, actor="r")                  # seq 4
    _write(home, _spec("edited"))
    _run(home, capsys, "observe-spec", KEY)                                        # seq 5

    assert [ops.spec_text_at(cfg, KEY, seq) for seq in (0, 1, 2, 3, 4, 5, 99)] == [
        None, None, None, _spec(), _spec(), _spec("edited"), _spec("edited")]


def test_printing_surfaces_leave_the_body_out(home, cfg, capsys):
    _seed(home, _spec())
    _run(home, capsys, "observe-spec", KEY)

    for argv in (("show", KEY), ("show", KEY, "--tail", "1"), ("events", KEY)):
        out = _run(home, capsys, *argv)
        assert MARKER not in out, argv
        assert E.SPEC_OBSERVED in out
        assert ops.spec_hash_on_disk(home, KEY) in out

    context.regenerate(cfg, KEY)
    assert MARKER not in context.context_path(home, KEY).read_text(encoding="utf-8")
    assert MARKER not in event_summary(_observed(home)[0])
    assert MARKER in _observed(home)[0]["payload"]["spec_text"]  # the log keeps it whole
