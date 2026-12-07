import json
from pathlib import Path

import pytest

from agent.evals.checks import run_checks
from agent.evals.runner import case_checks, load_cases
from agent.loop import CUT_OFF_NOTE, ToolCall, Turn

DATA = json.loads((Path(__file__).parent / "data" / "eval_answers_2026-12-06.json").read_text(encoding="utf-8"))
CASES = {case["id"]: case for case in load_cases()}


def turn_from(fixture):
    calls = [
        ToolCall(name=call["name"], input=call["input"], content=json.dumps(call["result"]), is_error=False, seconds=0.0)
        for call in fixture["tool_calls"]
    ]
    return Turn(text=fixture["answer"], stop_reason=fixture.get("stop_reason", "end_turn"), tool_calls=calls)


@pytest.mark.parametrize("fixture", DATA["cases"], ids=lambda fixture: f"{fixture['id']}-{DATA['cases'].index(fixture)}")
def test_real_answers_fail_only_what_they_should(fixture):
    case = CASES[fixture["id"]]
    assert fixture["question"] == case["question"]
    assert (CUT_OFF_NOTE in fixture["answer"]) == (fixture.get("stop_reason") == "max_tokens")
    results = run_checks(turn_from(fixture), case_checks(case), case["question"])
    failed = [(result.check["type"], result.detail) for result in results if not result.passed]
    assert [check_type for check_type, _ in failed] == fixture.get("fails", []), failed
