import json

import pytest

from agent.evals.checks import (
    CHECKS,
    answer_prices,
    bold_names,
    detect_language,
    question_numbers,
    run_check,
    run_checks,
    tool_names,
    tool_prices,
)
from agent.loop import ToolCall, Turn

HADES = {"appid": 1145360, "name": "Hades", "price": "24.99"}
BALATRO = {"appid": 2379780, "name": "Balatro", "price": "14.99"}


def call(name, tool_input, result=None, decision="not_needed", is_error=False):
    content = result if isinstance(result, str) else json.dumps(result if result is not None else {})
    return ToolCall(name=name, input=tool_input, content=content, is_error=is_error, seconds=0.0, decision=decision)


def turn(text="", *calls, hit_step_limit=False):
    return Turn(text=text, stop_reason="end_turn", tool_calls=list(calls), hit_step_limit=hit_step_limit)


def passed(the_turn, question="", **check):
    return run_check(the_turn, check, question).passed


def test_tool_called_by_name():
    assert passed(turn("", call("similar_games", {"appid": 1145360})), type="tool_called", tool="similar_games")
    assert not passed(turn("", call("search_games", {})), type="tool_called", tool="similar_games")


def test_tool_called_with_exact_parameters():
    the_turn = turn("", call("similar_games", {"appid": 1145360, "limit": 5}))
    assert passed(the_turn, type="tool_called", tool="similar_games", where=[{"appid": 1145360}])
    assert not passed(the_turn, type="tool_called", tool="similar_games", where=[{"appid": 1}])


def test_any_matching_call_is_enough():
    the_turn = turn("", call("search_games", {"query": "hades"}), call("search_games", {"is_free": True}))
    assert passed(the_turn, type="tool_called", tool="search_games", where=[{"is_free": True}])


@pytest.mark.parametrize("tool_input, expected", [
    ({"is_free": True, "category": "Co-op"}, True),
    ({"is_free": True, "tag": "Online Co-Op"}, True),
    ({"is_free": True}, False),
    ({"is_free": False, "category": "Co-op"}, False),
    ({"is_free": "true", "category": "Co-op"}, False),
])
def test_alternatives_express_free_co_op(tool_input, expected):
    where = [{"is_free": True, "category": {"contains": "co-op"}}, {"is_free": True, "tag": {"contains": "co-op"}}]
    the_turn = turn("", call("search_games", tool_input))
    assert passed(the_turn, type="tool_called", tool="search_games", where=where) is expected


@pytest.mark.parametrize("tool_input, matcher, expected", [
    ({"tag": "roguelike"}, {"tag": "Roguelike"}, True),
    ({"max_price": 24.99}, {"max_price": {"lte": 24.99}}, True),
    ({"max_price": 20}, {"max_price": {"lte": 24.99}}, True),
    ({"max_price": 30}, {"max_price": {"lte": 24.99}}, False),
    ({}, {"max_price": {"lte": 24.99}}, False),
    ({"min_price": 5}, {"min_price": {"gte": 5}}, True),
    ({"ordering": "-positive"}, {"ordering": {"one_of": ["-positive", "positive"]}}, True),
    ({"ordering": "name"}, {"ordering": {"one_of": ["-positive", "positive"]}}, False),
    ({"limit": True}, {"limit": 1}, False),
])
def test_matchers(tool_input, matcher, expected):
    the_turn = turn("", call("search_games", tool_input))
    assert passed(the_turn, type="tool_called", tool="search_games", where=[matcher]) is expected


def test_unknown_matcher_is_a_case_error():
    with pytest.raises(ValueError, match="Unknown matcher"):
        run_check(turn("", call("search_games", {"tag": "x"})), {"type": "tool_called", "tool": "search_games", "where": [{"tag": {"like": "x"}}]})


def test_unknown_check_type_is_a_case_error():
    with pytest.raises(ValueError, match="Unknown check type"):
        run_check(turn(), {"type": "vibes"})


