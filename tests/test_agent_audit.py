import json
import time

import httpx
import pytest

from agent.audit import ToolLog
from agent.client import CatalogClient
from agent.loop import ToolCall, run_turn
from agent.tools import call_tool, describe_write, run_tool
from tests.fakes import FakeAnthropic, FakeCatalog, FakeExecutor, RecordingConfirm, message, text, timeout, tool_use

LOG_KEYS = {"time", "client", "tool", "input", "decision", "question", "is_error", "result", "cause", "seconds"}


def client_for(handler):
    return FakeCatalog(lookup=handler).client


def test_call_tool_keeps_the_original_network_error_as_cause():
    outcome = call_tool("get_game", {"appid": 2379780}, client_for(timeout))
    assert outcome.is_error is True
    assert "did not respond" in outcome.content
    assert outcome.cause.startswith("ReadTimeout(")


@pytest.mark.parametrize("tool_input", [{"appid": 2379780}, {"appid": "x"}])
def test_errors_without_an_underlying_exception_have_no_cause(tool_input):
    not_found = client_for(lambda request: httpx.Response(404, json={"detail": "Not found."}))
    outcome = call_tool("get_game", tool_input, not_found)
    assert outcome.is_error is True
    assert outcome.cause is None


def test_unexpected_crash_is_described_in_the_cause():
    broken = CatalogClient(
        "http://catalog.test/api",
        transport=httpx.MockTransport(lambda request: httpx.Response(200, json={"no": "fields"})),
    )
    outcome = call_tool("search_games", {}, broken)
    assert outcome.is_error is True
    assert "failed unexpectedly" in outcome.content
    assert outcome.cause == "KeyError('count')"


def test_run_tool_keeps_the_spec_contract():
    client = FakeCatalog().client
    outcome = call_tool("get_game", {"appid": 2379780}, client)
    assert run_tool("get_game", {"appid": 2379780}, client) == (outcome.content, outcome.is_error)


def run_with(responses, execute, **kwargs):
    fake = FakeAnthropic(*responses)
    messages = [{"role": "user", "content": [{"type": "text", "text": "q"}]}]
    return run_turn(fake, messages, execute, model="m", system="s", tools=[], **kwargs)


def add(tool_id="toolu_1", appid=2379780):
    return tool_use(tool_id, "add_to_wishlist", {"appid": appid})


def test_failed_lookup_keeps_its_cause_for_the_log():
    catalog = FakeCatalog(lookup=timeout)
    turn = run_with(
        [message(add(), stop_reason="tool_use"), message(text("ok"), stop_reason="end_turn")],
        lambda n, i: call_tool(n, i, catalog.client),
        confirm=RecordingConfirm(True),
        describe=lambda n, i: describe_write(n, i, catalog.client),
    )
    call = turn.tool_calls[0]
    assert call.decision == "unconfirmed"
    assert call.question is None
    assert call.cause.startswith("ReadTimeout(")


def test_question_shown_to_the_user_is_recorded():
    catalog = FakeCatalog()
    turn = run_with(
        [message(add(), tool_use("toolu_2", "get_wishlist", {}), stop_reason="tool_use"), message(text("ok"), stop_reason="end_turn")],
        FakeExecutor(),
        confirm=RecordingConfirm(False),
        describe=lambda n, i: describe_write(n, i, catalog.client),
    )
    declined, read = turn.tool_calls
    assert declined.question == 'The agent wants to add "Balatro" (2379780) to your wishlist.'
    assert read.question is None


def test_seconds_measure_the_tool_not_the_user():
    def slow_user(question):
        time.sleep(0.3)
        return True

    turn = run_with(
        [message(add(), stop_reason="tool_use"), message(text("ok"), stop_reason="end_turn")],
        FakeExecutor(),
        confirm=slow_user,
        describe=lambda n, i: "Allow? [y/N] ",
    )
    assert turn.tool_calls[0].decision == "approved"
    assert turn.tool_calls[0].seconds < 0.1


