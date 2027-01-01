"""Job manager: isolated git worktrees + one background worker at a time.

Jobs are persisted to <root>/.delegate/jobs.json so a server restart does not
lose them. Worktrees live at <root>/.delegate/jobs/<id> on branch
delegate/<id>. The worker runs as a background subprocess (default: opencode
headless; tests inject a fake command). When the worker exits, the job is
finalised as passed/failed/timeout; cancel_task can interrupt queued or
running jobs.

States: queued -> running -> passed | failed | cancelled | timeout.
"""

from __future__ import annotations

import json
import os
import shlex
import signal
import subprocess
import threading
import time
import uuid
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Callable

from . import state
from .security import PathSecurityError, resolve_safe_path

QUEUED = "queued"
RUNNING = "running"
PASSED = "passed"
FAILED = "failed"
CANCELLED = "cancelled"
TIMEOUT = "timeout"
TERMINAL_STATES = frozenset({PASSED, FAILED, CANCELLED, TIMEOUT})

STATUS_LOG_TAIL = 40

# task_diff returns at most this many chars of diff; larger diffs are replaced
# by `git diff --stat` plus the first DIFF_MAX_CHARS chars and a note.
DIFF_MAX_CHARS = 20000

# Permission rules written into every worktree before opencode starts.
# --auto approves anything not explicitly denied, so we need explicit denies
# to keep the worker from reading ~/.ssh, editing its own permission config,
# or accessing the filesystem outside the worktree.
#
# These rules constrain opencode's OWN tools (read/edit/shell). They are a
# seatbelt, not a wall: shell denies are trivially beaten by `python -c
# "open(...)"`, a path that walks back out of the worktree, or a symlink, and
# they do NOT sandbox subprocesses the agent launches. Acceptance therefore
# runs with the MCP server process user's full filesystem authority.
# (See _run_acceptance: it runs in the worktree as the server user, with an
# allowlisted env but no sandbox.)
WORKER_PERMISSIONS: dict = {
    "$schema": "https://opencode.ai/config.json",
    "permissions": [
        # Never let the worker alter its own permission config (self-modification)
        { "action": "edit", "resource": "opencode.json", "effect": "deny" },
        { "action": "edit", "resource": "opencode.jsonc", "effect": "deny" },
        { "action": "shell", "resource": "* opencode.json*", "effect": "deny" },
        # Block all filesystem access outside the active worktree
        { "action": "external_directory", "resource": "*", "effect": "deny" },
        # Block shell access to sensitive home/system paths
        { "action": "shell", "resource": "* ~/.ssh/*", "effect": "deny" },
        { "action": "shell", "resource": "* ~/.config/*", "effect": "deny" },
        { "action": "shell", "resource": "* ~/.env*", "effect": "deny" },
        { "action": "shell", "resource": "* /root/*", "effect": "deny" },
        { "action": "shell", "resource": "* /etc/shadow*", "effect": "deny" },
        { "action": "shell", "resource": "* /etc/passwd", "effect": "deny" },
        { "action": "shell", "resource": "* sudo *", "effect": "deny" },
        { "action": "shell", "resource": "* su *", "effect": "deny" },
        # Block direct read/edit of sensitive files via opencode tools
        { "action": "read", "resource": "~/.ssh/*", "effect": "deny" },
        { "action": "read", "resource": "~/.env*", "effect": "deny" },
        { "action": "edit", "resource": "~/.ssh/*", "effect": "deny" },
        { "action": "edit", "resource": "~/.env*", "effect": "deny" },
    ],
}

# Infrastructure files written into the worktree by delegate-mcp (not by the
# worker). They are excluded from the job's commit and diff so they never get
# merged into the main project.
EXCLUDED_FROM_COMMIT = frozenset({"opencode.json", "opencode.jsonc"})

# Every child process (worker, git, acceptance) gets exactly these env vars,
# plus names from config's "worker_env_passthrough".
CHILD_ENV_BASE: tuple[str, ...] = ("PATH", "LANG", "LC_ALL", "TERM", "HOME")


def _is_excluded(path: str) -> bool:
    if path in EXCLUDED_FROM_COMMIT:
        return True
    parts = Path(path).parts
    return "__pycache__" in parts or ".pytest_cache" in parts


class JobError(ValueError):
    """Raised for invalid job requests (unknown id, bad state, not a repo...)."""


@dataclass
class Job:
    id: str
    goal: str
    files: list[str]
    do_not_touch: list[str]
    acceptance: str
    model: str
    state: str = QUEUED
    created_at: float = field(default_factory=time.time)
    started_at: float | None = None
    finished_at: float | None = None
    base_sha: str = ""
    # Tip of the job branch, read immediately after the passing commit in
    # _commit_changes (never re-resolved later). merge_task refuses to merge
    # unless the branch still points at exactly this commit, and merges this
    # sha rather than the (mutable) branch name; task_diff diffs base..head.
    head_sha: str = ""
    branch: str = ""
    worktree: str = ""  # relative to project root
    log_file: str = ""  # relative to project root
    error: str | None = None
    acceptance_result: str | None = None
    exit_code: int | None = None
    discarded: bool = False


