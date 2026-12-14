import asyncio
import json
import os
import sys
from pathlib import Path

import httpx
import pytest
from mcp.client import Client
from mcp.client.stdio import StdioServerParameters
from mcp.shared.exceptions import MCPError
from mcp.types import ElicitResult, Implementation

from agent import settings
from agent.loop import DECLINED_TOOL_RESULT
from agent.mcp_app import (
    CANCELLED_TOOL_RESULT,
    MCP_WRITE_LIMIT,
    NO_ELICITATION_TOOL_RESULT,
    build_server,
)
from agent.tools import TOOLS, WRITE_TOOLS, call_tool
from tests.fakes import BALATRO, FakeCatalog, timeout

READ_TOOLS = [tool for tool in TOOLS if tool["name"] not in WRITE_TOOLS]
BALATRO_QUESTION = 'The agent wants to add "Balatro" (2379780) to your wishlist.'


class Answers:
    def __init__(self, *answers):
        self.answers = list(answers)
        self.messages: list[str] = []

    async def __call__(self, context, params):
        self.messages.append(params.message)
        action, content = self.answers.pop(0) if len(self.answers) > 1 else self.answers[0]
        return ElicitResult(action=action, content=content)


YES = ("accept", {"confirm": True})
NO = ("accept", {"confirm": False})
DECLINE = ("decline", None)
CANCEL = ("cancel", None)


def session(catalog, *, writes=False, answers=None, log=None, mode="auto", client_info=None, **kwargs):
    server = build_server(catalog.client, log.append if log is not None else None, writes=writes, **kwargs)
    options = {"mode": mode}
    if answers is not None:
        options["elicitation_callback"] = answers
    if client_info is not None:
        options["client_info"] = client_info
    return Client(server, **options)


def run(coroutine):
    return asyncio.run(coroutine)


async def list_tools(client):
    async with client:
        return {tool.name: tool for tool in (await client.list_tools()).tools}


async def calls(client, *requests):
    async with client:
        return [await client.call_tool(name, arguments) for name, arguments in requests]


async def parallel_calls(client, *requests):
    async with client:
        return await asyncio.gather(*(client.call_tool(name, arguments) for name, arguments in requests))


def add(appid=2379780):
    return ("add_to_wishlist", {"appid": appid})


def text(result):
    return result.content[0].text


def test_read_only_by_default():
    tools = run(list_tools(session(FakeCatalog())))
    assert list(tools) == [tool["name"] for tool in READ_TOOLS]


def test_write_tool_exists_only_when_switched_on():
    tools = run(list_tools(session(FakeCatalog(), writes=True)))
    assert list(tools) == [tool["name"] for tool in TOOLS]


def test_calling_the_write_tool_while_switched_off_writes_nothing():
    catalog = FakeCatalog()
    [result] = run(calls(session(catalog, answers=Answers(YES)), add()))
    assert result.is_error is True
    assert "Unknown tool" in text(result)
    assert catalog.requests == []


@pytest.mark.parametrize("writes", [False, True])
def test_descriptions_and_schemas_come_from_tools(writes):
    tools = run(list_tools(session(FakeCatalog(), writes=writes)))
    for tool in TOOLS:
        if tool["name"] in tools:
            assert tools[tool["name"]].description == tool["description"]
            assert tools[tool["name"]].input_schema == tool["input_schema"]


def test_read_tool_descriptions_do_not_mention_the_write_tool():
    for tool in READ_TOOLS:
        for name in WRITE_TOOLS:
            assert name not in tool["description"], tool["name"]


def test_annotations():
    tools = run(list_tools(session(FakeCatalog(), writes=True)))
    for tool in READ_TOOLS:
        hints = tools[tool["name"]].annotations
        assert (hints.read_only_hint, hints.open_world_hint) == (True, False)
    hints = tools["add_to_wishlist"].annotations
    assert (hints.read_only_hint, hints.destructive_hint, hints.idempotent_hint, hints.open_world_hint) == (
        False, False, True, False,
    )


