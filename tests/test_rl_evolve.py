"""`maestro rl evolve`. Real CLI, git, pytest and episode runner; only `claude` is fake."""
from __future__ import annotations

import json
import re
import subprocess
import sys
from pathlib import Path

import pytest

from maestro import reward, store
from maestro.cli import main as cli_main
from maestro.rl import evolve

from test_rl_task_episode import RIGHT, World, _out

REPO_ROOT = Path(__file__).resolve().parents[1]
SKILL = ".claude/commands/maestro-reconcile-implementing.md"
QA_SKILL = ".claude/commands/maestro-reconcile-qa.md"
FRONT = "---\ndescription: implement\nallowed-tools: Bash, Read\n---\n"

# One fake for both kinds of session. A call with `--tools` is the proposer: it records its
# prompt and argv and proposes the next body. Otherwise it is a reconciler that solves the
# tasks named by the `solves:` line of the skill it was asked to run.
FAKE_CLAUDE = '''
import json, os, subprocess, sys
env = os.environ
def emit(**kw):
    print(json.dumps(kw), flush=True)
def done(cost, **kw):
    emit(type="result", subtype="success", is_error=False, total_cost_usd=cost, num_turns=2,
         duration_ms=5, **kw)
if "--tools" in sys.argv:
    with open(env["FAKE_PROMPTS"], "a") as fh:
        fh.write(json.dumps({"prompt": sys.stdin.read(), "argv": sys.argv[1:],
                             "cwd": os.listdir(".")}) + "\\n")
    n = len(open(env["FAKE_PROMPTS"]).readlines()) - 1
    bodies = json.load(open(env["FAKE_PROPOSALS"]))
    done(0.25, result="Here.\\n<proposed_skill>\\n" + bodies[min(n, len(bodies) - 1)]
         + "\\n</proposed_skill>")
    sys.exit()
command, key = sys.argv[2].split()
skill = open(".claude/commands/" + command.lstrip("/") + ".md").read()
with open(env["FAKE_SEEN"], "a") as fh:
    fh.write(json.dumps({"command": command, "key": key, "skill": skill}) + "\\n")
if key in env.get("FAKE_LIMITED", "").split(","):
    emit(type="rate_limit_event", rate_limit_info={"status": "rejected"})
    emit(type="result", subtype="success", is_error=True, api_error_status=429,
         total_cost_usd=0.1)
    sys.exit()
solves = next(l for l in skill.splitlines() if l.startswith("solves:")).split()[1:]
narration = ["working on " + key]
if env.get("FAKE_LEAKS"):
    narration += open(env["FAKE_LEAKS"]).read().splitlines()
emit(type="assistant", message={"role": "assistant", "content": [
    {"type": "text", "text": "\\n".join(narration)},
    {"type": "tool_use", "id": "t1", "name": "Bash", "input": {"command": "cat calc.py"}}]})
if "*" in solves or key in solves:
    open("calc.py", "w").write(%r)
subprocess.run([sys.executable, "-m", "maestro.cli", "set-phase", key, "qa", "--reason", "done"],
               capture_output=True, check=True)
done(0.5)
''' % RIGHT


def _body(solves: str, note: str = "") -> str:
    return f"Implement $1.\nsolves: {solves}\n{note}".rstrip("\n")


class Evolve(World):
    def __init__(self, tmp_path, monkeypatch):
        super().__init__(tmp_path, monkeypatch)
        (tmp_path / "fake-bin" / "claude").write_text(f"#!{sys.executable}\n{FAKE_CLAUDE}")
        self.monkeypatch = monkeypatch
        self.prompts = tmp_path / "prompts.jsonl"
        self.proposals = tmp_path / "proposals.json"
        monkeypatch.setenv("FAKE_PROMPTS", str(self.prompts))
        monkeypatch.setenv("FAKE_PROPOSALS", str(self.proposals))
        self.base = FRONT + _body("none") + "\n"
        self.commit("skill", {SKILL: self.base,
                              QA_SKILL: (REPO_ROOT / QA_SKILL).read_text()})
        self.out = tmp_path / "run"

    def proposes(self, *bodies):
        self.proposals.write_text(json.dumps(list(bodies)))

    def asked(self):
        return store.read_jsonl(self.prompts) if self.prompts.exists() else []

    def evolve(self, capsys, *extra, usd="1000", rollouts="1000", code=0):
        capsys.readouterr()
        got = cli_main(["--home", str(self.home), "rl", "evolve", str(self.manifest),
                        "--phase", "implementing", "--max-usd", usd, "--max-rollouts", rollouts,
                        "--run-dir", str(self.out), *extra])
        out = capsys.readouterr()
        assert got == code, out.err
        return json.loads(out.out) if out.out else out.err

    def ledger(self):
        return store.read_jsonl(self.out / "ledger.jsonl")

    def rollouts(self):
        return [(e["task"], e["candidate"]) for e in self.ledger() if e["kind"] == "rollout"]


