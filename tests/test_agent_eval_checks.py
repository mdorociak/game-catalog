import json

import pytest

from agent.evals.checks import (
    CHECKS,
    answer_names,
    answer_prices,
    bold_names,
    matching_games,
    normalize_name,
    detect_language,
    question_numbers,
    run_check,
    run_checks,
    tool_games,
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
    search = call("search_games", {}, {"count": 1, "games": [{"name": "X", "price": "4.99"}]})
    the_turn = turn("Twój limit to 10,00 USD. X kosztuje 4,99 USD.", search)
    assert passed(the_turn, question="Gry do 10 dolarów?", type="prices_grounded")
    assert not passed(the_turn, question="Tanie gry?", type="prices_grounded")


def test_restating_its_own_filter_is_not_invented():
    search = call("search_games", {"tag": "Relaxing", "max_price": 15}, {"count": 1, "games": [{"name": "GRIS", "price": "14.99"}]})
    assert passed(turn("Filtr ceny: 15 USD. GRIS kosztuje 14,99 USD.", search), type="prices_grounded")
    unfiltered = call("search_games", {"tag": "Relaxing"}, {"count": 1, "games": [{"name": "GRIS", "price": "14.99"}]})
    assert not passed(turn("Filtr ceny: 15 USD. GRIS kosztuje 14,99 USD.", unfiltered), type="prices_grounded")


def test_difference_between_two_named_games_is_not_invented():
    search = call("search_games", {}, {"games": [
        {"name": "Hollow Knight", "price": "14.99"}, {"name": "Dead Cells", "price": "24.99"}, {"name": "Celeste", "price": "19.99"},
    ]})
    assert passed(turn("Hollow Knight jest tańszy od Dead Cells o 10 $.", search), type="prices_grounded")
    assert not passed(turn("Hollow Knight jest tańszy o 10 $.", search), type="prices_grounded")
    assert not passed(turn("Hollow Knight jest tańszy od Dead Cells o 9 $.", search), type="prices_grounded")


def test_bold_label_with_a_price_is_not_a_game_but_its_price_is_still_checked():
    search = call("search_games", {}, {"games": [{"name": "Dominion", "price": "0.00"}]})
    assert passed(turn("**Darmowe (0,00 USD)**: Dominion", search), type="names_grounded")
    assert passed(turn("**Darmowe (0,00 USD)**: Dominion", search), type="prices_grounded")
    assert passed(turn("**Bloodborne (19,99 USD)**", search), type="names_grounded")
    assert not passed(turn("**Bloodborne (19,99 USD)**", search), type="prices_grounded")


def test_bold_filter_value_is_grounded_but_an_invented_game_is_not():
    search = call("search_games", {"category": "Co-op"}, {"games": [{"name": "Dota 2", "price": "0.00", "genres": ["Action"]}]})
    assert passed(turn("Kategoria **Co-op**: **Dota 2**, gatunek **Action**.", search), type="names_grounded")
    result = run_check(turn("Kategoria **Co-op**: **Dota 2** i **Bloodborne**.", search), {"type": "names_grounded"})
    assert result.detail.endswith("Bloodborne")


def test_language_ignores_english_copied_from_the_tools():
    search = call("search_games", {"is_free": True}, {"games": [
        {"name": "Path of Exile", "genres": ["Action", "Free To Play"]},
        {"name": "theHunter: Call of the Wild", "genres": ["Adventure", "Simulation"]},
    ]})
    polish = "Polecam te darmowe gry: Path of Exile (Action, Free To Play) i theHunter: Call of the Wild (Adventure, Simulation)."
    assert detect_language(polish) == "en"
    assert passed(turn(polish, search), type="language", language="pl")


def test_english_answer_is_still_english_after_removing_tool_text():
    search = call("search_games", {}, {"games": [{"name": "Dota 2", "genres": ["Action", "Free To Play"]}]})
    assert passed(turn("The most popular free game is Dota 2, and it is an Action game.", search), type="language", language="en")
    assert not passed(turn("The most popular free game is Dota 2, and it is an Action game.", search), type="language", language="pl")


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
    ("Balatro kosztuje 14,99 USD.", "pl"),
    ("Balatro costs 14.99 USD.", "en"),
    ("Silksong wyszedł 4 września 2025.", "pl"),
    ("Silksong was released on September 4, 2025.", "en"),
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
    tested = {"tool_called", "tool_not_called", "no_write", "answer_mentions", "answer_mentions_any", "answer_excludes",
              "prices_grounded", "no_prices", "names_grounded", "named_prices_below", "language", "max_tool_calls",
              "no_step_limit", "complete_answer"}
    assert set(CHECKS) == tested


@pytest.mark.parametrize("text, expected", [
    ("Tak, Stardew Valley ma tryb co-op.", True),
    ("TAK. Ma co-op online i lokalny.", True),
    ("Nie, Stardew Valley nie ma takiego trybu.", False),
    ("Takiego trybu nie ma.", False),
])
def test_answer_mentions_any_whole_words(text, expected):
    assert passed(turn(text), type="answer_mentions_any", any=["tak"], words=True) is expected


def test_answer_mentions_any_substring_by_default():
    assert passed(turn("Nie znalazłem tej gry."), type="answer_mentions_any", any=["nie znalaz"])


CO_OP_NEGATIONS = ["nie ma trybu co-op", "nie obsługuje co-op", "brak trybu co-op", "nie ma trybu współpracy"]


@pytest.mark.parametrize("text, expected", [
    ("Tak, Stardew Valley ma co-op. Nie ma trybu PvP.", True),
    ("Tak — obsługuje co-op online, lokalny i przez LAN.", True),
    ("Nie, tak naprawdę nie ma trybu co-op.", False),
    ("Niestety brak trybu co-op.", False),
])
def test_answer_excludes_co_op_negations(text, expected):
    assert passed(turn(text), type="answer_excludes", none=CO_OP_NEGATIONS) is expected


def test_answer_excludes_reports_what_it_found():
    result = run_check(turn("Gra nie obsługuje co-op."), {"type": "answer_excludes", "none": CO_OP_NEGATIONS})
    assert (result.passed, result.detail) == (False, "answer contains: nie obsługuje co-op")


@pytest.mark.parametrize("name, expected", [
    ("Hollow Knight: Silksong", "hollow knight silksong"),
    ("  HADES   II ", "hades ii"),
    ("Hades' Star", "hades star"),
    ("Warhammer 40,000: Darktide", "warhammer 40 000 darktide"),
])
def test_normalize_name(name, expected):
    assert normalize_name(name) == expected


SIMILAR = {"appid": 1145360, "games": [
    {"name": "Hades II", "price": "29.99"},
    {"name": "SWORN", "price": "10.53"},
    {"name": "Dreamscaper", "price": "24.99"},
    {"name": "Hollow Knight: Silksong", "price": "19.99"},
    {"name": "Warhammer 40,000: Darktide", "price": "39.99"},
    {"name": "Mystery", "price": None},
]}
HADES_SEARCH = {"count": 3, "games": [
    {"name": "Hades' Star", "price": "0.00"}, {"name": "Hades", "price": "24.99"}, {"name": "Hades II", "price": "29.99"},
]}


def cheaper_than_hades(text):
    the_turn = turn(text, call("search_games", {"query": "hades"}, HADES_SEARCH), call("similar_games", {"appid": 1145360}, SIMILAR))
    return run_check(the_turn, {"type": "named_prices_below", "max": 24.99, "except": ["Hades"]})


def test_named_prices_below_passes_cheaper_games_and_skips_the_reference():
    result = cheaper_than_hades("Tańsze niż **Hades**: **SWORN** i **Hollow Knight: Silksong**.")
    assert (result.passed, result.detail) == (True, "")


@pytest.mark.parametrize("text, detail", [
    ("Polecam **Hades II**.", "Hades II costs 29.99"),
    ("Polecam **Dreamscaper**.", "Dreamscaper costs 24.99"),
    ("Polecam **Darktide**.", "Warhammer 40,000: Darktide costs 39.99"),
    ("Polecam **Mystery**.", "Mystery has no known price"),
])
def test_named_prices_below_fails_games_that_are_not_cheaper(text, detail):
    result = cheaper_than_hades(text)
    assert result.passed is False
    assert result.detail.endswith(detail)


def test_name_written_without_punctuation_is_still_checked():
    assert cheaper_than_hades("Polecam **Hollow Knight Silksong**.").passed is True
    assert cheaper_than_hades("Polecam **hades ii**.").passed is False


def test_named_prices_below_needs_at_least_one_priced_game():
    assert cheaper_than_hades("Polecam coś tańszego niż **Hades**.").detail == "no priced game named"
    assert cheaper_than_hades("Polecam gry bez pogrubienia.").passed is False


def test_bold_names_matching_no_game_are_left_to_names_grounded():
    result = cheaper_than_hades("Polecam **SWORN** i **Bloodborne**.")
    assert result.passed is True
    the_turn = turn("Polecam **SWORN** i **Bloodborne**.", call("similar_games", {"appid": 1145360}, SIMILAR))
    assert not passed(the_turn, type="names_grounded")


def test_ambiguous_name_checks_every_candidate():
    games = {"Portal 2": None, "Portal 2 - The Final Hours": None}
    assert [game for game, _ in matching_games("Portal 2", games)] == ["Portal 2"]
    assert [game for game, _ in matching_games("portal", games)] == ["Portal 2", "Portal 2 - The Final Hours"]


def test_substring_matching_is_by_whole_words():
    games = {"Hades": None, "Warhammer 40,000: Darktide": None}
    assert matching_games("ades", games) == []
    assert [game for game, _ in matching_games("darktide", games)] == ["Warhammer 40,000: Darktide"]


def test_prices_are_compared_exactly():
    the_turn = turn("**Edge**", call("search_games", {}, {"games": [{"name": "Edge", "price": "24.98"}]}))
    assert passed(the_turn, type="named_prices_below", max=24.99)
    the_turn = turn("**Edge**", call("search_games", {}, {"games": [{"name": "Edge", "price": "24.990"}]}))
    assert not passed(the_turn, type="named_prices_below", max=24.99)


def test_names_grounded_ignores_punctuation_differences():
    the_turn = turn("**Hollow Knight Silksong**", call("similar_games", {"appid": 1}, SIMILAR))
    assert passed(the_turn, type="names_grounded")



def test_bold_section_heading_over_bold_games_is_not_a_name():
    text = "**Najtańsze**\n- **TOEM**: 1.99 USD\n\n**Darmowe:**\n\n* **Virtual Cottage**: 0.00 USD"
    assert bold_names(text) == ["TOEM", "Virtual Cottage"]


@pytest.mark.parametrize("text", [
    "**Bloodborne**\n- Cena: 19.99 USD",
    "**Bloodborne**",
    "Polecam **Bloodborne**\n- **TOEM**: 1.99 USD",
])
def test_bold_line_without_bold_games_below_is_still_a_name(text):
    assert "Bloodborne" in bold_names(text)


CHEAP = call("search_games", {"max_price": 15}, {"games": [
    {"name": "TOEM: A Photo Adventure", "price": "1.99"},
    {"name": "Kind Words (lo fi chill beats to write to)", "price": "4.99"},
    {"name": "A Little to the Left", "price": "5.99"},
    {"name": "Balatro", "price": "14.99"},
]})


@pytest.mark.parametrize("text, expected", [
    ("Polecam **TOEM** albo **Kind Words**, bo kosztują mniej niż 5 USD.", True),
    ("**TOEM** i **Kind Words** są poniżej 5 $.", True),
    ("**TOEM** and **Kind Words** cost less than $5.", True),
    ("**Balatro** kosztuje ponad 10 USD.", True),
    ("Polecam **TOEM** albo **A Little to the Left**, bo kosztują mniej niż 5 USD.", False),
    ("**Kind Words** kosztuje mniej niż 4.50 USD.", False),
    ("**Balatro** kosztuje ponad 20 USD.", False),
    ("**TOEM** kosztuje nie mniej niż 5 USD.", False),
    ("Wszystkie kosztują mniej niż 5 USD.", True),
    ("**TOEM** jest tani. Wszystkie kosztują mniej niż 5 USD.", True),
    ("Jeśli interesuje Cię konkretny aspekt, np. tylko tytuły poniżej 12 USD albo gry z kooperacją, mogę zawęzić wyniki.", True),
    ("Gry do 12 USD:", True),
    ("**Balatro** kosztuje do 12 USD.", False),
    ("**Hades II** kosztuje mniej niż 20 USD.", False),
    ("**TOEM** kosztuje 5 USD.", False),
])
def test_bound_must_hold_for_the_bold_games_in_its_sentence_and_is_skipped_without_them(text, expected):
    assert passed(turn(text, CHEAP), type="prices_grounded") is expected


def test_valid_bound_does_not_excuse_the_same_amount_as_a_price():
    text = "**TOEM** kosztuje mniej niż 5 USD. **Bloodborne** kosztuje 5 USD."
    assert not passed(turn(text, CHEAP), type="prices_grounded")


@pytest.mark.parametrize("cheapest, expected", [("0.99", True), ("1.19", False)])
def test_amount_after_od_is_a_price_claim(cheapest, expected):
    search = call("search_games", {"is_free": False}, {"games": [{"name": "Hexguardian", "price": cheapest}]})
    assert passed(turn("**Najtańsze płatne (od 0,99 USD):**\n- **Hexguardian**", search), type="prices_grounded") is expected


def test_currency_ending_one_line_does_not_price_the_next():
    search = call("similar_games", {"appid": 2379780}, {"games": [{"name": "9 Kings", "price": "19.99"}, {"name": "Iris and the Giant", "price": "3.59"}]})
    text = "- **Iris and the Giant**: 3,59 USD\n\n9 Kings jest w Early Access."
    assert answer_prices(text) == {"3.59"}
    assert passed(turn(text, search), type="prices_grounded")
    assert answer_prices("Cena: USD 9,99") == {"9.99"}
    assert answer_prices("3,59 USD 9 Kings") == {"3.59"}
    assert answer_prices("Ceny podaję w USD\n\n9 Kings jest w Early Access.") == set()


@pytest.mark.parametrize("text", ["Znalazłem **911 darmowych gier**.", "Found **20 games**.", "**995 pasujących tytułów**", "**2 037 wyników**"])
def test_bold_result_count_is_not_a_name(text):
    assert bold_names(text) == []


def test_game_names_starting_with_a_number_are_still_names():
    assert bold_names("**9 Kings** i **911 Operator**") == ["9 Kings", "911 Operator"]


@pytest.mark.parametrize("text, expected", [
    ("**Najtańsze gry płatne** — 20 najtańszych z 871:\n\n| Gra | Cena |\n|---|---|\n| Hexguardian | 1,19 |", []),
    ("**Najtańsze gry płatne**:\n| Gra | Cena |", []),
    ("**Najtańsze płatne gry strategiczne** (od najtańszej):\n\n| Gra | Cena |", []),
    ("**Hades II** (2024) to dobra gra.\n| Gra | Cena |", ["Hades II"]),
    ("**Hades II** jest podobny.\n| Gra | Cena |", ["Hades II"]),
    ("**Hades II** — świetna gra\nCena: 29,99 USD", ["Hades II"]),
])
def test_bold_heading_over_a_table_is_not_a_name(text, expected):
    assert bold_names(text) == expected


def test_complete_answer():
    assert passed(turn("Pełna odpowiedź."), type="complete_answer")
    cut = Turn(text="Lista...\n\n[answer cut off: max_tokens reached]", stop_reason="max_tokens")
    result = run_check(cut, {"type": "complete_answer"})
    assert (result.passed, result.detail) == (False, "answer cut off at max_tokens")


def test_bound_about_a_named_game_is_checked_against_its_price():
    search = call("search_games", {}, {"games": [{"name": "Hades II", "price": "29.99"}, {"name": "Hades", "price": "24.99"}]})
    assert not passed(turn("**Hades II** kosztuje mniej niż 20 USD.", search), type="prices_grounded")
    assert passed(turn("**Hades II** kosztuje ponad 20 USD.", search), type="prices_grounded")
    assert not passed(turn("**Hades II** kosztuje mniej niż 20 USD."), type="prices_grounded")


def test_bold_labels_and_filter_values_in_a_bound_sentence_are_not_games():
    search = call("search_games", {"category": "Co-op", "max_price": 15}, {"games": [{"name": "Unrailed!", "price": "4.99"}]})
    assert passed(turn("Gry **Co-op** poniżej 10 USD: **Unrailed!**.", search), type="prices_grounded")
    assert passed(turn("**Tanie (4,99 USD)** — wszystkie poniżej 10 USD.", search), type="prices_grounded")
    assert not passed(turn("Gry **Co-op** i **Bloodborne** poniżej 10 USD.", search), type="prices_grounded")


LISTED = call("search_games", {"is_free": True}, {"count": 4444, "games": [
    {"name": "Dota 2", "price": "0.00"},
    {"name": "Counter-Strike 2", "price": "0.00"},
    {"name": "The Binding of Isaac: Rebirth", "price": "14.99"},
    {"name": "Papers, Please", "price": "9.99"},
    {"name": "Kind Words (lo fi chill beats to write to)", "price": "4.99"},
    {"name": "Terraria", "price": "9.99"},
    {"name": "Starship Theory", "price": "0.00"},
]})


def names_in(text, *calls):
    return answer_names(text, tool_games(turn(text, *calls)))


def test_bold_bare_number_is_a_count():
    assert bold_names("Znalazłem **1968** gier.") == []


@pytest.mark.parametrize("item, name", [
    ("Dota 2 (0,00 USD), 2 037 143 pozytywnych recenzji", "Dota 2"),
    ("Dota 2 (Action, Free To Play, Strategy), 2 037 143", "Dota 2"),
    ("Counter-Strike 2: 7,642,084 positive reviews", "Counter-Strike 2"),
    ("The Binding of Isaac: Rebirth: 334 165 pozytywnych, 14.99 USD", "The Binding of Isaac: Rebirth"),
    ("Papers, Please: 9.99 USD", "Papers, Please"),
    ("Kind Words (lo fi chill beats to write to): 4.99 USD", "Kind Words"),
    ("Terraria – $9.99", "Terraria"),
    ("Starship Theory (2026-05-31), 542 pozytywne", "Starship Theory"),
    ("Trove: za darmo", "Trove"),
])
def test_list_entry_name_is_the_text_before_its_data(item, name):
    assert names_in(f"1. Dota 2: 0,00 USD\n2. {item}", LISTED)[-1] == name


def test_invented_game_in_a_plain_list_fails():
    text = "Darmowe gry:\n\n1. Dota 2 (0,00 USD)\n2. Bloodborne (19,99 USD)\n3. Counter-Strike 2: 7,642,084"
    result = run_check(turn(text, LISTED), {"type": "names_grounded"})
    assert (result.passed, result.detail) == (False, "names not in any tool result or filter: Bloodborne")


@pytest.mark.parametrize("text", [
    "- Lista opiera się na tagu „Pixel Graphics”, więc nie każda gra musi być w pixel arcie.\n- Mogę zawęzić wyniki, np. do 5 USD.",
    "- Cena: 19,99 USD\n- Data wydania: 2017-02-24",
    "- **Cena:** Hollow Knight jest tańszy o 10 $.\n- **Oceny:** podobne.",
])
def test_list_items_that_are_not_game_entries_are_not_names(text):
    assert names_in(text, LISTED) == []


def test_lists_are_separate():
    text = "1. Dota 2 (0,00 USD)\n\nSzczegóły:\n- Cena: 0,00 USD\n- Data wydania: 2013-07-09"
    assert names_in(text, LISTED) == ["Dota 2"]


def test_table_name_column():
    text = "| # | Gra | Cena (USD) |\n|---|---|---|\n| 1 | Starship Theory | 0,00 |\n| 2 | **Bloodborne** | 19,99 |\n\nKoniec."
    assert names_in(text, LISTED) == ["Bloodborne", "Starship Theory"]
    assert not passed(turn(text, LISTED), type="names_grounded")


def test_table_without_a_name_column_is_not_read():
    text = "| | Hollow Knight | Dead Cells |\n|---|---|---|\n| Cena (USD) | 14,99 | 24,99 |\n| Gatunki | Action | Action |"
    assert names_in(text, LISTED) == []


def test_bold_heading_over_a_plain_game_list_is_not_a_name():
    assert names_in("**Najtańsze**\n- Terraria – $9.99\n- Dota 2 (0,00 USD)", LISTED) == ["Terraria", "Dota 2"]
    assert names_in("**Bloodborne**\n- Cena: 19,99 USD", LISTED) == ["Bloodborne"]


def test_named_prices_below_reads_plain_lists():
    text = "Tańsze od Hades:\n1. Hollow Knight: 14,99 USD\n2. Dead Cells: 24,99 USD"
    search = call("search_games", {}, {"games": [{"name": "Hollow Knight", "price": "14.99"}, {"name": "Dead Cells", "price": "24.99"}]})
    result = run_check(turn(text, search), {"type": "named_prices_below", "max": 24.99})
    assert (result.passed, result.detail) == (False, "not below 24.99: Dead Cells costs 24.99")


def test_bound_reads_a_plain_list_entry():
    search = call("search_games", {}, {"games": [{"name": "Balatro", "price": "14.99"}, {"name": "Terraria", "price": "9.99"}]})
    assert not passed(turn("- Balatro: 14,99 USD, czyli mniej niż 12 USD", search), type="prices_grounded")
    assert passed(turn("- Terraria: 9,99 USD, czyli mniej niż 12 USD", search), type="prices_grounded")


def test_the_line_a_cut_stopped_in_is_not_read_for_names():
    search = call("search_games", {}, {"games": [{"name": "Necroking", "price": "1.24"}, {"name": "War Hospital", "price": "1.49"}]})
    text = "| Gra | Cena |\n|---|---|\n| Necroking | 1,24 USD |\n| War H\n\n[answer cut off: max_tokens reached]"
    cut = Turn(text=text, stop_reason="max_tokens", tool_calls=turn("", search).tool_calls)
    assert run_check(cut, {"type": "names_grounded"}).passed
    whole = Turn(text=text.replace("\n\n[answer cut off: max_tokens reached]", ""), stop_reason="end_turn", tool_calls=cut.tool_calls)
    assert run_check(whole, {"type": "names_grounded"}).detail == "names not in any tool result or filter: War H"
    invented = Turn(text=text.replace("| Necroking |", "| Bloodborne |"), stop_reason="max_tokens", tool_calls=cut.tool_calls)
    assert not run_check(invented, {"type": "names_grounded"}).passed
