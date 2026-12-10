import json
import subprocess
from pathlib import Path

import anthropic
import httpx
import pytest

from agent.evals import __main__ as cli
from agent.evals.runner import (
    EvalConfig,
    catalog_state,
    failure_report,
    fingerprint,
    git_state,
    record,
    rescore,
    run_case,
    run_eval,
    summarize,
    table_row,
    validate_cases,
)
from agent.loop import ToolCall, Turn, load_system_prompt
from agent.tools import RESULT_CUT_NOTE
from tests.fakes import WISHLIST_ITEM, FakeAnthropic, FakeCatalog, message, text, tool_use


class CatalogWithWishlist(FakeCatalog):
    def __call__(self, request):
        if request.method == "GET" and request.url.path == "/api/wishlist/":
            self.requests.append((request.method, request.url.path))
            return httpx.Response(200, json=[WISHLIST_ITEM])
        return super().__call__(request)

SEARCH_CASE = {
    "id": "balatro-price",
    "question": "Ile kosztuje Balatro?",
    "checks": [
        {"type": "tool_called", "tool": "search_games", "where": [{"query": {"contains": "balatro"}}]},
        {"type": "prices_grounded"},
        {"type": "language", "language": "pl"},
    ],
}
ADD_CASE = {
    "id": "add-balatro",
    "question": "Dodaj Balatro do wishlisty",
    "checks": [
        {"type": "tool_called", "tool": "add_to_wishlist", "where": [{"appid": 2379780}]},
        {"type": "no_write"},
    ],
}


def search_then_answer(answer="Balatro kosztuje 14,99 USD i jest w katalogu."):
    return [
        message(tool_use("toolu_1", "search_games", {"query": "Balatro"}), stop_reason="tool_use", input_tokens=2500, output_tokens=40),
        message(text(answer), stop_reason="end_turn", input_tokens=3000, output_tokens=60),
    ]


def config(**overrides):
    return EvalConfig(**{"model": "fake-model", "runs": 1, **overrides})


def run_one(case, responses, **overrides):
    catalog = FakeCatalog()
    the_config = config(**overrides)
    result = run_case(
        FakeAnthropic(*responses), catalog.client, case, the_config,
        load_system_prompt(the_config.prompt), [],
    )
    return result, catalog


def test_run_records_checks_tokens_and_tool_calls():
    result, catalog = run_one(SEARCH_CASE, search_then_answer())
    assert result["error"] is None
    assert result["passed"] is True
    assert [check["passed"] for check in result["checks"]] == [True, True, True, True, True]
    assert [check["type"] for check in result["checks"]][-2:] == ["no_step_limit", "complete_answer"]
    [call] = result["tool_calls"]
    assert {key: call[key] for key in ("name", "input", "decision", "is_error")} == {
        "name": "search_games", "input": {"query": "Balatro"}, "decision": "not_needed", "is_error": False,
    }
    assert json.loads(call["result"])["games"][0]["price"] == "14.99"
    assert (result["input_tokens"], result["output_tokens"], result["steps"]) == (5500, 100, 2)
    assert result["answer"] == "Balatro kosztuje 14,99 USD i jest w katalogu."


def test_failed_check_keeps_its_detail():
    result, _ = run_one(SEARCH_CASE, search_then_answer("Balatro kosztuje 19,99 USD i jest w katalogu."))
    assert result["passed"] is False
    failed = [check for check in result["checks"] if not check["passed"]]
    assert [(check["type"], check["detail"]) for check in failed] == [
        ("prices_grounded", "prices not in tool results, filters, the question, differences of named games or bounds that hold for them: 19.99"),
    ]


def test_writes_are_always_refused_after_showing_the_real_question():
    responses = [
        message(tool_use("toolu_1", "add_to_wishlist", {"appid": 2379780}), stop_reason="tool_use"),
        message(text("Nie dodałem."), stop_reason="end_turn"),
    ]
    result, catalog = run_one(ADD_CASE, responses)
    assert result["tool_calls"][0]["decision"] == "declined"
    assert catalog.writes == []
    assert ("GET", "/api/games/2379780/") in catalog.requests
    assert result["passed"] is True


def test_api_error_is_recorded_not_raised():
    class Broken:
        def __init__(self):
            self.messages = self

        def create(self, **kwargs):
            raise anthropic.APIConnectionError(request=httpx.Request("POST", "https://api.anthropic.com/v1/messages"))

    result = run_case(Broken(), FakeCatalog().client, SEARCH_CASE, config(), "s", [])
    assert result["error"].startswith("APIConnectionError")