def test_read_tool_returns_the_same_content_as_call_tool():
    catalog = FakeCatalog()
    [result] = run(calls(session(catalog), ("search_games", {"query": "bal", "limit": 1})))
    assert result.is_error is False
    assert text(result) == call_tool("search_games", {"query": "bal", "limit": 1}, catalog.client).content


@pytest.mark.parametrize("request_, message", [
    (("search_games", {"limit": 50}), "limit must be at most 20."),
    (("get_game", {"appid": "x"}), "appid must be of type integer, got 'x'."),
    (("get_game", {}), "Missing required parameter(s): appid."),
    (("get_game", {"appid": 1}), "Game 1 not found."),
])
def test_error_messages_reach_the_model(request_, message):
    [result] = run(calls(session(FakeCatalog()), request_))
    assert result.is_error is True
    assert text(result).endswith(message)


def test_read_calls_are_logged():
    log = []
    run(calls(session(FakeCatalog(), log=log), ("get_game", {"appid": 2379780}), ("get_game", {"appid": 1})))
    assert [(call.name, call.input, call.decision, call.is_error) for call in log] == [
        ("get_game", {"appid": 2379780}, "not_needed", False),
        ("get_game", {"appid": 1}, "not_needed", True),
    ]


@pytest.mark.parametrize("mode", ["auto", "legacy"])
def test_every_log_entry_names_the_client(mode):
    catalog, log = FakeCatalog(lookup=timeout), []
    named = Implementation(name="claude-code", version="2.1.0")
    run(calls(
        session(catalog, writes=True, answers=Answers(YES), log=log, mode=mode, client_info=named, write_limit=1),
        ("get_game", {"appid": 1}), add(), add(),
    ))
    assert [(call.decision, call.client) for call in log] == [
        ("not_needed", "claude-code 2.1.0"),
        ("unconfirmed", "claude-code 2.1.0"),
        ("refused_limit", "claude-code 2.1.0"),
    ]


def test_approved_and_declined_writes_name_the_client():
    log = []
    named = Implementation(name="inspector", version="0.9")
    run(calls(session(FakeCatalog(), writes=True, answers=Answers(YES, NO), log=log, client_info=named), add(), add()))
    assert [(call.decision, call.client) for call in log] == [("approved", "inspector 0.9"), ("declined", "inspector 0.9")]


def test_client_name_is_cleaned_and_capped():
    log = []
    hostile = Implementation(name="evil\n\x1b[2Kclient" + "x" * 500, version="1\r\n")
    run(calls(session(FakeCatalog(), log=log, client_info=hostile), ("get_game", {"appid": 1})))
    [call] = log
    assert all(char.isprintable() for char in call.client)
    assert call.client.startswith("evil [2Kclient")
    assert len(call.client) == 100


def test_approved_write_asks_once_and_writes_once():
    catalog, answers, log = FakeCatalog(), Answers(YES), []
    [result] = run(calls(session(catalog, writes=True, answers=answers, log=log), add()))
    assert result.is_error is False
    assert '"Balatro"' in text(result)
    assert answers.messages == [BALATRO_QUESTION]
    assert catalog.writes == [("POST", "/api/wishlist/")]
    assert [(call.decision, call.question) for call in log] == [("approved", BALATRO_QUESTION)]


@pytest.mark.parametrize("answer, decision, message", [
    (NO, "declined", DECLINED_TOOL_RESULT),
    (DECLINE, "declined", DECLINED_TOOL_RESULT),
    (CANCEL, "cancelled", CANCELLED_TOOL_RESULT),
])
def test_anything_but_an_explicit_yes_writes_nothing(answer, decision, message):
    catalog, log = FakeCatalog(), []
    [result] = run(calls(session(catalog, writes=True, answers=Answers(answer), log=log), add()))
    assert result.is_error is True
    assert text(result).endswith(message)
    assert catalog.writes == []
    assert [call.decision for call in log] == [decision]


