"""Static checks on setup.sh: secret file handling, source-dir ownership,
invoker-relative paths, no secret on a command line, banner printed only
after the delegate-user check. The script needs root to actually run, so
these assertions are on its text (plus a `bash -n` syntax check), except the
banner and fail() blocks, which are executed directly with a fake secret."""

from __future__ import annotations

import os
import re
import shutil
import subprocess
from pathlib import Path

import pytest

SETUP = Path(__file__).resolve().parents[1] / "setup.sh"
SU_MARKER = 'su -s /bin/bash delegate -c'


def script() -> str:
    return SETUP.read_text()


def su_blocks(text: str) -> list[str]:
    """Every `su -s /bin/bash delegate -c "..."` command body."""
    blocks: list[str] = []
    start = 0
    while True:
        i = text.find(SU_MARKER, start)
        if i < 0:
            return blocks
        quote = text.index('"', i)
        end = re.search(r'\n[ \t]*"\n', text[quote:]).start() + quote
        blocks.append(text[i:end])
        start = end + 1


def test_setup_sh_syntax():
    if shutil.which("bash") is None:
        pytest.skip("bash not available")
    res = subprocess.run(["bash", "-n", str(SETUP)], capture_output=True, text=True)
    assert res.returncode == 0, res.stderr


# ---------------------------------------------------------- source handling

def test_setup_sh_has_no_tmp_source_fallback():
    text = script()
    assert "delegate_stage" not in text, "a /tmp staging fallback is not allowed"
    # exactly one source resolution: $HERE/delegate_mcp, abort otherwise
    assert 'SRC="$HERE/delegate_mcp"' in text
    assert text.count('SRC=') == 1


def test_setup_sh_checks_source_owner():
    text = script()
    assert 'stat -c %u "$SRC"' in text, "source dir ownership must be checked"
    assert "INVOKER_UID" in text
    assert 'SRC_UID" != "0"' in text and 'SRC_UID" != "$INVOKER_UID"' in text
    assert "refusing to install source" in text
    # ownership check happens before any file is copied into /opt
    assert text.index('stat -c %u "$SRC"') < text.index('cp -a "$SRC"')


# ------------------------------------------------------------- secret files

def test_setup_sh_reads_secret_from_root_only_file():
    text = script()
    assert "/etc/delegate-mcp/secret" in text
    assert "openssl rand -hex 16" in text
    assert 'chown root:root "$SECRET_FILE"' in text
    assert 'chmod 600 "$SECRET_FILE"' in text
    # created only when missing, or when --rotate is passed
    assert '[ ! -f "$SECRET_FILE" ]' in text
    assert "--rotate" in text
    assert '"$ROTATE" -eq 1' in text
    # no secret from the caller's environment anymore
    assert "MCP_SECRET:-" not in text


def test_setup_sh_passes_secret_via_root_only_env_file():
    text = script()
    env_file = "/etc/delegate-mcp/server.env"
    assert env_file in text
    assert 'chown root:root "$ENV_FILE"' in text
    assert 'chmod 600 "$ENV_FILE"' in text
    assert 'printf \'export MCP_SECRET=%q\\n\' "$SECRET" > "$ENV_FILE"' in text
    # root sources it before su; the delegate shell never reads the file
    start = text.index("==> starting server")
    src = text.index('. "$ENV_FILE"')
    server_su = text.index(SU_MARKER, start)
    assert start < src < server_su, "env file must be sourced before the server su"


def test_setup_sh_never_puts_secret_on_a_command_line():
    blocks = su_blocks(script())
    assert len(blocks) >= 2, "expected the server-start and demo-repo su calls"
    for block in blocks:
        assert "$SECRET" not in block
        assert "MCP_SECRET" not in block


# ------------------------------------------------------- checks and banner

def test_setup_sh_prints_banner_only_after_delegate_check():
    text = script()
    check = text.index('[ "$SRV_USER" = "delegate" ]')
    banner = text.index("=== ready ===")
    assert check < banner, "banner must come after the delegate-user check"
    # ...and after the secret actually reached the server process
    assert text.index("did not receive MCP_SECRET") < banner


def test_setup_sh_never_prints_secret_on_failure():
    text = script()
    fail_body = text[text.index("fail() {") : text.index("PID=")]
    assert "$SECRET" not in fail_body, "the error reporter must not echo the secret"
    # every error path exits through fail() or an explicit >&2 message
    assert "exit 1" in text