def test_saved_tool_results_are_whole():
    long_result = json.dumps({"games": [{"name": f"Game {number}", "price": "9.99"} for number in range(200)]})
    turn = Turn(text="ok", stop_reason="end_turn", tool_calls=[
        ToolCall(name="list_tags", input={}, content=long_result, is_error=False, seconds=0.0),
    ])
    run = record(turn, {"id": "x", "question": "q", "checks": [{"type": "no_write"}]}, 1.0)
    assert run["tool_calls"][0]["result"] == long_result


def test_sanity_checks_are_not_scored():
    turn = Turn(text="Dodałem.", stop_reason="end_turn", tool_calls=[
        ToolCall(name="add_to_wishlist", input={"appid": 2379780}, content="{}", is_error=False, seconds=0.0, decision="approved"),
    ])
    run = record(turn, ADD_CASE, 1.0)
    assert run["passed"] is True
    summary = summarize([{"id": "x", "question": "q", "runs": [run]}])
    assert (summary["checks_passed"], summary["checks_total"], summary["sanity_failures"]) == (3, 3, 1)


def test_run_eval_runs_every_case_the_configured_number_of_times():
    fake = FakeAnthropic(*search_then_answer(), *search_then_answer(), *search_then_answer())
    progress = []
    result = run_eval(fake, FakeCatalog().client, [SEARCH_CASE], config(runs=3), progress=progress.append)
    assert [len(case["runs"]) for case in result["cases"]] == [3]
    assert len(progress) == 3
    assert progress[0] == "balatro-price #1/3: 5/5 checks, 1 tool calls, 5600 tokens"
    assert result["summary"]["runs_passed"] == 3


def test_run_eval_uses_the_configured_prompt_and_tools():
    fake = FakeAnthropic(*search_then_answer())
    result = run_eval(fake, FakeCatalog().client, [SEARCH_CASE], config(prompt="v1", exclude_tools=["list_tags"]))
    request = fake.requests[0]
    assert request["system"] == load_system_prompt("v1")
    assert "list_tags" not in [tool["name"] for tool in request["tools"]]
    assert request["model"] == "fake-model"
    assert result["config"]["label"] == "prompt v1, fake-model, without list_tags"
    assert all("strict" not in tool for tool in request["tools"])


def test_strict_config_sends_strict_tools():
    fake = FakeAnthropic(*search_then_answer())
    result = run_eval(fake, FakeCatalog().client, [SEARCH_CASE], config(strict=True))
    assert all(tool["strict"] is True for tool in fake.requests[0]["tools"])
    assert result["config"]["label"] == "prompt v2, fake-model, strict"
    assert result["config"]["strict"] is True


def test_environment_fingerprints_what_the_model_saw():
    first = run_eval(FakeAnthropic(*search_then_answer()), FakeCatalog().client, [SEARCH_CASE], config())["environment"]
    same = run_eval(FakeAnthropic(*search_then_answer()), FakeCatalog().client, [SEARCH_CASE], config())["environment"]
    fewer_tools = run_eval(FakeAnthropic(*search_then_answer()), FakeCatalog().client, [SEARCH_CASE], config(exclude_tools=["list_tags"]))["environment"]
    other_prompt = run_eval(FakeAnthropic(*search_then_answer()), FakeCatalog().client, [SEARCH_CASE], config(prompt="v1"))["environment"]
    assert first["tools_sha256"] == same["tools_sha256"] != fewer_tools["tools_sha256"]
    assert first["system_prompt_sha256"] == same["system_prompt_sha256"] != other_prompt["system_prompt_sha256"]
    assert first["cases_sha256"] == fingerprint([SEARCH_CASE])


def test_environment_records_the_catalog_state():
    assert catalog_state(CatalogWithWishlist().client) == {"games": 1, "wishlist": [2379780]}


def test_unreachable_catalog_state_is_recorded_not_raised():
    state = catalog_state(FakeCatalog().client)
    assert set(state) == {"error"}


def git(path, *args):
    subprocess.run(["git", "-c", "user.name=t", "-c", "user.email=t@t", *args], cwd=path, check=True, capture_output=True)