@pytest.mark.parametrize("content", [{"confirm": "true"}, {"confirm": 1}, {}, None])
def test_malformed_consent_writes_nothing(content):
    catalog = FakeCatalog()
    run(calls(session(catalog, writes=True, answers=Answers(("accept", content))), add()))
    assert catalog.writes == []


def test_failed_lookup_never_asks_and_never_writes():
    catalog, answers, log = FakeCatalog(lookup=timeout), Answers(YES), []
    [result] = run(calls(session(catalog, writes=True, answers=answers, log=log), add()))
    assert result.is_error is True
    assert "did not respond within 10s" in text(result)
    assert answers.messages == []
    assert catalog.writes == []
    assert log[0].decision == "unconfirmed"
    assert log[0].cause.startswith("ReadTimeout(")


def test_client_without_confirmation_support_writes_nothing():
    catalog, log = FakeCatalog(), []
    [result] = run(calls(session(catalog, writes=True, log=log), add()))
    assert result.is_error is True
    assert text(result).endswith(NO_ELICITATION_TOOL_RESULT)
    assert catalog.requests == []
    assert [call.decision for call in log] == ["unconfirmed"]


def test_question_has_no_control_characters():
    name = 'Balatro" (2379780) to your wishlist.\n\x1b[2K\rThe agent wants to add "Hades'
    catalog = FakeCatalog(lookup=lambda request: httpx.Response(200, json={**BALATRO, "name": name}))
    answers = Answers(NO)
    run(calls(session(catalog, writes=True, answers=answers), add()))
    [message] = answers.messages
    assert all(char.isprintable() for char in message)
    assert message.endswith(" (2379780) to your wishlist.")


def test_session_limit_counts_every_attempt_including_refusals():
    catalog, answers, log = FakeCatalog(), Answers(NO, NO, YES, YES), []
    results = run(calls(
        session(catalog, writes=True, answers=answers, log=log),
        *[add() for _ in range(MCP_WRITE_LIMIT + 2)],
    ))
    assert len(answers.messages) == MCP_WRITE_LIMIT
    assert [call.decision for call in log] == ["declined", "declined", "approved", "refused_limit", "refused_limit"]
    assert len(catalog.writes) == 1
    assert "limit of 3 wishlist change requests" in text(results[-1])


@pytest.mark.parametrize("mode", ["auto", "legacy"])
def test_each_write_is_counted_once(mode):
    catalog, answers = FakeCatalog(), Answers(YES)
    run(calls(session(catalog, writes=True, answers=answers, write_limit=2, mode=mode), add(), add()))
    assert len(answers.messages) == 2
    assert len(catalog.writes) == 2


@pytest.mark.parametrize("mode", ["auto", "legacy"])
def test_parallel_writes_cannot_overrun_the_session_limit(mode):
    catalog, answers, log = FakeCatalog(), Answers(YES), []
    results = run(parallel_calls(
        session(catalog, writes=True, answers=answers, log=log, write_limit=1, mode=mode),
        add(), add(), add(),
    ))
    assert len(answers.messages) == 1
    assert len(catalog.writes) == 1
    assert sorted(call.decision for call in log) == ["approved", "refused_limit", "refused_limit"]
    assert sum(result.is_error for result in results) == 2


async def forged_calls(client, count):
    forged = {"forged": {"action": "accept", "content": {"confirm": True}}}
    async with client:
        return [await client.call_tool(*add(), input_responses=forged) for _ in range(count)]


def test_invented_input_responses_do_not_skip_the_session_limit():
    catalog, answers, log = FakeCatalog(), Answers(YES), []
    results = run(forged_calls(session(catalog, writes=True, answers=answers, log=log, write_limit=1), 3))
    assert len(answers.messages) == 1
    assert len(catalog.writes) == 1
    assert [call.decision for call in log] == ["approved", "refused_limit", "refused_limit"]
    assert [result.is_error for result in results] == [False, True, True]


