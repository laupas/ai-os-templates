"""Graph: any Microsoft Graph call, as the signed-in user.

ai-os starts it as an MCP session over stdio, for a turn. AIOS_ACCESS_TOKEN is the
access token of the turn's sign-in (the connector's `oauth:` client, each user's own
account), and AIOS_ACCESS_TOKEN_FILE, where ai-os has it, the same token as it is
after every renewal. The permissions are delegated: Graph lets a call through only
when the app was granted the permission *and* the user's own rights allow it. The
server keeps nothing: no token, no data.

One class per file: `GraphPath` checks where a call may go, `GraphClient` makes it,
`GraphTools` are the tools, `Container` wires them.
"""

import os
import sys

from container import Container
from graph_client import ROOT
from graph_settings import GraphSettings
from graph_tools import GraphTools
from mcp.server.mcpserver import MCPServer

READING = ["whoami", "graph_get"]
WRITING = ["graph_request"]


def server(tools: GraphTools, settings: GraphSettings) -> MCPServer:
    mcp = MCPServer("graph")
    for name in READING + ([] if settings.read_only else WRITING):
        mcp.tool()(getattr(tools, name))
    return mcp


def container() -> Container:
    wired = Container()
    wired.config.from_dict(
        {
            "token": os.environ.get("AIOS_ACCESS_TOKEN"),
            "token_file": os.environ.get("AIOS_ACCESS_TOKEN_FILE"),
            # Only the tests set this: ai-os passes a code connector nothing it does not declare.
            "root": os.environ.get("GRAPH_URL") or ROOT,
        }
    )
    return wired


if __name__ == "__main__":
    if sys.argv[1:2]:
        raise SystemExit(f"unknown command {sys.argv[1]}")
    wired = container()
    server(wired.tools(), wired.settings()).run()
