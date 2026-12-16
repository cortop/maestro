"""CLI-backed provider adapters. Thin shells over ``jira`` / ``gh`` / a custom import
command. All project-specific values come from ``config.toml`` — nothing hardcoded.
"""
from __future__ import annotations

import json
import os
import re
import subprocess
import tempfile


def _run(cmd: list[str], timeout: int = 60, env: dict | None = None) -> tuple[int, str, str]:
    """*env* (GA-17) is a credential overlay (``dispatcher.resolve_credential``)
    to merge ON TOP of the ambient environment -- never a replacement for it.
    ``subprocess.run(env=...)`` treats a given ``env`` as the child's ENTIRE
    environment, so passing the overlay dict (e.g. just ``{"GH_TOKEN": ...}``)
    straight through drops ``PATH`` and everything else, which breaks locating
    `gh` itself whenever it lives outside Python's ``os.defpath`` fallback
    (e.g. Homebrew's ``/opt/homebrew/bin`` on macOS) -- the resulting
    ``FileNotFoundError`` was observed misclassified as a `gh` auth failure
    (its stderr text matches the "executable not found" auth marker). None
    (the default) is byte-identical to before this ticket -- no overlay, no
    dict built, a bare call inherits the parent's environment exactly."""
    run_env = {**os.environ, **env} if env else None
    try:
        p = subprocess.run(cmd, capture_output=True, text=True, timeout=timeout, env=run_env)
        return p.returncode, p.stdout, p.stderr
    except FileNotFoundError as e:
        # The executable itself is missing (e.g. `gh` not installed) -- a config
        # problem, not something a retry fixes. Sentinel rc=127 (shell convention
        # for "command not found") plus distinguishing text; `classify_gh_failure`
        # keys primarily on the text so this stays symmetric with real `gh` output.
        return 127, "", f"maestro: executable not found: {e}"
    except subprocess.TimeoutExpired as e:
        # The process itself never returned -- a transient/retryable condition
        # (network blip, slow host), unlike a FileNotFoundError. Sentinel rc=124
        # (shell convention for "command timed out").
        return 124, "", f"maestro: command timed out after {timeout}s: {e}"


# Verbatim substrings from real `gh` 2.94.0 stderr (measured, not guessed) --
# matched lowercase. Order matters: SAML enforcement reads like a 403/not-found
# to a human but is an auth problem (the token needs the org's blessing), so the
# auth check must win over any accidental "not found" phrasing.
_AUTH_MARKERS = (
    "bad credentials",
    "must grant your oauth token access",
    "protected by organization saml enforcement",
    "executable not found",  # gh itself missing: a human must fix the environment
)
_NOT_FOUND_MARKERS = (
    "could not resolve to a repository",
    "could not resolve to a pullrequest",
)
_TRANSIENT_MARKERS = (
    "timed out",
    "connection reset",
    "could not resolve host",
    "temporary failure in name resolution",
)

# T-123: a check's `statusCheckRollup[].detailsUrl` for a GitHub Actions check
# looks like ".../actions/runs/<run id>/job/<job id>" -- this is what
# `GitHubCliVCS.rerun_failed` resolves a run id from, per failing check.
_RUN_ID_RE = re.compile(r"/actions/runs/(\d+)")


_FAILING_CONCLUSIONS = {"FAILURE", "ERROR", "CANCELLED", "TIMED_OUT"}


def _check_name(c: dict) -> str:
    return c.get("name") or c.get("context") or "check"


def _check_conclusion(c: dict) -> str:
    return (c.get("conclusion") or c.get("state") or "").upper()


def _failing_rollup_checks(checks: list[dict]) -> list[dict]:
    """The rollup entries that read as failing: a CANCELLED run is dropped when a
    same-named run in the same rollup (one head) concluded SUCCESS."""
    succeeded = {_check_name(c) for c in checks if _check_conclusion(c) == "SUCCESS"}
    return [c for c in checks
            if _check_conclusion(c) in _FAILING_CONCLUSIONS
            and not (_check_conclusion(c) == "CANCELLED" and _check_name(c) in succeeded)]


