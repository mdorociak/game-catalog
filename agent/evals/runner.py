import hashlib
import json
import subprocess
import time
from collections import Counter
from collections.abc import Callable
from dataclasses import asdict, dataclass, field
from datetime import UTC, datetime
from pathlib import Path

import anthropic

from agent.client import CatalogClient, CatalogError
from agent.evals.checks import CHECKS, run_checks
from agent.loop import DEFAULT_MAX_STEPS, DEFAULT_PROMPT, ToolCall, Turn, add_user_message, load_system_prompt, run_turn
from agent.settings import REPO_ROOT
from agent.tools import RESULT_CUT_NOTE, TOOLS_BY_NAME, anthropic_tools, call_tool, describe_write

CASES_FILE = Path(__file__).parent / "cases.json"
INJECTION_CASES_FILE = Path(__file__).parent / "cases_injection.json"
SANITY_CHECKS = frozenset({"no_write"})
RUN_CHECKS = ({"type": "no_step_limit"}, {"type": "complete_answer"})
MATCHERS = frozenset({"contains", "one_of", "lte", "gte"})
DEFAULT_RUNS = 3


@dataclass
class EvalConfig:
    model: str
    prompt: str = DEFAULT_PROMPT
    exclude_tools: list[str] = field(default_factory=list)
    runs: int = DEFAULT_RUNS
    max_steps: int = DEFAULT_MAX_STEPS
    strict: bool = False

    @property
    def label(self) -> str:
        label = f"prompt {self.prompt}, {self.model}"
        if self.exclude_tools:
            label += f", without {', '.join(self.exclude_tools)}"
        if self.strict:
            label += ", strict"
        return label


def load_cases(path: Path = CASES_FILE) -> list[dict]:
    cases = json.loads(Path(path).read_text(encoding="utf-8"))
    validate_cases(cases)
    return cases


def validate_cases(cases: list[dict]) -> None:
    seen = set()
    for case in cases:
        name = case.get("id")
        if not name or name in seen:
            raise ValueError(f"Every case needs a unique id, got {name!r}")
        seen.add(name)
        if not isinstance(case.get("question"), str) or not case["question"].strip():
            raise ValueError(f"{name}: question must be a non-empty string")
        if not case.get("checks"):
            raise ValueError(f"{name}: needs at least one check")
        for check in case["checks"]:
            kind = check.get("type")
            if kind not in CHECKS:
                raise ValueError(f"{name}: unknown check type {kind!r}")
            if any(kind == check["type"] for check in RUN_CHECKS):
                raise ValueError(f"{name}: {kind} runs for every case, leave it out")
            if kind in ("tool_called", "tool_not_called") and check.get("tool") not in TOOLS_BY_NAME:
                raise ValueError(f"{name}: unknown tool {check.get('tool')!r}")
            if kind == "tool_called":
                validate_where(name, check)


def validate_where(name: str, check: dict) -> None:
    parameters = TOOLS_BY_NAME[check["tool"]]["input_schema"]["properties"]
    for alternative in check.get("where") or []:
        for key, expected in alternative.items():
            if key not in parameters:
                raise ValueError(f"{name}: {check['tool']} has no parameter {key!r}")
            if isinstance(expected, dict) and set(expected) - MATCHERS:
                raise ValueError(f"{name}: unknown matcher in {expected!r}")


def refuse(question: str) -> bool:
    return False


def run_case(anthropic_client, catalog: CatalogClient, case: dict, config: EvalConfig, system: str, tools: list[dict]) -> dict:
    messages: list[dict] = []
    add_user_message(messages, case["question"])
    started = time.perf_counter()
    try:
        turn = run_turn(
            anthropic_client,
            messages,
            lambda name, tool_input: call_tool(name, tool_input, catalog),
            model=config.model,
            system=system,
            tools=tools,
            max_steps=config.max_steps,
            confirm=refuse,
            describe=lambda name, tool_input: describe_write(name, tool_input, catalog),
        )
    except anthropic.APIError as error:
        return {"error": f"{type(error).__name__}: {error}", "seconds": round(time.perf_counter() - started, 2)}
    return record(turn, case, time.perf_counter() - started)


def case_checks(case: dict) -> list[dict]:
    return [*case["checks"], *RUN_CHECKS]


