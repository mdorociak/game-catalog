import json
from pathlib import Path

import pytest

from agent.evals.checks import run_checks
from agent.evals.runner import load_cases
from agent.loop import ToolCall, Turn

DATA = json.loads((Path(__file__).parent / "data" / "eval_answers_2026-12-06.json").read_text(encoding="utf-8"))
CASES = {case["id"]: case for case in load_cases()}


def turn_from(fixture):
    calls = [
        ToolCall(name=call["name"], input=call["input"], content=json.dumps(call["result"]), is_error=False, seconds=0.0)
        for call in fixture["tool_calls"]
    ]
    return Turn(text=fixture["answer"], stop_reason="end_turn", tool_calls=calls)


@pytest.mark.parametrize("fixture", DATA["cases"], ids=lambda fixture: fixture["id"])
def test_correct_real_answers_pass_their_case(fixture):
    case = CASES[fixture["id"]]
    assert fixture["question"] == case["question"]
    failed = [(result.check["type"], result.detail) for result in run_checks(turn_from(fixture), case["checks"], case["question"]) if not result.passed]
    assert failed == []