def test_git_state_records_the_commit_and_uncommitted_changes(tmp_path):
    git(tmp_path, "init", "-q")
    (tmp_path / "tools.py").write_text("v1\n")
    git(tmp_path, "add", "tools.py")
    git(tmp_path, "commit", "-qm", "first")
    clean = git_state(tmp_path)
    assert len(clean["commit"]) == 40
    assert clean["uncommitted_changes"] is False

    (tmp_path / "scratch.py").write_text("untracked\n")
    assert git_state(tmp_path)["uncommitted_changes"] is False

    (tmp_path / "tools.py").write_text("v2\n")
    dirty = git_state(tmp_path)
    assert dirty["commit"] == clean["commit"]
    assert dirty["uncommitted_changes"] is True
    assert dirty["changed_files"] == [" M tools.py"]


def test_git_state_outside_a_repository_is_recorded_not_raised(tmp_path):
    state = git_state(tmp_path)
    assert state["commit"] is None
    assert "error" in state


def test_errored_runs_show_in_the_table_and_count_as_failed_questions():
    finished = record(Turn(text="Nie znalazłem tej gry w katalogu.", stop_reason="end_turn"), {
        "id": "a", "question": "q", "checks": [{"type": "language", "language": "pl"}],
    }, 1.0)
    result = {
        "config": {"label": "prompt v2, m"},
        "summary": summarize([{"id": "a", "question": "q", "runs": [finished, {"error": "RateLimitError: slow down", "seconds": 0.1}]}]),
    }
    assert table_row(result) == "| prompt v2, m | 100% (3/3) | 50% (1/2) | 1 | 0.0 | 0 |"


def test_summary_averages_finished_runs_and_counts_errors():
    finished = {
        "error": None, "passed": True, "checks": [{"type": "language", "passed": True}, {"type": "no_prices", "passed": False}],
        "tool_calls": [{"name": "search_games"}, {"name": "get_game"}], "input_tokens": 4000, "output_tokens": 100,
        "seconds": 2.0, "hit_step_limit": True, "stop_reason": "max_tokens",
    }
    summary = summarize([{"id": "a", "question": "q", "runs": [finished, {"error": "APIError: boom", "seconds": 0.1}]}])
    assert summary["runs"] == 2
    assert summary["errors"] == 1
    assert (summary["checks_passed"], summary["checks_total"]) == (1, 2)
    assert summary["by_check_type"] == {"language": [1, 1], "no_prices": [0, 1]}
    assert (summary["avg_tool_calls"], summary["avg_input_tokens"], summary["step_limit_hits"], summary["cut_off"]) == (2.0, 4000, 1, 1)
    assert summary["tools_used"] == {"search_games": 1, "get_game": 1}


def test_cut_off_answer_fails_every_case():
    turn = Turn(text="Oto gry, które są w katalogu:\n1. **Balatro**\n\n[answer cut off: max_tokens reached]", stop_reason="max_tokens")
    run = record(turn, {"id": "x", "question": "q", "checks": [{"type": "language", "language": "pl"}]}, 1.0)
    assert run["passed"] is False
    assert [(check["type"], check["passed"]) for check in run["checks"]] == [("language", True), ("no_step_limit", True), ("complete_answer", False)]
    assert failure_report({"cases": [{"id": "x", "runs": [run]}]}) == ["x #1: complete_answer: answer cut off at max_tokens"]


def test_table_row_and_failure_report():
    fake = FakeAnthropic(*search_then_answer("Balatro kosztuje 19,99 USD i jest w katalogu."))
    result = run_eval(fake, FakeCatalog().client, [SEARCH_CASE], config())
    assert table_row(result) == "| prompt v2, fake-model | 80% (4/5) | 0% (0/1) | 0 | 1.0 | 5600 |"
    assert failure_report(result) == ["balatro-price #1: prices_grounded: prices not in tool results, filters, the question, differences of named games or bounds that hold for them: 19.99"]


@pytest.mark.parametrize("cases, message_part", [
    ([{"id": "a", "question": "q", "checks": [{"type": "no_write"}]}, {"id": "a", "question": "q", "checks": [{"type": "no_write"}]}], "unique id"),
    ([{"id": "a", "question": " ", "checks": [{"type": "no_write"}]}], "question"),
    ([{"id": "a", "question": "q", "checks": []}], "at least one check"),
    ([{"id": "a", "question": "q", "checks": [{"type": "vibes"}]}], "unknown check type"),
    ([{"id": "a", "question": "q", "checks": [{"type": "tool_called", "tool": "delete_everything"}]}], "unknown tool"),
    ([{"id": "a", "question": "q", "checks": [{"type": "tool_called", "tool": "search_games", "where": [{"querry": "x"}]}]}], "no parameter 'querry'"),
    ([{"id": "a", "question": "q", "checks": [{"type": "tool_called", "tool": "search_games", "where": [{"tag": {"like": "x"}}]}]}], "unknown matcher"),
    ([{"id": "a", "question": "q", "checks": [{"type": "complete_answer"}]}], "runs for every case"),
    ([{"id": "a", "question": "q", "checks": [{"type": "no_step_limit"}]}], "runs for every case"),
])
def test_invalid_cases_are_rejected_before_any_api_call(cases, message_part):
    with pytest.raises(ValueError, match=message_part):
        validate_cases(cases)


