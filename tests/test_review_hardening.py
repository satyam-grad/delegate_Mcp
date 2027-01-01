"""Review hardening: head_sha pinning, git hooks disabled, token-based
acceptance prefixes, task_diff head line / size limit / path argument,
and repo hygiene (config prefixes, .gitignore, setup.sh)."""

from __future__ import annotations

import json
import os
import subprocess
import sys
import time
from pathlib import Path

import pytest

from delegate_mcp.jobs import (
    DIFF_MAX_CHARS,
    FAILED,
    PASSED,
    Job,
    JobError,
    JobManager,
)

WRITE_FEATURE = "from pathlib import Path; Path('feature.txt').write_text('ok')"
CHECK_FEATURE = (
    "python3 -c \"from pathlib import Path; assert Path('feature.txt').read_text() == 'ok'\""
)


def make_manager(project: Path, **kwargs) -> JobManager:
    kwargs.setdefault("worker_cmd", lambda job: [sys.executable, "-c", WRITE_FEATURE])
    return JobManager(
        project,
        worker_model="test/model",
        task_timeout_s=30,
        allowed_acceptance_prefixes=("pytest", "python -m pytest", "python3 -c"),
        **kwargs,
    )


def git(project: Path, *args: str, cwd: Path | None = None) -> str:
    return subprocess.run(
        ["git", *args],
        cwd=str(cwd or project),
        check=True,
        capture_output=True,
        text=True,
    ).stdout


def run_job(
    mgr: JobManager,
    goal: str = "do the work",
    files: tuple[str, ...] = ("feature.txt",),
    do_not_touch: tuple[str, ...] = (),
    acceptance: str = CHECK_FEATURE,
) -> str:
    jid = mgr.start_task(goal, list(files), list(do_not_touch), acceptance)
    assert mgr.wait_for_terminal(jid, timeout=30) in (PASSED, FAILED)
    return jid


# ------------------------------------------------------------- head_sha pinning

def test_head_sha_recorded_and_shown_as_first_diff_line(project: Path):
    mgr = make_manager(project)
    jid = run_job(mgr)
    assert mgr.task_status(jid)["state"] == PASSED

    branch_tip = git(project, "rev-parse", f"delegate/{jid}").strip()
    first, _, rest = mgr.task_diff(jid).partition("\n")
    assert first == f"head: {branch_tip}"
    assert "feature.txt" in rest

    persisted = json.loads((project / ".delegate" / "jobs.json").read_text())["jobs"]
    assert persisted[jid]["head_sha"] == branch_tip


def test_failed_job_has_no_head_and_cannot_merge(project: Path):
    mgr = make_manager(
        project, worker_cmd=lambda job: [sys.executable, "-c", "import sys; sys.exit(3)"]
    )
    jid = mgr.start_task("boom", ["README.md"], [], CHECK_FEATURE)
    assert mgr.wait_for_terminal(jid) == FAILED

    assert mgr._get(jid).head_sha == ""
    assert mgr.task_diff(jid).startswith("head: (not set)")
    with pytest.raises(JobError, match="must be passed"):
        mgr.merge_task(jid)


def test_merge_refuses_when_branch_tip_changes_after_pass(project: Path):
    mgr = make_manager(project)
    jid = run_job(mgr)
    assert mgr._get(jid).head_sha

    # a second commit on the branch AFTER the job passed: tip != head_sha
    wt = project / ".delegate" / "jobs" / jid
    (wt / "sneaky.txt").write_text("post-pass change\n")
    git(wt, "add", "sneaky.txt")
    git(wt, "commit", "-m", "sneaky extra commit")

    with pytest.raises(JobError, match="does not match recorded head"):
        mgr.merge_task(jid)
    # the main tree was never touched
    assert git(project, "status", "--porcelain") == ""
    assert not (project / "sneaky.txt").exists()


def test_merge_merges_the_recorded_head_sha(project: Path):
    mgr = make_manager(project)
    jid = run_job(mgr)
    head = mgr._get(jid).head_sha

    message = mgr.merge_task(jid)
    assert jid in message or "delegate/" in message

    # the merge commit's second parent is exactly the recorded sha
    parents = git(project, "rev-list", "--parents", "-n", "1", "HEAD").split()
    assert len(parents) == 3, "expected a merge commit"
    assert parents[2] == head
    assert git(project, "status", "--porcelain") == ""