def build_opencode_prompt(job: Job) -> str:
    """Build the worker prompt from the task spec (goal, files, do_not_touch,
    acceptance) plus the minimal-changes rule."""
    files_block = (
        "\n".join(f"- {f}" for f in job.files) if job.files else "- (none specified)"
    )
    forbidden_block = (
        "\n".join(f"- {f}" for f in job.do_not_touch)
        if job.do_not_touch
        else "- (none specified)"
    )
    return (
        "You are an autonomous coding worker running inside a git worktree of a project.\n"
        "\n"
        "GOAL:\n"
        f"{job.goal}\n"
        "\n"
        "FILES TO FOCUS ON:\n"
        f"{files_block}\n"
        "\n"
        "FILES YOU MUST NOT TOUCH (never modify, delete or create files under these paths):\n"
        f"{forbidden_block}\n"
        "\n"
        "ACCEPTANCE COMMAND (run inside this worktree; the task is done when it passes):\n"
        f"{job.acceptance}\n"
        "\n"
        "Rules:\n"
        "- Make minimal changes; stop once acceptance passes.\n"
        "- Never touch the FILES YOU MUST NOT TOUCH listed above.\n"
        "- Work only inside this worktree.\n"
    )


class JobManager:
    """Owns the job queue, the single worker slot, worktrees and persistence."""

    def __init__(
        self,
        root: Path,
        *,
        worker_model: str,
        task_timeout_s: int = 900,
        allowed_acceptance_prefixes: tuple[str, ...] = (),
        worker_env_passthrough: tuple[str, ...] = (),
        worker_cmd: Callable[[Job], list[str]] | None = None,
        autostart: bool = True,
        opencode_bin: str = "opencode",
    ) -> None:
        self.root = root.resolve()
        self.worker_model = worker_model
        self.task_timeout_s = task_timeout_s
        self.allowed_acceptance_prefixes = allowed_acceptance_prefixes
        self.worker_env_passthrough = worker_env_passthrough
        self.opencode_bin = opencode_bin
        self._worker_cmd = worker_cmd
        self.jobs_dir = self.root / ".delegate" / "jobs"
        self.logs_dir = self.root / ".delegate" / "logs"
        self.state_path = self.root / ".delegate" / "jobs.json"
        self._lock = threading.RLock()
        self._cond = threading.Condition(self._lock)
        self._jobs: dict[str, Job] = {}
        self._procs: dict[str, subprocess.Popen] = {}
        self._thread: threading.Thread | None = None
        self._load()
        self._ensure_delegate_excluded()
        if autostart:
            self.start()

    # ------------------------------------------------------------------ setup

    def start(self) -> None:
        if self._thread is not None and self._thread.is_alive():
            return
        self._thread = threading.Thread(target=self._loop, name="delegate-jobs", daemon=True)
        self._thread.start()

    def _ensure_delegate_excluded(self) -> None:
        """Add .delegate/ to .git/info/exclude so the main working tree stays
        clean (merge_task requires a clean tree). Local-only, never touches
        tracked files."""
        exclude = self.root / ".git" / "info" / "exclude"
        if not exclude.parent.is_dir():
            return  # not a git repo (or bare); start_task will report it
        try:
            current = exclude.read_text(encoding="utf-8") if exclude.exists() else ""
        except OSError:
            return
        if any(line.strip() == ".delegate/" for line in current.splitlines()):
            return
        separator = "" if current.endswith("\n") or not current else "\n"
        try:
            exclude.write_text(f"{current}{separator}.delegate/\n", encoding="utf-8")
        except OSError:
            pass

    # ------------------------------------------------------------- persistence

    def _save(self) -> None:
        data = {"version": 1, "jobs": {jid: asdict(job) for jid, job in self._jobs.items()}}
        self.state_path.parent.mkdir(parents=True, exist_ok=True)
        tmp = self.state_path.with_name(self.state_path.name + ".tmp")
        tmp.write_text(json.dumps(data, indent=2), encoding="utf-8")
        os.replace(tmp, self.state_path)

    def _load(self) -> None:
        if not self.state_path.exists():
            return
        try:
            data = json.loads(self.state_path.read_text(encoding="utf-8"))
            raw_jobs = data.get("jobs", {})
        except (OSError, json.JSONDecodeError):
            return
        changed = False
        for jid, raw in raw_jobs.items():
            try:
                job = Job(**raw)
            except TypeError:
                continue
            if job.state == RUNNING:
                # The server died while this job was running; the worker
                # process is gone. Do not silently re-run it.
                job.state = FAILED
                job.error = "server restarted while job was running"
                job.finished_at = time.time()
                changed = True
            elif job.state in (QUEUED, RUNNING) and not (
                self.root / job.worktree
            ).is_dir():
                job.state = FAILED
                job.error = "worktree is missing"
                job.finished_at = time.time()
                changed = True
            self._jobs[job.id] = job
        if changed:
            self._save()

    # ------------------------------------------------------------------ logging

    def _log(self, job: Job, message: str) -> None:
        if not job.log_file:
            return
        path = self.root / job.log_file
        try:
            path.parent.mkdir(parents=True, exist_ok=True)
            with path.open("a", encoding="utf-8") as fh:
                fh.write(f"[delegate] {message}\n")
        except OSError:
            pass

    def _log_tail(self, job: Job) -> list[str]:
        if not job.log_file:
            return []
        path = self.root / job.log_file
        try:
            with path.open("rb") as fh:
                fh.seek(0, os.SEEK_END)
                size = fh.tell()
                fh.seek(max(0, size - 64 * 1024))
                chunk = fh.read().decode("utf-8", errors="replace")
        except OSError:
            return []
        lines = chunk.splitlines()
        if size > 64 * 1024 and lines:
            lines = lines[1:]  # first line may be a partial read
        return lines[-STATUS_LOG_TAIL:]

    # ------------------------------------------------------------------- tools

    def start_task(
        self,
        goal: str,
        files: list[str],
        do_not_touch: list[str],
        acceptance: str,
        model: str | None = None,
    ) -> str:
        """Create the worktree + job record and enqueue it. Returns job_id."""
        if not isinstance(goal, str) or not goal.strip():
            raise JobError("goal must be a non-empty string")
        for name, value in (("files", files), ("do_not_touch", do_not_touch)):
            if not isinstance(value, list) or not all(
                isinstance(v, str) and v.strip() for v in value
            ):
                raise JobError(f"{name} must be a list of non-empty strings")
        if not isinstance(acceptance, str) or not acceptance.strip():
            raise JobError("acceptance must be a non-empty string")
        job_model = model or self.worker_model
        if not isinstance(job_model, str) or not job_model.strip():
            raise JobError("model must be a non-empty string")

        rev = self._git("rev-parse", "HEAD")
        if rev.returncode != 0:
            raise JobError(
                "project_root must be a git repository with at least one commit: "
                + (rev.stderr.strip() or "git rev-parse HEAD failed")
            )
        base_sha = rev.stdout.strip()
        job_id = uuid.uuid4().hex[:12]
        branch = f"delegate/{job_id}"
        worktree_rel = str(Path(".delegate") / "jobs" / job_id)
        worktree = self.root / worktree_rel

        add = self._git("worktree", "add", "-b", branch, str(worktree), base_sha)
        if add.returncode != 0:
            raise JobError(f"git worktree add failed: {add.stderr.strip()}")

        job = Job(
            id=job_id,
            goal=goal.strip(),
            files=[f.strip() for f in files],
            do_not_touch=[f.strip() for f in do_not_touch],
            acceptance=acceptance.strip(),
            model=job_model.strip(),
            base_sha=base_sha,
            branch=branch,
            worktree=worktree_rel,
            log_file=str(Path(".delegate") / "logs" / f"{job_id}.log"),
        )
        with self._cond:
            self._jobs[job_id] = job
            self._save()
            self._log(job, f"created; branch {branch} base {base_sha[:12]}")
            self._cond.notify()
        return job_id

    def task_status(self, job_id: str) -> dict:
        job = self._get(job_id)
        with self._lock:
            state = job.state
            created, started, finished = job.created_at, job.started_at, job.finished_at
            acceptance_result = job.acceptance_result
            error = job.error
            goal = job.goal
        now = time.time()
        if state == RUNNING and started is not None:
            elapsed = now - started
        elif state == QUEUED or started is None:
            elapsed = now - created
        else:
            elapsed = (finished or now) - (started or created)
        return {
            "job_id": job.id,
            "state": state,
            "elapsed_s": round(elapsed, 1),
            "log_tail": self._log_tail(job),
            "acceptance_result": acceptance_result,
            "error": error,
            "goal": goal,
        }

    def task_diff(self, job_id: str, path: str | None = None) -> str:
        """Git diff of the job branch vs its base commit (see task_diff tool).

        First line is always "head: <sha>" (the commit that passed, empty
        until the job passes). Once head_sha is set the diff is
        ``base_sha..head_sha`` -- the exact commit that will be merged -- so
        later edits in the worktree cannot change what the reviewer sees.
        Before that (queued/running) the live working tree is shown.

        ``path`` narrows the diff to one project path and is validated like
        every other tool path. Diffs longer than DIFF_MAX_CHARS are replaced
        by `git diff --stat` + the first DIFF_MAX_CHARS chars + a truncation
        note.
        """
        job = self._get(job_id)
        if job.discarded:
            raise JobError(f"job {job_id} was discarded; its worktree is gone")
        worktree = self.root / job.worktree
        if not worktree.is_dir():
            raise JobError(f"worktree for job {job_id} is missing")

        rel: str | None = None
        if path is not None:
            wt = worktree.resolve()
            try:
                rel = str(resolve_safe_path(wt, path).relative_to(wt))
            except PathSecurityError as exc:
                raise JobError(f"invalid path: {exc}") from None

        scope = ["--", rel] if rel is not None else []
        # head_sha set -> diff the recorded commit pair (stable review);
        # otherwise -> diff base against the live working tree (progress).
        right = [job.head_sha] if job.head_sha else []
        res = self._git("diff", job.base_sha, *right, *scope, cwd=worktree)
        if res.returncode != 0:
            raise JobError(f"git diff failed: {res.stderr.strip()}")

        head_line = f"head: {job.head_sha}" if job.head_sha else "head: (not set)"
        diff = res.stdout or "(no changes)"
        if len(diff) <= DIFF_MAX_CHARS:
            return f"{head_line}\n{diff}"

        stat = self._git(
            "diff", "--stat", job.base_sha, *right, *scope, cwd=worktree
        )
        stat_text = stat.stdout.strip() if stat.returncode == 0 else "(stat unavailable)"
        if not stat_text:
            stat_text = "(stat unavailable)"
        return (
            f"{head_line}\n{stat_text}\n{diff[:DIFF_MAX_CHARS]}\n"
            f"... [truncated: diff is {len(diff)} chars, showing the first "
            f"{DIFF_MAX_CHARS}. Pass path= to narrow the diff.]"
        )

    def merge_task(self, job_id: str) -> str:
        """Merge a passed job's branch into the main project (see tool doc)."""
        job = self._get(job_id)
        if job.discarded:
            raise JobError(f"job {job_id} was discarded; its branch is gone")
        if job.state != PASSED:
            raise JobError(f"job must be passed before merge (currently {job.state})")

        if not job.head_sha:
            raise JobError(
                f"job {job_id} has no recorded head_sha (the branch head could "
                "not be resolved when it passed); refusing to merge"
            )
        tip = self._git("rev-parse", "--verify", f"refs/heads/{job.branch}")
        if tip.returncode != 0:
            raise JobError(
                f"could not resolve branch {job.branch}: "
                + (tip.stderr.strip() or "git rev-parse failed")
            )
        tip_sha = tip.stdout.strip()
        if tip_sha != job.head_sha:
            raise JobError(
                f"branch tip {tip_sha[:12]} does not match recorded head "
                f"{job.head_sha[:12]} (branch {job.branch} changed after the job "
                "passed); refusing to merge"
            )

        status = self._git("status", "--porcelain")
        if status.returncode != 0:
            raise JobError(f"git status failed: {status.stderr.strip()}")
        if status.stdout.strip():
            raise JobError(
                "main working tree is not clean; commit or stash local changes first"
            )

        message = f"Merge {job.branch}: {job.goal[:60]}"
        # Merge the exact commit that passed, not the (mutable) branch name.
        res = self._git("merge", "--no-ff", job.head_sha, "-m", message)
        if res.returncode != 0:
            detail = (res.stderr or res.stdout).strip()
            self._git("merge", "--abort")  # best effort: never leave a half-merged tree
            raise JobError(f"git merge failed: {detail}")
        return f"merged {job.branch} into the current branch"

    def discard_task(self, job_id: str) -> str:
        """Remove a finished job's worktree and branch (see tool doc)."""
        job = self._get(job_id)
        if job.state in (QUEUED, RUNNING):
            raise JobError(f"job is {job.state}; cancel_task it before discarding")
        if job.discarded:
            raise JobError(f"job {job_id} was already discarded")

        worktree = self.root / job.worktree
        if worktree.is_dir():
            res = self._git("worktree", "remove", "--force", str(worktree))
            if res.returncode != 0:
                raise JobError(f"git worktree remove failed: {(res.stderr or res.stdout).strip()}")

        branch = self._git("branch", "-D", job.branch)
        if branch.returncode != 0:
            combined = (branch.stderr + branch.stdout).lower()
            if "not found" not in combined and "not a valid" not in combined:
                raise JobError(f"could not delete branch {job.branch}: {(branch.stderr or branch.stdout).strip()}")

        job.discarded = True
        self._save()
        self._log(job, "discarded: worktree and branch removed")
        return f"job {job_id} discarded (worktree and branch removed)"

    def cancel_task(self, job_id: str) -> str:
        with self._cond:
            job = self._get(job_id)
            if job.state in TERMINAL_STATES:
                raise JobError(f"job is already {job.state}")
            if job.state == QUEUED:
                job.state = CANCELLED
                job.finished_at = time.time()
                self._save()
                self._log(job, "state -> cancelled (was queued)")
                self._cond.notify_all()
                return f"job {job_id} cancelled (was queued)"
            # Running: flag it; the runner loop kills the process.
            job.state = CANCELLED
            job.finished_at = time.time()
            self._save()
            self._log(job, "state -> cancelled (terminating worker)")
            proc = self._procs.get(job_id)
        if proc is not None:
            self._terminate(proc)
        return f"job {job_id} cancellation requested"

    # -------------------------------------------------------------- internals

    def _get(self, job_id: str) -> Job:
        if not isinstance(job_id, str) or job_id not in self._jobs:
            raise JobError(f"unknown job_id: {job_id!r}")
        return self._jobs[job_id]

    def _git(self, *args: str, cwd: Path | None = None) -> subprocess.CompletedProcess:
        try:
            return subprocess.run(
                # Never run repository hooks: the project's .git/hooks could
                # contain arbitrary code written by an earlier worker/job, and
                # a hook failure would also block committing a passing job.
                ["git", "-c", "core.hooksPath=/dev/null", *args],
                cwd=str(cwd or self.root),
                capture_output=True,
                text=True,
                timeout=60,
                env=self._child_env(),
            )
        except FileNotFoundError:
            raise JobError("git executable not found") from None
        except subprocess.TimeoutExpired:
            raise JobError(f"git {' '.join(args)} timed out") from None

    def _child_env(self) -> dict[str, str]:
        """Environment for worker, git, and acceptance child processes.

        Built as an ALLOWLIST from scratch, never a denylist: PATH, LANG,
        LC_ALL, TERM, HOME, plus names listed in config's
        ``worker_env_passthrough``. Anything else in the server's environment
        (tokens, cloud credentials, MCP_SECRET, ...) is dropped even if it
        would be useful to the child. MCP_SECRET can never be re-added, even
        if misconfigured.

        This reduces accidental credential leakage only. It is NOT a sandbox:
        acceptance runs worker-written code (conftest.py counts) as the MCP
        server process user, with that user's full filesystem and network
        authority.
        """
        allowed = set(CHILD_ENV_BASE) | set(self.worker_env_passthrough)
        allowed.discard("MCP_SECRET")
        return {k: os.environ[k] for k in allowed if k in os.environ}

    @staticmethod
    def _terminate(proc: subprocess.Popen) -> None:
        if proc.poll() is not None:
            return
        try:
            os.killpg(proc.pid, signal.SIGTERM)
        except (ProcessLookupError, PermissionError, OSError):
            try:
                proc.terminate()
            except OSError:
                return
        try:
            proc.wait(timeout=5)
        except subprocess.TimeoutExpired:
            try:
                os.killpg(proc.pid, signal.SIGKILL)
            except (ProcessLookupError, PermissionError, OSError):
                try:
                    proc.kill()
                except OSError:
                    pass

    def _default_worker_cmd(self, job: Job) -> list[str]:
        # Flags verified against `opencode run --help`:
        #   --model provider/model  worker model
        #   --auto                  auto-approve permissions
        #   --standalone            private server, no shared background service
        #   <message...>            the prompt (positional)
        # Working directory is the subprocess cwd (there is no cwd flag).
        return [
            self.opencode_bin,
            "run",
            "--standalone",
            "--auto",
            "--model",
            job.model,
            build_opencode_prompt(job),
        ]

    # ------------------------------------------------------- enforcement (m4)

    def _changed_files(self, worktree: Path, base_sha: str) -> set[str]:
        """Files the worker changed vs the job's base commit.

        Uses `git diff --name-only <base>` (committed + staged + unstaged) plus
        untracked files, so a violation cannot hide in a commit or in a newly
        created file. Infrastructure files written by delegate-mcp (opencode.json,
        __pycache__, etc.) are excluded.
        """
        changed: set[str] = set()
        for args in (("diff", "--name-only", base_sha), ("ls-files", "--others", "--exclude-standard")):
            res = self._git(*args, cwd=worktree)
            if res.returncode != 0:
                raise JobError(f"git {' '.join(args)} failed: {res.stderr.strip()}")
            for line in res.stdout.splitlines():
                line = line.strip()
                if line and not _is_excluded(line):
                    changed.add(line)
        return changed

    @staticmethod
    def _violations(changed: set[str], do_not_touch: list[str]) -> set[str]:
        out: set[str] = set()
        for path in changed:
            for forbidden in do_not_touch:
                f = forbidden.strip()
                if f.startswith("./"):
                    f = f[2:]
                f = f.rstrip("/")
                if f in ("", ".") or path == f or path.startswith(f + "/"):
                    out.add(path)
                    break
        return out

    def _acceptance_allowed(self, argv: list[str]) -> bool:
        """True if argv starts with one of the configured prefixes, compared
        token by token (shlex), so "pytest" matches `pytest -q` but not
        `pytest-evil` and not `python3 -cfoo` for prefix "python3 -c"."""
        for prefix in self.allowed_acceptance_prefixes:
            try:
                tokens = shlex.split(prefix)
            except ValueError:
                continue  # unusable prefix: never matches
            if not tokens:
                continue  # empty prefix would match everything
            if argv[: len(tokens)] == tokens:
                return True
        return False

    def _run_acceptance(self, job: Job, worktree: Path) -> tuple[str, str, str]:
        """Run the acceptance command in the worktree.

        Runs cwd=worktree as the MCP server process user (same user that runs
        delegate-mcp), with a reduced env (MCP_SECRET and credential sockets
        stripped). It runs WITHOUT a shell (argv only) so the prefix gate
        cannot be bypassed with ";" or "&&".

        TRUST BOUNDARY: the acceptance command runs worker-written code --
        conftest.py and test files are arbitrary Python executed with the
        server user's full filesystem authority. There is no sandbox. In
        production, run the MCP server as a dedicated unprivileged user and/or
        inside a container so a malicious worker cannot read ~/.ssh, etc.

        The prefix gate compares shlex tokens: the configured prefix "pytest"
        matches `pytest -q` but NOT `pytest-evil` (a plain startswith check
        would accept the latter).

        Returns (status, summary, error). status is one of
        passed | failed | not-allowed | timeout | error.
        """
        cmd = job.acceptance.strip()
        try:
            argv = shlex.split(cmd)
        except ValueError as exc:
            return "error", f"invalid: {cmd}", f"acceptance command could not be parsed: {exc}"
        if not argv:
            return "error", "invalid: (empty)", "acceptance command is empty"
        if not self._acceptance_allowed(argv):
            prefixes = ", ".join(self.allowed_acceptance_prefixes) or "(none configured)"
            return (
                "not-allowed",
                f"not allowed: {cmd}",
                f"acceptance command not allowed (must start with one of: {prefixes}): {cmd}",
            )
        try:
            result = subprocess.run(
                argv,
                cwd=str(worktree),
                capture_output=True,
                text=True,
                timeout=self.task_timeout_s,
                env=self._child_env(),
            )
        except subprocess.TimeoutExpired:
            return (
                "timeout",
                f"timed out: {cmd}",
                f"acceptance timed out after {self.task_timeout_s}s: {cmd}",
            )
        except OSError as exc:
            return "error", f"failed: {cmd}", f"acceptance could not be run: {exc}"

        output = (result.stdout or "") + (result.stderr or "")
        for line in output.splitlines()[-15:]:
            self._log(job, f"acceptance| {line}")
        if result.returncode == 0:
            return "passed", f"passed: {cmd}", ""
        return (
            "failed",
            f"failed (exit {result.returncode}): {cmd}",
            f"acceptance failed (exit {result.returncode}): {cmd}\n{output[-2000:]}",
        )

    def _commit_changes(self, job: Job, worktree: Path, changed: set[str]) -> str | None:
        """Commit the worker's changes on the job branch so merge/task_diff
        see them, and pin job.head_sha to the resulting commit.

        The sha is read immediately after `git commit` (or, when there is
        nothing to commit, from the untouched HEAD) so `_finalize` never has
        to re-resolve the branch -- what merge_task later compares against is
        decided here, at commit time.

        Returns an error message, or None on success/nothing to do."""
        if not changed:
            # Nothing to commit: the branch head is still base_sha. Record it
            # anyway so merge_task can run its clean-tree check (and merging a
            # no-op job is a no-op merge).
            job.head_sha = self._rev(worktree, "HEAD")
            if not job.head_sha:
                return "could not resolve HEAD in the job worktree"
            return None
        # Only stage the worker's actual changes, never delegate-mcp
        # infrastructure (opencode.json, __pycache__, etc.).
        add = self._git("add", "--", *sorted(changed), cwd=worktree)
        if add.returncode != 0:
            return f"git add failed: {add.stderr.strip()}"
        commit = self._git(
            "commit", "-m", f"delegate job {job.id}: {job.goal[:60]}", cwd=worktree
        )
        if commit.returncode != 0:
            return f"git commit failed: {(commit.stderr or commit.stdout).strip()}"
        # Read the new HEAD straight away: this is the commit merge_task
        # will merge and task_diff will show.
        head = self._rev(worktree, "HEAD")
        if not head:
            return "git commit succeeded but the new HEAD could not be resolved"
        job.head_sha = head
        return None

    def _rev(self, cwd: Path, rev: str = "HEAD") -> str:
        """`git rev-parse --verify <rev>` in cwd, or "" if it cannot be resolved."""
        res = self._git("rev-parse", "--verify", rev, cwd=cwd)
        return res.stdout.strip() if res.returncode == 0 else ""

    def _post_worker(self, job: Job, *, exit_code: int) -> None:
        """After a successful worker run: enforce do_not_touch, run the
        acceptance command, commit on pass -> PASSED, else FAILED."""
        worktree = self.root / job.worktree
        try:
            changed = self._changed_files(worktree, job.base_sha)
            violations = self._violations(changed, job.do_not_touch)
            if violations:
                self._finalize(
                    job,
                    FAILED,
                    error="do_not_touch violated: " + ", ".join(sorted(violations)),
                    acceptance_result="not run (do_not_touch violated)",
                    exit_code=exit_code,
                )
                return

            self._log(job, f"acceptance: {job.acceptance}")
            status, summary, error = self._run_acceptance(job, worktree)
            if status != "passed":
                self._finalize(job, FAILED, error=error, acceptance_result=summary, exit_code=exit_code)
                return
            if job.state == CANCELLED:  # cancelled while acceptance ran
                return

            commit_error = self._commit_changes(job, worktree, changed)
            if commit_error:
                self._finalize(
                    job, FAILED, error=commit_error, acceptance_result=summary, exit_code=exit_code
                )
                return
            self._finalize(job, PASSED, acceptance_result=summary, exit_code=exit_code)
        except Exception as exc:  # never leave the job stuck in running
            self._finalize(job, FAILED, error=f"post-processing failed: {exc}", exit_code=exit_code)

    def _loop(self) -> None:
        while True:
            with self._cond:
                job = None
                while job is None:
                    queued = [j for j in self._jobs.values() if j.state == QUEUED]
                    if queued:
                        queued.sort(key=lambda j: j.created_at)
                        job = queued[0]
                        job.state = RUNNING
                        job.started_at = time.time()
                        self._save()
                        self._log(job, "state -> running")
                    else:
                        self._cond.wait(timeout=1.0)
            try:
                self._run_job(job)
            except Exception as exc:  # keep the runner alive no matter what
                try:
                    self._finalize(job, FAILED, error=f"internal error: {exc}")
                except Exception:
                    pass

    def _write_worker_permissions(self, worktree: Path) -> None:
        """Write opencode permission denies into the worktree before opencode
        starts. Opencode searches upward from its CWD, so this file (closest
        to the worker's CWD) takes precedence via last-match-wins.

        The worker runs with --auto, so explicit deny rules are the only thing
        that blocks it. These rules constrain opencode's own tools; they do
        not sandbox subprocesses the agent launches.

        FAIL CLOSED: raises OSError if the file cannot be written. The caller
        must fail the job instead of spawning a worker that would run with
        --auto and no denies.
        """
        cfg = worktree / "opencode.json"
        cfg.write_text(json.dumps(WORKER_PERMISSIONS, indent=2), encoding="utf-8")

    def _run_job(self, job: Job) -> None:
        try:
            cmd = (self._worker_cmd or self._default_worker_cmd)(job)
        except Exception as exc:  # prompt/command construction failed
            self._finalize(job, FAILED, error=f"could not build worker command: {exc}")
            return

        log_path = self.root / job.log_file
        log_path.parent.mkdir(parents=True, exist_ok=True)
        worktree = self.root / job.worktree
        try:
            self._write_worker_permissions(worktree)
        except OSError as exc:
            # Fail closed: never spawn --auto without the deny rules.
            self._finalize(
                job,
                FAILED,
                error=(
                    "could not write worker permission config "
                    f"({worktree / 'opencode.json'}): {exc}. "
                    "refusing to run the worker without deny rules"
                ),
            )
            return
        with self._lock:
            if job.state != RUNNING:
                # Cancelled between enqueue and spawn.
                if job.state == CANCELLED and job.finished_at is None:
                    job.finished_at = time.time()
                    self._save()
                return
            self._log(job, f"worker: {cmd[0]} ... (cwd={job.worktree})")
            with log_path.open("a", encoding="utf-8") as log_fh:
                try:
                    proc = subprocess.Popen(
                        cmd,
                        cwd=str(self.root / job.worktree),
                        stdout=log_fh,
                        stderr=subprocess.STDOUT,
                        env=self._child_env(),
                        start_new_session=True,
                    )
                except OSError as exc:
                    self._finalize(job, FAILED, error=f"could not start worker: {exc}")
                    return
                self._procs[job.id] = proc

        deadline = job.started_at + self.task_timeout_s if job.started_at else time.time() + self.task_timeout_s
        rc: int | None = None
        timed_out = False
        while True:
            try:
                rc = proc.wait(timeout=0.25)
                break
            except subprocess.TimeoutExpired:
                with self._lock:
                    current = job.state
                if current == CANCELLED:
                    self._terminate(proc)
                    proc.wait()
                    break
                if time.time() >= deadline:
                    timed_out = True
                    self._terminate(proc)
                    proc.wait()
                    break

        with self._lock:
            self._procs.pop(job.id, None)

        if timed_out:
            self._finalize(
                job,
                TIMEOUT,
                error=f"worker timed out after {self.task_timeout_s}s",
            )
            return
        if job.state == CANCELLED:
            with self._lock:
                if job.finished_at is None:
                    job.finished_at = time.time()
                    self._save()
            return
        if rc != 0:
            self._finalize(job, FAILED, error=f"worker exited with code {rc}", exit_code=rc)
            return
        self._post_worker(job, exit_code=rc)

    def _finalize(
        self,
        job: Job,
        state: str,
        *,
        error: str | None = None,
        exit_code: int | None = None,
        acceptance_result: str | None = None,
    ) -> None:
        with self._lock:
            if job.state in TERMINAL_STATES:
                return
            job.state = state
            job.finished_at = time.time()
            if error is not None:
                job.error = error
            if exit_code is not None:
                job.exit_code = exit_code
            if acceptance_result is not None:
                job.acceptance_result = acceptance_result
            # NOTE: head_sha is NOT resolved here. It is set by _commit_changes
            # at commit time; re-resolving the branch in _finalize would let a
            # tip moved in between be recorded as "the commit that passed".
            self._save()
            self._log(job, f"state -> {state}" + (f" ({error})" if error else ""))

    def _branch_head(self, job: Job) -> str:
        """Tip commit of the job's branch, or "" if it cannot be resolved."""
        if not job.branch:
            return ""
        res = self._git("rev-parse", "--verify", f"refs/heads/{job.branch}")
        if res.returncode != 0:
            return ""
        return res.stdout.strip()

    def wait_for_terminal(self, job_id: str, timeout: float = 30.0) -> str:
        """Test/helper: block until the job leaves queued/running."""
        deadline = time.time() + timeout
        while time.time() < deadline:
            state = self.task_status(job_id)["state"]
            if state in TERMINAL_STATES:
                return state
            time.sleep(0.05)
        raise TimeoutError(f"job {job_id} still {self.task_status(job_id)['state']}")


