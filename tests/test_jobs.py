"""Milestone 2 check: job manager with a FAKE worker.

Covers worktree creation, state transitions, persistence across restart,
cancel, timeout, and the one-job-at-a-time queue.
"""

from __future__ import annotations

import json
import subprocess
import sys
import time
from pathlib import Path

import pytest

from delegate_mcp.jobs import (
    CANCELLED,
    FAILED,
    PASSED,
    QUEUED,
    RUNNING,
    TIMEOUT,
    JobError,
    JobManager,
)


def make_manager(
    project: Path,
    *,
    worker_cmd=None,
    autostart: bool = True,
    task_timeout_s: int = 30,
) -> JobManager:
    return JobManager(
        project,
        worker_model="test/model",
        task_timeout_s=task_timeout_s,
        allowed_acceptance_prefixes=("pytest", "python -m pytest", "python3 -c"),
        worker_cmd=worker_cmd or (lambda job: ["echo", "done"]),
        autostart=autostart,
    )


def git(project: Path, *args: str) -> str:
    return subprocess.run(
        ["git", *args], cwd=project, check=True, capture_output=True, text=True
    ).stdout


def start(mgr: JobManager, goal: str = "do nothing") -> str:
    return mgr.start_task(goal, ["README.md"], [".env"], 'python3 -c "print(1)"')


# ------------------------------------------------------------- worktree creation

def test_worktree_created_on_start_task(project: Path):
    mgr = make_manager(project, autostart=False)
    jid = start(mgr, goal="add a function")

    wt = project / ".delegate" / "jobs" / jid
    assert wt.is_dir()
    assert (wt / "README.md").is_file()  # checked out from base
    branches = git(project, "branch", "--list", f"delegate/{jid}")
    assert f"delegate/{jid}" in branches
    worktrees = git(project, "worktree", "list")
    assert str(wt) in worktrees

    status = mgr.task_status(jid)
    assert status["state"] == QUEUED
    assert status["goal"] == "add a function"

    # main tree stays clean (merge precondition) and jobs.json exists
    assert git(project, "status", "--porcelain") == ""
    persisted = json.loads((project / ".delegate" / "jobs.json").read_text())
    assert jid in persisted["jobs"]
    assert persisted["jobs"][jid]["state"] == QUEUED


def test_start_task_validates_spec(project: Path):
    mgr = make_manager(project, autostart=False)
    with pytest.raises(JobError):
        mgr.start_task("", ["a"], [], "pytest")
    with pytest.raises(JobError):
        mgr.start_task("ok", "not-a-list", [], "pytest")
    with pytest.raises(JobError):
        mgr.start_task("ok", [], [], "")
    with pytest.raises(JobError):
        mgr.task_status("nope")


# ----------------------------------------------------------- state transitions

def test_queued_to_running_to_passed(project: Path):
    mgr = make_manager(project)
    jid = start(mgr)
    assert mgr.wait_for_terminal(jid) == PASSED

    status = mgr.task_status(jid)
    assert status["state"] == PASSED
    assert status["error"] is None
    assert status["elapsed_s"] >= 0
    joined = "\n".join(status["log_tail"])
    assert "[delegate] state -> running" in joined
    assert "[delegate] state -> passed" in joined
    assert "done" in joined  # fake worker output captured in the log file


def test_worker_failure_marks_failed(project: Path):
    mgr = make_manager(
        project,
        worker_cmd=lambda job: [sys.executable, "-c", "import sys; sys.exit(3)"],
    )
    jid = start(mgr)
    assert mgr.wait_for_terminal(jid) == FAILED
    status = mgr.task_status(jid)
    assert "code 3" in status["error"]


def test_timeout_state(project: Path):
    mgr = make_manager(
        project,
        worker_cmd=lambda job: [sys.executable, "-c", "import time; time.sleep(30)"],
        task_timeout_s=1,
    )
    jid = start(mgr)
    assert mgr.wait_for_terminal(jid, timeout=15) == TIMEOUT
    assert "timed out" in mgr.task_status(jid)["error"]


