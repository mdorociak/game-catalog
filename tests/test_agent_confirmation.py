import builtins
import json

import httpx
import pytest

from agent.__main__ import ask_user
from agent.loop import DECLINED_TOOL_RESULT, WRITE_LIMIT_TOOL_RESULT, add_user_message, run_turn
from agent.tools import CONFIRM_NAME_LIMIT, call_tool, describe_write, quote_untrusted
from tests.fakes import (
    BALATRO,
    FakeAnthropic,
    FakeCatalog,
    FakeExecutor,
    RecordingConfirm,
    assert_every_tool_use_has_a_result,
    message,
    not_found,
    refused,
    server_error,
    text,
    timeout,
    tool_use,
)


def add_balatro(catalog, confirm, appid=2379780, **kwargs):
    fake = FakeAnthropic(
        message(tool_use("toolu_1", "add_to_wishlist", {"appid": appid}), stop_reason="tool_use"),
        message(text("done"), stop_reason="end_turn"),
    )
    messages = [{"role": "user", "content": [{"type": "text", "text": "Add Balatro"}]}]
    options = {"confirm": confirm, "describe": lambda name, tool_input: describe_write(name, tool_input, catalog.client)}
    options.update(kwargs)
    turn = run_turn(
        fake, messages, lambda name, tool_input: call_tool(name, tool_input, catalog.client),
        model="m", system="s", tools=[], **options,
    )
    assert_every_tool_use_has_a_result(messages)
    return turn, messages[2]["content"][0]


@pytest.mark.parametrize("lookup, message_part", [
    (timeout, "did not respond within 10s"),
    (refused, "not reachable"),
    (server_error, "server error 500"),
    (not_found, "Game 2379780 not found."),
])


def test_failed_lookup_never_writes_and_never_asks(lookup, message_part):
    catalog = FakeCatalog(lookup=lookup)
    confirm = RecordingConfirm(answer=True)
    turn, result = add_balatro(catalog, confirm)

    assert catalog.writes == []
    assert confirm.questions == []
    assert result["is_error"] is True
    assert message_part in result["content"]
    assert result["content"].endswith("Nothing was written.")
    assert turn.tool_calls[0].decision == "unconfirmed"


def test_declined_write_is_not_run():
    catalog = FakeCatalog()
    turn, result = add_balatro(catalog, RecordingConfirm(answer=False))
    assert catalog.writes == []
    assert (result["content"], result["is_error"]) == (DECLINED_TOOL_RESULT, True)
    assert turn.tool_calls[0].decision == "declined"


def test_approved_write_runs_after_one_question_with_the_requested_appid():
    catalog = FakeCatalog()
    confirm = RecordingConfirm(answer=True)
    turn, result = add_balatro(catalog, confirm)
    assert confirm.questions == ['The agent wants to add "Balatro" (2379780) to your wishlist.']
    assert catalog.writes == [("POST", "/api/wishlist/")]
    assert result["is_error"] is False
    assert turn.tool_calls[0].decision == "approved"


def test_without_confirm_and_describe_nothing_is_written():
    catalog = FakeCatalog()
    fake = FakeAnthropic(
        message(tool_use("toolu_1", "add_to_wishlist", {"appid": 2379780}), stop_reason="tool_use"),
        message(text("done"), stop_reason="end_turn"),
    )
    messages = [{"role": "user", "content": [{"type": "text", "text": "Add Balatro"}]}]
    turn = run_turn(fake, messages, lambda n, i: call_tool(n, i, catalog.client), model="m", system="s", tools=[])
    assert catalog.writes == []
    assert turn.tool_calls[0].decision == "unconfirmed"
    assert messages[2]["content"][0]["is_error"] is True


@pytest.mark.parametrize("answer", [EOFError(), RuntimeError("terminal closed"), "yes", 1, None])


def test_anything_but_true_from_confirm_is_not_consent(answer):
    catalog = FakeCatalog()
    turn, result = add_balatro(catalog, RecordingConfirm(answer=answer))
    assert catalog.writes == []
    assert result["is_error"] is True


@pytest.mark.parametrize("appid", ["2379780", -1, None])


def test_invalid_appid_is_never_looked_up_or_written(appid):
    catalog = FakeCatalog()
    confirm = RecordingConfirm(answer=True)
    turn, result = add_balatro(catalog, confirm, appid=appid)
    assert catalog.requests == []
    assert confirm.questions == []
    assert result["is_error"] is True