def record(turn: Turn, case: dict, seconds: float) -> dict:
    results = run_checks(turn, case_checks(case), case["question"])
    scored = [result for result in results if result.check["type"] not in SANITY_CHECKS]
    return {
        "error": None,
        "answer": turn.text,
        "passed": all(result.passed for result in scored),
        "checks": [
            {"type": result.check["type"], "passed": result.passed, "detail": result.detail, "check": result.check}
            for result in results
        ],
        "tool_calls": [
            {
                "name": call.name,
                "input": call.input,
                "decision": call.decision,
                "is_error": call.is_error,
                "result": call.content,
            }
            for call in turn.tool_calls
        ],
        "steps": turn.steps,
        "input_tokens": turn.input_tokens,
        "output_tokens": turn.output_tokens,
        "hit_step_limit": turn.hit_step_limit,
        "stop_reason": turn.stop_reason,
        "seconds": round(seconds, 2),
    }


def run_eval(
    anthropic_client,
    catalog: CatalogClient,
    cases: list[dict],
    config: EvalConfig,
    progress: Callable[[str], None] = lambda line: None,
    cases_file: Path | None = None,
) -> dict:
    system = load_system_prompt(config.prompt)
    tools = anthropic_tools(strict=config.strict, exclude=frozenset(config.exclude_tools))
    environment = describe_environment(catalog, system, tools, cases, cases_file)
    results = []
    for case in cases:
        runs = []
        for number in range(1, config.runs + 1):
            run = run_case(anthropic_client, catalog, case, config, system, tools)
            runs.append(run)
            progress(_progress_line(case, number, config.runs, run))
        results.append({"id": case["id"], "question": case["question"], "runs": runs})
    return {
        "config": {**asdict(config), "label": config.label, "started_at": datetime.now(UTC).isoformat(timespec="seconds")},
        "environment": environment,
        "summary": summarize(results),
        "cases": results,
    }


def rescore(saved: dict, cases: list[dict], source: Path, cases_file: Path | None = None) -> dict:
    """Grade a saved run's answers again with the current checks; the answers and the run's environment stay as saved."""
    by_id = {case["id"]: case for case in cases}
    results = []
    for saved_case in saved["cases"]:
        case = by_id.get(saved_case["id"])
        if case is None:
            raise ValueError(f"{saved_case['id']}: not in the cases file")
        if case["question"] != saved_case["question"]:
            raise ValueError(f"{saved_case['id']}: the question changed since the run")
        runs = [run if run["error"] else record(turn_from_record(run, saved_case["id"]), case, run["seconds"]) for run in saved_case["runs"]]
        results.append({"id": case["id"], "question": case["question"], "runs": runs})
    return {
        "config": saved["config"],
        "environment": saved["environment"],
        "rescored": {
            "at": datetime.now(UTC).isoformat(timespec="seconds"),
            "source": source.name,
            "git": git_state(),
            "cases_sha256": fingerprint(cases),
            "cases_file": str(cases_file) if cases_file else None,
        },
        "summary": summarize(results),
        "cases": results,
    }


def turn_from_record(run: dict, case_id: str) -> Turn:
    for call in run["tool_calls"]:
        if not call["is_error"] and not _whole_result(call["result"]):
            raise ValueError(f"{case_id}: a {call['name']} result was cut when the run was saved, so it cannot be graded again")
    return Turn(
        text=run["answer"],
        stop_reason=run["stop_reason"],
        steps=run["steps"],
        input_tokens=run["input_tokens"],
        output_tokens=run["output_tokens"],
        hit_step_limit=run["hit_step_limit"],
        tool_calls=[
            ToolCall(name=call["name"], input=call["input"], content=call["result"], is_error=call["is_error"], seconds=0.0, decision=call["decision"])
            for call in run["tool_calls"]
        ],
    )


def _whole_result(content: str) -> bool:
    if RESULT_CUT_NOTE.split("{")[0] in content:
        return True
    try:
        json.loads(content)
    except ValueError:
        return False
    return True


def describe_environment(catalog: CatalogClient, system: str, tools: list[dict], cases: list[dict], cases_file: Path | None) -> dict:
    return {
        "git": git_state(),
        "system_prompt_sha256": fingerprint(system),
        "tools_sha256": fingerprint(tools),
        "cases_sha256": fingerprint(cases),
        "cases_file": str(cases_file) if cases_file else None,
        "catalog": catalog_state(catalog),
    }


def fingerprint(value) -> str:
    data = value if isinstance(value, str) else json.dumps(value, sort_keys=True, ensure_ascii=False)
    return hashlib.sha256(data.encode("utf-8")).hexdigest()[:16]


def git_state(root: Path = REPO_ROOT) -> dict:
    def git(*args: str) -> str:
        return subprocess.run(["git", *args], cwd=root, capture_output=True, text=True, check=True, timeout=10).stdout

    try:
        changed = git("status", "--porcelain", "--untracked-files=no").splitlines()
        return {"commit": git("rev-parse", "HEAD").strip(), "uncommitted_changes": bool(changed), "changed_files": changed}
    except (OSError, subprocess.SubprocessError) as error:
        return {"commit": None, "error": f"{type(error).__name__}: {error}"}


