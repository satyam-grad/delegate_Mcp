"""Milestone 4 check: acceptance gating, do_not_touch enforcement,
merge/discard."""

from __future__ import annotations

import json
import subprocess
import sys
import time
from pathlib import Path

import pytest

from delegate_mcp.jobs import FAILED, PASSED, QUEUED, RUNNING, JobError, JobManager

ALLOWED = ("pytest", "python -m pytest", "python3 -c")
WRITE_FEATURE = "from pathlib import Path; Path('feature.txt').write_text('ok')"
CHECK_FEATURE = (
    "python3 -c \"from pathlib import Path; assert Path('feature.txt').read_text() == 'ok'\""
)


def make_manager(project: Path, worker_cmd, **kwargs) -> JobManager:
    return JobManager(
        project,
        worker_model="test/model",
        task_timeout_s=60,
        allowed_acceptance_prefixes=ALLOWED,
        worker_cmd=worker_cmd,
        **kwargs,
    )


def git(project: Path, *args: str) -> str:
    return subprocess.run(
        ["git", *args], cwd=project, check=True, capture_output=True, text=True
    ).stdout


def run_job(mgr: JobManager, goal, files, do_not_touch, acceptance) -> str:
    jid = mgr.start_task(goal, files, do_not_touch, acceptance)
    assert mgr.wait_for_terminal(jid, timeout=30) in (PASSED, FAILED)
    return jid


# --------------------------------------------------- allowed acceptance command

def test_allowed_acceptance_command_passes(project: Path):
    mgr = make_manager(project, lambda job: [sys.executable, "-c", WRITE_FEATURE])
    jid = run_job(
        mgr,
        goal="create feature.txt",
        files=["feature.txt"],
        do_not_touch=["README.md"],
        acceptance=CHECK_FEATURE,
    )
    status = mgr.task_status(jid)
    assert status["state"] == PASSED, status["error"]
    assert status["acceptance_result"].startswith("passed:")

    # the change was committed on the branch, so the diff shows it
    diff = mgr.task_diff(jid)
    assert "feature.txt" in diff
    assert (project / ".delegate" / "jobs" / jid / "feature.txt").is_file()


def test_disallowed_acceptance_command_fails(project: Path):
    mgr = make_manager(project, lambda job: [sys.executable, "-c", WRITE_FEATURE])
    jid = run_job(
        mgr,
        goal="create feature.txt",
        files=["feature.txt"],
        do_not_touch=[],
        acceptance="touch pwned_by_acceptance",
    )
    status = mgr.task_status(jid)
    assert status["state"] == FAILED
    assert "not allowed" in status["error"]
    assert status["acceptance_result"].startswith("not allowed")

    worktree = project / ".delegate" / "jobs" / jid
    # the command was never executed...
    assert not (worktree / "pwned_by_acceptance").exists()
    # ...while the worker itself did run successfully
    assert (worktree / "feature.txt").is_file()


# ------------------------------------------------------ do_not_touch enforcement

def test_do_not_touch_violation_fails(project: Path):
    mgr = make_manager(
        project,
        lambda job: [
            sys.executable,
            "-c",
            "from pathlib import Path; Path('README.md').write_text('hacked')",
        ],
    )
    jid = run_job(
        mgr,
        goal="rewrite readme",
        files=["README.md"],
        do_not_touch=["README.md"],
        acceptance='python3 -c "print(1)"',  # would have passed
    )
    status = mgr.task_status(jid)
    assert status["state"] == FAILED
    assert "do_not_touch" in status["error"]
    assert "README.md" in status["error"]
    assert status["acceptance_result"] == "not run (do_not_touch violated)"

    # the violation really happened in the worktree, but the main tree is intact
    assert (project / ".delegate" / "jobs" / jid / "README.md").read_text() == "hacked"
    assert (project / "README.md").read_text() == "# demo\n"


# -------------------------------------------------- worker permission config

def test_worker_permissions_written_into_worktree(project: Path):
    mgr = make_manager(project, lambda job: ["echo", "done"], autostart=False)
    jid = mgr.start_task("write perms", ["README.md"], [], 'python3 -c "print(1)"')
    mgr.start()
    mgr.wait_for_terminal(jid, timeout=15)

    pc = project / ".delegate" / "jobs" / jid / "opencode.json"
    assert pc.is_file()
    data = json.loads(pc.read_text())
    denys = [r for r in data["permissions"] if r["effect"] == "deny"]
    resources = {r["resource"] for r in denys}
    # external directory access is blocked
    assert {"action": "external_directory", "resource": "*", "effect": "deny"} in data["permissions"]
    # sensitive shell paths are blocked
    assert "* ~/.ssh/*" in resources
    assert "* ~/.env*" in resources
    assert "* sudo *" in resources
    # opencode config self-modification is blocked
    assert {"action": "edit", "resource": "opencode.json", "effect": "deny"} in data["permissions"]
    assert {"action": "shell", "resource": "* opencode.json*", "effect": "deny"} in data["permissions"]