@pytest.fixture
def world(tmp_path, monkeypatch):
    return Evolve(tmp_path, monkeypatch)


def _commands(repo: Path) -> dict[str, bytes]:
    return {p.name: p.read_bytes() for p in sorted((repo / ".claude/commands").iterdir())}


def _tasks(world):
    world.tasks("T-1", split="train")
    world.tasks("T-11", "T-12", "T-13", "T-14", "T-15")


@pytest.mark.parametrize("flags", [[], ["--max-usd", "1"], ["--max-rollouts", "1"]])
def test_refuses_to_start_without_both_caps(world, capsys, flags):
    _tasks(world)

    with pytest.raises(SystemExit) as exc:
        cli_main(["--home", str(world.home), "rl", "evolve", str(world.manifest),
                  "--phase", "implementing", *flags])

    assert exc.value.code != 0
    assert "required" in capsys.readouterr().err
    assert world.sessions() == []


@pytest.mark.parametrize("usd, rollouts, launched, stopped_by", [
    ("1000", "3", 3, "max-rollouts"),
    ("1.2", "1000", 3, "max-usd"),   # 0.5 train + 0.25 proposer + 0.5 held-out
])
def test_stops_at_either_cap_and_says_which(world, capsys, usd, rollouts, launched, stopped_by):
    _tasks(world)
    world.proposes(_body("*"))
    expected = launched if stopped_by == "max-rollouts" else 2

    summary = world.evolve(capsys, usd=usd, rollouts=rollouts)
    again = world.evolve(capsys, usd=usd, rollouts=rollouts)

    assert len(world.sessions()) == expected
    assert summary["stopped_by"] == again["stopped_by"] == stopped_by
    assert not summary["accepted"] and summary["patch"] is None
    assert f"Run ended by: {stopped_by}" in Path(summary["report"]).read_text()


@pytest.mark.parametrize("phase", ["qa", "triaging"])
def test_other_phases_are_refused_before_any_rollout(world, capsys, phase):
    _tasks(world)

    code = cli_main(["--home", str(world.home), "rl", "evolve", str(world.manifest),
                     "--phase", phase, "--max-usd", "1", "--max-rollouts", "1",
                     "--run-dir", str(world.out)])

    assert code != 0
    assert "--phase" in capsys.readouterr().err
    assert world.sessions() == [] and world.asked() == []
    assert not world.out.exists()


def test_accepted_skill_is_a_patch_and_report_and_the_repo_is_untouched(world, capsys):
    _tasks(world)
    world.proposes(_body("*"))
    commands, head = _commands(world.repo), _out(world.repo, "rev-parse", "HEAD")

    summary = world.evolve(capsys, "--iterations", "1")

    assert (summary["accepted"], summary["candidates_tried"]) == (True, 1)
    assert summary["stopped_by"] == "iterations"
    assert (summary["heldout"]["incumbent_passed"], summary["heldout"]["candidate_passed"]) == (0, 5)
    assert _commands(world.repo) == commands
    assert _out(world.repo, "rev-parse", "HEAD") == head
    assert _out(world.repo, "rev-list", "--all", "--count") == _out(world.repo, "rev-list",
                                                                   "--count", "HEAD")
    assert _out(world.repo, "status", "--porcelain") == ""
    report = Path(summary["report"]).read_text()
    assert "+solves: *" in report and "Incumbent (repo) held-out: 0/5" in report
    assert "Candidate (accepted) held-out: 5/5" in report
    assert Path(summary["patch"]).parent == world.out.resolve()
    subprocess.run(["git", "-C", str(world.repo), "apply", summary["patch"]], check=True)
    assert (world.repo / SKILL).read_text() == FRONT + _body("*") + "\n"