def test_head_sha_read_at_commit_not_re_resolved(project: Path, monkeypatch):
    """_commit_changes reads HEAD right after `git commit`; _finalize must
    never re-resolve the branch (a tip moved in between would otherwise be
    recorded as 'the commit that passed')."""
    mgr = make_manager(project)
    resolved: list[str] = []
    monkeypatch.setattr(
        mgr, "_branch_head", lambda job: resolved.append(job.id) or "0" * 40
    )

    jid = run_job(mgr)
    assert mgr.task_status(jid)["state"] == PASSED

    assert resolved == [], "_finalize re-resolved the branch head"
    job = mgr._get(jid)
    assert job.head_sha == git(project, "rev-parse", f"delegate/{jid}").strip()
    assert job.head_sha != "0" * 40
    # persisted with the job, so a restart keeps the same pinned commit
    persisted = json.loads((project / ".delegate" / "jobs.json").read_text())["jobs"]
    assert persisted[jid]["head_sha"] == job.head_sha


def test_no_change_job_still_records_head(project: Path):
    """A job that passes with nothing to commit records the untouched HEAD,
    so merge_task still reaches its clean-tree check instead of refusing
    with 'no recorded head_sha'."""
    mgr = make_manager(project, worker_cmd=lambda job: [sys.executable, "-c", "pass"])
    jid = mgr.start_task("nothing to do", [], [], 'python3 -c "print(1)"')
    assert mgr.wait_for_terminal(jid) == PASSED

    job = mgr._get(jid)
    assert job.head_sha == job.base_sha
    assert mgr.task_diff(jid) == f"head: {job.base_sha}\n(no changes)"

    readme = project / "README.md"
    readme.write_text("local uncommitted work\n")
    try:
        with pytest.raises(JobError, match="not clean"):
            mgr.merge_task(jid)
    finally:
        readme.write_text("# demo\n")
    assert "merged" in mgr.merge_task(jid)  # clean tree: no-op merge is fine


# ----------------------------------------------------------------- git hooks

def test_git_commands_never_run_repo_hooks(project: Path):
    """A pre-commit hook in the shared hooks dir must not fire for our git
    calls (it could be arbitrary code left behind by an earlier job), while
    plain git in the same worktree still runs it."""
    hook = project / ".git" / "hooks" / "pre-commit"
    hook.write_text("#!/bin/sh\necho 'hook fired' >&2\nexit 1\n")
    hook.chmod(0o755)
    try:
        mgr = make_manager(project)
        jid = run_job(mgr)
        status = mgr.task_status(jid)
        assert status["state"] == PASSED, status["error"]  # commit succeeded anyway

        # control: the hook really is effective for a normal git invocation
        wt = project / ".delegate" / "jobs" / jid
        (wt / "control.txt").write_text("x\n")
        git(wt, "add", "control.txt")
        blocked = subprocess.run(
            ["git", "commit", "-m", "control"],
            cwd=wt,
            capture_output=True,
            text=True,
        )
        assert blocked.returncode != 0
        assert "hook fired" in blocked.stderr
    finally:
        hook.unlink(missing_ok=True)


# ------------------------------------------------------- acceptance prefix gate

def test_acceptance_prefix_is_token_based(project: Path, tmp_path: Path, monkeypatch):
    """'pytest' matches `pytest -q` but not `pytest-evil`; 'python3 -c' does
    not match `python3 -cfoo` (a startswith check would allow both)."""
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    for name, marker in (("pytest", "pytest_ran"), ("pytest-evil", "evil_ran")):
        script = bin_dir / name
        script.write_text(f"#!/bin/sh\ntouch \"$PWD/{marker}\"\nexit 0\n")
        script.chmod(0o755)
    monkeypatch.setenv("PATH", f"{bin_dir}{os.pathsep}{os.environ['PATH']}")

    mgr = make_manager(project, worker_cmd=lambda job: ["echo", "done"], autostart=False)
    job = Job(id="probe", goal="g", files=[], do_not_touch=[], acceptance="pytest -q", model="m")

    # extra tokens after the prefix are fine
    status, summary, _ = mgr._run_acceptance(job, project)
    assert status == "passed", summary
    assert (project / "pytest_ran").is_file()

    # a sibling binary whose name only starts with the prefix is not allowed
    job.acceptance = "pytest-evil"
    status, _, _ = mgr._run_acceptance(job, project)
    assert status == "not-allowed"
    assert not (project / "evil_ran").exists()

    # prefix as a substring of a longer token does not count either
    job.acceptance = "python3 -cfoo"
    status, _, _ = mgr._run_acceptance(job, project)
    assert status == "not-allowed"

    # multi-word prefixes are matched token-wise too (and do get executed)
    job.acceptance = "python -m pytest -q"
    status, _, _ = mgr._run_acceptance(job, project)
    assert status != "not-allowed"


# ---------------------------------------------------------------- task_diff