def test_permission_write_failure_fails_the_job(project: Path):
    """Fail closed: if opencode.json cannot be written, the job fails and the
    worker is never spawned (no --auto run without deny rules)."""

    def worker(job):
        # marker written only if the worker process actually executes
        return [
            sys.executable,
            "-c",
            "from pathlib import Path; Path('worker_ran.txt').write_text('ran')",
        ]

    mgr = make_manager(project, worker, autostart=False)
    jid = mgr.start_task("no perms", [], [], 'python3 -c "print(1)"')
    worktree = project / ".delegate" / "jobs" / jid
    assert worktree.is_dir()

    # make the worktree unwritable so writing opencode.json raises OSError
    worktree.chmod(0o555)
    try:
        mgr.start()
        state = mgr.wait_for_terminal(jid, timeout=15)
    finally:
        worktree.chmod(0o755)

    assert state == FAILED
    status = mgr.task_status(jid)
    assert "opencode.json" in status["error"]
    assert "refusing to run the worker" in status["error"]
    # the worker process never ran
    assert not (worktree / "worker_ran.txt").exists()


# -------------------------------------------------- child env (allowlist)

def test_child_env_is_an_allowlist(project: Path, monkeypatch):
    """Only PATH/LANG/LC_ALL/TERM/HOME (+ passthrough) reach a child."""
    import os

    monkeypatch.setenv("MCP_SECRET", "super-secret")
    monkeypatch.setenv("FOO_TOKEN", "should-not-leak")
    monkeypatch.setenv("SSH_AUTH_SOCK", "/tmp/ssh-agent.sock")
    monkeypatch.setenv("AWS_SECRET_ACCESS_KEY", "akiasandbox")
    mgr = make_manager(project, lambda job: ["echo", "done"], autostart=False)

    env = mgr._child_env()
    for key in ("PATH", "HOME"):
        if key in os.environ:
            assert key in env
    assert "FOO_TOKEN" not in env
    assert "MCP_SECRET" not in env
    assert "SSH_AUTH_SOCK" not in env
    assert "AWS_SECRET_ACCESS_KEY" not in env
    # nothing beyond the base allowlist (nothing configured)
    from delegate_mcp.jobs import CHILD_ENV_BASE

    assert set(env) <= set(CHILD_ENV_BASE)


def test_worker_env_passthrough_config(project: Path, monkeypatch):
    import os

    from delegate_mcp.jobs import CHILD_ENV_BASE

    monkeypatch.setenv("FOO_TOKEN", "leaky")
    monkeypatch.setenv("MCP_SECRET", "super-secret")
    mgr = make_manager(
        project,
        lambda job: ["echo", "done"],
        autostart=False,
        worker_env_passthrough=("FOO_TOKEN", "MCP_SECRET"),
    )
    env = mgr._child_env()
    # configured passthrough arrives...
    assert env.get("FOO_TOKEN") == "leaky"
    # ...but the secret can never be re-added
    assert "MCP_SECRET" not in env
    assert set(env) <= set(CHILD_ENV_BASE) | {"FOO_TOKEN"}


def test_config_worker_env_passthrough_default_and_parsed(tmp_path: Path):
    import os

    from delegate_mcp.config import load_config

    (tmp_path / "proj").mkdir()
    base = {"project_root": str(tmp_path / "proj"), "worker_model": "m"}

    (tmp_path / "a.json").write_text(json.dumps(base))
    assert load_config(tmp_path / "a.json").worker_env_passthrough == ()

    (tmp_path / "b.json").write_text(
        json.dumps({**base, "worker_env_passthrough": ["FOO_TOKEN"]})
    )
    assert load_config(tmp_path / "b.json").worker_env_passthrough == ("FOO_TOKEN",)

    (tmp_path / "c.json").write_text(
        json.dumps({**base, "worker_env_passthrough": "not-a-list"})
    )
    with pytest.raises(Exception, match="worker_env_passthrough"):
        load_config(tmp_path / "c.json")


