import json
import sys
from types import SimpleNamespace

import pytest

from chess_assistant.ai_coach import AICoach, CoachContext


class FakeCompletions:
    def __init__(self, response=None, stream=None):
        self.response = response
        self.stream = stream
        self.kwargs = None

    def create(self, **kwargs):
        self.kwargs = kwargs
        return self.stream if kwargs.get("stream") else self.response


def test_coach_sends_verified_context_and_token_limit(monkeypatch):
    completions = FakeCompletions(response=SimpleNamespace(choices=[SimpleNamespace(message=SimpleNamespace(content="Play for the center."))]))
    constructor = SimpleNamespace(chat=SimpleNamespace(completions=completions))
    options = {}
    def make_client(**kwargs):
        options.update(kwargs)
        return constructor
    monkeypatch.setitem(sys.modules, "openai", SimpleNamespace(OpenAI=make_client))
    coach = AICoach("test-secret", "test-model", "https://api.example/v1", max_output_tokens=500)
    context = CoachContext("rnbqkbnr/pppppppp/8/8/8/8/PPPPPPPP/RNBQKBNR w KQkq - 0 1", historical_context="One stored win.")
    answer = coach.ask("What is the plan?", context)
    payload = json.loads(completions.kwargs["messages"][1]["content"].split("\n\nQuestion:")[0].split("\n", 1)[1])
    assert answer == "Play for the center."
    assert payload["verified_fen"] == context.fen
    assert payload["historical_context"] == "One stored win."
    assert completions.kwargs["max_completion_tokens"] == 500
    assert options["base_url"] == "https://api.example/v1"
    assert options["timeout"] == 30


def test_coach_rejects_invalid_context_before_request(monkeypatch):
    completions = FakeCompletions()
    constructor = SimpleNamespace(chat=SimpleNamespace(completions=completions))
    monkeypatch.setitem(sys.modules, "openai", SimpleNamespace(OpenAI=lambda **_kwargs: constructor))
    coach = AICoach("test-secret", "test-model")
    with pytest.raises(ValueError, match="Invalid FEN"):
        coach.ask("Question", CoachContext("invalid"))
    assert completions.kwargs is None


def test_coach_supports_streamed_response(monkeypatch):
    chunks = [SimpleNamespace(choices=[SimpleNamespace(delta=SimpleNamespace(content=part))]) for part in ("Chess ", "plan.")]
    completions = FakeCompletions(stream=iter(chunks))
    constructor = SimpleNamespace(chat=SimpleNamespace(completions=completions))
    monkeypatch.setitem(sys.modules, "openai", SimpleNamespace(OpenAI=lambda **_kwargs: constructor))
    coach = AICoach("test-secret", "test-model", streaming=True)
    context = CoachContext("rnbqkbnr/pppppppp/8/8/8/8/PPPPPPPP/RNBQKBNR w KQkq - 0 1")
    received = []
    assert coach.ask("What now?", context, on_chunk=received.append) == "Chess plan."
    assert received == ["Chess ", "plan."]
    assert completions.kwargs["stream"] is True


def test_coach_custom_instructions_and_temperature(monkeypatch):
    completions = FakeCompletions(response=SimpleNamespace(choices=[SimpleNamespace(message=SimpleNamespace(content="Explain simply."))]))
    constructor = SimpleNamespace(chat=SimpleNamespace(completions=completions))
    monkeypatch.setitem(sys.modules, "openai", SimpleNamespace(OpenAI=lambda **_kwargs: constructor))
    coach = AICoach("test-secret", "test-model", temperature=0.2, custom_instructions="Use concise language.")
    context = CoachContext("rnbqkbnr/pppppppp/8/8/8/8/PPPPPPPP/RNBQKBNR w KQkq - 0 1")
    coach.ask("Why?", context)
    assert completions.kwargs["temperature"] == 0.2
    assert "Use concise language" in completions.kwargs["messages"][0]["content"]


def test_coach_uses_installed_sdk_without_network(monkeypatch):
    openai = pytest.importorskip("openai")
    httpx = pytest.importorskip("httpx2")
    seen = {}

    def respond(request):
        seen["url"] = str(request.url)
        seen["authorization"] = request.headers.get("authorization")
        seen["payload"] = json.loads(request.content)
        if seen["payload"].get("stream"):
            events = [
                {"id": "chatcmpl-stream", "object": "chat.completion.chunk", "created": 1, "model": "test-model",
                 "choices": [{"index": 0, "delta": {"content": "A clear "}, "finish_reason": None}]},
                {"id": "chatcmpl-stream", "object": "chat.completion.chunk", "created": 1, "model": "test-model",
                 "choices": [{"index": 0, "delta": {"content": "plan."}, "finish_reason": None}]},
                {"id": "chatcmpl-stream", "object": "chat.completion.chunk", "created": 1, "model": "test-model",
                 "choices": [{"index": 0, "delta": {}, "finish_reason": "stop"}]},
            ]
            content = "".join("data: " + json.dumps(event) + "\n\n" for event in events) + "data: [DONE]\n\n"
            return httpx.Response(200, content=content.encode(), headers={"content-type": "text/event-stream"}, request=request)
        return httpx.Response(200, json={
            "id": "chatcmpl-test",
            "object": "chat.completion",
            "created": 1,
            "model": "test-model",
            "choices": [{"index": 0, "message": {"role": "assistant", "content": "Use the open file."}, "finish_reason": "stop"}],
        }, request=request)

    real_openai = openai.OpenAI

    def client_factory(**kwargs):
        transport = httpx.MockTransport(respond)
        return real_openai(**kwargs, http_client=httpx.Client(transport=transport))

    monkeypatch.setattr(openai, "OpenAI", client_factory)
    coach = AICoach("mock-api-key", "test-model", "https://mock.example/v1", max_output_tokens=321)
    context = CoachContext("rnbqkbnr/pppppppp/8/8/8/8/PPPPPPPP/RNBQKBNR w KQkq - 0 1")
    assert coach.ask("Explain my plan", context) == "Use the open file."
    coach._client.close()
    assert seen["url"] == "https://mock.example/v1/chat/completions"
    assert seen["authorization"] == "Bearer mock-api-key"
    assert seen["payload"]["max_completion_tokens"] == 321

    nvidia_coach = AICoach("nvidia-test-key", "nvidia/test-model",
                           "https://integrate.api.nvidia.com/v1", max_output_tokens=321)
    assert nvidia_coach.ask("Explain my plan", context) == "Use the open file."
    nvidia_coach._client.close()
    assert seen["url"] == "https://integrate.api.nvidia.com/v1/chat/completions"
    assert seen["authorization"] == "Bearer nvidia-test-key"
    assert seen["payload"]["max_tokens"] == 321
    assert "max_completion_tokens" not in seen["payload"]

    streaming_coach = AICoach("mock-api-key", "test-model", "https://mock.example/v1", streaming=True)
    assert streaming_coach.ask("Explain", context) == "A clear plan."
    streaming_coach._client.close()
    assert seen["payload"]["stream"] is True