# ------------------------------------------------------------------- MCP tools

def start_task(
    goal: str,
    files: list[str],
    do_not_touch: list[str],
    acceptance: str,
    model: str | None = None,
) -> str:
    """Start a delegated coding task for the opencode worker.

    Use this once you have read enough of the project (list_files/read_file)
    to write a precise, self-contained `goal`. The worker runs in an isolated
    git worktree on a branch, so the main tree is untouched until you merge.
    `files`: project-relative paths the worker should focus on.
    `do_not_touch`: project-relative paths the worker must never modify
    (doing so fails the job).
    `acceptance`: command that must pass inside the worktree (e.g. "pytest");
    it must match an allowed prefix token-by-token (so "pytest" allows
    "pytest -q" but not "pytest-evil"), otherwise the job fails.
    `model`: optional opencode "provider/model" override of the configured
    worker_model. Returns a job_id; only ONE job runs at a time, others are
    queued. Poll task_status(job_id) to follow progress - do not start a
    second task expecting it to run in parallel.
    """
    return state.get_manager().start_task(goal, files, do_not_touch, acceptance, model)


def task_status(job_id: str) -> dict:
    """Check the progress/result of a task started with start_task.

    Returns `state` (queued | running | passed | failed | cancelled |
    timeout), `elapsed_s`, the last 40 worker `log_tail` lines,
    `acceptance_result`, and `error` (why it failed, if it did).
    Poll this every 30-60s while a task is running. A job is only safe to
    merge when state == "passed".
    """
    return state.get_manager().task_status(job_id)