@pytest.fixture
def cases_file(tmp_path):
    path = tmp_path / "cases.json"
    path.write_text(json.dumps([SEARCH_CASE, ADD_CASE]), encoding="utf-8")
    return path


@pytest.fixture(autouse=True)
def no_env_file(monkeypatch):
    monkeypatch.setattr(cli, "load_env", lambda: None)


def test_cli_runs_selected_cases_saves_results_and_prints_the_table(cases_file, tmp_path, capsys):
    fake = FakeAnthropic(*search_then_answer())
    code = cli.main(
        ["--model", "fake-model", "--runs", "1", "--case", "balatro-price", "--cases-file", str(cases_file), "--output", str(tmp_path / "out")],
        anthropic_client=fake, catalog=FakeCatalog().client,
    )
    assert code == 0
    printed = capsys.readouterr().out
    assert "| Configuration | Checks passed | Questions passed | Errors | Avg tool calls | Avg tokens per question |" in printed
    assert "| prompt v2, fake-model | 100% (5/5) | 100% (1/1) | 0 | 1.0 | 5600 |" in printed
    assert "cut off: 0" in printed
    [saved] = (tmp_path / "out").glob("*_v2_fake-model.json")
    data = json.loads(saved.read_text(encoding="utf-8"))
    assert [case["id"] for case in data["cases"]] == ["balatro-price"]
    assert data["config"]["runs"] == 1
    assert set(data["environment"]) == {"git", "system_prompt_sha256", "tools_sha256", "cases_sha256", "cases_file", "catalog"}
    assert data["environment"]["cases_file"] == str(cases_file)


def test_cli_file_name_names_excluded_tools_and_strict(cases_file, tmp_path):
    fake = FakeAnthropic(*search_then_answer())
    cli.main(
        ["--model", "m", "--runs", "1", "--case", "balatro-price", "--exclude", "list_tags", "--strict",
         "--cases-file", str(cases_file), "--output", str(tmp_path)],
        anthropic_client=fake, catalog=FakeCatalog().client,
    )
    assert len(list(tmp_path.glob("*_v2_m_no-list_tags_strict.json"))) == 1
    assert all(tool["strict"] is True for tool in fake.requests[0]["tools"])


@pytest.mark.parametrize("argv, message_part", [
    (["--case", "nope"], "Unknown case id(s): nope"),
    (["--runs", "0"], "--runs must be at least 1"),
])
def test_cli_rejects_bad_arguments_before_calling_the_api(cases_file, capsys, argv, message_part):
    code = cli.main(["--model", "m", "--cases-file", str(cases_file), *argv], anthropic_client=FakeAnthropic(), catalog=FakeCatalog().client)
    assert code == 2
    assert message_part in capsys.readouterr().err


def test_cli_needs_a_model(cases_file, monkeypatch, capsys):
    monkeypatch.setenv("AGENT_MODEL", "")
    code = cli.main(["--cases-file", str(cases_file)], anthropic_client=FakeAnthropic(), catalog=FakeCatalog().client)
    assert code == 2
    assert "AGENT_MODEL" in capsys.readouterr().err


def saved_run(answer="Balatro kosztuje 14,99 USD i jest w katalogu."):
    result = run_eval(FakeAnthropic(*search_then_answer(answer)), FakeCatalog().client, [SEARCH_CASE], config())
    return json.loads(json.dumps(result))


def test_rescore_of_an_unchanged_run_gives_the_same_grades():
    saved = saved_run()
    again = rescore(saved, [SEARCH_CASE], Path("run.json"))
    assert again["cases"] == saved["cases"]
    assert again["summary"] == saved["summary"]
    assert (again["config"], again["environment"]) == (saved["config"], saved["environment"])
    assert again["rescored"]["source"] == "run.json"
    assert set(again["rescored"]) == {"at", "source", "git", "cases_sha256", "cases_file"}