def test_unrelated_env_var_never_reaches_worker(project: Path, monkeypatch):
    """FOO_TOKEN set on the server must not show up in the worker process."""
    monkeypatch.setenv("FOO_TOKEN", "should-not-leak")
    monkeypatch.setenv("MCP_SECRET", "super-secret")

    dump = (
        "import os, pathlib; "
        "pathlib.Path('child_env.txt').write_text('\\n'.join(sorted(os.environ)))"
    )
    mgr = make_manager(
        project, lambda job: [sys.executable, "-c", dump], autostart=False
    )
    jid = mgr.start_task("dump env", ["child_env.txt"], [], 'python3 -c "print(1)"')
    mgr.start()
    assert mgr.wait_for_terminal(jid, timeout=30) == PASSED

    names = (project / ".delegate" / "jobs" / jid / "child_env.txt")
    env_names = names.read_text().splitlines()
    assert "FOO_TOKEN" not in env_names
    assert "MCP_SECRET" not in env_names
    assert "PATH" in env_names


def test_unrelated_env_var_never_reaches_acceptance(project: Path, monkeypatch):
    monkeypatch.setenv("FOO_TOKEN", "should-not-leak")

    dump = (
        "import os, pathlib; "
        "pathlib.Path('acc_env.txt').write_text('\\n'.join(sorted(os.environ)))"
    )
    mgr = make_manager(project, lambda job: [sys.executable, "-c", "pass"])
    jid = mgr.start_task("acceptance env", [], [], f'python3 -c "{dump}"')
    assert mgr.wait_for_terminal(jid, timeout=30) == PASSED

    env_names = (project / ".delegate" / "jobs" / jid / "acc_env.txt")
    # acceptance ran and wrote its env dump...
    assert env_names.is_file()
    names = env_names.read_text().splitlines()
    # ...but only allowlisted vars were in it
    assert "FOO_TOKEN" not in names
    assert "PATH" in names


# ------------------------------------------------------------------- merge flow

def test_merge_passed_job(project: Path):
    mgr = make_manager(project, lambda job: [sys.executable, "-c", WRITE_FEATURE])
    jid = run_job(mgr, "create feature.txt", ["feature.txt"], ["README.md"], CHECK_FEATURE)
    assert mgr.task_status(jid)["state"] == PASSED

    message = mgr.merge_task(jid)
    assert jid in message or "delegate/" in message
    assert (project / "feature.txt").read_text() == "ok"  # change is in main tree
    merges = git(project, "log", "--merges", "--oneline")
    assert f"delegate/{jid}" in merges
    assert git(project, "status", "--porcelain") == ""  # still clean after merge


def test_merge_rejects_failed_job(project: Path):
    mgr = make_manager(project, lambda job: [sys.executable, "-c", "import sys; sys.exit(1)"])
    jid = run_job(mgr, "doomed", ["README.md"], [], 'python3 -c "print(1)"')
    assert mgr.task_status(jid)["state"] == FAILED
    with pytest.raises(JobError, match="must be passed"):
        mgr.merge_task(jid)


def test_merge_rejects_dirty_main_tree(project: Path):
    mgr = make_manager(project, lambda job: [sys.executable, "-c", "pass"])
    jid = run_job(mgr, "no-op", [], [], 'python3 -c "print(1)"')
    assert mgr.task_status(jid)["state"] == PASSED

    readme = project / "README.md"
    readme.write_text("local uncommitted work\n")
    try:
        with pytest.raises(JobError, match="not clean"):
            mgr.merge_task(jid)
    finally:
        readme.write_text("# demo\n")


# ----------------------------------------------------------------- discard flow

def test_discard_removes_worktree_and_branch(project: Path):
    mgr = make_manager(project, lambda job: [sys.executable, "-c", WRITE_FEATURE])
    jid = run_job(mgr, "create feature.txt", ["feature.txt"], ["README.md"], CHECK_FEATURE)
    assert mgr.task_status(jid)["state"] == PASSED

    message = mgr.discard_task(jid)
    assert jid in message
    assert not (project / ".delegate" / "jobs" / jid).exists()
    assert f"delegate/{jid}" not in git(project, "branch", "--list", f"delegate/{jid}")
    with pytest.raises(JobError, match="discarded"):
        mgr.task_diff(jid)
    with pytest.raises(JobError, match="discarded"):
        mgr.discard_task(jid)


def test_discard_requires_finished_job(project: Path):
    mgr = make_manager(project, lambda job: ["echo", "done"], autostart=False)
    jid = mgr.start_task("queued job", [], [], 'python3 -c "print(1)"')
    with pytest.raises(JobError, match="cancel_task"):
        mgr.discard_task(jid)
