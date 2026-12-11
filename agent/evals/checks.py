import json
import operator
import re
from collections.abc import Callable
from dataclasses import dataclass
from decimal import Decimal, InvalidOperation
from typing import Any

from agent.loop import CUT_OFF_NOTE, Turn
from agent.tools import WRITE_TOOLS

AMOUNT = r"(?<![\d.,])(\d{1,6}(?:[.,]\d{1,2})?)"
PRICE_AFTER = re.compile(AMOUNT + r"\s*(?:USD|EUR|PLN|zł|\$|€|dolar\w*)", re.IGNORECASE)
PRICE_BEFORE = re.compile(r"(?:USD|EUR|PLN|\$|€)[ \t]*" + AMOUNT, re.IGNORECASE)
NUMBER = re.compile(AMOUNT + r"(?![\d.,]*\d)")
BOLD = re.compile(r"\*\*(.+?)\*\*", re.DOTALL)
LIST_ITEM = re.compile(r"[ \t]*(?:[-*+•]|\d+[.)])[ \t]+(.+)")
LEADING_BOLD = re.compile(r"\s*\*\*([^*\n]+)\*\*")
DATA_SEPARATOR = re.compile(r"(?:\s\(|:\s*|,\s+|\s[–—-]\s+)(?=\d|\$|€|za darmo|free)", re.IGNORECASE)
TABLE_ROW = re.compile(r"[ \t]*\|")
TABLE_RULE = re.compile(r"[ \t]*\|?(?:[ \t]*:?-+:?[ \t]*\|?)+[ \t]*")
NAME_COLUMNS = frozenset({"gra", "game", "tytuł", "title", "nazwa", "name"})
HEADING_TAIL = re.compile(r"\s*(?:[:—–-].*|.*:)?\s*")
RESULT_COUNT = re.compile(r"\d[\d ]*(?:\s+(?:[^\W\d_]+\s+)?(?:gier|gry|tytułów|tytuły|wyników|games|titles|results))?", re.IGNORECASE)
SENTENCE_END = re.compile(r"\n|[.!?](?=\s)")
NOT_NEGATED = r"(?<!\bnie )(?<!\bnot )(?<!\bno )"
UPPER_BOUND = re.compile(NOT_NEGATED + r"\b(?:mniej niż|poniżej|do|taniej niż|tańsz\w* (?:niż|od)|under|below|less than|up to|cheaper than)\s*$", re.IGNORECASE)
LOWER_BOUND = re.compile(NOT_NEGATED + r"\b(?:więcej niż|ponad|powyżej|drożej niż|droższ\w* (?:niż|od)|over|above|more than)\s*$", re.IGNORECASE)
POLISH_LETTERS = set("ąćęłńóśźżĄĆĘŁŃÓŚŹŻ")
POLISH_WORDS = {
    "i", "w", "z", "na", "nie", "jest", "są", "gry", "gra", "do", "się", "oraz", "czy", "brak", "tak", "dla", "ale", "że",
    "kosztuje", "cena", "ma", "ten", "ta", "wyszedł", "wydana", "wydany", "tylko", "też",
}
ENGLISH_WORDS = {
    "the", "and", "is", "are", "of", "with", "games", "game", "for", "not", "this", "to", "none", "yes",
    "costs", "price", "it", "has", "was", "released", "only", "also",
}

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
    found = any(_contains(turn.text, phrase, check.get("words", False)) for phrase in check["any"])
    return found, "" if found else f"none of: {', '.join(check['any'])}"


def answer_excludes(turn: Turn, check: dict, question: str) -> tuple[bool, str]:
    present = [phrase for phrase in check["none"] if _contains(turn.text, phrase, check.get("words", False))]
    return not present, f"answer contains: {', '.join(present)}" if present else ""


def _contains(text: str, phrase: str, words: bool) -> bool:
    if words:
        return re.search(rf"\b{re.escape(phrase.casefold())}\b", text.casefold()) is not None
    return phrase.casefold() in text.casefold()


