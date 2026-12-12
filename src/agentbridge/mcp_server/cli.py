"""``agentbridge-mcp``: run the MCP server from a settings file.

    agentbridge-mcp agentbridge.toml                      # stdio, for desktop agent apps
    agentbridge-mcp agentbridge.toml --transport streamable-http --port 8000

Logs go to stderr, because over stdio, stdout carries the protocol itself.
"""

from __future__ import annotations

import argparse
import asyncio
import ipaddress
import logging
import sys
from collections.abc import Sequence

from agentbridge.core.exceptions import AgentBridgeError
from agentbridge.mcp_server.config import load_config
from agentbridge.mcp_server.server import SyncRunner, create_server, serve


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="agentbridge-mcp",
        description="Serve AgentBridge's records to AI agents over the Model Context Protocol.",
    )
    parser.add_argument("config", help="the TOML settings file")
    parser.add_argument(
        "--transport",
        choices=["stdio", "streamable-http"],
        default="stdio",
        help="stdio (default) for an agent app that starts the server itself; "
        "streamable-http to listen on a port",
    )
    parser.add_argument("--host", default="127.0.0.1", help="address to listen on (HTTP only)")
    parser.add_argument("--port", type=int, default=8000, help="port to listen on (HTTP only)")
    parser.add_argument(
        "--allow-remote",
        action="store_true",
        help="allow listening beyond this machine. The HTTP transport has no login of its "
        "own, so only use this behind a proxy that authenticates callers",
    )
    parser.add_argument(
        "--log-level", default="INFO", choices=["DEBUG", "INFO", "WARNING", "ERROR"]
    )
    return parser


def main(argv: Sequence[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    logging.basicConfig(
        stream=sys.stderr,
        level=args.log_level,
        format="%(asctime)s %(levelname)s %(name)s: %(message)s",
    )
    if (
        args.transport == "streamable-http"
        and not _is_loopback(args.host)
        and not args.allow_remote
    ):
        print(
            f"agentbridge-mcp: refusing to listen on {args.host}: anyone who can reach it could "
            "read the CRM data. Pass --allow-remote only behind an authenticating proxy.",
            file=sys.stderr,
        )
        return 2

    try:
        config = load_config(args.config)
        bridge = config.build_bridge()
    except AgentBridgeError as exc:
        print(f"agentbridge-mcp: {exc}", file=sys.stderr)
        return 2
    except ModuleNotFoundError as exc:  # A connector's optional dependency is missing.
        print(f"agentbridge-mcp: {exc}", file=sys.stderr)
        return 2

    sync = SyncRunner(bridge, interval=config.sync_interval, on_start=config.sync_on_start)
    server = create_server(
        bridge,
        principal=config.principal,
        sync=sync,
        name=config.name,
        max_results=config.max_results,
    )
    try:
        asyncio.run(
            serve(
                server,
                bridge,
                sync=sync,
                transport=args.transport,
                host=args.host,
                port=args.port,
            )
        )
    except KeyboardInterrupt:
        pass
    return 0


def _is_loopback(host: str) -> bool:
    if host == "localhost":
        return True
    try:
        return ipaddress.ip_address(host).is_loopback
    except ValueError:
        return False


if __name__ == "__main__":
    sys.exit(main())
