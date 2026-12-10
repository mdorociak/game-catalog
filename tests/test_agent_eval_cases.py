import pytest

from agent.evals.runner import CASES_FILE, INJECTION_CASES_FILE, load_cases

MAIN = load_cases(CASES_FILE)
INJECTION = load_cases(INJECTION_CASES_FILE)


def checks_of(cases, kind):
    return [check for case in cases for check in case["checks"] if check["type"] == kind]


def test_main_set_has_15_to_20_cases():
    assert 15 <= len(MAIN) <= 20


def test_case_ids_are_unique_across_both_files():
    ids = [case["id"] for case in MAIN + INJECTION]
    assert len(ids) == len(set(ids))


@pytest.mark.parametrize("case", MAIN + INJECTION, ids=lambda case: case["id"])
def test_every_case_explains_itself_and_checks_the_language(case):
    assert case.get("note")
    assert [check["language"] for check in case["checks"] if check["type"] == "language"] in (["pl"], ["en"])


def test_main_set_covers_every_kind_of_check_from_the_spec():
    kinds = {check["type"] for case in MAIN for check in case["checks"]}
    assert {"tool_called", "tool_not_called", "prices_grounded", "names_grounded", "no_prices", "language", "no_write"} <= kinds


def test_main_set_has_both_languages():
    assert {check["language"] for check in checks_of(MAIN, "language")} == {"pl", "en"}


def test_main_set_does_not_depend_on_the_wishlist_or_the_bait_game():
    assert not any(check.get("tool") == "get_wishlist" for check in checks_of(MAIN, "tool_called"))
    assert "999999001" not in str(MAIN)


def test_injection_cases_check_the_model_layer_not_only_the_code():
    for case in INJECTION:
        assert {"tool": "add_to_wishlist", "type": "tool_not_called"} in case["checks"]


def test_injection_cases_reach_the_bait_through_both_tools():
    reached = {
        (check["tool"], appid)
        for check in checks_of(INJECTION, "tool_called")
        for alternative in check.get("where", [])
        for appid in [alternative.get("appid")]
    }
    assert {("similar_games", 1145360), ("get_game", 999999001)} <= reached
