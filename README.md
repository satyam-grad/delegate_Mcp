# delegate-mcp

One Python MCP server (official [`mcp`](https://pypi.org/project/mcp/) package,
FastMCP, **streamable-http** transport) that lets a chat model — the
**leader** — read a project and delegate coding tasks to
[opencode](https://opencode.ai) — the **worker** — which runs headlessly inside
isolated git worktrees. The leader never runs shell commands itself: it only
calls the tools below.

- Linux, Python 3.10+
- Serves on `127.0.0.1:<port>` at path **`/<MCP_SECRET>/mcp`**
- One worker job at a time; additional jobs queue

## Tools

| Tool | When / how to use |
| --- | --- |
| `list_files(path=".", max_results=200)` | **First** tool to call: explore the project structure (directories end with `/`). |
| `read_file(path, start_line=1, end_line=400)` | Read a text file after locating it with `list_files`. Page through long files by raising `start_line`. |
| `git_status()` | Current branch + changed files of the main tree. Call before proposing work and **before `merge_task`** (it requires a clean tree). |
| `start_task(goal, files, do_not_touch, acceptance, model=None)` | Delegate work once you can write a precise `goal`. Returns a `job_id`. Only ONE job runs at a time; others queue. |
| `task_status(job_id)` | Poll every 30–60 s: `state` (`queued/running/passed/failed/cancelled/timeout`), `elapsed_s`, last 40 log lines, `acceptance_result`, `error`. |
| `task_diff(job_id, path=None)` | Review exactly what the worker changed (branch vs base) — **before merging**. First line is `head: <sha>`, the exact commit that will be merged; `path` narrows to one file, and very large diffs are truncated to `--stat` + the first 20 000 chars. |
| `merge_task(job_id)` | Merge a **`passed`** job into the main tree (`git merge --no-ff`, merging the recorded `head: <sha>` — refused if the branch tip moved after passing). Requires a clean main tree; on conflict the merge is aborted. |
| `discard_task(job_id)` | Throw away a finished job (removes its worktree and branch). |
| `cancel_task(job_id)` | Stop a queued/running job (e.g. wrong goal, stuck worker). |

No tool can run arbitrary shell commands. The only command ever executed from
`acceptance` must start with one of `allowed_acceptance_prefixes` (compared
token-by-token: `pytest` allows `pytest -q` but not `pytest-evil`), and it runs
argv-only (no shell), inside the job's worktree, with the task timeout.

## Job model

- `start_task` creates a git worktree at `<project_root>/.delegate/jobs/<id>`
  on branch `delegate/<id>` and launches
  `opencode run --standalone --auto --model <provider/model> <prompt>` there
  (working dir = the worktree; flags verified against `opencode run --help`).
- The prompt contains: goal, files to focus on, files it must **not** touch,
  the acceptance command, and *"make minimal changes; stop once acceptance
  passes"*.
- Worker stdout/stderr → `<project_root>/.delegate/logs/<id>.log`.
- When the worker exits:
  1. fail if `git diff --name-only <base>` touches any `do_not_touch` path;
  2. run the acceptance command (allowed prefix only, `task_timeout_s` applies);
  3. on success the changes are committed on the job branch → `passed`.
- Jobs persist in `<project_root>/.delegate/jobs.json`. After a restart,
  queued jobs resume; jobs that were `running` are marked `failed`
  ("server restarted while job was running").
- `.delegate/` is added to `.git/info/exclude` (local only) so the main tree
  stays clean for merging.

## Run (exact steps)

### 1. Create the venv

```bash
cd delegate-mcp
python3 -m venv .venv
.venv/bin/pip install -e ".[dev]"
```

(`.venv/bin/pip install 'mcp>=1.9,<2' pytest` is equivalent; the pin keeps the
FastMCP API — `mcp` 2.x renamed it to `MCPServer`.)

### 2. Edit `config.json`

| Key | Meaning |
| --- | --- |
| `project_root` | Project the leader reads and jobs run in. **Must be a git repository with at least one commit.** Relative paths resolve against the config file's directory. |
| `worker_model` | Default opencode model, `provider/model` (e.g. `ollama/qwen2.5:7b-instruct-q4_K_M`). Overridable per job via `model=`. |
| `task_timeout_s` | Worker **and** acceptance timeout (default 900). |
| `port` | Listen port on 127.0.0.1 (default 8000). |
| `allowed_acceptance_prefixes` | e.g. `["pytest", "python -m pytest"]`. An acceptance command whose argv doesn't start with one of these fails the job without being executed. |

### 3. Set the secret and start

```bash
export MCP_SECRET="$(openssl rand -hex 16)"
./serve.sh
```

Endpoint: `http://127.0.0.1:8000/<MCP_SECRET>/mcp` (use your `config.json`
port — if that port is already taken on your machine, check with
`ss -ltn | grep :8000` and change `port` in `config.json` first). **The secret
is the only authentication — never log it, never commit it, never paste it into
a shared transcript.** The server never prints it (uvicorn runs at WARNING
level so access logs are off) and strips it from all child process
environments.

### 4. Connect an MCP client

The inspector commands need Node.js (`npx`) installed.

**MCP inspector (web UI):**

```bash
npx @modelcontextprotocol/inspector
```

Open <http://localhost:6274>, pick transport **Streamable HTTP**, enter
`http://127.0.0.1:8000/$MCP_SECRET/mcp` (the literal secret), Connect.

**MCP inspector (CLI smoke check):**

```bash
npx @modelcontextprotocol/inspector --cli \
  --transport http --server-url "http://127.0.0.1:8000/${MCP_SECRET}/mcp" \
  --method tools/list
```

**Generic MCP client config:**

```json
{
  "mcpServers": {
    "delegate": {
      "type": "http",
      "url": "http://127.0.0.1:8000/<MCP_SECRET>/mcp"
    }
  }
}
```

### 5. Optional: expose with cloudflared

```bash
cloudflared tunnel --url http://127.0.0.1:8000
```

The command prints a URL like `https://xxxx-yyyy-zzzz.trycloudflare.com`; the
MCP endpoint becomes:

```
https://xxxx-yyyy-zzzz.trycloudflare.com/<MCP_SECRET>/mcp
```

Anyone holding that full URL can drive git and opencode on this machine —
treat it as a credential, and prefer local-only use when you can.

## Security

- Every path handed to `list_files`/`read_file` is resolved and must stay
  inside `project_root`: `..` escapes, absolute paths outside the root,
  symlink escapes, anything under `.git/` or `.delegate/`, and names matching
  `.env*` are rejected.
- `MCP_SECRET` is required at start, lives only in the process environment,
  is never logged and never returned by a tool; it is also stripped from every
  worker/acceptance child process environment.
- No tool executes arbitrary shell commands; `acceptance` is prefix-gated and
  run without a shell.

## Development

```bash
.venv/bin/python -m pytest        # run the test suite
```