def test_only_one_job_runs_at_a_time(project: Path):
    slow = lambda job: [sys.executable, "-c", "import time; time.sleep(0.5)"]
    mgr = make_manager(project, worker_cmd=slow)
    j1 = start(mgr, goal="first")
    j2 = start(mgr, goal="second")

    both_running = False
    deadline = time.time() + 15
    while time.time() < deadline:
        s1 = mgr.task_status(j1)["state"]
        s2 = mgr.task_status(j2)["state"]
        if s1 == RUNNING and s2 == RUNNING:
            both_running = True
            break
        if s1 in (PASSED, FAILED) and s2 in (PASSED, FAILED):
            break
        time.sleep(0.02)
    assert not both_running, "two workers ran concurrently"
    assert mgr.wait_for_terminal(j1) == PASSED
    assert mgr.wait_for_terminal(j2) == PASSED
    # ordering: the first job must have started before the second finished
    data = json.loads((project / ".delegate" / "jobs.json").read_text())["jobs"]
    assert data[j1]["started_at"] <= data[j2]["finished_at"]


# ----------------------------------------------------------------- persistence

def test_persistence_queued_job_survives_restart(project: Path):
    mgr_a = make_manager(project, autostart=False)
    jid = start(mgr_a, goal="survive restart")
    assert mgr_a.task_status(jid)["state"] == QUEUED

    # simulate a server restart: fresh manager loads jobs.json
    mgr_b = make_manager(project, autostart=False)
    status = mgr_b.task_status(jid)
    assert status["state"] == QUEUED
    assert status["goal"] == "survive restart"

    # and the recovered job can still be executed
    mgr_b.start()
    assert mgr_b.wait_for_terminal(jid) == PASSED


def test_persistence_running_job_marked_failed_on_restart(project: Path):
    mgr_a = make_manager(project, autostart=False)
    jid = start(mgr_a)
    # simulate a crash mid-run: jobs.json says "running" but no process exists
    state_path = project / ".delegate" / "jobs.json"
    data = json.loads(state_path.read_text())
    data["jobs"][jid]["state"] = RUNNING
    state_path.write_text(json.dumps(data))

    mgr_b = make_manager(project, autostart=False)
    status = mgr_b.task_status(jid)
    assert status["state"] == FAILED
    assert "restarted" in status["error"]
    assert (project / ".delegate" / "jobs" / jid).is_dir()  # worktree not lost


# ---------------------------------------------------------------------- cancel

def test_cancel_queued_job(project: Path):
    mgr = make_manager(project, autostart=False)
    jid = start(mgr)
    message = mgr.cancel_task(jid)
    assert jid in message
    assert mgr.task_status(jid)["state"] == CANCELLED
    # a cancelled queued job is never executed by the runner
    mgr.start()
    time.sleep(0.3)
    assert mgr.task_status(jid)["state"] == CANCELLED


def test_cancel_running_job(project: Path):
    mgr = make_manager(
        project,
        worker_cmd=lambda job: [sys.executable, "-c", "import time; time.sleep(60)"],
        task_timeout_s=120,
    )
    jid = start(mgr)
    deadline = time.time() + 10
    while mgr.task_status(jid)["state"] != RUNNING and time.time() < deadline:
        time.sleep(0.02)
    assert mgr.task_status(jid)["state"] == RUNNING

    mgr.cancel_task(jid)
    assert mgr.wait_for_terminal(jid, timeout=15) == CANCELLED
    assert mgr.task_status(jid)["elapsed_s"] < 30


def test_cancel_finished_job_raises(project: Path):
    mgr = make_manager(project)
    jid = start(mgr)
    assert mgr.wait_for_terminal(jid) == PASSED
    with pytest.raises(JobError, match="already passed"):
        mgr.cancel_task(jid)
