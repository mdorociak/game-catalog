import copy

import pytest
from anthropic.types import Message, TextBlock, ToolUseBlock, Usage

from agent.loop import (
    CUT_OFF_NOTE,
    CUT_OFF_TOOL_RESULT,
    LAST_STEP_NOTE,
    STEP_LIMIT_TOOL_RESULT,
    add_user_message,
    checkpoint,
    load_system_prompt,
    rollback,
    run_turn,
)


def text(value):
    return TextBlock(type="text", text=value)


def tool_use(tool_id, name, tool_input):
    return ToolUseBlock(type="tool_use", id=tool_id, name=name, input=tool_input)


def message(*blocks, stop_reason, input_tokens=100, output_tokens=10):
    return Message(
        id="msg", type="message", role="assistant", model="fake",
        content=list(blocks), stop_reason=stop_reason, stop_sequence=None,
        usage=Usage(input_tokens=input_tokens, output_tokens=output_tokens),
    )


class FakeAnthropic:
    def __init__(self, *responses):
        self.responses = list(responses)
        self.requests: list[dict] = []
        self.messages = self

    def create(self, **kwargs):
        self.requests.append(copy.deepcopy(kwargs))
        if not self.responses:
            raise AssertionError("the loop called the model more times than scripted")
        return self.responses.pop(0)


class FakeExecutor:
    def __init__(self, results=None):
        self.results = results or {}
        self.calls: list[tuple[str, dict]] = []

    def __call__(self, name, tool_input):
        self.calls.append((name, tool_input))
        return self.results.get(name, (f'{{"tool": "{name}"}}', False))


def ask(fake, question="Find roguelikes", execute=None, **kwargs):
    messages = []
    add_user_message(messages, question)
    turn = run_turn(
        fake, messages, execute or FakeExecutor(),
        model="fake-model", system="SYSTEM", tools=[{"name": "t"}], **kwargs,
    )
    return turn, messages


def assert_every_tool_use_has_a_result(messages):
    for index, entry in enumerate(messages):
        if entry["role"] != "assistant":
            continue
        ids = [block.id for block in entry["content"] if block.type == "tool_use"]
        if not ids:
            continue
        following = messages[index + 1]
        assert following["role"] == "user"
        result_ids = [block["tool_use_id"] for block in following["content"] if block["type"] == "tool_result"]
        assert result_ids == ids
        kinds = [block["type"] for block in following["content"]]
        assert kinds == sorted(kinds, key=lambda kind: kind != "tool_result")


def test_plain_answer_is_one_model_call():
    fake = FakeAnthropic(message(text("Hades is a roguelike."), stop_reason="end_turn"))
    turn, messages = ask(fake)
    assert turn.text == "Hades is a roguelike."
    assert turn.steps == 1
    assert turn.hit_step_limit is False
    assert [m["role"] for m in messages] == ["user", "assistant"]


def test_request_carries_model_system_tools_and_max_tokens():
    fake = FakeAnthropic(message(text("ok"), stop_reason="end_turn"))
    ask(fake, max_tokens=321)
    request = fake.requests[0]
    assert request["model"] == "fake-model"
    assert request["system"] == "SYSTEM"
    assert request["tools"] == [{"name": "t"}]
    assert request["max_tokens"] == 321


def test_tool_result_answers_the_same_tool_use_id():
    fake = FakeAnthropic(
        message(text("Let me search."), tool_use("toolu_1", "search_games", {"tag": "Roguelike"}), stop_reason="tool_use"),
        message(text("Found Hades."), stop_reason="end_turn"),
    )
    execute = FakeExecutor({"search_games": ('{"count": 1}', False)})
    turn, messages = ask(fake, execute=execute)

    assert execute.calls == [("search_games", {"tag": "Roguelike"})]
    assert turn.text == "Found Hades."
    assert turn.steps == 2
    second_request = fake.requests[1]["messages"]
    assert second_request[-1] == {
        "role": "user",
        "content": [{"type": "tool_result", "tool_use_id": "toolu_1", "content": '{"count": 1}', "is_error": False}],
    }


def test_assistant_content_is_kept_unchanged():
    response = message(tool_use("toolu_1", "get_game", {"appid": 1}), stop_reason="tool_use")
    fake = FakeAnthropic(response, message(text("done"), stop_reason="end_turn"))
    _, messages = ask(fake)
    assert messages[1] == {"role": "assistant", "content": response.content}