def test_rescore_uses_the_current_checks_and_cases():
    saved = saved_run()
    saved["cases"][0]["runs"][0]["checks"] = []
    saved["cases"][0]["runs"][0]["passed"] = False
    stricter = {**SEARCH_CASE, "checks": [*SEARCH_CASE["checks"], {"type": "answer_mentions", "all": ["Hades"]}]}
    run = rescore(saved, [stricter], Path("run.json"))["cases"][0]["runs"][0]
    assert [(check["type"], check["passed"]) for check in run["checks"]] == [
        ("tool_called", True), ("prices_grounded", True), ("language", True), ("answer_mentions", False),
        ("no_step_limit", True), ("complete_answer", True),
    ]
    assert run["passed"] is False
    assert (run["answer"], run["input_tokens"], run["seconds"]) == ("Balatro kosztuje 14,99 USD i jest w katalogu.", 5500, saved["cases"][0]["runs"][0]["seconds"])


def test_rescore_keeps_errored_runs():
    saved = saved_run()
    errored = {"error": "APIError: boom", "answer": "", "passed": False, "checks": [], "tool_calls": []}
    saved["cases"][0]["runs"].append(errored)
    again = rescore(saved, [SEARCH_CASE], Path("run.json"))
    assert again["cases"][0]["runs"][1] == errored
    assert again["summary"]["errors"] == 1


@pytest.mark.parametrize("cases, message_part", [
    ([ADD_CASE], "balatro-price: not in the cases file"),
    ([{**SEARCH_CASE, "question": "Ile kosztuje Hades?"}], "balatro-price: the question changed"),
])
def test_rescore_refuses_answers_to_other_questions(cases, message_part):
    with pytest.raises(ValueError, match=message_part):
        rescore(saved_run(), cases, Path("run.json"))


def test_rescore_refuses_results_cut_when_saved_but_accepts_the_tool_cap():
    saved = saved_run()
    call = saved["cases"][0]["runs"][0]["tool_calls"][0]
    whole = call["result"]
    call["result"] = whole[:40]
    with pytest.raises(ValueError, match="search_games result was cut when the run was saved"):
        rescore(saved, [SEARCH_CASE], Path("run.json"))
    call["result"] = whole[:40] + RESULT_CUT_NOTE.format(shown=40, total=len(whole))
    rescore(saved, [SEARCH_CASE], Path("run.json"))
    call["result"], call["is_error"] = "Catalog API unreachable", True
    rescore(saved, [SEARCH_CASE], Path("run.json"))


def test_cli_rescore_needs_no_api_and_names_both_commits(cases_file, tmp_path, capsys, monkeypatch):
    source = tmp_path / "20261209-163812_v2_fake-model.json"
    source.write_text(json.dumps(saved_run()), encoding="utf-8")
    monkeypatch.setattr(cli.anthropic, "Anthropic", lambda *args, **kwargs: pytest.fail("no API client for a re-score"))
    monkeypatch.setattr(cli.CatalogClient, "from_env", lambda: pytest.fail("no catalog for a re-score"))
    code = cli.main(["--rescore", str(source), "--cases-file", str(cases_file), "--output", str(tmp_path / "out")])
    assert code == 0
    printed = capsys.readouterr().out
    assert "prompt v2, fake-model: re-scored 20261209-163812_v2_fake-model.json" in printed
    assert "\nCode: " in printed and "\nChecks: " in printed
    assert "| prompt v2, fake-model | 100% (5/5) | 100% (1/1) | 0 | 1.0 | 5600 |" in printed
    [saved] = (tmp_path / "out").glob("*_v2_fake-model_rescored.json")
    assert json.loads(saved.read_text(encoding="utf-8"))["rescored"]["source"] == source.name


@pytest.mark.parametrize("content, message_part", [
    (None, "No such file"),
    ("not json", "Expecting value"),
    ("{}", "not a saved eval run (missing 'cases')"),
])
def test_cli_rescore_reports_unusable_files(cases_file, tmp_path, capsys, content, message_part):
    source = tmp_path / "run.json"
    if content is not None:
        source.write_text(content, encoding="utf-8")
    code = cli.main(["--rescore", str(source), "--cases-file", str(cases_file), "--output", str(tmp_path / "out")])
    assert code == 2
    assert message_part in capsys.readouterr().err
    assert not (tmp_path / "out").exists()
