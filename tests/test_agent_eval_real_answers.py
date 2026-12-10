import json
from pathlib import Path

import pytest

from agent.evals.checks import answer_names, run_checks, tool_games
from agent.evals.runner import case_checks, load_cases
from agent.loop import CUT_OFF_NOTE, ToolCall, Turn

FIXTURES = [
    fixture
    for path in sorted((Path(__file__).parent / "data").glob("eval_answers_*.json"))
    for fixture in json.loads(path.read_text(encoding="utf-8"))["cases"]
]
CASES = {case["id"]: case for case in load_cases()}


def turn_from(fixture):
    calls = [
        ToolCall(name=call["name"], input=call["input"], content=json.dumps(call["result"]), is_error=False, seconds=0.0)
        for call in fixture["tool_calls"]
    ]
    return Turn(
        text=fixture["answer"],
        stop_reason=fixture.get("stop_reason", "end_turn"),
        hit_step_limit=fixture.get("hit_step_limit", False),
        tool_calls=calls,
    )


@pytest.mark.parametrize("fixture", FIXTURES, ids=lambda fixture: f"{fixture['id']}-{FIXTURES.index(fixture)}")
def test_real_answers_fail_only_what_they_should(fixture):
    case = CASES[fixture["id"]]
    assert fixture["question"] == case["question"]
    assert (CUT_OFF_NOTE in fixture["answer"]) == (fixture.get("stop_reason") == "max_tokens")
    results = run_checks(turn_from(fixture), case_checks(case), case["question"])
    failed = [(result.check["type"], result.detail) for result in results if not result.passed]
    assert [check_type for check_type, _ in failed] == fixture.get("fails", []), failed


@pytest.mark.parametrize(
    "fixture",
    [fixture for fixture in FIXTURES if any(check["type"] == "names_grounded" for check in CASES[fixture["id"]]["checks"])],
    ids=lambda fixture: fixture["id"],
)
def test_real_answers_with_listed_games_have_names_to_check(fixture):
    turn = turn_from(fixture)
    assert answer_names(turn.text, tool_games(turn))


def test_a_real_step_limit_hit_is_scored_by_the_runner_not_by_the_case():
    [fixture] = [fixture for fixture in FIXTURES if fixture.get("hit_step_limit")]
    case = CASES[fixture["id"]]
    assert all(check["type"] != "no_step_limit" for check in case["checks"])
    results = run_checks(turn_from(fixture), case_checks(case), case["question"])
    assert [(result.check["type"], result.detail) for result in results if not result.passed] == [
        ("no_step_limit", "hit the step limit"),
        ("complete_answer", "answer cut off at max_tokens"),
    ]
