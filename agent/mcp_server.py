import sys
from pathlib import Path

if not __package__:
    sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from agent.audit import ToolLog
from agent.client import CatalogClient
from agent.mcp_app import build_server
from agent.settings import load_env, mcp_writes_enabled, tool_log_path

load_env()
server = build_server(CatalogClient.from_env(), ToolLog(tool_log_path()), writes=mcp_writes_enabled())

if __name__ == "__main__":
    server.run()