def task_diff(job_id: str, path: str | None = None) -> str:
    """Show the git diff of a task's branch vs the commit it started from.

    The first line is always `head: <sha>`: the exact commit that passed,
    which is what merge_task will merge. Use after task_status shows
    "running" or "passed" to review exactly what the worker changed, BEFORE
    calling merge_task. Returns "(no changes)" if the worker has not changed
    anything yet.
    `path`: optional project-relative path (e.g. "src/app.py") to show only
    that file's diff; "..", absolute paths, .git/, .delegate/ and .env* are
    rejected. Very large diffs are shortened to `git diff --stat` plus the
    first 20000 characters with a note, so re-run with path= to see more.
    """
    return state.get_manager().task_diff(job_id, path)


def merge_task(job_id: str) -> str:
    """Merge a finished task's branch into the main project (git merge --no-ff).

    Preconditions (all enforced, raises otherwise): task_status(job_id) ==
    "passed", the branch tip still equals the `head: <sha>` recorded when it
    passed (if the branch was modified afterwards the merge is refused), AND
    the main working tree is clean (verify with git_status first; commit or
    stash anything local). Always review task_diff(job_id) BEFORE merging.
    On merge conflicts the merge is aborted and the tree is left untouched,
    with the git error in the message. After a successful merge use
    discard_task(job_id) to clean up the worktree and branch.
    """
    return state.get_manager().merge_task(job_id)


def discard_task(job_id: str) -> str:
    """Throw away a finished task: removes its git worktree and branch.

    Use after you reviewed a failed/rejected task you don't want, or after a
    successful merge_task to clean up. Queued/running jobs must be cancelled
    first with cancel_task. The job record itself stays in jobs.json for
    history, but the diff is no longer available afterwards.
    """
    return state.get_manager().discard_task(job_id)


def cancel_task(job_id: str) -> str:
    """Cancel a queued or running task.

    Use when the goal was wrong, the worker is stuck, or you no longer want
    the change. Queued jobs are cancelled immediately; running workers are
    terminated. Finished jobs (passed/failed/cancelled/timeout) cannot be
    cancelled - use discard_task for those.
    """
    return state.get_manager()