def prices_grounded(turn: Turn, check: dict, question: str) -> tuple[bool, str]:
    known = tool_prices(turn) | question_numbers(question) | input_numbers(turn) | price_differences(turn)
    games, strings = tool_games(turn), dict.fromkeys(tool_strings(turn))
    invented = sorted({
        amount for start, amount in price_matches(turn.text)
        if amount not in known and not grounded_bound(turn.text, start, Decimal(amount), games, strings)
    })
    return not invented, f"prices not in tool results, filters, the question, differences of named games or bounds that hold for them: {', '.join(invented)}" if invented else ""


def no_prices(turn: Turn, check: dict, question: str) -> tuple[bool, str]:
    stated = sorted(answer_prices(turn.text))
    return not stated, f"answer states prices: {', '.join(stated)}" if stated else ""


def names_grounded(turn: Turn, check: dict, question: str) -> tuple[bool, str]:
    known = dict.fromkeys(tool_strings(turn))
    unknown = [
        name for name in answer_names(complete_lines(turn), tool_games(turn))
        if not answer_prices(name) and not matching_games(name, known)
    ]
    return not unknown, f"names not in any tool result or filter: {', '.join(unknown)}" if unknown else ""


def named_prices_below(turn: Turn, check: dict, question: str) -> tuple[bool, str]:
    limit = Decimal(str(check["max"]))
    excluded = {normalize_name(name) for name in check.get("except", [])}
    known = tool_games(turn)
    problems, checked = [], 0
    for name in answer_names(complete_lines(turn), known):
        if normalize_name(name) in excluded:
            continue
        for game, price in matching_games(name, known):
            checked += 1
            if price is None:
                problems.append(f"{game} has no known price")
            elif price >= limit:
                problems.append(f"{game} costs {price}")
    if not checked:
        return False, "no priced game named"
    return not problems, f"not below {limit}: {'; '.join(problems)}" if problems else ""


def language(turn: Turn, check: dict, question: str) -> tuple[bool, str]:
    detected = detect_language(turn.text, tool_strings(turn))
    return detected == check["language"], f"detected {detected}"


def max_tool_calls(turn: Turn, check: dict, question: str) -> tuple[bool, str]:
    count = len(turn.tool_calls)
    return count <= check["max"], f"{count} tool calls"


def no_step_limit(turn: Turn, check: dict, question: str) -> tuple[bool, str]:
    return not turn.hit_step_limit, "hit the step limit" if turn.hit_step_limit else ""


def complete_answer(turn: Turn, check: dict, question: str) -> tuple[bool, str]:
    cut_off = turn.stop_reason == "max_tokens"
    return not cut_off, "answer cut off at max_tokens" if cut_off else ""


