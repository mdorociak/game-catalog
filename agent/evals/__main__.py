import argparse
import json
import os
import sys
from pathlib import Path

import anthropic

from agent.client import CatalogClient
from agent.evals.runner import (
    CASES_FILE,
    DEFAULT_RUNS,
    TABLE_HEADER,
    EvalConfig,
    failure_report,
    load_cases,
    rescore,
    run_eval,
    save,
    table_row,
)
from agent.loop import DEFAULT_MAX_STEPS, DEFAULT_PROMPT
from agent.settings import load_env, repo_path
from agent.tools import TOOLS_BY_NAME


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(prog="python -m agent.evals", description="Run the agent eval cases.")
    parser.add_argument("--model", default=None, help="Model to evaluate (default: AGENT_MODEL).")
    parser.add_argument("--prompt", default=DEFAULT_PROMPT, help=f"System prompt version (default: {DEFAULT_PROMPT}).")
    parser.add_argument("--exclude", action="append", default=[], choices=sorted(TOOLS_BY_NAME), help="Leave a tool out; repeatable.")
    parser.add_argument("--runs", type=int, default=DEFAULT_RUNS, help=f"Runs per case (default: {DEFAULT_RUNS}).")
    parser.add_argument("--max-steps", type=int, default=DEFAULT_MAX_STEPS)
    parser.add_argument("--strict", action="store_true", help="Send strict tool definitions.")
    parser.add_argument("--case", action="append", default=[], help="Run only this case id; repeatable.")
    parser.add_argument("--cases-file", default=str(CASES_FILE))
    parser.add_argument("--output", default="logs/evals", help="Directory for result files (default: logs/evals).")
    parser.add_argument("--rescore", metavar="FILE", help="Grade a saved run again with the current checks and --cases-file, without calling any API; run options are ignored.")
    return parser.parse_args(argv)


def main(argv: list[str] | None = None, anthropic_client=None, catalog: CatalogClient | None = None) -> int:
    load_env()
    args = parse_args(argv)
    if args.rescore:
        return main_rescore(Path(args.rescore), Path(args.cases_file), repo_path(args.output))
    model = args.model or os.environ.get("AGENT_MODEL")
    if not model:
        print("Set --model or AGENT_MODEL.", file=sys.stderr)
        return 2
    if args.runs < 1:
        print("--runs must be at least 1.", file=sys.stderr)
        return 2

    cases = load_cases(args.cases_file)
    if args.case:
        unknown = sorted(set(args.case) - {case["id"] for case in cases})
        if unknown:
            print(f"Unknown case id(s): {', '.join(unknown)}", file=sys.stderr)
            return 2
        cases = [case for case in cases if case["id"] in args.case]

    config = EvalConfig(
        model=model, prompt=args.prompt, exclude_tools=args.exclude, runs=args.runs, max_steps=args.max_steps, strict=args.strict,
    )
    anthropic_client = anthropic_client or anthropic.Anthropic()
    catalog = catalog or CatalogClient.from_env()
    print(f"{config.label}: {len(cases)} cases x {config.runs} runs")

    result = run_eval(anthropic_client, catalog, cases, config, progress=print, cases_file=Path(args.cases_file))
    report(result, save(result, repo_path(args.output)))
    return 0


def main_rescore(source: Path, cases_file: Path, output: Path) -> int:
    try:
        saved = json.loads(source.read_text(encoding="utf-8"))
        result = rescore(saved, load_cases(cases_file), source, cases_file)
    except (OSError, ValueError) as error:
        print(f"Cannot re-score {source}: {error}", file=sys.stderr)
        return 2
    except KeyError as error:
        print(f"Cannot re-score {source}: not a saved eval run (missing {error})", file=sys.stderr)
        return 2
    print(f"{result['config']['label']}: re-scored {source.name}")
    report(result, save(result, output))
    return 0


def report(result: dict, path: Path) -> None:
    summary = result["summary"]

    print("\nFailed checks:")
    for line in failure_report(result) or ["(none)"]:
        print(f"  {line}")
    print(
        f"\nRuns fully passed: {summary['runs_passed']}/{summary['runs'] - summary['errors']}, "
        f"errors: {summary['errors']}, cut off: {summary['cut_off']}, step-limit hits: {summary['step_limit_hits']}, "
        f"sanity failures: {summary['sanity_failures']}"
    )
    print(f"Tokens: {summary['total_input_tokens']} in, {summary['total_output_tokens']} out")
    environment = result["environment"]
    print(f"Code: {describe_git(environment['git'])}")
    if "rescored" in result:
        print(f"Checks: {describe_git(result['rescored']['git'])}")
    print(f"Catalog: {environment['catalog']}")
    print(f"\n{TABLE_HEADER}")
    print(table_row(result))
    print(f"\nSaved {path}")


def describe_git(git: dict) -> str:
    dirty = " + uncommitted changes" if git.get("uncommitted_changes") else ""
    return f"{git.get('commit') or git.get('error')}{dirty}"


if __name__ == "__main__":
    sys.exit(main())
