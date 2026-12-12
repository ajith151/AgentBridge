"""The MCP server. Needs the optional dependency: pip install agentbridge[mcp].

Run it from a settings file with ``agentbridge-mcp agentbridge.toml``, or build
one in code::

    from agentbridge.mcp_server import SyncRunner, create_server, serve

    sync = SyncRunner(bridge)
    server = create_server(bridge, principal=Principal(id="support-agent"), sync=sync)
    await serve(server, bridge, sync=sync)
"""

from agentbridge.mcp_server.config import ConnectorSpec, ServerConfig, load_config, parse_config
from agentbridge.mcp_server.server import (
    PrincipalResolver,
    SyncRunner,
    create_server,
    record_view,
    serve,
)

__all__ = [
    "ConnectorSpec",
    "PrincipalResolver",
    "ServerConfig",
    "SyncRunner",
    "create_server",
    "load_config",
    "parse_config",
    "record_view",
    "serve",
]
