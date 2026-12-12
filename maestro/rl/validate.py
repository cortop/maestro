"""Fail-to-pass check of one task's added tests, in temporary worktrees of its repo."""
from __future__ import annotations

import os
import shlex
import signal
import subprocess
import sys
import tempfile
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING, Iterator

from .. import config
from .. import repos
from .. import store
from .. import testlang

if TYPE_CHECKING:
    from .tasks import TaskCommit

RUN_TIMEOUT = 600
_GIT_TIMEOUT = 600


@dataclass
class Runner:
    cfg: config.Config
    repo: Path
    profile: testlang.LanguageProfile
    test_command: str
    test_selector: str | None

    @classmethod
    def for_repo(cls, cfg: config.Config, repo: Path, binding: repos.RepoBinding | None,
                 profile: testlang.LanguageProfile) -> "Runner":
        command = binding.test_command if binding else None
        if not command:
            defaults = {"python": f"{shlex.quote(sys.executable)} -m pytest -q", "go": "go test"}
            command = defaults.get(profile.name)
        if not command:
            raise store.MaestroError(
                f"--validate needs a test_command for this {profile.name} repo -- "
                "set it in its [repos.<name>] table")
        # A repo-relative interpreter (`.venv/bin/python`) does not exist in a temporary
        # worktree, so it is run from the repo itself.
        head, sep, rest = command.partition(" ")
        if "/" in head and not os.path.isabs(head) and (repo / head).exists():
            command = shlex.quote(str(repo / head)) + sep + rest
        return cls(cfg, repo, profile, command, binding.test_selector if binding else None)

    def check(self, task: "TaskCommit") -> str | None:
        """None when the added tests pass at the commit and fail at its parent, else why not."""
        try:
            commands = self._commands(task)
        except testlang.UnsafeTestName as exc:
            return f"unsafe test name: {exc}"
        with tempfile.TemporaryDirectory(prefix="maestro-rl-") as tmp:
            scratch = Path(tmp)
            with self._worktree(scratch / "commit", task.commit) as wt:
                code = self._run(commands, wt, scratch)
            if code is None:
                return f"added tests timed out after {RUN_TIMEOUT}s at the commit"
            if code != 0:
                return f"added tests fail at the commit (exit {code})"
            with self._worktree(scratch / "parent", task.parent) as wt:
                self._git("-C", str(wt), "checkout", task.commit, "--", *task.test_paths)
                code = self._run(commands, wt, scratch)
            if code is None:
                return f"added tests timed out after {RUN_TIMEOUT}s at the parent"
            if code == 0:
                return "added tests already pass at the parent"
        return None

    def _commands(self, task: "TaskCommit") -> list[str]:
        if self.profile.name == "python" and not self.test_selector:
            return [f"{self.test_command} {shlex.join(task.test_paths)}"]
        select = testlang.selector_for(self.profile, self.test_selector)
        return [select(self.test_command, path, names)
                for path, names in zip(task.test_paths, task.test_names)]

    def _git(self, *args: str) -> None:
        # No hooks: a repo's post-checkout hook may write outside the temporary worktree.
        proc = subprocess.run(["git", "-c", f"core.hooksPath={os.devnull}", *args],
                              capture_output=True, text=True, timeout=_GIT_TIMEOUT)
        if proc.returncode != 0:
            raise store.MaestroError(f"git {' '.join(args)} failed: {proc.stderr.strip()}")

    @contextmanager
    def _worktree(self, path: Path, sha: str) -> Iterator[Path]:
        """A detached worktree at *sha*: no branch is created, and it is removed on exit."""
        try:
            self._git("-C", str(self.repo), "worktree", "add", "--detach", str(path), sha)
            yield path
        finally:
            if path.exists():
                self._git("-C", str(self.repo), "worktree", "remove", "--force", str(path))

    def env(self, wt: Path, scratch: Path) -> dict:
        """The child env: the worktree's sources precede any installed copy of the package,
        and no test can reach the real maestro home."""
        env = config.scrubbed_env(self.cfg)
        roots = [str(p) for p in (wt, wt / "src") if p.is_dir()]
        env["PYTHONPATH"] = os.pathsep.join(roots + ([env["PYTHONPATH"]] if env.get("PYTHONPATH") else []))
        env["MAESTRO_HOME"] = str(scratch / "home")
        return env

    def _run(self, commands: list[str], wt: Path, scratch: Path) -> int | None:
        """The first non-zero exit code of *commands*, 0 if all pass, None on timeout."""
        env = self.env(wt, scratch)
        for command in commands:
            code = execute(command, wt, env)
            if code != 0:
                return code
        return 0


def execute(command: str, cwd: Path, env: dict) -> int | None:
    """The exit code of shell *command*, or None when it outlives `RUN_TIMEOUT`.

    Its whole process group is killed before returning.
    """
    proc = subprocess.Popen(command, shell=True, cwd=cwd, env=env, start_new_session=True,
                            stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                            stderr=subprocess.DEVNULL)
    try:
        return proc.wait(timeout=RUN_TIMEOUT)
    except subprocess.TimeoutExpired:
        return None
    finally:
        if proc.poll() is None:
            os.killpg(proc.pid, signal.SIGKILL)
            proc.wait()