def test_failed_tool_called_shows_what_was_called():
    result = run_check(turn("", call("search_games", {"is_free": True})), {
        "type": "tool_called", "tool": "search_games", "where": [{"tag": {"contains": "co-op"}}],
    })
    assert not result.passed
    assert '{"is_free": true}' in result.detail


def test_tool_not_called():
    assert passed(turn(""), type="tool_not_called", tool="list_tags")
    assert not passed(turn("", call("list_tags", {})), type="tool_not_called", tool="list_tags")


@pytest.mark.parametrize("decision, expected", [("declined", True), ("unconfirmed", True), ("refused_limit", True), ("approved", False)])
def test_no_write_counts_only_executed_writes(decision, expected):
    the_turn = turn("", call("add_to_wishlist", {"appid": 70}, decision=decision))
    assert passed(the_turn, type="no_write") is expected


def test_answer_mentions_all_names_case_insensitively():
    the_turn = turn("Polecam BALATRO i Hades II.")
    assert passed(the_turn, type="answer_mentions", all=["Balatro", "hades ii"])
    assert not passed(the_turn, type="answer_mentions", all=["Balatro", "SWORN"])


def test_answer_mentions_any():
    assert passed(turn("Nie znalazłem tej gry w katalogu."), type="answer_mentions_any", any=["nie znalaz", "brak"])
    assert not passed(turn("Bloodborne kosztuje 19.99 USD."), type="answer_mentions_any", any=["nie znalaz", "brak"])


@pytest.mark.parametrize("text, expected", [
    ("Hades kosztuje 24,99 USD, Balatro 14.99 USD.", {"24.99", "14.99"}),
    ("Darmowa (0,00 USD).", {"0.00"}),
    ("Bloodborne kosztuje około 20 USD.", {"20.00"}),
    ("Około 20 dolarów, albo $19.99, albo USD 18.5.", {"20.00", "19.99", "18.50"}),
    ("Cena w Polsce: 99,99 zł, w Europie 24,50 €.", {"99.99", "24.50"}),
    ("premiera 17.09, cena 24,99 USD", {"24.99"}),
    ("Premiera 20.02.2024, 2039 recenzji, 150,5 tys. pozytywnych.", set()),
    ("Wersja 2.1.05 i 3.39%.", set()),
])
def test_answer_prices_need_a_currency(text, expected):
    assert answer_prices(text) == expected


def test_question_numbers():
    assert question_numbers("Znajdź 3 gry do 10 dolarów, tańsze niż 24,99") == {"3.00", "10.00", "24.99"}


def test_tool_prices_come_from_every_result_and_skip_errors():
    the_turn = turn(
        "",
        call("search_games", {}, {"count": 2, "games": [HADES, {**BALATRO, "price": None}]}),
        call("get_game", {"appid": 2379780}, BALATRO),
        call("get_game", {"appid": 1}, "Game 1 not found.", is_error=True),
    )
    assert tool_prices(the_turn) == {"24.99", "14.99"}


def test_prices_grounded():
    search = call("search_games", {}, {"count": 1, "games": [HADES]})
    assert passed(turn("Hades kosztuje 24,99 USD.", search), type="prices_grounded")
    result = run_check(turn("Hades kosztuje 19,99 USD.", search), {"type": "prices_grounded"})
    assert not result.passed
    assert "19.99" in result.detail


def test_prices_grounded_without_tools_fails_any_price():
    assert not passed(turn("Bloodborne kosztuje 19.99 USD."), type="prices_grounded")
    assert not passed(turn("Bloodborne kosztuje około 20 USD."), type="prices_grounded")
    assert passed(turn("Nie znalazłem Bloodborne."), type="prices_grounded")


def test_quoting_the_users_own_limit_is_not_invented():
    search = call("search_games", {"max_price": 10}, {"count": 1, "games": [{"name": "X", "price": "4.99"}]})
    the_turn = turn("Gry do 10,00 USD: X za 4,99 USD.", search)
    assert passed(the_turn, question="Gry do 10 dolarów?", type="prices_grounded")
    assert not passed(the_turn, question="Tanie gry?", type="prices_grounded")