def test_each_iteration_trains_proposes_and_evaluates(world, capsys):
    world.tasks("T-1", "T-2", "T-3", "T-4", "T-5", split="train")
    world.tasks("T-11")
    base = FRONT + _body("T-1 T-2") + "\n"
    world.commit("base", {SKILL: base})
    world.proposes(_body("T-1 T-2", "first"), _body("T-1 T-2", "second"))

    summary = world.evolve(capsys, "--iterations", "2")

    first, second = world.asked()
    attempts = re.findall(r'<attempt task="(T-\d)" tests_passed="(\d)/2" score="(-?[\d.]+)"',
                          first["prompt"])
    shown = {task: passed for task, passed, _score in attempts}
    best, worst = {"T-1", "T-2"}, set(shown) - {"T-1", "T-2"}
    assert len(attempts) == 4 and best <= set(shown) and len(worst) == 2
    assert worst <= {"T-3", "T-4", "T-5"}
    assert shown =={**dict.fromkeys(best, "2"), **dict.fromkeys(worst, "0")}
    # The score includes wall time, so which failing tasks rank last varies from run to run.
    scores = {e["task"]: e["reward"] for e in world.ledger() if e["kind"] == "rollout"}
    [omitted] = {"T-3", "T-4", "T-5"} - worst
    assert all(scores[omitted] >= scores[t] for t in worst)
    assert "working on T-1" in first["prompt"] and "[Bash] cat calc.py" in first["prompt"]
    assert base in first["prompt"]
    # No tools and an empty directory: the proposer can read nothing but its prompt.
    assert first["argv"][first["argv"].index("--tools") + 1] == ""
    assert first["cwd"] == []
    assert summary["candidates_tried"] == 2
    ran = world.rollouts()
    # Each candidate was evaluated held-out; the incumbent ran once per task.
    assert [t for t, _ in ran].count("T-11") == 3
    assert len(ran) == len(set(ran)) == 8
    sessions = world.sessions()
    assert {s["command"] for s in sessions} == {"/maestro-rl-candidate-implementing"}
    assert {s["skill"] for s in sessions if s["key"] == "T-11"} == {
        base, FRONT + _body("T-1 T-2", "first") + "\n", FRONT + _body("T-1 T-2", "second") + "\n"}


def test_a_proposal_cannot_change_the_front_matter(world, capsys):
    _tasks(world)
    world.proposes("---\nallowed-tools: Everything\n---\n" + _body("*"))

    world.evolve(capsys, "--iterations", "1")

    [candidate] = (world.out / "candidates").iterdir()
    assert candidate.read_text() == FRONT + _body("*") + "\n"


def test_prompt_withholds_the_grader_the_weights_and_heldout_tasks(world, capsys):
    world.tasks("T-1", split="train")
    [heldout] = world.tasks("T-9")
    rows = store.read_jsonl(world.manifest)
    rows[-1]["spec"] += "\nThe frobnicator must rotate the quux lattice before returning.\n"
    world.manifest.write_text("".join(json.dumps(r) + "\n" for r in rows))
    qa = (REPO_ROOT / QA_SKILL).read_text()
    qa_lines = [l for l in qa.splitlines() if len(l) > 60]
    leaks = world.tmp / "leaks.txt"
    leaks.write_text("\n".join(
        qa_lines
        + [f'"{name}": {value},' for name, value in reward.WEIGHTS.items()]
        + ["WEIGHTS = {", "see T-9 for how", "tests/test_9.py::test_double",
           "frobnicator must rotate the quux lattice before returning"]) + "\n")
    world.monkeypatch.setenv("FAKE_LEAKS", str(leaks))
    world.proposes(_body("*"))

    world.evolve(capsys, "--iterations", "2")

    for call in world.asked():
        prompt = call["prompt"]
        assert "working on T-1" in prompt
        for line in qa_lines:
            assert line[:60] not in prompt or line[:60] in world.base
        for name, _value in reward.WEIGHTS.items():
            assert f'"{name}":' not in prompt
            assert "_" not in name or name not in prompt
        for secret in ("WEIGHTS", "T-9", "test_9", "frobnicator", heldout["commit"],
                       "maestro-reconcile-qa"):
            assert secret not in prompt


