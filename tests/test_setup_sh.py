"""Static checks on setup.sh: secret file handling, source-dir ownership,
invoker-relative paths, no secret on a command line, banner printed only
after the delegate-user check. The script needs root to actually run, so
these assertions are on its text (plus a `bash -n` syntax check)."""

from __future__ import annotations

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
