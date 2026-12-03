import os
from pathlib import Path

from dotenv import load_dotenv

REPO_ROOT = Path(__file__).resolve().parent.parent
DEFAULT_TOOL_LOG = "logs/agent-tools.jsonl"


def load_env() -> None:
    load_dotenv(REPO_ROOT / ".env")


def repo_path(value: str | Path) -> Path:
    path = Path(value).expanduser()
    return path if path.is_absolute() else REPO_ROOT / path


def tool_log_path() -> Path:
    return repo_path(os.environ.get("AGENT_LOG") or DEFAULT_TOOL_LOG)


def mcp_writes_enabled() -> bool:
    return os.environ.get("GAME_CATALOG_MCP_WRITES") == "1"