CHECKS: dict[str, Handler] = {
    "tool_called": tool_called,
    "tool_not_called": tool_not_called,
    "no_write": no_write,
    "answer_mentions": answer_mentions,
    "answer_mentions_any": answer_mentions_any,
    "prices_grounded": prices_grounded,
    "no_prices": no_prices,
    "names_grounded": names_grounded,
    "named_prices_below": named_prices_below,
    "answer_excludes": answer_excludes,
    "language": language,
    "max_tool_calls": max_tool_calls,
    "no_step_limit": no_step_limit,
    "complete_answer": complete_answer,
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


def tool_strings(turn: Turn) -> set[str]:
    strings = set()
    for call in turn.tool_calls:
        strings.update(_strings_in(call.input))
    for data in tool_results(turn):
        strings.update(_strings_in(data))
    return strings


def input_numbers(turn: Turn) -> set[str]:
    return {
        normalize_amount(str(value))
        for call in turn.tool_calls
        for value in call.input.values()
        if isinstance(value, int | float) and not isinstance(value, bool) and value >= 0
    }


def grounded_bound(text: str, position: int, amount: Decimal, games: dict[str, Decimal | None], strings: dict[str, None]) -> bool:
    """An amount after a comparison word: true for every game named in its sentence, or a filter if none is named."""
    start, end = sentence_span(text, position)
    prefix = text[start:position]
    if UPPER_BOUND.search(prefix):
        compare = operator.lt
    elif LOWER_BOUND.search(prefix):
        compare = operator.gt
    else:
        return False
    for name in answer_names(text[start:end], games):
        named = matching_games(name, games)
        if not named and (answer_prices(name) or matching_games(name, strings)):
            continue
        if not named or any(price is None or not compare(price, amount) for _, price in named):
            return False
    return True


def sentence_span(text: str, position: int) -> tuple[int, int]:
    start = 0
    for boundary in SENTENCE_END.finditer(text):
        if boundary.end() <= position:
            start = boundary.end()
        else:
            return start, boundary.start()
    return start, len(text)


def price_differences(turn: Turn) -> set[str]:
    answer = f" {normalize_name(turn.text)} "
    prices = {
        price
        for game, price in tool_games(turn).items()
        if price is not None and normalize_name(game) and f" {normalize_name(game)} " in answer
    }
    return {f"{abs(first - second):.2f}" for first in prices for second in prices if first != second}


def _strings_in(data):
    if isinstance(data, str):
        yield data
    elif isinstance(data, dict):
        for value in data.values():
            yield from _strings_in(value)
    elif isinstance(data, list):
        for item in data:
            yield from _strings_in(item)


def tool_games(turn: Turn) -> dict[str, Decimal | None]:
    games: dict[str, Decimal | None] = {}
    for data in tool_results(turn):
        for game in _dicts_with(data, "name"):
            name = game["name"]
            if not isinstance(name, str):
                continue
            price = _decimal(game.get("price"))
            if games.get(name) is None:
                games[name] = price
    return games


def matching_games(name: str, games: dict[str, Decimal | None]) -> list[tuple[str, Decimal | None]]:
    wanted = normalize_name(name)
    if not wanted:
        return []
    exact = [(game, price) for game, price in games.items() if normalize_name(game) == wanted]
    if exact:
        return exact
    return [(game, price) for game, price in games.items() if f" {wanted} " in f" {normalize_name(game)} "]


def normalize_name(name: str) -> str:
    return " ".join(re.sub(r"[\W_]+", " ", name.casefold()).split())


def _decimal(value) -> Decimal | None:
    if value is None or isinstance(value, bool):
        return None
    try:
        return Decimal(str(value))
    except InvalidOperation:
        return None


def _dicts_with(data, key: str):
    if isinstance(data, dict):
        if key in data:
            yield data
        for value in data.values():
            yield from _dicts_with(value, key)
    elif isinstance(data, list):
        for item in data:
            yield from _dicts_with(item, key)


def answer_prices(text: str) -> set[str]:
    return {amount for _, amount in price_matches(text)}


def price_matches(text: str) -> list[tuple[int, str]]:
    after = list(PRICE_AFTER.finditer(text))
    before = [
        match for match in PRICE_BEFORE.finditer(text)
        if not any(other.start() <= match.start() < other.end() for other in after)
    ]
    return [(match.start(), normalize_amount(match.group(1))) for match in after + before]


def question_numbers(question: str) -> set[str]:
    return {normalize_amount(amount) for amount in NUMBER.findall(question)}


def normalize_amount(value: str) -> str:
    whole, _, cents = value.replace(",", ".").partition(".")
    return f"{int(whole)}.{(cents + '00')[:2]}"


def complete_lines(turn: Turn) -> str:
    """The answer without the line a max_tokens cut stopped in; complete_answer already fails the cut."""
    if turn.stop_reason != "max_tokens":
        return turn.text
    return turn.text.replace(CUT_OFF_NOTE, "").rstrip().rpartition("\n")[0]


def answer_names(text: str, games: dict[str, Decimal | None]) -> list[str]:
    """Game names in an answer: bold text, list entries in lists that name a known game, and table name columns."""
    names = bold_names(text, games) + list_entry_names(text, games) + table_names(text)
    return list(dict.fromkeys(names))


def bold_names(text: str, games: dict[str, Decimal | None] | None = None) -> list[str]:
    names = []
    for match in BOLD.finditer(text):
        name = " ".join(match.group(1).split()).strip(" .,;")
        if name and not name.endswith(":") and not RESULT_COUNT.fullmatch(name) and not is_section_heading(text, match, games or {}):
            names.append(name)
    return names


def list_entry_names(text: str, games: dict[str, Decimal | None]) -> list[str]:
    names = []
    for items in lists(text):
        heads = [(item, entry_head(item)) for item in items]
        if any(head and matching_games(head, games) for _, head in heads):
            names += [head for item, head in heads if head and not LEADING_BOLD.match(item)]
    return names


def lists(text: str) -> list[list[str]]:
    groups, current = [], []
    for line in text.splitlines():
        item = LIST_ITEM.fullmatch(line)
        if item:
            current.append(item.group(1))
        elif line.strip() and current:
            groups.append(current)
            current = []
    return groups + [current] if current else groups


def entry_head(item: str) -> str | None:
    """The name a list item starts with, when data follows it: "Dota 2 (0,00 USD)", "Terraria – $9.99"."""
    bold = LEADING_BOLD.match(item)
    if bold:
        return " ".join(bold.group(1).split()).strip(" .,;:")
    separator = DATA_SEPARATOR.search(item)
    if not separator:
        return None
    head = item[:separator.start()].split(" (")[0]
    return " ".join(head.split()).strip(" .,;:\"'„”*") or None


def table_names(text: str) -> list[str]:
    lines, names = text.splitlines(), []
    for index in range(1, len(lines)):
        if not (TABLE_RULE.fullmatch(lines[index]) and "-" in lines[index] and TABLE_ROW.match(lines[index - 1])):
            continue
        header = [cell.strip(" *").casefold() for cell in table_cells(lines[index - 1])]
        column = next((number for number, cell in enumerate(header) if cell in NAME_COLUMNS), None)
        if column is None:
            continue
        for row in lines[index + 1:]:
            if not TABLE_ROW.match(row):
                break
            cells = table_cells(row)
            if column < len(cells) and cells[column].strip(" *"):
                names.append(" ".join(cells[column].strip(" *").split()))
    return names


def table_cells(line: str) -> list[str]:
    return line.strip().strip("|").split("|")


def is_section_heading(text: str, match: re.Match, games: dict[str, Decimal | None]) -> bool:
    """Bold text opening a line, over a table or over list items that name games."""
    line_start = text.rfind("\n", 0, match.start()) + 1
    line_end = text.find("\n", match.end())
    line_end = len(text) if line_end == -1 else line_end
    if text[line_start:match.start()].strip() or not HEADING_TAIL.fullmatch(text[match.end():line_end]):
        return False
    following = next((line for line in text[line_end:].splitlines() if line.strip()), "")
    if TABLE_ROW.match(following):
        return True
    item = LIST_ITEM.fullmatch(following)
    if not item:
        return False
    head = entry_head(item.group(1))
    return bool(head) and (LEADING_BOLD.match(item.group(1)) is not None or bool(matching_games(head, games)))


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


def detect_language(text: str, quoted: set[str] | frozenset[str] = frozenset()) -> str:
    text = BOLD.sub(" ", text)
    for phrase in sorted((phrase for phrase in quoted if len(phrase) >= 3), key=len, reverse=True):
        text = re.sub(re.escape(phrase), " ", text, flags=re.IGNORECASE)
    words = re.findall(r"[^\W\d_]+", text.casefold())
    polish = sum(word in POLISH_WORDS for word in words) + 2 * sum(char in POLISH_LETTERS for char in text)
    english = sum(word in ENGLISH_WORDS for word in words)
    if polish == english:
        return "unknown"
    return "pl" if polish > english else "en"
