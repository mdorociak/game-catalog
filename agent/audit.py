import json
from datetime import UTC, datetime
from pathlib import Path

from .loop import ToolCall


class ToolLog:
    def __init__(self, path: str | Path, client: str | None = None):
        self.path = Path(path)
        self.client = client
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self.path.open("a", encoding="utf-8").close()

    def __call__(self, call: ToolCall) -> None:
        entry = {
            "time": datetime.now(UTC).isoformat(timespec="milliseconds"),
            "client": call.client or self.client,
            "tool": call.name,
            "input": call.input,
            "decision": call.decision,
            "question": call.question,
            "is_error": call.is_error,
            "result": call.content,
            "cause": call.cause,
            "seconds": round(call.seconds, 3),
        }
        with self.path.open("a", encoding="utf-8") as file:
            file.write(json.dumps(entry, ensure_ascii=False) + "\n")