def _run_ids(checks: list[dict]) -> list[str]:
    """T-315: the distinct GitHub Actions run ids behind *checks*, in order."""
    out: list[str] = []
    for c in checks:
        m = _RUN_ID_RE.search(c.get("detailsUrl") or "")
        if m and m.group(1) not in out:
            out.append(m.group(1))
    return out


def classify_gh_failure(rc: int, stdout: str, stderr: str) -> str:
    """Classify a failed `gh` invocation into "auth" | "not_found" | "transient"
    | "unknown", from stderr TEXT -- real `gh` exits 1 for auth failures,
    not-found errors, and everything else alike, so the exit code alone can
    never be the signal (`rc`/`stdout` are accepted for a stable signature and
    future use, but only `stderr` text is matched today). Unmatched text
    degrades to "unknown" -- today's behavior -- rather than a guess.
    """
    text = stderr.lower()
    if any(m in text for m in _AUTH_MARKERS):
        return "auth"
    if any(m in text for m in _NOT_FOUND_MARKERS):
        return "not_found"
    if any(m in text for m in _TRANSIENT_MARKERS):
        return "transient"
    return "unknown"


_HUNK_RE = re.compile(r"^@@ -\d+(?:,\d+)? \+(\d+)(?:,\d+)? @@")


def _json_documents(text: str) -> list:
    """Every JSON document in *text*: `gh api --paginate` prints one array per page."""
    decoder, docs, i = json.JSONDecoder(), [], 0
    while i < len(text):
        if text[i].isspace():
            i += 1
            continue
        doc, i = decoder.raw_decode(text, i)
        docs.append(doc)
    return docs


def _json_rows(text: str) -> list:
    """The rows of a paginated list response, flattened across pages."""
    rows: list = []
    for doc in _json_documents(text):
        rows.extend(doc if isinstance(doc, list) else [doc])
    return rows


def patch_new_lines(patch: str) -> list[int]:
    """New-side line numbers (context and added lines) of one file's unified-diff *patch*."""
    lines: list[int] = []
    n = None
    for row in patch.splitlines():
        m = _HUNK_RE.match(row)
        if m:
            n = int(m.group(1))
        elif n is None or row.startswith("\\") or row.startswith("-"):
            continue
        else:
            lines.append(n)
            n += 1
    return lines


class JiraCliTracker:
    def __init__(self, settings: dict):
        self.project_key = settings.get("project_key", "")

    def view(self, key: str) -> dict:
        rc, out, _ = _run(["jira", "issue", "view", key, "--raw"])
        if rc == 0 and out.strip():
            try:
                return json.loads(out)
            except json.JSONDecodeError:
                return {"plain": out}
        return {}

    def transition(self, key: str, status: str) -> None:
        _run(["jira", "issue", "move", key, status])

    def assignee(self, key: str) -> str | None:
        data = self.view(key)
        try:
            return data["fields"]["assignee"]["displayName"]
        except (KeyError, TypeError):
            return None

    def import_new(self, home) -> int:
        return 0  # sync via the `jira` CLI is out of scope; see JiraTracker for REST-based sync

    def refresh(self, home, key: str, external_id: str) -> int:
        return 0