def test_two_tool_uses_give_two_results_in_one_message():
    fake = FakeAnthropic(
        message(
            tool_use("toolu_a", "get_game", {"appid": 1145360}),
            tool_use("toolu_b", "similar_games", {"appid": 1145360}),
            stop_reason="tool_use",
        ),
        message(text("Here you go."), stop_reason="end_turn"),
    )
    execute = FakeExecutor({"get_game": ("Game 1145360 not found.", True)})
    turn, messages = ask(fake, execute=execute)

    assert [name for name, _ in execute.calls] == ["get_game", "similar_games"]
    results = messages[2]["content"]
    assert messages[2]["role"] == "user"
    assert [(r["tool_use_id"], r["is_error"]) for r in results] == [("toolu_a", True), ("toolu_b", False)]
    assert [call.is_error for call in turn.tool_calls] == [True, False]
    assert_every_tool_use_has_a_result(messages)


def test_identical_tool_calls_are_both_run_and_answered():
    same = {"is_free": True}
    fake = FakeAnthropic(
        message(tool_use("toolu_1", "search_games", same), tool_use("toolu_2", "search_games", same), stop_reason="tool_use"),
        message(text("ok"), stop_reason="end_turn"),
    )
    execute = FakeExecutor()
    _, messages = ask(fake, execute=execute)
    assert len(execute.calls) == 2
    assert [r["tool_use_id"] for r in messages[2]["content"]] == ["toolu_1", "toolu_2"]


def test_usage_is_summed_over_all_steps():
    fake = FakeAnthropic(
        message(tool_use("toolu_1", "list_tags", {}), stop_reason="tool_use", input_tokens=2400, output_tokens=50),
        message(text("ok"), stop_reason="end_turn", input_tokens=3100, output_tokens=200),
    )
    turn, _ = ask(fake)
    assert (turn.input_tokens, turn.output_tokens) == (5500, 250)


def test_on_tool_call_reports_each_call_with_its_duration():
    seen = []
    fake = FakeAnthropic(
        message(tool_use("toolu_1", "get_wishlist", {}), stop_reason="tool_use"),
        message(text("ok"), stop_reason="end_turn"),
    )
    ask(fake, on_tool_call=seen.append)
    assert [(call.name, call.input) for call in seen] == [("get_wishlist", {})]
    assert seen[0].seconds >= 0


def test_last_step_forces_a_text_answer_from_the_results_so_far():
    fake = FakeAnthropic(
        message(tool_use("toolu_0", "search_games", {"query": "hades"}), stop_reason="tool_use"),
        message(tool_use("toolu_1", "similar_games", {"appid": 1145360}), stop_reason="tool_use"),
        message(text("From what I found: Balatro."), stop_reason="end_turn"),
    )
    execute = FakeExecutor()
    turn, messages = ask(fake, execute=execute, max_steps=3)

    assert [request.get("tool_choice") for request in fake.requests] == [None, None, {"type": "none"}]
    assert all(request["tools"] == [{"name": "t"}] for request in fake.requests)
    assert len(execute.calls) == 2
    assert turn.text == "From what I found: Balatro."
    assert turn.hit_step_limit is True
    last_user = fake.requests[2]["messages"][-1]["content"]
    assert [block["type"] for block in last_user] == ["tool_result", "text"]
    assert last_user[-1]["text"] == LAST_STEP_NOTE
    assert_every_tool_use_has_a_result(messages)


def test_answer_before_the_last_step_has_not_hit_the_limit():
    fake = FakeAnthropic(
        message(tool_use("toolu_0", "search_games", {}), stop_reason="tool_use"),
        message(text("done"), stop_reason="end_turn"),
    )
    turn, _ = ask(fake, max_steps=3)
    assert turn.steps == 2
    assert turn.hit_step_limit is False
    assert all("tool_choice" not in request for request in fake.requests)


def test_single_step_forces_text_without_a_note():
    fake = FakeAnthropic(message(text("ok"), stop_reason="end_turn"))
    ask(fake, max_steps=1)
    assert fake.requests[0]["tool_choice"] == {"type": "none"}
    assert fake.requests[0]["messages"][-1]["content"] == [{"type": "text", "text": "Find roguelikes"}]


def test_default_step_limit_is_8_with_the_last_call_forced_to_text():
    fake = FakeAnthropic(
        *[message(tool_use(f"toolu_{i}", "search_games", {}), stop_reason="tool_use") for i in range(7)],
        message(text("done"), stop_reason="end_turn"),
    )
    turn, _ = ask(fake)
    assert turn.steps == 8
    assert "tool_choice" not in fake.requests[6]
    assert fake.requests[7]["tool_choice"] == {"type": "none"}


def test_tool_use_on_the_last_step_is_not_run():
    fake = FakeAnthropic(*[
        message(tool_use(f"toolu_{i}", "search_games", {}), stop_reason="tool_use") for i in range(3)
    ])
    execute = FakeExecutor()
    turn, messages = ask(fake, execute=execute, max_steps=3)
    assert turn.steps == 3
    assert len(execute.calls) == 2
    assert turn.text.startswith("I stopped after 3 steps without")
    assert turn.hit_step_limit is True
    assert messages[-1]["content"] == [
        {"type": "tool_result", "tool_use_id": "toolu_2", "content": STEP_LIMIT_TOOL_RESULT, "is_error": True}
    ]
    assert_every_tool_use_has_a_result(messages)