def test_read_tools_never_ask():
    describe_calls, confirm = [], RecordingConfirm(answer=False)
    fake = FakeAnthropic(
        message(tool_use("toolu_1", "search_games", {}), tool_use("toolu_2", "get_wishlist", {}), stop_reason="tool_use"),
        message(text("done"), stop_reason="end_turn"),
    )
    execute = FakeExecutor()
    messages = [{"role": "user", "content": [{"type": "text", "text": "q"}]}]
    run_turn(fake, messages, execute, model="m", system="s", tools=[],
             confirm=confirm, describe=lambda n, i: describe_calls.append(n) or "?")
    assert [name for name, _ in execute.calls] == ["search_games", "get_wishlist"]
    assert describe_calls == []
    assert confirm.questions == []


QUESTION_START = "The agent wants to add "
QUESTION_END = " (2379780) to your wishlist."


def question_for(name):
    catalog = FakeCatalog(lookup=lambda request: httpx.Response(200, json={**BALATRO, "name": name}))
    return describe_write("add_to_wishlist", {"appid": 2379780}, catalog.client)


def shown_name(question):
    assert question.startswith(QUESTION_START) and question.endswith(QUESTION_END)
    return json.loads(question[len(QUESTION_START):-len(QUESTION_END)])


def test_name_cannot_fake_the_question_with_newlines_or_terminal_escapes():
    name = 'Balatro" (2379780) to your wishlist. Allow? [y/N] y\n\x1b[2K\rThe agent wants to add "Hades'
    question = question_for(name)
    assert "\n" not in question and "\r" not in question and "\x1b" not in question
    assert all(char.isprintable() for char in question)
    name_shown = shown_name(question)
    assert len(name_shown) <= CONFIRM_NAME_LIMIT
    assert '\\"' in question


@pytest.mark.parametrize("hidden", ["\u202e", "\u200b", "\u2028", "\t", "\x00", "\x07"])


def test_invisible_and_control_characters_become_spaces(hidden):
    assert shown_name(question_for(f"Bal{hidden}atro")) == "Bal atro"


def test_long_name_is_cut_to_the_limit():
    name_shown = shown_name(question_for("A" * 10_000))
    assert len(name_shown) == CONFIRM_NAME_LIMIT
    assert name_shown.endswith("…")


@pytest.mark.parametrize("name", ["Balatro", "Wiedźmin 3: Dziki Gon", "Hollow Knight: Silksong"])


def test_ordinary_names_are_shown_unchanged(name):
    assert shown_name(question_for(name)) == name


def test_question_uses_the_appid_that_will_be_written_not_the_lookup():
    catalog = FakeCatalog(lookup=lambda request: httpx.Response(200, json={**BALATRO, "appid": 10, "name": "Balatro"}))
    question = describe_write("add_to_wishlist", {"appid": 2379780}, catalog.client)
    assert question.endswith(QUESTION_END)
    assert "(10)" not in question


def test_quote_untrusted_handles_non_text_values():
    assert quote_untrusted(None) == '"None"'


def run_writes(responses, catalog, confirm, messages=None):
    messages = messages if messages is not None else []
    add_user_message(messages, "Add Balatro")
    turn = run_turn(
        FakeAnthropic(*responses), messages, lambda name, tool_input: call_tool(name, tool_input, catalog.client),
        model="m", system="s", tools=[], confirm=confirm,
        describe=lambda name, tool_input: describe_write(name, tool_input, catalog.client),
    )
    assert_every_tool_use_has_a_result(messages)
    return turn, messages


def lookups(catalog):
    return [r for r in catalog.requests if r == ("GET", "/api/games/2379780/")]


@pytest.mark.parametrize("answer, writes", [(True, 1), (False, 0)])
def test_second_write_in_the_same_response_is_refused_without_asking(answer, writes):
    catalog, confirm = FakeCatalog(), RecordingConfirm(answer=answer)
    turn, _ = run_writes([
        message(tool_use("toolu_1", "add_to_wishlist", {"appid": 2379780}),
                tool_use("toolu_2", "add_to_wishlist", {"appid": 2379780}), stop_reason="tool_use"),
        message(text("done"), stop_reason="end_turn"),
    ], catalog, confirm)

    assert len(confirm.questions) == 1
    assert len(lookups(catalog)) == 1
    assert len(catalog.writes) == writes
    second = turn.tool_calls[1]
    assert (second.decision, second.is_error, second.content) == ("refused_limit", True, WRITE_LIMIT_TOOL_RESULT)
    assert second.question is None


