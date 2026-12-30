"""FastMCP server entry point: streamable-http transport on 127.0.0.1.

The endpoint is served at /<MCP_SECRET>/mcp. The secret is taken from the
MCP_SECRET env var only; it is never logged (uvicorn runs at WARNING level so
access logs, which would print the URL path, are suppressed) and never
returned by any tool.
"""

from __future__ import annotations

from mcp.server.fastmcp import FastMCP
from mcp.server.transport_security import TransportSecuritySettings

from . import config as config_mod
from . import files, jobs, state
from .config import Config


def build_server(cfg: Config, secret: str) -> FastMCP:
    """Build the FastMCP app bound to 127.0.0.1:<cfg.port> at /<secret>/mcp."""
    mcp = FastMCP(
        name="delegate-mcp",
        host="127.0.0.1",
        port=cfg.port,
        streamable_http_path=f"/{secret}/mcp",
        # WARNING suppresses uvicorn access logs: they would print the
        # secret-bearing URL path. Never raise this above WARNING.
        log_level="WARNING",
        # Access is gated by the secret path, so DNS-rebinding protection is
        # disabled: otherwise the Host/Origin headers of the cloudflared
        # tunnel (random *.trycloudflare.com) and of the MCP inspector UI
        # would be rejected.
        transport_security=TransportSecuritySettings(
            enable_dns_rebinding_protection=False
        ),
    )
    mcp.tool()(files.list_files)
    mcp.tool()(files.read_file)
    mcp.tool()(files.git_status)
    mcp.tool()(jobs.start_task)
    mcp.tool()(jobs.task_status)
    mcp.tool()(jobs.task_diff)
    mcp.tool()(jobs.cancel_task)
    mcp.tool()(jobs.merge_task)
    mcp.tool()(jobs.discard_task)
    return mcp


def main() -> None:
    cfg = config_mod.load_config()
    secret = config_mod.require_secret()
    state.set_config(cfg)
    manager = jobs.JobManager(
        cfg.project_root,
        worker_model=cfg.worker_model,
        task_timeout_s=cfg.task_timeout_s,
        allowed_acceptance_prefixes=cfg.allowed_acceptance_prefixes,
        worker_env_passthrough=cfg.worker_env_passthrough,
    )
    state.set_manager(manager)
    build_server(cfg, secret).run(transport="streamable-http")


if __name__ == "__main__":
    main()