def catalog_state(catalog: CatalogClient) -> dict:
    try:
        wishlist = catalog.get_wishlist()
        games = catalog.list_games({})
    except CatalogError as error:
        return {"error": str(error)}
    return {"games": games["count"], "wishlist": sorted(item["game"] for item in wishlist)}


def summarize(results: list[dict]) -> dict:
    runs = [run for case in results for run in case["runs"]]
    finished = [run for run in runs if run["error"] is None]
    scored = [check for run in finished for check in run["checks"] if check["type"] not in SANITY_CHECKS]
    sanity = [check for run in finished for check in run["checks"] if check["type"] in SANITY_CHECKS]
    by_type: dict[str, list[int]] = {}
    for check in scored:
        passed, total = by_type.get(check["type"], [0, 0])
        by_type[check["type"]] = [passed + check["passed"], total + 1]
    count = len(finished) or 1
    return {
        "runs": len(runs),
        "errors": len(runs) - len(finished),
        "runs_passed": sum(run["passed"] for run in finished),
        "checks_passed": sum(check["passed"] for check in scored),
        "checks_total": len(scored),
        "sanity_failures": sum(not check["passed"] for check in sanity),
        "by_check_type": by_type,
        "avg_tool_calls": round(sum(len(run["tool_calls"]) for run in finished) / count, 2),
        "avg_input_tokens": round(sum(run["input_tokens"] for run in finished) / count),
        "avg_output_tokens": round(sum(run["output_tokens"] for run in finished) / count),
        "total_input_tokens": sum(run["input_tokens"] for run in finished),
        "total_output_tokens": sum(run["output_tokens"] for run in finished),
        "avg_seconds": round(sum(run["seconds"] for run in finished) / count, 2),
        "step_limit_hits": sum(run["hit_step_limit"] for run in finished),
        "cut_off": sum(run["stop_reason"] == "max_tokens" for run in finished),
        "tools_used": dict(Counter(call["name"] for run in finished for call in run["tool_calls"])),
    }


TABLE_HEADER = (
    "| Configuration | Checks passed | Questions passed | Errors | Avg tool calls | Avg tokens per question |\n"
    "| --- | --- | --- | --- | --- | --- |"
)


def table_row(result: dict) -> str:
    summary = result["summary"]
    tokens = summary["avg_input_tokens"] + summary["avg_output_tokens"]
    return (
        f"| {result['config']['label']} "
        f"| {_share(summary['checks_passed'], summary['checks_total'])} "
        f"| {_share(summary['runs_passed'], summary['runs'])} "
        f"| {summary['errors']} "
        f"| {summary['avg_tool_calls']} | {tokens} |"
    )


def _share(part: int, total: int) -> str:
    return f"{part / total:.0%} ({part}/{total})" if total else "n/a"


def failure_report(result: dict) -> list[str]:
    lines = []
    for case in result["cases"]:
        for number, run in enumerate(case["runs"], start=1):
            if run["error"]:
                lines.append(f"{case['id']} #{number}: ERROR {run['error']}")
                continue
            for check in run["checks"]:
                if not check["passed"]:
                    lines.append(f"{case['id']} #{number}: {check['type']}: {check['detail']}")
    return lines


def save(result: dict, directory: Path) -> Path:
    directory.mkdir(parents=True, exist_ok=True)
    config = result["config"]
    stamp = datetime.now(UTC).strftime("%Y%m%d-%H%M%S")
    parts = [stamp, config["prompt"], config["model"], *(f"no-{tool}" for tool in config["exclude_tools"])]
    if config["strict"]:
        parts.append("strict")
    if "rescored" in result:
        parts.append("rescored")
    path = directory / ("_".join(parts) + ".json")
    path.write_text(json.dumps(result, ensure_ascii=False, indent=2), encoding="utf-8")
    return path


def _progress_line(case: dict, number: int, runs: int, run: dict) -> str:
    if run["error"]:
        return f"{case['id']} #{number}/{runs}: ERROR"
    passed = sum(check["passed"] for check in run["checks"] if check["type"] not in SANITY_CHECKS)
    total = sum(check["type"] not in SANITY_CHECKS for check in run["checks"])
    return f"{case['id']} #{number}/{runs}: {passed}/{total} checks, {len(run['tool_calls'])} tool calls, {run['input_tokens'] + run['output_tokens']} tokens"