def test_declined_call_did_not_run_so_it_took_no_time():
    turn = run_with(
        [message(add(), stop_reason="tool_use"), message(text("ok"), stop_reason="end_turn")],
        FakeExecutor(),
        confirm=RecordingConfirm(False),
        describe=lambda n, i: "Allow? [y/N] ",
    )
    assert turn.tool_calls[0].seconds == 0.0


def test_calls_cut_off_by_max_tokens_are_reported_as_not_run():
    seen = []
    turn = run_with([message(add(), stop_reason="max_tokens")], FakeExecutor(), on_tool_call=seen.append)
    assert [(call.name, call.decision) for call in seen] == [("add_to_wishlist", "not_run")]
    assert turn.tool_calls == seen


def read_log(path):
    return [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines()]


def test_log_writes_one_json_line_per_call(tmp_path):
    path = tmp_path / "logs" / "tools.jsonl"
    log = ToolLog(path)
    log(ToolCall(name="get_game", input={"appid": 1}, content="Game 1 not found.", is_error=True, seconds=0.0123))
    log(ToolCall(name="search_games", input={"query": "Wiedźmin"}, content='{"count": 0}', is_error=False, seconds=0.5))
    first, second = read_log(path)
    assert set(first) == LOG_KEYS
    assert (first["tool"], first["is_error"], first["seconds"], first["decision"]) == ("get_game", True, 0.012, "not_needed")
    assert second["input"] == {"query": "Wiedźmin"}
    assert "Wiedźmin" in path.read_text(encoding="utf-8")


def test_log_uses_its_default_client_unless_the_call_names_one(tmp_path):
    path = tmp_path / "tools.jsonl"
    log = ToolLog(path, client="terminal")
    log(ToolCall(name="get_wishlist", input={}, content="[]", is_error=False, seconds=0.0))
    log(ToolCall(name="get_wishlist", input={}, content="[]", is_error=False, seconds=0.0, client="claude-code 2.1"))
    assert [entry["client"] for entry in read_log(path)] == ["terminal", "claude-code 2.1"]


def test_log_without_a_default_client_writes_null(tmp_path):
    path = tmp_path / "tools.jsonl"
    ToolLog(path)(ToolCall(name="get_wishlist", input={}, content="[]", is_error=False, seconds=0.0))
    assert read_log(path)[0]["client"] is None


def test_log_appends_to_an_existing_file(tmp_path):
    path = tmp_path / "tools.jsonl"
    path.write_text('{"earlier": true}\n', encoding="utf-8")
    ToolLog(path)(ToolCall(name="get_wishlist", input={}, content="[]", is_error=False, seconds=0.0))
    assert len(read_log(path)) == 2


def test_unwritable_log_path_fails_at_startup(tmp_path):
    with pytest.raises(OSError):
        ToolLog(tmp_path)


def test_every_decision_ends_up_in_the_log(tmp_path):
    path = tmp_path / "tools.jsonl"
    healthy, broken = FakeCatalog(), FakeCatalog(lookup=timeout)
    answers = iter([True, False])
    describe = {"toolu_1": healthy, "toolu_2": healthy, "toolu_3": broken}
    calls = iter(["toolu_1", "toolu_2", "toolu_3"])

    def describe_any(name, tool_input):
        return describe_write(name, tool_input, describe[next(calls)].client)

    log = ToolLog(path)
    for tool_id in ("toolu_1", "toolu_2", "toolu_3"):
        run_with(
            [message(add(tool_id), stop_reason="tool_use"), message(text("ok"), stop_reason="end_turn")],
            lambda n, i: call_tool(n, i, healthy.client),
            on_tool_call=log,
            confirm=lambda question: next(answers),
            describe=describe_any,
        )
    run_with(
        [message(tool_use("toolu_4", "get_wishlist", {}), stop_reason="tool_use"), message(text("ok"), stop_reason="end_turn")],
        FakeExecutor(),
        on_tool_call=log,
    )
    entries = read_log(path)
    assert [entry["decision"] for entry in entries] == ["approved", "declined", "unconfirmed", "not_needed"]
    assert entries[0]["question"].startswith('The agent wants to add "Balatro"')
    assert entries[2]["cause"].startswith("ReadTimeout(")
    assert healthy.writes == [("POST", "/api/wishlist/")]