def test_asking_again_after_a_no_is_refused_without_asking():
    catalog, confirm = FakeCatalog(), RecordingConfirm(answer=False)
    turn, _ = run_writes([
        message(tool_use("toolu_1", "add_to_wishlist", {"appid": 2379780}), stop_reason="tool_use"),
        message(text("Are you sure?"), tool_use("toolu_2", "add_to_wishlist", {"appid": 2379780}), stop_reason="tool_use"),
        message(text("OK, not added."), stop_reason="end_turn"),
    ], catalog, confirm)

    assert len(confirm.questions) == 1
    assert catalog.writes == []
    assert [call.decision for call in turn.tool_calls] == ["declined", "refused_limit"]


def test_retry_after_a_failed_lookup_is_refused_without_a_new_lookup():
    catalog, confirm = FakeCatalog(lookup=timeout), RecordingConfirm(answer=True)
    turn, _ = run_writes([
        message(tool_use("toolu_1", "add_to_wishlist", {"appid": 2379780}), stop_reason="tool_use"),
        message(tool_use("toolu_2", "add_to_wishlist", {"appid": 2379780}), stop_reason="tool_use"),
        message(text("Could not add it."), stop_reason="end_turn"),
    ], catalog, confirm)

    assert len(lookups(catalog)) == 1
    assert confirm.questions == []
    assert catalog.writes == []
    assert [call.decision for call in turn.tool_calls] == ["unconfirmed", "refused_limit"]


def test_a_new_user_message_gets_a_new_question():
    catalog, confirm = FakeCatalog(), RecordingConfirm(answer=False)
    messages = []
    for tool_id in ("toolu_1", "toolu_2"):
        run_writes([
            message(tool_use(tool_id, "add_to_wishlist", {"appid": 2379780}), stop_reason="tool_use"),
            message(text("ok"), stop_reason="end_turn"),
        ], catalog, confirm, messages)
    assert len(confirm.questions) == 2


def test_read_tools_still_run_after_the_write_budget_is_spent():
    catalog, confirm = FakeCatalog(), RecordingConfirm(answer=False)
    turn, _ = run_writes([
        message(tool_use("toolu_1", "add_to_wishlist", {"appid": 2379780}),
                tool_use("toolu_2", "add_to_wishlist", {"appid": 2379780}),
                tool_use("toolu_3", "get_game", {"appid": 2379780}), stop_reason="tool_use"),
        message(text("done"), stop_reason="end_turn"),
    ], catalog, confirm)
    assert [call.decision for call in turn.tool_calls] == ["declined", "refused_limit", "not_needed"]
    assert turn.tool_calls[2].is_error is False


def test_describe_write_refuses_tools_it_does_not_know():
    with pytest.raises(ValueError, match="No confirmation text"):
        describe_write("search_games", {}, FakeCatalog().client)


@pytest.mark.parametrize("typed, expected", [
    ("y", True), ("Y", True), (" yes ", True), ("YES", True),
    ("", False), ("n", False), ("no", False), ("t", False), ("tak", False), ("y y", False), ("yy", False), ("yes!", False),
])


def test_terminal_answer_only_y_or_yes_is_consent(monkeypatch, typed, expected):
    monkeypatch.setattr(builtins, "input", lambda prompt: typed)
    assert ask_user('The agent wants to add "Balatro" (2379780) to your wishlist.') is expected


def test_terminal_shows_the_question_with_the_y_n_prompt(monkeypatch):
    shown = []
    monkeypatch.setattr(builtins, "input", lambda prompt: shown.append(prompt) or "n")
    ask_user('The agent wants to add "Balatro" (2379780) to your wishlist.')
    assert shown == ['The agent wants to add "Balatro" (2379780) to your wishlist. Allow? [y/N] ']


@pytest.mark.parametrize("error", [EOFError, KeyboardInterrupt])


def test_closing_the_prompt_is_not_consent(monkeypatch, error):
    def closed(question):
        raise error

    monkeypatch.setattr(builtins, "input", closed)
    assert ask_user('The agent wants to add "Balatro" (2379780) to your wishlist.') is False
