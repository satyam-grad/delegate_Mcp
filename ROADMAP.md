# Roadmap / known limitations

## Security

### Split worker user (planned, not blocking v1)

The worker (opencode) and the acceptance command run as **the same Unix user
as the MCP server**. With the hardened layout (`/opt/delegate-mcp` owned by
`root:delegate`, server running as `delegate`), that means:

- the worker can read the server's own environment, including `MCP_SECRET`:

  ```bash
  sudo -u delegate cat /proc/$(cat /run/delegate-mcp/server.pid)/environ \
    | tr '\0' '\n' | grep MCP_SECRET
  ```

- the worker can `kill` the server process (same UID).

This is accepted for v1: the secret only opens the 9 exposed tools, none of
which run arbitrary shell commands, and path/acceptance gates still apply.

**Fix:** launch the worker under a second account (`delegate-worker`) via
`sudo -u delegate-worker` or `setpriv`, so it inherits neither the server's
UID nor its environment. The acceptance command should move there too.

**Mitigations until then:**

- The path secret lives in `/etc/delegate-mcp/secret` (`root:root` 600),
  created once by `setup.sh` and stable across runs, so an already-configured
  MCP client keeps working. Rotate it deliberately with
  `sudo bash setup.sh --rotate`. It is handed to the server through the
  root-only `/etc/delegate-mcp/server.env`, never on a command line.
- Keep any tunnel (e.g. cloudflared) short-lived; the path secret is the gate.
- `/home/delegate` is `700`, so the worker cannot reach `fallen`'s files at
  all — the OS boundary is what actually holds, not the opencode deny rules.

## Review gate (intended friction)

Job branches never land in a main tree automatically. Getting work out of the
isolated account is a deliberate human step:

```bash
sudo -u delegate git -C /home/delegate/practice_repo \
  bundle create /tmp/delegate-review.bundle --all

git clone /tmp/delegate-review.bundle /tmp/opencode/delegate-review
git -C /tmp/opencode/delegate-review log --oneline   # human review, then merge
```

The bundle cannot be written by `delegate` into a `fallen`-owned directory
(mode `700` home, `755` dirs), so a person has to carry it across.