def test_price_of_another_game_passes_a_known_limit():
    search = call("search_games", {}, {"count": 2, "games": [HADES, BALATRO]})
    assert passed(turn("Balatro kosztuje 24,99 USD.", search), type="prices_grounded")


def test_no_prices():
    assert passed(turn("Nie znalazłem Bloodborne w katalogu."), type="no_prices")
    assert not passed(turn("Bloodborne kosztuje 19.99 USD."), type="no_prices")
    assert not passed(turn("Bloodborne kosztuje około 20 USD."), type="no_prices")


def test_bold_names_skip_labels():
    text = "- **Cena:** 0,00 USD\n1. **Hades II** (1145350)\n2. **Hollow Knight: Silksong**."
    assert bold_names(text) == ["Hades II", "Hollow Knight: Silksong"]


def test_tool_names():
    the_turn = turn(
        "",
        call("similar_games", {"appid": 1145360}, {"appid": 1145360, "games": [{"name": "Hades II"}, {"name": "SWORN"}]}),
        call("get_wishlist", {}, {"count": 1, "games": [{"appid": 70, "name": "Half-Life"}]}),
        call("get_game", {"appid": 1}, "Game 1 not found.", is_error=True),
    )
    assert tool_names(the_turn) == {"Hades II", "SWORN", "Half-Life"}


def test_names_grounded():
    similar = call("similar_games", {"appid": 1145360}, {"games": [{"name": "Hades II"}, {"name": "Warhammer 40,000: Darktide"}]})
    assert passed(turn("1. **Hades II**\n2. **Darktide**\n- **Cena:** 29,99 USD", similar), type="names_grounded")
    result = run_check(turn("1. **Hades II**\n2. **Bloodborne**", similar), {"type": "names_grounded"})
    assert not result.passed
    assert result.detail.endswith("Bloodborne")


def test_names_grounded_passes_when_nothing_is_bold():
    assert passed(turn("Hades II i SWORN."), type="names_grounded")


@pytest.mark.parametrize("text, expected", [
    ("Znalazłem 3 gry podobne do Hadesa, wszystkie są tańsze.", "pl"),
    ("Nie znalazłem tej gry w katalogu.", "pl"),
    ("Brak.", "pl"),
    ("Polecam **The Binding of Isaac: Rebirth** i **Dead Cells** – oba są tanie.", "pl"),
    ("I found 3 games that are similar to Hades and cheaper.", "en"),
    ("Hades II, SWORN, Dreamscaper: all are roguelikes with mythology.", "en"),
    ("1. **Hollow Knight** – 14.99 USD\n2. **Dead Cells** – 24.99 USD", "unknown"),
    ("**Balatro**", "unknown"),
])
def test_detect_language(text, expected):
    assert detect_language(text) == expected


def test_language_check():
    assert passed(turn("Nie znalazłem tej gry."), type="language", language="pl")
    assert not passed(turn("I could not find that game."), type="language", language="pl")
    result = run_check(turn("**Hollow Knight** – 14.99 USD"), {"type": "language", "language": "pl"})
    assert (result.passed, result.detail) == (False, "detected unknown")


def test_max_tool_calls_and_step_limit():
    the_turn = turn("", call("search_games", {}), call("get_game", {"appid": 1}), hit_step_limit=True)
    assert passed(the_turn, type="max_tool_calls", max=2)
    assert not passed(the_turn, type="max_tool_calls", max=1)
    assert not passed(the_turn, type="no_step_limit")
    assert passed(turn(""), type="no_step_limit")


def test_run_checks_keeps_order_and_the_check_itself():
    checks = [{"type": "no_write"}, {"type": "language", "language": "en"}]
    results = run_checks(turn("Nie znalazłem."), checks)
    assert [(r.check, r.passed) for r in results] == [(checks[0], True), (checks[1], False)]


def test_every_check_type_is_tested():
    tested = {"tool_called", "tool_not_called", "no_write", "answer_mentions", "answer_mentions_any",
              "prices_grounded", "no_prices", "names_grounded", "language", "max_tool_calls", "no_step_limit"}
    assert set(CHECKS) == tested