class GitHubCliVCS:
    def __init__(self, settings: dict):
        self.repos = settings.get("repos", [])

    def pr_for_branch(self, branch: str, repo: str | None = None,
                      env: dict | None = None) -> dict | None:
        for r in [repo] if repo else (self.repos or [None]):
            cmd = ["gh", "pr", "list", "--head", branch, "--state", "all",
                   "--json", "number,url,isDraft,state,mergeStateStatus"]
            if r:
                cmd += ["--repo", r]
            rc, out, _ = _run(cmd, env=env)
            if rc == 0 and out.strip():
                rows = json.loads(out)
                if rows:
                    return rows[0]
        return None

    def pr_status(self, pr_number: int, repo: str | None = None,
                  env: dict | None = None) -> dict:
        repo = repo or (self.repos[0] if self.repos else None)
        cmd = ["gh", "pr", "view", str(pr_number), "--json",
               "state,mergeable,headRefOid,statusCheckRollup,isDraft"]
        if repo:
            cmd += ["--repo", repo]
        rc, out, err = _run(cmd, env=env)
        if rc != 0 or not out.strip():
            return {"state": "unknown", "mergeable": "UNKNOWN", "head_sha": None,
                    "ci_state": "unknown", "failing_checks": [], "draft": None,
                    "error": classify_gh_failure(rc, out, err)}
        data = json.loads(out)
        checks = data.get("statusCheckRollup") or []
        failing, pending = [], False
        failing_ids = {id(c) for c in _failing_rollup_checks(checks)}
        for c in checks:
            name = _check_name(c)
            conclusion = _check_conclusion(c)
            status = (c.get("status") or "").upper()
            if id(c) in failing_ids:
                failing.append(name)
            elif conclusion in _FAILING_CONCLUSIONS:
                continue  # a cancelled twin of a passing run
            elif not conclusion and status in {"IN_PROGRESS", "QUEUED", "PENDING"}:
                pending = True
            elif conclusion == "PENDING":
                pending = True
        if failing:
            ci_state = "failing"
        elif pending:
            ci_state = "pending"
        elif checks:
            ci_state = "passing"
        else:
            ci_state = "unknown"
        return {
            "state": data.get("state", "unknown"),
            "mergeable": data.get("mergeable", "UNKNOWN"),
            "head_sha": data.get("headRefOid"),
            "ci_state": ci_state,
            "failing_checks": failing,
            "failing_run_ids": _run_ids(_failing_rollup_checks(checks)),
            "draft": bool(data.get("isDraft", False)),
        }

    def pr_head(self, pr_number: int, repo: str | None = None,
                env: dict | None = None) -> dict:
        repo = repo or (self.repos[0] if self.repos else None)
        cmd = ["gh", "pr", "view", str(pr_number), "--json",
               "headRefOid,headRefName,isCrossRepository,state,title,author,"
               "isDraft,baseRefName,additions,deletions,changedFiles"]
        if repo:
            cmd += ["--repo", repo]
        rc, out, err = _run(cmd, env=env)
        if rc != 0 or not out.strip():
            return {"head_sha": None, "head_ref": None, "is_fork": False, "state": "unknown",
                    "title": None, "error": classify_gh_failure(rc, out, err), "detail": err.strip()}
        data = json.loads(out)
        return {"head_sha": data.get("headRefOid"), "head_ref": data.get("headRefName"),
                "is_fork": bool(data.get("isCrossRepository")),
                "state": data.get("state", "unknown"), "title": data.get("title"),
                "author": (data.get("author") or {}).get("login"),
                "draft": data.get("isDraft"), "base_ref": data.get("baseRefName"),
                "additions": data.get("additions"), "deletions": data.get("deletions"),
                "changed_files": data.get("changedFiles")}

    def review_feedback(self, pr_number: int, repo: str | None = None,
                        env: dict | None = None) -> list[dict]:
        repo = repo or (self.repos[0] if self.repos else None)
        cmd = ["gh", "pr", "view", str(pr_number), "--json", "reviews"]
        if repo:
            cmd += ["--repo", repo]
        rc, out, _ = _run(cmd, env=env)
        if rc != 0 or not out.strip():
            return []
        reviews = json.loads(out).get("reviews") or []
        result = []
        for r in reviews:
            rid = r.get("id")
            if not rid:
                continue
            result.append({
                "id": str(rid),
                "state": r.get("state"),
                "body": r.get("body", ""),
                "author": (r.get("author") or {}).get("login"),
            })
        result.extend(self._inline_review_comments(pr_number, repo, env))
        result.extend(self._issue_comments(pr_number, repo, env))
        return result

    def _issue_comments(self, pr_number: int, repo: str | None,
                        env: dict | None) -> list[dict]:
        """T-147: Conversation-tab PR comments (`gh api .../issues/<n>/comments`),
        which neither `gh pr view --json reviews` nor `pulls/<n>/comments`
        returns. Each gets state `ISSUE_COMMENT` and an `issue-<id>` id (own
        prefix: numeric ids must not collide with `inline-<id>`). Empty-body
        and failed/garbled fetches yield none."""
        slug = repo or "{owner}/{repo}"
        rc, out, _ = _run(["gh", "api", "--paginate", f"repos/{slug}/issues/{pr_number}/comments"],
                          env=env)
        if rc != 0 or not out.strip():
            return []
        try:
            comments = json.loads(out)
        except ValueError:
            return []
        result = []
        for c in comments if isinstance(comments, list) else []:
            cid = c.get("id")
            if not cid or not (c.get("body") or "").strip():
                continue
            result.append({
                "id": f"issue-{cid}",
                "state": "ISSUE_COMMENT",
                "body": c["body"],
                "author": (c.get("user") or {}).get("login"),
            })
        return result

    def _inline_review_comments(self, pr_number: int, repo: str | None,
                                env: dict | None) -> list[dict]:
        """T-117: inline review-thread comments (`gh api .../pulls/<n>/comments`),
        which `gh pr view --json reviews` never returns. Each gets state
        `INLINE_COMMENT` and an `inline-<id>` id (numeric ids must not collide
        with the review node ids). A failed/garbled fetch yields none."""
        slug = repo or "{owner}/{repo}"
        rc, out, _ = _run(["gh", "api", "--paginate", f"repos/{slug}/pulls/{pr_number}/comments"],
                          env=env)
        if rc != 0 or not out.strip():
            return []
        try:
            comments = json.loads(out)
        except ValueError:
            return []
        result = []
        for c in comments if isinstance(comments, list) else []:
            cid = c.get("id")
            if not cid or not (c.get("body") or "").strip():
                continue
            result.append({
                "id": f"inline-{cid}",
                "state": "INLINE_COMMENT",
                "body": c["body"],
                "author": (c.get("user") or {}).get("login"),
                "path": c.get("path"),
                "line": c.get("line") or c.get("original_line"),
            })
        return result

    def pr_ready(self, pr_number: int, repo: str | None = None,
                env: dict | None = None) -> dict:
        repo = repo or (self.repos[0] if self.repos else None)
        cmd = ["gh", "pr", "ready", str(pr_number)]
        if repo:
            cmd += ["--repo", repo]
        rc, out, err = _run(cmd, env=env)
        if rc != 0:
            return {"ok": False, "error": classify_gh_failure(rc, out, err)}
        return {"ok": True}

    def set_base(self, pr_number: int, base: str, repo: str | None = None,
                 env: dict | None = None) -> dict:
        repo = repo or (self.repos[0] if self.repos else None)
        cmd = ["gh", "pr", "edit", str(pr_number), "--base", base]
        if repo:
            cmd += ["--repo", repo]
        rc, out, err = _run(cmd, env=env)
        if rc != 0:
            return {"ok": False, "error": classify_gh_failure(rc, out, err)}
        return {"ok": True}

    def rerun_failed(self, pr_number: int, head_sha: str, repo: str | None = None,
                     env: dict | None = None) -> dict:
        repo = repo or (self.repos[0] if self.repos else None)
        cmd = ["gh", "pr", "view", str(pr_number), "--json", "headRefOid,statusCheckRollup"]
        if repo:
            cmd += ["--repo", repo]
        rc, out, _ = _run(cmd, env=env)
        if rc != 0 or not out.strip():
            return {"ok": False}
        try:
            data = json.loads(out)
        except ValueError:
            return {"ok": False}
        if data.get("headRefOid") != head_sha:
            # The PR advanced since the poll that triggered this call -- a
            # rerun against the wrong head would waste a request and record a
            # CiRerunRequested for a SHA nothing actually reran.
            return {"ok": False}
        run_ids: list[str] = []
        for c in _failing_rollup_checks(data.get("statusCheckRollup") or []):
            m = _RUN_ID_RE.search(c.get("detailsUrl") or "")
            if m and m.group(1) not in run_ids:
                run_ids.append(m.group(1))
        if not run_ids:
            return {"ok": False}
        ok = False
        for run_id in run_ids:
            rcmd = ["gh", "run", "rerun", run_id, "--failed"]
            if repo:
                rcmd += ["--repo", repo]
            rrc, _, _ = _run(rcmd, env=env)
            ok = ok or rrc == 0
        if not ok:
            return {"ok": False}
        return {"ok": True, "run_ids": run_ids}

    def failed_log_tail(self, run_id: str, max_bytes: int = 2048, repo: str | None = None,
                        env: dict | None = None) -> str:
        repo = repo or (self.repos[0] if self.repos else None)
        cmd = ["gh", "run", "view", str(run_id), "--log-failed"]
        if repo:
            cmd += ["--repo", repo]
        rc, out, _ = _run(cmd, env=env)
        if rc != 0 or not out:
            return ""
        data = out.encode("utf-8", errors="replace")
        return data[-max_bytes:].decode("utf-8", errors="replace")

    def branch_ci(self, branch: str, repo: str | None = None,
                  env: dict | None = None) -> dict:
        unknown = {"state": "unknown", "head_sha": None, "run_id": None, "url": None}
        repo = repo or (self.repos[0] if self.repos else None)
        cmd = ["gh", "run", "list", "--branch", branch, "--limit", "20", "--json",
               "databaseId,headSha,status,conclusion,url,event"]
        if repo:
            cmd += ["--repo", repo]
        rc, out, _ = _run(cmd, env=env)
        if rc != 0 or not out.strip():
            return unknown
        try:
            runs = json.loads(out)
        except ValueError:
            return unknown
        if not isinstance(runs, list):
            return unknown
        for run in runs:  # newest first
            if not isinstance(run, dict) or (run.get("status") or "").lower() != "completed":
                continue
            conclusion = (run.get("conclusion") or "").lower()
            state = {"success": "passing", "failure": "failing",
                     "timed_out": "failing"}.get(conclusion, "unknown")
            return {"state": state, "head_sha": run.get("headSha"),
                    "run_id": str(run["databaseId"]) if run.get("databaseId") else None,
                    "url": run.get("url")}
        return unknown

    def reply_to_review_comment(self, pr_number: int, comment_id: str, body: str,
                                repo: str | None = None, env: dict | None = None) -> dict:
        """T-128: thread a reply under an inline review comment -- the ``gh api``
        POST GitHub itself calls a "reply", the only way to land in the SAME
        thread rather than opening a new top-level one (`gh pr comment` cannot
        target a thread at all). ``-f body=<...>`` is what tells ``gh api`` to
        POST rather than its default GET (see ``_inline_review_comments``'s own
        ``{owner}/{repo}`` fallback -- same shim, for when no repo is
        configured/resolved)."""
        slug = repo or (self.repos[0] if self.repos else None) or "{owner}/{repo}"
        rc, out, err = _run(
            ["gh", "api", f"repos/{slug}/pulls/{pr_number}/comments/{comment_id}/replies",
             "-f", f"body={body}"], env=env)
        if rc != 0:
            return {"ok": False, "error": classify_gh_failure(rc, out, err)}
        try:
            posted = json.loads(out).get("id")
        except (ValueError, AttributeError):
            posted = None
        return {"ok": True, **({"id": f"inline-{posted}"} if posted else {})}

    def comment_pr(self, pr_number: int, body: str, repo: str | None = None,
                   env: dict | None = None) -> dict:
        """T-128: one plain, top-level PR comment -- the fallback for a
        review-body (non-inline) id, which has no threaded-reply endpoint."""
        repo = repo or (self.repos[0] if self.repos else None)
        cmd = ["gh", "pr", "comment", str(pr_number), "--body", body]
        if repo:
            cmd += ["--repo", repo]
        rc, out, err = _run(cmd, env=env)
        if rc != 0:
            return {"ok": False, "error": classify_gh_failure(rc, out, err)}
        # `gh pr comment` prints the new comment's URL (`...#issuecomment-<id>`).
        m = re.search(r"#issuecomment-(\d+)", out)
        return {"ok": True, **({"id": f"issue-{m.group(1)}"} if m else {})}


    def pending_review(self, pr_number: int, repo: str | None = None,
                       env: dict | None = None) -> dict:
        """T-253: GitHub lists a PENDING review only to its author, so any PENDING row is ours."""
        slug = repo or (self.repos[0] if self.repos else None) or "{owner}/{repo}"
        rc, out, err = _run(["gh", "api", "--paginate", f"repos/{slug}/pulls/{pr_number}/reviews"],
                            env=env)
        if rc != 0:
            return {"ok": False, "error": classify_gh_failure(rc, out, err), "detail": err.strip()}
        try:
            rows = _json_rows(out)
        except ValueError:
            return {"ok": False, "error": "unknown"}
        for r in rows:
            if isinstance(r, dict) and r.get("state") == "PENDING":
                return {"ok": True, "review_id": str(r.get("id"))}
        return {"ok": True, "review_id": None}

    def pr_diff_lines(self, pr_number: int, repo: str | None = None,
                      env: dict | None = None) -> dict:
        slug = repo or (self.repos[0] if self.repos else None) or "{owner}/{repo}"
        rc, out, err = _run(["gh", "api", "--paginate", f"repos/{slug}/pulls/{pr_number}/files"],
                            env=env)
        if rc != 0:
            return {"ok": False, "error": classify_gh_failure(rc, out, err), "detail": err.strip()}
        try:
            rows = _json_rows(out)
        except ValueError:
            return {"ok": False, "error": "unknown"}
        return {"ok": True, "lines": {r["filename"]: patch_new_lines(r.get("patch") or "")
                                      for r in rows if isinstance(r, dict) and r.get("filename")}}

    def create_pending_review(self, pr_number: int, head_sha: str, body: str,
                              comments: list[dict], repo: str | None = None,
                              env: dict | None = None) -> dict:
        """T-253: POST a review with no ``event``, which GitHub keeps PENDING. The JSON goes
        through a temp file (`--input`) so the comment text reaches GitHub byte for byte."""
        slug = repo or (self.repos[0] if self.repos else None) or "{owner}/{repo}"
        payload = {"commit_id": head_sha,
                   "comments": [{"path": c["path"], "line": c["line"], "side": "RIGHT",
                                 "body": c["body"]} for c in comments]}
        if body:
            payload["body"] = body
        with tempfile.NamedTemporaryFile("w", suffix=".json", encoding="utf-8") as fh:
            json.dump(payload, fh)
            fh.flush()
            rc, out, err = _run(["gh", "api", f"repos/{slug}/pulls/{pr_number}/reviews",
                                 "--input", fh.name], env=env)
        if rc != 0:
            return {"ok": False, "error": classify_gh_failure(rc, out, err), "detail": err.strip()}
        try:
            data = json.loads(out)
        except ValueError:
            return {"ok": False, "error": "unknown"}
        if data.get("state") != "PENDING" or not data.get("id"):
            return {"ok": False, "error": "unknown", "detail": f"unexpected state {data.get('state')!r}"}
        return {"ok": True, "id": str(data["id"])}

    def review_state(self, pr_number: int, review_id: str, repo: str | None = None,
                     env: dict | None = None) -> dict:
        slug = repo or (self.repos[0] if self.repos else None) or "{owner}/{repo}"
        rc, out, err = _run(["gh", "api", f"repos/{slug}/pulls/{pr_number}/reviews/{review_id}"],
                            env=env)
        if rc != 0:
            if "404" in err or "not found" in err.lower():
                return {"ok": True, "state": "DELETED"}  # a pending review the human discarded
            return {"ok": False, "error": classify_gh_failure(rc, out, err)}
        try:
            return {"ok": True, "state": json.loads(out).get("state") or "unknown"}
        except ValueError:
            return {"ok": False, "error": "unknown"}


class CommandFetcher:
    """Runs an arbitrary import command (e.g. the old helsinki.sh) that is expected
    to enqueue create-requests via `maestro create`. Fully project-defined."""

    def __init__(self, settings: dict):
        self.cmd = settings.get("cmd", "")

    def fetch(self) -> int:
        if not self.cmd:
            return 0
        rc, out, _ = _run(["bash", "-lc", os.path.expanduser(self.cmd)], timeout=600)
        # The command reports the count it enqueued on its last stdout line.
        try:
            return int(out.strip().splitlines()[-1])
        except (ValueError, IndexError):
            return 0