def test_task_diff_ignores_worktree_edits_after_pass(project: Path):
    """Once PASSED, task_diff diffs base..head_sha: editing the worktree
    (tracked, untracked or the committed file itself) must not change a
    single character of the review output, and the merge must still bring in
    the committed content, not the tampered one."""
    mgr = make_manager(project)
    jid = run_job(mgr)
    assert mgr.task_status(jid)["state"] == PASSED
    before = mgr.task_diff(jid)
    assert "feature.txt" in before

    wt = project / ".delegate" / "jobs" / jid
    (wt / "feature.txt").write_text("tampered after the job passed\n")
    (wt / "README.md").write_text("tracked file tampered\n")
    (wt / "junk.txt").write_text("untracked junk\n")

    after = mgr.task_diff(jid)
    assert after == before
    assert "tampered" not in after
    assert "junk" not in after

    mgr.merge_task(jid)
    assert (project / "feature.txt").read_text() == "ok"  # committed content wins


def test_task_diff_shows_live_worktree_before_pass(project: Path):
    """head_sha is not set while the job runs, so task_diff still shows the
    live working tree (that is how the leader watches progress)."""
    marker = "live edit during the run\n"

    def worker(job):
        return [
            sys.executable,
            "-c",
            f"from pathlib import Path; Path('README.md').write_text({marker!r});"
            " import time; time.sleep(5)",
        ]

    mgr = make_manager(project, worker_cmd=worker)
    jid = mgr.start_task("slow edit", ["README.md"], [], 'python3 -c "print(1)"')

    wt = project / ".delegate" / "jobs" / jid
    deadline = time.time() + 20
    while time.time() < deadline and marker not in (wt / "README.md").read_text():
        time.sleep(0.2)
    if marker not in (wt / "README.md").read_text():
        pytest.fail("worker never made its edit")

    diff = mgr.task_diff(jid)
    assert "head: (not set)" in diff
    assert "+live edit during the run" in diff

    assert mgr.wait_for_terminal(jid, timeout=30) == PASSED
    assert mgr._get(jid).head_sha  # pinned now that it passed


def test_task_diff_truncates_large_diffs(project: Path):
    big = "x" * (DIFF_MAX_CHARS + 5000)
    mgr = make_manager(
        project,
        worker_cmd=lambda job: [
            sys.executable,
            "-c",
            f"from pathlib import Path; Path('big.txt').write_text({big!r})",
        ],
    )
    jid = run_job(mgr, goal="big file", files=("big.txt",), acceptance='python3 -c "print(1)"')
    assert mgr.task_status(jid)["state"] == PASSED

    diff = mgr.task_diff(jid)
    assert diff.startswith("head: ")
    assert "big.txt" in diff  # --stat line names the file
    assert "[truncated:" in diff
    assert len(diff) < DIFF_MAX_CHARS + 2000  # bounded, not the whole diff


def test_task_diff_path_argument(project: Path):
    def worker(job):
        return [
            sys.executable,
            "-c",
            "from pathlib import Path; "
            "Path('a.txt').write_text('A\\n'); Path('b.txt').write_text('B\\n')",
        ]

    mgr = make_manager(project, worker_cmd=worker)
    jid = run_job(
        mgr, goal="two files", files=("a.txt", "b.txt"), acceptance='python3 -c "print(1)"'
    )
    assert mgr.task_status(jid)["state"] == PASSED

    only_a = mgr.task_diff(jid, path="a.txt")
    assert only_a.startswith("head: ")
    assert "a.txt" in only_a
    assert "b.txt" not in only_a

    both = mgr.task_diff(jid)
    assert "a.txt" in both and "b.txt" in both

    for bad in ("../escape", "/etc/passwd", ".git/config", ".delegate/jobs", ".env"):
        with pytest.raises(JobError, match="invalid path"):
            mgr.task_diff(jid, path=bad)


# ------------------------------------------------------------ repo hygiene

def test_repo_config_has_no_npm_test_prefix():
    root = Path(__file__).resolve().parents[1]
    cfg_path = root / "config.json"
    prefixes = json.loads(cfg_path.read_text())["allowed_acceptance_prefixes"]
    assert "npm test" not in prefixes

    from delegate_mcp.config import load_config

    assert load_config(cfg_path).allowed_acceptance_prefixes == tuple(prefixes)


def test_repo_hygiene():
    root = Path(__file__).resolve().parents[1]
    ignored = {line.strip() for line in (root / ".gitignore").read_text().splitlines()}
    assert "delegate_mcp.egg-info/" in ignored
    assert (root / "setup.sh").is_file()

    tracked = subprocess.run(
        ["git", "ls-files"], cwd=root, capture_output=True, text=True, check=True
    ).stdout.splitlines()
    assert not [p for p in tracked if p.startswith("delegate_mcp.egg-info/")]
