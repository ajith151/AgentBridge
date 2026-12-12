"""``python -m agentbridge.mcp_server agentbridge.toml``: the same as ``agentbridge-mcp``."""

import sys

from agentbridge.mcp_server.cli import main

sys.exit(main())