# ------------------------------------------- banner / error output, run live
# The banner code is executed below with a KNOWN fake secret in the
# environment: if any line (or `set -x` tracing it) echoed the value, the
# assertion would see it in stdout/stderr.

FAKE_SECRET = "0123456789abcdef0123456789abcdef"

BANNER_MARKERS = ("# --- begin banner", "# --- end banner ---")


def banner_block() -> str:
    text = script()
    start = text.index(BANNER_MARKERS[0])
    end = text.index(BANNER_MARKERS[1])
    return text[start:end]


def run_bash(code: str, extra_env: dict[str, str], *, xtrace: bool):
    prefix = "set -x; " if xtrace else ""
    env = {**os.environ, "SECRET": FAKE_SECRET, **extra_env}
    return subprocess.run(
        ["bash", "-c", prefix + "set -u; " + code],
        capture_output=True,
        text=True,
        env=env,
    )


@pytest.mark.parametrize("xtrace", [False, True], ids=["plain", "set -x"])
def test_banner_never_prints_the_secret(xtrace: bool):
    res = run_bash(
        banner_block(),
        {
            "PORT": "8011",
            "SRV_USER": "delegate",
            "PID": "4242",
            "SRV_CMD": "python -m delegate_mcp.server",
            "LOGDIR": "/var/log/delegate-mcp",
            "RUNDIR": "/run/delegate-mcp",
            "INVOKER": "tester",
            "REPO": "/home/delegate/practice_repo",
        },
        xtrace=xtrace,
    )
    out = res.stdout + res.stderr
    assert res.returncode == 0, out
    assert FAKE_SECRET not in out, "banner leaked the secret"
    assert "http://127.0.0.1:8011/<secret>/mcp" in res.stdout
    assert "retrieve it with: sudo cat /etc/delegate-mcp/secret" in res.stdout
    assert "secret:" not in res.stdout, "the 'secret:' line must be gone"


@pytest.mark.parametrize("xtrace", [False, True], ids=["plain", "set -x"])
def test_fail_path_never_prints_the_secret(xtrace: bool):
    text = script()
    fail_src = text[text.index("fail() {") : text.index("\nPID=")]
    res = run_bash(
        fail_src + '\nfail "something broke"\n',
        {"LOGDIR": "/var/log/delegate-mcp"},
        xtrace=xtrace,
    )
    out = res.stdout + res.stderr
    assert res.returncode == 1, out
    assert FAKE_SECRET not in out, "fail() leaked the secret"
    assert "error: something broke" in res.stderr


# ------------------------------------------------------- xtrace-safe secret

# A line that would put the secret VALUE into a traced/printed command:
# assigning it, expanding it, or sourcing the env file that exports it.
RISKY_SECRET_LINE = re.compile(
    r"(^SECRET=|(?<![A-Za-z0-9_])\$SECRET(?![_A-Za-z0-9])|\. \"\$ENV_FILE\")"
)


def test_secret_value_lines_are_xtrace_guarded():
    """Under `set -x` bash prints expanded commands, so every line that
    touches the secret value must sit inside a `set +x` guard."""
    text = script()
    offs = text.count("# xtrace guard: off")
    ons = text.count("# xtrace guard: on")
    assert offs == ons and offs >= 2, "unbalanced xtrace guards"

    guarded, offending = False, []
    for no, line in enumerate(text.splitlines(), 1):
        stripped = line.strip()
        if stripped.startswith("# xtrace guard: off"):
            guarded = True
            continue
        if stripped.startswith("# xtrace guard: on"):
            guarded = False
            continue
        if RISKY_SECRET_LINE.search(line) and not guarded:
            offending.append((no, stripped))
    assert not offending, f"unguarded secret handling: {offending}"
    assert not guarded, "a guard was left open at end of file"


def test_setup_sh_uses_invoker_home_not_hardcoded_account():
    text = script()
    assert "/home/fallen" not in text, "hardcoded account path"
    assert 'INVOKER="${SUDO_USER:-root}"' in text
    assert "INVOKER_HOME" in text
    assert text.count("INVOKER_HOME") >= 4  # binary, config, canary, resolution


# --------------------------------------------------------- config prefixes

def test_setup_sh_acceptance_prefixes_have_no_python3_c():
    text = script()
    line = next(
        ln for ln in text.splitlines() if "allowed_acceptance_prefixes" in ln
    )
    assert '"python3 -c"' not in line, "python3 -c must not be an allowed prefix"
    assert '"python3 -m pytest"' in line
