import json
import logging
import os

import anthropic

from .audit import ToolLog
from .client import CatalogClient
from .loop import DEFAULT_PROMPT, ToolCall, add_user_message, checkpoint, load_system_prompt, rollback, run_turn
from .settings import load_env, tool_log_path
from .tools import anthropic_tools, call_tool, describe_write


def ask_user(question: str) -> bool:
    try:
        answer = input(f"{question} Zgoda? [t/N] ")
    except (EOFError, KeyboardInterrupt):
        print()
        return False
    return answer.strip().lower() in {"t", "tak"}


def print_tool_call(call: ToolCall) -> None:
    arguments = json.dumps(call.input, ensure_ascii=False)
    line = f"  · {call.name} {arguments} ({call.seconds:.2f}s)"
    if call.decision != "not_needed":
        line += f" [{call.decision}]"
    if call.is_error:
        line += f" ERROR: {call.content}"
    print(line)


def main() -> None:
    load_env()
    logging.basicConfig(level=logging.WARNING)
    model = os.environ.get("AGENT_MODEL")
    if not model:
        raise SystemExit("AGENT_MODEL is not set (check your .env)")

    anthropic_client = anthropic.Anthropic()
    catalog = CatalogClient.from_env()
    system = load_system_prompt(os.environ.get("AGENT_PROMPT", DEFAULT_PROMPT))
    tools = anthropic_tools()
    tool_log = ToolLog(tool_log_path(), client="terminal")

    def report(call: ToolCall) -> None:
        tool_log(call)
        print_tool_call(call)
    messages: list[dict] = []
    total_in = total_out = 0

    print(f"Game Catalog agent ({model}). /reset clears the conversation, /exit quits.")
    while True:
        try:
            question = input("\n> ").strip()
        except (EOFError, KeyboardInterrupt):
            print()
            break
        if not question:
            continue
        if question == "/exit":
            break
        if question == "/reset":
            messages.clear()
            total_in = total_out = 0
            print("(conversation cleared)")
            continue

        point = checkpoint(messages)
        add_user_message(messages, question)
        try:
            turn = run_turn(
                anthropic_client,
                messages,
                lambda name, tool_input: call_tool(name, tool_input, catalog),
                model=model,
                system=system,
                tools=tools,
                on_tool_call=report,
                confirm=ask_user,
                describe=lambda name, tool_input: describe_write(name, tool_input, catalog),
            )
        except (anthropic.APIError, KeyboardInterrupt) as error:
            rollback(messages, point)
            print(f"\n(question dropped: {type(error).__name__}: {error})")
            continue

        total_in += turn.input_tokens
        total_out += turn.output_tokens
        print(f"\n{turn.text}")
        if turn.hit_step_limit:
            print("\n(step limit reached, the answer may be incomplete)")
        print(
            f"\n[{turn.steps} model call{'s' if turn.steps != 1 else ''} · this answer {turn.input_tokens} in / {turn.output_tokens} out"
            f" · conversation {total_in} in / {total_out} out tokens]"
        )

    catalog.close()


if __name__ == "__main__":
    main()