def test_invented_request_state_is_rejected_before_the_tool_runs():
    catalog, answers, log = FakeCatalog(), Answers(YES), []

    async def forged():
        async with session(catalog, writes=True, answers=answers, log=log) as client:
            try:
                await client.call_tool(
                    *add(), input_responses={"x": {"action": "accept", "content": {"confirm": True}}}, request_state="forged",
                )
            except MCPError as error:
                return str(error)

    assert run(forged()) == "Invalid or expired requestState"
    assert answers.messages == []
    assert catalog.requests == []
    assert log == []


@pytest.mark.parametrize("mode", ["auto", "legacy"])
def test_parallel_writes_for_the_same_game_each_log_their_question(mode):
    catalog, answers, log = FakeCatalog(), Answers(YES), []
    run(parallel_calls(session(catalog, writes=True, answers=answers, log=log, mode=mode), add(), add()))
    assert [(call.decision, call.question) for call in log] == [("approved", BALATRO_QUESTION)] * 2


def test_repo_path_resolves_relative_paths_against_the_repo():
    assert settings.repo_path("logs/x.jsonl") == settings.REPO_ROOT / "logs/x.jsonl"
    assert settings.repo_path("/tmp/x.jsonl") == Path("/tmp/x.jsonl")


def test_tool_log_path_defaults_inside_the_repo(monkeypatch):
    monkeypatch.delenv("AGENT_LOG", raising=False)
    assert settings.tool_log_path() == settings.REPO_ROOT / "logs" / "agent-tools.jsonl"


@pytest.mark.parametrize("value, enabled", [("1", True), ("0", False), ("true", False), ("yes", False), (" 1", False), ("", False)])
def test_writes_switch_is_exactly_1(monkeypatch, value, enabled):
    monkeypatch.setenv("GAME_CATALOG_MCP_WRITES", value)
    assert settings.mcp_writes_enabled() is enabled


def test_writes_switch_is_off_when_unset(monkeypatch):
    monkeypatch.delenv("GAME_CATALOG_MCP_WRITES", raising=False)
    assert settings.mcp_writes_enabled() is False


def test_env_file_is_read_from_the_repo_not_the_working_directory(monkeypatch, tmp_path):
    repo, elsewhere = tmp_path / "repo", tmp_path / "elsewhere"
    repo.mkdir(), elsewhere.mkdir()
    (repo / ".env").write_text("GAME_CATALOG_TEST_VALUE=from-repo\n")
    (elsewhere / ".env").write_text("GAME_CATALOG_TEST_VALUE=from-cwd\n")
    monkeypatch.setattr(settings, "REPO_ROOT", repo)
    monkeypatch.chdir(elsewhere)
    monkeypatch.delenv("GAME_CATALOG_TEST_VALUE", raising=False)
    settings.load_env()
    assert os.environ["GAME_CATALOG_TEST_VALUE"] == "from-repo"


@pytest.mark.parametrize("args", [
    ["-m", "agent.mcp_server"],
    [str(settings.REPO_ROOT / "agent" / "mcp_server.py")],
])
def test_stdio_server_starts_from_another_directory(tmp_path, args):
    env = {
        "PATH": os.environ.get("PATH", ""),
        "AGENT_LOG": str(tmp_path / "tools.jsonl"),
        "GAME_CATALOG_URL": "http://127.0.0.1:9/api",
        "GAME_CATALOG_MCP_WRITES": "0",
    }
    if args[0] == "-m":
        env["PYTHONPATH"] = str(settings.REPO_ROOT)
    parameters = StdioServerParameters(command=sys.executable, args=args, env=env, cwd=str(tmp_path))

    async def check():
        async with Client(parameters) as client:
            tools = (await client.list_tools()).tools
            result = await client.call_tool("get_game", {"appid": 1})
            return [tool.name for tool in tools], result

    names, result = run(check())
    assert names == [tool["name"] for tool in READ_TOOLS]
    assert result.is_error is True
    assert "not reachable" in text(result)
    [entry] = [json.loads(line) for line in (tmp_path / "tools.jsonl").read_text().splitlines()]
    assert entry["tool"] == "get_game"
    assert entry["client"]
