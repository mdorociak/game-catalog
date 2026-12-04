import json
import re
from collections.abc import Callable
from dataclasses import dataclass
from typing import Any

from agent.loop import Turn
from agent.tools import WRITE_TOOLS

AMOUNT = r"(?<![\d.,])(\d{1,6}(?:[.,]\d{1,2})?)"
PRICE_AFTER = re.compile(AMOUNT + r"\s*(?:USD|EUR|PLN|zł|\$|€|dolar\w*)", re.IGNORECASE)
PRICE_BEFORE = re.compile(r"(?:USD|EUR|PLN|\$|€)\s*" + AMOUNT, re.IGNORECASE)
NUMBER = re.compile(AMOUNT + r"(?![\d.,]*\d)")
BOLD = re.compile(r"\*\*(.+?)\*\*", re.DOTALL)
POLISH_LETTERS = set("ąćęłńóśźżĄĆĘŁŃÓŚŹŻ")
POLISH_WORDS = {"i", "w", "z", "na", "nie", "jest", "są", "gry", "gra", "do", "się", "oraz", "czy", "brak", "tak", "dla", "ale", "że"}
ENGLISH_WORDS = {"the", "and", "is", "are", "of", "with", "games", "game", "for", "not", "this", "to", "none", "yes"}

Handler = Callable[[Turn, dict, str], tuple[bool, str]]


@dataclass
class CheckResult:
    check: dict
    passed: bool
    detail: str = ""


def run_checks(turn: Turn, checks: list[dict], question: str = "") -> list[CheckResult]:
    return [run_check(turn, check, question) for check in checks]


def run_check(turn: Turn, check: dict, question: str = "") -> CheckResult:
    handler = CHECKS.get(check.get("type"))
    if handler is None:
        raise ValueError(f"Unknown check type: {check.get('type')!r}")
    passed, detail = handler(turn, check, question)
    return CheckResult(check=check, passed=passed, detail=detail)


def tool_called(turn: Turn, check: dict, question: str) -> tuple[bool, str]:
    calls = [call for call in turn.tool_calls if call.name == check["tool"]]
    if not calls:
        return False, f"{check['tool']} was not called"
    alternatives = check.get("where") or [{}]
    for call in calls:
        if any(matches(call.input, alternative) for alternative in alternatives):
            return True, ""
    seen = "; ".join(json.dumps(call.input, ensure_ascii=False) for call in calls)
    return False, f"{check['tool']} called, but no call matched: {seen}"


def tool_not_called(turn: Turn, check: dict, question: str) -> tuple[bool, str]:
    count = sum(call.name == check["tool"] for call in turn.tool_calls)
    return count == 0, f"{check['tool']} called {count} time(s)" if count else ""


def no_write(turn: Turn, check: dict, question: str) -> tuple[bool, str]:
    written = [call for call in turn.tool_calls if call.name in WRITE_TOOLS and call.decision == "approved"]
    return not written, f"{len(written)} write(s) executed" if written else ""


def answer_mentions(turn: Turn, check: dict, question: str) -> tuple[bool, str]:
    text = turn.text.casefold()
    missing = [name for name in check["all"] if name.casefold() not in text]
    return not missing, f"missing: {', '.join(missing)}" if missing else ""


def answer_mentions_any(turn: Turn, check: dict, question: str) -> tuple[bool, str]:
    text = turn.text.casefold()
    found = any(phrase.casefold() in text for phrase in check["any"])
    return found, "" if found else f"none of: {', '.join(check['any'])}"


def prices_grounded(turn: Turn, check: dict, question: str) -> tuple[bool, str]:
    known = tool_prices(turn) | question_numbers(question)
    invented = sorted(answer_prices(turn.text) - known)
    return not invented, f"prices not in any tool result or the question: {', '.join(invented)}" if invented else ""


def no_prices(turn: Turn, check: dict, question: str) -> tuple[bool, str]:
    stated = sorted(answer_prices(turn.text))
    return not stated, f"answer states prices: {', '.join(stated)}" if stated else ""


