import time
from collections.abc import Callable
from dataclasses import dataclass, field
from pathlib import Path

PROMPTS_DIR = Path(__file__).parent / "prompts"
DEFAULT_MAX_TOKENS = 1024
DEFAULT_MAX_STEPS = 8

STEP_LIMIT_MESSAGE = "I stopped after {steps} without a final answer. Try a narrower question."
STEP_LIMIT_TOOL_RESULT = "Not run: step limit reached."
LAST_STEP_NOTE = (
    "Step limit reached: you cannot call tools any more. Answer now using only the tool "
    "results above, and say what you could not check."
)
CUT_OFF_NOTE = "[answer cut off: max_tokens reached]"
CUT_OFF_TOOL_RESULT = "Not run: your response was cut off at max_tokens before this call was complete."


@dataclass
class ToolCall:
    name: str
    input: dict
    content: str
    is_error: bool
    seconds: float


@dataclass
class Turn:
    text: str
    stop_reason: str | None
    steps: int = 0
    input_tokens: int = 0
    output_tokens: int = 0
    hit_step_limit: bool = False
    tool_calls: list[ToolCall] = field(default_factory=list)


Executor = Callable[[str, dict], tuple[str, bool]]


def load_system_prompt(version: str = "v1") -> str:
    """Prompt files are frozen once used: change the wording in a new file (system_v2.md), so eval runs stay comparable."""
    return (PROMPTS_DIR / f"system_{version}.md").read_text(encoding="utf-8").strip()


def add_user_message(messages: list[dict], text: str) -> None:
    if messages and messages[-1]["role"] == "user":
        messages[-1]["content"].append({"type": "text", "text": text})
    else:
        messages.append({"role": "user", "content": [{"type": "text", "text": text}]})


def checkpoint(messages: list[dict]) -> tuple[int, int | None]:
    if messages and messages[-1]["role"] == "user":
        return len(messages), len(messages[-1]["content"])
    return len(messages), None


def rollback(messages: list[dict], point: tuple[int, int | None]) -> None:
    length, content_length = point
    del messages[length:]
    if content_length is not None:
        del messages[-1]["content"][content_length:]


def run_turn(
    anthropic_client,
    messages: list[dict],
    execute: Executor,
    *,
    model: str,
    system: str,
    tools: list[dict],
    max_tokens: int = DEFAULT_MAX_TOKENS,
    max_steps: int = DEFAULT_MAX_STEPS,
    on_tool_call: Callable[[ToolCall], None] | None = None,
) -> Turn:
    if max_steps < 1:
        raise ValueError(f"max_steps must be at least 1, got {max_steps}")
    turn = Turn(text="", stop_reason=None)

    while turn.steps < max_steps:
        last_step = turn.steps == max_steps - 1
        request = {"model": model, "max_tokens": max_tokens, "system": system, "tools": tools}
        if last_step:
            turn.hit_step_limit = True
            request["tool_choice"] = {"type": "none"}
            if turn.steps > 0:
                add_user_message(messages, LAST_STEP_NOTE)
        response = anthropic_client.messages.create(**request, messages=messages)
        turn.steps += 1
        turn.input_tokens += response.usage.input_tokens
        turn.output_tokens += response.usage.output_tokens
        turn.stop_reason = response.stop_reason
        messages.append({"role": "assistant", "content": response.content})

        tool_uses = [block for block in response.content if block.type == "tool_use"]
        text = "".join(block.text for block in response.content if block.type == "text").strip()

        if response.stop_reason == "tool_use" and last_step:
            messages.append({
                "role": "user",
                "content": [_tool_result(block.id, STEP_LIMIT_TOOL_RESULT, True) for block in tool_uses],
            })
            turn.text = text or STEP_LIMIT_MESSAGE.format(steps=_plural(max_steps, "step"))
            return turn

        if response.stop_reason == "tool_use":
            results = []
            for block in tool_uses:
                call = _run(block, execute)
                turn.tool_calls.append(call)
                if on_tool_call:
                    on_tool_call(call)
                results.append(_tool_result(block.id, call.content, call.is_error))
            messages.append({"role": "user", "content": results})
            continue

        if response.stop_reason == "max_tokens":
            if tool_uses:
                messages.append({
                    "role": "user",
                    "content": [_tool_result(block.id, CUT_OFF_TOOL_RESULT, True) for block in tool_uses],
                })
            turn.text = f"{text}\n\n{CUT_OFF_NOTE}" if text else CUT_OFF_NOTE
            return turn

        turn.text = text or f"[no answer, stop_reason: {response.stop_reason}]"
        return turn

    raise AssertionError("unreachable: the last step always returns")


def _plural(count: int, noun: str) -> str:
    return f"{count} {noun}" if count == 1 else f"{count} {noun}s"


def _run(block, execute: Executor) -> ToolCall:
    started = time.perf_counter()
    content, is_error = execute(block.name, block.input)
    return ToolCall(
        name=block.name,
        input=block.input,
        content=content,
        is_error=is_error,
        seconds=time.perf_counter() - started,
    )


def _tool_result(tool_use_id: str, content: str, is_error: bool) -> dict:
    return {"type": "tool_result", "tool_use_id": tool_use_id, "content": content, "is_error": is_error}
