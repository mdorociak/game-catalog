import copy

import httpx
from anthropic.types import Message, TextBlock, ToolUseBlock, Usage

from agent.client import CatalogClient
from agent.tools import ToolOutcome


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
        return ToolOutcome(*self.results.get(name, (f'{{"tool": "{name}"}}', False)))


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


BALATRO = {
    "appid": 2379780, "name": "Balatro", "release_date": "2024-02-20", "price": "14.99",
    "is_free": False, "positive": 150000, "negative": 2000, "genres": ["Indie", "Strategy"],
    "required_age": 0, "categories": ["Single-player"], "tags": [],
}


WISHLIST_ITEM = {"id": 1, "game": 2379780, "game_name": "Balatro", "added_at": "2026-11-29T15:00:00Z"}


def ok_lookup(request):
    return httpx.Response(200, json=BALATRO)


def timeout(request):
    raise httpx.ReadTimeout("timed out", request=request)


def refused(request):
    raise httpx.ConnectError("Connection refused", request=request)


def server_error(request):
    return httpx.Response(500, text="boom")


def not_found(request):
    return httpx.Response(404, json={"detail": "Not found."})


class FakeCatalog:
    def __init__(self, lookup=ok_lookup):
        self.lookup = lookup
        self.requests: list[tuple[str, str]] = []
        self.client = CatalogClient("http://catalog.test/api", transport=httpx.MockTransport(self))

    def __call__(self, request):
        self.requests.append((request.method, request.url.path))
        if request.method == "GET" and request.url.path == "/api/games/2379780/":
            return self.lookup(request)
        if request.method == "POST" and request.url.path == "/api/wishlist/":
            return httpx.Response(201, json=WISHLIST_ITEM)
        if request.method == "GET" and request.url.path == "/api/games/":
            return httpx.Response(200, json={"count": 1, "next": None, "previous": None, "results": [BALATRO]})
        return httpx.Response(404, json={"detail": "Not found."})

    @property
    def writes(self):
        return [r for r in self.requests if r[0] == "POST"]


class RecordingConfirm:
    def __init__(self, answer=True):
        self.answer = answer
        self.questions: list[str] = []

    def __call__(self, question):
        self.questions.append(question)
        if isinstance(self.answer, BaseException):
            raise self.answer
        return self.answer