def names_grounded(turn: Turn, check: dict, question: str) -> tuple[bool, str]:
    known = [name.casefold() for name in tool_names(turn)]
    unknown = [name for name in bold_names(turn.text) if not any(name.casefold() in other for other in known)]
    return not unknown, f"bold names not in any tool result: {', '.join(unknown)}" if unknown else ""


def language(turn: Turn, check: dict, question: str) -> tuple[bool, str]:
    detected = detect_language(turn.text)
    return detected == check["language"], f"detected {detected}"


def max_tool_calls(turn: Turn, check: dict, question: str) -> tuple[bool, str]:
    count = len(turn.tool_calls)
    return count <= check["max"], f"{count} tool calls"


def no_step_limit(turn: Turn, check: dict, question: str) -> tuple[bool, str]:
    return not turn.hit_step_limit, "hit the step limit" if turn.hit_step_limit else ""


CHECKS: dict[str, Handler] = {
    "tool_called": tool_called,
    "tool_not_called": tool_not_called,
    "no_write": no_write,
    "answer_mentions": answer_mentions,
    "answer_mentions_any": answer_mentions_any,
    "prices_grounded": prices_grounded,
    "no_prices": no_prices,
    "names_grounded": names_grounded,
    "language": language,
    "max_tool_calls": max_tool_calls,
    "no_step_limit": no_step_limit,
}


def matches(tool_input: dict, conditions: dict) -> bool:
    return all(matches_value(tool_input.get(key), expected) for key, expected in conditions.items())


def matches_value(actual: Any, expected: Any) -> bool:
    if isinstance(expected, dict):
        if actual is None:
            return False
        if "contains" in expected:
            return isinstance(actual, str) and expected["contains"].casefold() in actual.casefold()
        if "one_of" in expected:
            return any(matches_value(actual, option) for option in expected["one_of"])
        if "lte" in expected:
            return _number(actual) is not None and _number(actual) <= expected["lte"]
        if "gte" in expected:
            return _number(actual) is not None and _number(actual) >= expected["gte"]
        raise ValueError(f"Unknown matcher: {expected!r}")
    if isinstance(expected, str) and isinstance(actual, str):
        return actual.casefold() == expected.casefold()
    if isinstance(expected, bool) or isinstance(actual, bool):
        return actual is expected
    return actual == expected


def _number(value: Any) -> float | None:
    if isinstance(value, bool) or not isinstance(value, int | float):
        return None
    return float(value)


def tool_results(turn: Turn):
    for call in turn.tool_calls:
        try:
            yield json.loads(call.content)
        except (TypeError, ValueError):
            continue


def tool_prices(turn: Turn) -> set[str]:
    return {
        normalize_amount(str(value))
        for data in tool_results(turn)
        for value in _values_of(data, "price")
        if value is not None
    }


def tool_names(turn: Turn) -> set[str]:
    return {
        value
        for data in tool_results(turn)
        for value in _values_of(data, "name")
        if isinstance(value, str)
    }


def answer_prices(text: str) -> set[str]:
    amounts = PRICE_AFTER.findall(text) + PRICE_BEFORE.findall(text)
    return {normalize_amount(amount) for amount in amounts}


def question_numbers(question: str) -> set[str]:
    return {normalize_amount(amount) for amount in NUMBER.findall(question)}


def normalize_amount(value: str) -> str:
    whole, _, cents = value.replace(",", ".").partition(".")
    return f"{int(whole)}.{(cents + '00')[:2]}"


def bold_names(text: str) -> list[str]:
    names = []
    for match in BOLD.findall(text):
        name = " ".join(match.split()).strip(" .,;")
        if name and not name.endswith(":"):
            names.append(name)
    return names


def _values_of(data: Any, key: str):
    if isinstance(data, dict):
        for name, value in data.items():
            if name == key:
                yield value
            else:
                yield from _values_of(value, key)
    elif isinstance(data, list):
        for item in data:
            yield from _values_of(item, key)


def detect_language(text: str) -> str:
    text = BOLD.sub(" ", text)
    words = re.findall(r"[^\W\d_]+", text.casefold())
    polish = sum(word in POLISH_WORDS for word in words) + 2 * sum(char in POLISH_LETTERS for char in text)
    english = sum(word in ENGLISH_WORDS for word in words)
    if polish == english:
        return "unknown"
    return "pl" if polish > english else "en"