def test_text_next_to_a_tool_use_on_the_last_step_is_kept():
    fake = FakeAnthropic(message(
        text("Here's what I found: Balatro. Let me check one more thing."),
        tool_use("toolu_1", "get_game", {"appid": 2379780}),
        stop_reason="tool_use",
    ))
    execute = FakeExecutor()
    turn, messages = ask(fake, execute=execute, max_steps=1)
    assert turn.text == "Here's what I found: Balatro. Let me check one more thing."
    assert turn.hit_step_limit is True
    assert execute.calls == []
    assert_every_tool_use_has_a_result(messages)


def test_write_on_the_last_step_is_never_executed():
    fake = FakeAnthropic(message(tool_use("toolu_1", "add_to_wishlist", {"appid": 70}), stop_reason="tool_use"))
    execute = FakeExecutor()
    turn, messages = ask(fake, execute=execute, max_steps=1)
    assert execute.calls == []
    assert turn.tool_calls == []
    assert turn.text.startswith("I stopped after 1 step without")
    assert_every_tool_use_has_a_result(messages)


def test_question_after_step_limit_joins_the_trailing_tool_results():
    fake = FakeAnthropic(message(tool_use("toolu_1", "search_games", {}), stop_reason="tool_use"))
    _, messages = ask(fake, max_steps=1)
    add_user_message(messages, "Try again")
    assert [m["role"] for m in messages] == ["user", "assistant", "user"]
    assert [block["type"] for block in messages[-1]["content"]] == ["tool_result", "text"]


@pytest.mark.parametrize("max_steps", [0, -1])
def test_max_steps_below_1_is_a_programming_error(max_steps):
    fake = FakeAnthropic()
    with pytest.raises(ValueError, match="max_steps must be at least 1"):
        ask(fake, max_steps=max_steps)
    assert fake.requests == []


def test_max_tokens_marks_the_answer_as_cut_off():
    fake = FakeAnthropic(message(text("The best roguelikes are"), stop_reason="max_tokens"))
    turn, _ = ask(fake)
    assert turn.text == f"The best roguelikes are\n\n{CUT_OFF_NOTE}"
    assert turn.stop_reason == "max_tokens"


def test_max_tokens_inside_a_tool_call_does_not_run_it():
    fake = FakeAnthropic(message(tool_use("toolu_1", "add_to_wishlist", {"appid": 70}), stop_reason="max_tokens"))
    execute = FakeExecutor()
    turn, messages = ask(fake, execute=execute)
    assert execute.calls == []
    assert messages[-1]["content"][0]["content"] == CUT_OFF_TOOL_RESULT
    assert messages[-1]["content"][0]["is_error"] is True
    assert turn.text == CUT_OFF_NOTE
    assert_every_tool_use_has_a_result(messages)


def test_empty_answer_names_the_stop_reason():
    fake = FakeAnthropic(message(stop_reason="refusal"))
    turn, _ = ask(fake)
    assert turn.text == "[no answer, stop_reason: refusal]"


def test_conversation_history_is_kept_between_questions():
    fake = FakeAnthropic(
        message(text("Hades costs 24.50 USD."), stop_reason="end_turn"),
        message(text("Yes, it is."), stop_reason="end_turn"),
    )
    messages = []
    for question in ("How much is Hades?", "Is it a roguelike?"):
        add_user_message(messages, question)
        run_turn(fake, messages, FakeExecutor(), model="m", system="s", tools=[])
    assert [m["role"] for m in fake.requests[1]["messages"]] == ["user", "assistant", "user"]


def test_rollback_restores_history_after_a_failed_question():
    messages = []
    add_user_message(messages, "first")
    messages.append({"role": "assistant", "content": [text("answer")]})
    before = copy.deepcopy(messages)
    point = checkpoint(messages)
    add_user_message(messages, "second")
    messages.append({"role": "assistant", "content": [text("partial")]})
    rollback(messages, point)
    assert messages == before


def test_rollback_removes_a_question_joined_to_tool_results():
    messages = [
        {"role": "user", "content": [{"type": "text", "text": "q"}]},
        {"role": "assistant", "content": [tool_use("toolu_1", "get_wishlist", {})]},
        {"role": "user", "content": [{"type": "tool_result", "tool_use_id": "toolu_1", "content": "[]", "is_error": False}]},
    ]
    before = copy.deepcopy(messages)
    point = checkpoint(messages)
    add_user_message(messages, "again")
    rollback(messages, point)
    assert messages == before


@pytest.mark.parametrize("rule", [
    "from tool results",
    "never from your own memory",
    "say so plainly",
    "language the user writes in",
    "wishlist",
])
def test_system_prompt_v1_covers_the_spec(rule):
    assert rule in load_system_prompt("v1")