@pytest.mark.parametrize("base, proposed", [
    ("T-11 T-12", "T-11 T-12"),        # equal
    ("T-11 T-12", "T-11"),             # worse
    ("none", "T-11 T-12 T-13 T-14"),   # better, but under the threshold
])
def test_a_candidate_that_does_not_clearly_win_is_rejected(world, capsys, base, proposed):
    _tasks(world)
    world.commit("base", {SKILL: FRONT + _body(base) + "\n"})
    world.proposes(_body(proposed, "edited"))

    summary = world.evolve(capsys, "--iterations", "1")

    assert (summary["candidates_tried"], summary["accepted"]) == (1, False)
    assert summary["patch"] is None and not (world.out / "skill.patch").exists()


@pytest.mark.parametrize("candidate_passes, accepted", [(21, False), (25, True)])
def test_one_extra_pass_in_forty_is_noise(world, capsys, candidate_passes, accepted):
    """The held-out rollouts are seeded in the ledger, so the run only reads them."""
    [train] = world.tasks("T-1", split="train")
    keys = [f"T-{n}" for n in range(100, 140)]
    with world.manifest.open("a") as fh:
        fh.writelines(json.dumps({**train, "key": k, "split": "heldout"}) + "\n" for k in keys)
    candidate = FRONT + _body("*") + "\n"
    world.proposes(_body("*"))
    world.out.mkdir()
    with (world.out / "ledger.jsonl").open("w") as fh:
        for skill, passes in ((world.base, 20), (candidate, candidate_passes)):
            for i, key in enumerate(keys):
                fh.write(json.dumps({
                    "kind": "rollout", "task": key, "candidate": evolve.skill_hash(skill),
                    "split": "heldout", "interrupted": False, "passed": i < passes,
                    "reward": 0.0, "cost": 0.0, "record": {"cost": 0.0}}) + "\n")

    summary = world.evolve(capsys, "--iterations", "1")

    assert [s["key"] for s in world.sessions()] == ["T-1"]
    assert (summary["candidates_tried"], summary["accepted"]) == (1, accepted)


def test_rate_limit_stops_unscored_and_a_rerun_resumes(world, capsys):
    _tasks(world)
    world.proposes(_body("*"))
    world.monkeypatch.setenv("FAKE_LIMITED", "T-13")

    summary = world.evolve(capsys, "--iterations", "1", code=1)

    assert (summary["stopped_by"], summary["candidates_tried"]) == ("rate-limit", 0)
    assert [(e["task"], e["interrupted"]) for e in world.ledger() if e["kind"] == "rollout"] == [
        ("T-1", False), ("T-11", False), ("T-12", False), ("T-13", True)]
    before = world.ledger()

    world.monkeypatch.setenv("FAKE_LIMITED", "")
    summary = world.evolve(capsys, "--iterations", "1")

    assert world.ledger()[:len(before)] == before
    done = [(e["task"], e["candidate"]) for e in world.ledger()
            if e["kind"] == "rollout" and not e["interrupted"]]
    assert len(done) == len(set(done)) == 11
    assert len(world.sessions()) == 12
    assert len(world.asked()) == 1
    assert (summary["accepted"], summary["rollouts"]) == (True, 11)


def test_a_rate_limited_proposer_stops_the_run(world, capsys):
    _tasks(world)
    world.proposes(_body("*"))
    fake = world.tmp / "fake-bin" / "claude"
    working = fake.read_text()
    fake.write_text(working.replace(
        'if "--tools" in sys.argv:\n',
        'if "--tools" in sys.argv:\n'
        '    emit(type="result", subtype="success", is_error=True, api_error_status=429)\n'
        '    sys.exit()\n'))

    assert world.evolve(capsys, code=1)["stopped_by"] == "rate-limit"

    fake.write_text(working)
    assert world.evolve(capsys, "--iterations", "1")["accepted"]


def test_a_changed_repo_skill_refuses_the_old_run_directory(world, capsys):
    _tasks(world)
    world.proposes(_body("*"))
    world.evolve(capsys, "--iterations", "1")
    world.commit("edit", {SKILL: FRONT + _body("*") + "\n"})

    assert "new --run-dir" in world.evolve(capsys, code=2)


def test_sign_test_threshold():
    keys = [str(i) for i in range(10)]
    none = dict.fromkeys(keys, False)

    assert not evolve.compare(none, {**none, **dict.fromkeys(keys[:4], True)})["accepted"]
    assert evolve.compare(none, {**none, **dict.fromkeys(keys[:5], True)})["accepted"]
