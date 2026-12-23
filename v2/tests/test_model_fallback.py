"""Fault-injection tests for the Luna/Haiku fallback; no network, AWS or real keys."""

from __future__ import annotations

import asyncio
import json
import selectors
from collections.abc import AsyncIterator, Callable
from dataclasses import dataclass, field
from types import SimpleNamespace
from typing import Any, cast

import httpx2
import pytest
from opentelemetry.sdk.trace import TracerProvider
from opentelemetry.sdk.trace.export import SimpleSpanProcessor
from opentelemetry.sdk.trace.export.in_memory_span_exporter import (
    InMemorySpanExporter,
)
from strands import tool  # pyright: ignore[reportUnknownVariableType]

from agent import toll_agent
from agent.agentcore_entrypoint import TollChatRuntime
from agent.telemetry import Redactor

LUNA_SENTINEL = "fixture-luna-0001"
HAIKU_SENTINEL = "fixture-haiku-0002"
QUESTION = "What is the toll from the Leesburg Bypass to Route 28 right now?"
LUNA_ANSWER = "Luna says the toll is four dollars."
HAIKU_ANSWER = "Haiku says the toll is four dollars."
_POINT = {
    "point_id": "greenway:1:entry:EB",
    "network_id": "greenway",
    "source_node_id": "1",
    "point_type": "entry",
    "direction": "EB",
    "label": "Exit 1 - US 15/SR 7 (Leesburg Bypass)",
    "aliases": ["Leesburg"],
    "location": {"type": "Point", "coordinates": [-77.5652813, 39.1000972]},
}


class FakeClock:
    def __init__(self) -> None:
        self.now = 1000.0

    def __call__(self) -> float:
        return self.now

    async def sleep(self, seconds: float) -> None:
        self.now += seconds


class _Stream(httpx2.AsyncByteStream):
    def __init__(self, chunks: list[bytes], error: Exception | None) -> None:
        self.chunks = chunks
        self.error = error

    async def __aiter__(self) -> AsyncIterator[bytes]:
        for chunk in self.chunks:
            yield chunk
        if self.error is not None:
            raise self.error


def _sse(events: list[tuple[str, dict[str, Any]]]) -> list[bytes]:
    return [f"event: {n}\ndata: {json.dumps(d)}\n\n".encode() for n, d in events]


def _stream_response(
    events: list[tuple[str, dict[str, Any]]], error: Exception | None = None
) -> httpx2.Response:
    return httpx2.Response(
        200,
        headers={"content-type": "text/event-stream"},
        stream=_Stream(_sse(events), error),
    )


_USAGE = {
    "input_tokens": 10,
    "output_tokens": 5,
    "total_tokens": 15,
    "input_tokens_details": {"cached_tokens": 0},
    "output_tokens_details": {"reasoning_tokens": 0},
}


def _luna_events(text: str, partial: bool = False) -> list[tuple[str, dict[str, Any]]]:
    events: list[tuple[str, dict[str, Any]]] = [
        ("response.created", {"type": "response.created", "response": {"id": "r1"}}),
        (
            "response.output_text.delta",
            {"type": "response.output_text.delta", "delta": text, "item_id": "m1"},
        ),
    ]
    if not partial:
        events.append(
            (
                "response.completed",
                {
                    "type": "response.completed",
                    "response": {"id": "r1", "usage": _USAGE},
                },
            )
        )
    return events


def _luna_tool_events(call_id: str) -> list[tuple[str, dict[str, Any]]]:
    return [
        ("response.created", {"type": "response.created", "response": {"id": "r1"}}),
        (
            "response.output_item.added",
            {
                "type": "response.output_item.added",
                "item": {
                    "type": "function_call",
                    "call_id": call_id,
                    "name": "lookup_toll",
                    "id": "fc1",
                    "arguments": "",
                },
            },
        ),
        (
            "response.function_call_arguments.done",
            {
                "type": "response.function_call_arguments.done",
                "item_id": "fc1",
                "arguments": json.dumps({"route": "greenway"}),
            },
        ),
        (
            "response.completed",
            {"type": "response.completed", "response": {"id": "r1", "usage": _USAGE}},
        ),
    ]


def _haiku_events(
    text: str, stop_reason: str = "end_turn", partial: bool = False
) -> list[tuple[str, dict[str, Any]]]:
    events: list[tuple[str, dict[str, Any]]] = [
        (
            "message_start",
            {
                "type": "message_start",
                "message": {
                    "id": "m1",
                    "type": "message",
                    "role": "assistant",
                    "model": "claude-haiku-5-5",
                    "content": [],
                    "usage": {"input_tokens": 10, "output_tokens": 1},
                },
            },
        ),
        (
            "content_block_start",
            {
                "type": "content_block_start",
                "index": 0,
                "content_block": {"type": "text", "text": ""},
            },
        ),
        (
            "content_block_delta",
            {
                "type": "content_block_delta",
                "index": 0,
                "delta": {"type": "text_delta", "text": text},
            },
        ),
    ]
    if not partial:
        events += [
            ("content_block_stop", {"type": "content_block_stop", "index": 0}),
            (
                "message_delta",
                {
                    "type": "message_delta",
                    "delta": {"stop_reason": stop_reason, "stop_sequence": None},
                    "usage": {"output_tokens": 5},
                },
            ),
            ("message_stop", {"type": "message_stop"}),
        ]
    return events


Behavior = Callable[[httpx2.Request], httpx2.Response]


def luna_ok(text: str = LUNA_ANSWER) -> Behavior:
    return lambda _r: _stream_response(_luna_events(text))


def haiku_ok(text: str = HAIKU_ANSWER, stop_reason: str = "end_turn") -> Behavior:
    return lambda _r: _stream_response(_haiku_events(text, stop_reason))


def http_error(status: int, clock: FakeClock | None = None) -> Behavior:
    def respond(_request: httpx2.Request) -> httpx2.Response:
        if clock is not None:
            clock.now += 1
        return httpx2.Response(
            status,
            json={
                "type": "error",
                "error": {"type": "api_error", "message": "boom", "code": "boom"},
            },
        )

    return respond


def raises(
    error: Exception, seconds: float = 0, clock: FakeClock | None = None
) -> Behavior:
    def respond(_request: httpx2.Request) -> httpx2.Response:
        if clock is not None:
            clock.now += seconds
        raise error

    return respond


def broken_after_text(provider: str) -> Behavior:
    events = (
        _luna_events("Partial luna answer. Still going", partial=True)
        if provider == "luna"
        else _haiku_events("Partial haiku answer. Still going", partial=True)
    )
    return lambda _r: _stream_response(events, httpx2.ReadError("connection reset"))


@dataclass
class Provider:
    script: list[Behavior] = field(default_factory=lambda: list[Behavior]())
    requests: list[dict[str, Any]] = field(
        default_factory=lambda: list[dict[str, Any]]()
    )
    starts: list[float] = field(default_factory=lambda: list[float]())


@dataclass
class World:
    clock: FakeClock
    luna: Provider
    haiku: Provider
    parameters: list[str]
    tool_calls: list[dict[str, Any]]


@pytest.fixture
def world(monkeypatch: pytest.MonkeyPatch) -> World:
    clock = FakeClock()
    luna, haiku = Provider(), Provider()
    parameters: list[str] = []
    monkeypatch.setattr(toll_agent, "_clock", clock)
    monkeypatch.setattr(toll_agent, "_sleep", clock.sleep)

    class Ssm:
        def get_parameter(self, Name: str, WithDecryption: bool) -> dict[str, Any]:
            assert WithDecryption is True
            parameters.append(Name)
            keys = {
                "/nova-toll/openai_api_key": LUNA_SENTINEL,
                "/nova-toll/anthropic-api": HAIKU_SENTINEL,
            }
            return {"Parameter": {"Value": keys[Name]}}

    def ssm_client(*_args: object, **_kwargs: object) -> Ssm:
        return Ssm()

    monkeypatch.setattr(toll_agent.boto3, "client", ssm_client)

    async def handle(_self: object, request: httpx2.Request) -> httpx2.Response:
        provider = {"api.openai.com": luna, "api.anthropic.com": haiku}[
            request.url.host
        ]
        provider.requests.append(json.loads(request.content))
        provider.starts.append(clock.now)
        assert provider.script, f"unexpected call to {request.url.host}"
        return provider.script.pop(0)(request)

    monkeypatch.setattr(httpx2.AsyncHTTPTransport, "handle_async_request", handle)
    return World(clock, luna, haiku, parameters, [])


def _runtime(world: World) -> TollChatRuntime:
    @tool
    def lookup_toll(route: str) -> dict[str, str]:
        """Look up a toll."""
        world.tool_calls.append({"route": route})
        return {"total_usd": "4.00"}

    return TollChatRuntime(
        lambda: toll_agent.build_agent(
            prompt_points=cast(Any, [_POINT]), tools=[lookup_toll]
        )
    )


def _turn(runtime: TollChatRuntime) -> list[dict[str, object]]:
    async def collect() -> list[dict[str, object]]:
        return [e async for e in runtime.stream({"prompt": QUESTION})]

    return asyncio.run(collect())


class _VirtualSelector(selectors.DefaultSelector):
    def __init__(self, clock: FakeClock) -> None:
        super().__init__()
        self.clock = clock

    def select(
        self, timeout: float | None = None
    ) -> list[tuple[selectors.SelectorKey, int]]:
        ready = super().select(0 if timeout is None else min(timeout, 0.05))
        if not ready and timeout is not None:
            self.clock.now += timeout
        return ready


def _virtual_turn(world: World, runtime: TollChatRuntime) -> list[dict[str, object]]:
    async def collect() -> list[dict[str, object]]:
        return [e async for e in runtime.stream({"prompt": QUESTION})]

    def make_loop() -> asyncio.AbstractEventLoop:
        loop = asyncio.SelectorEventLoop(_VirtualSelector(world.clock))
        loop.time = world.clock
        return loop

    with asyncio.Runner(loop_factory=make_loop) as runner:
        return runner.run(collect())


class _Stalled(httpx2.AsyncByteStream):
    async def __aiter__(self) -> AsyncIterator[bytes]:
        for chunk in _sse(_luna_events("", partial=True)[:1]):
            yield chunk
        await asyncio.Event().wait()


def _tool_use_after(clock: FakeClock, seconds: float) -> Behavior:
    def respond(_request: httpx2.Request) -> httpx2.Response:
        clock.now += seconds
        return _stream_response(_luna_tool_events("call_1"))

    return respond


def _stalls_without_text(_request: httpx2.Request) -> httpx2.Response:
    return httpx2.Response(
        200, headers={"content-type": "text/event-stream"}, stream=_Stalled()
    )


def _last(events: list[dict[str, object]]) -> dict[str, object]:
    return events[-1]


def _answer(events: list[dict[str, object]]) -> str:
    assert _last(events)["type"] == "answer", events
    return str(_last(events)["text"])


def _unavailable(events: list[dict[str, object]]) -> None:
    assert _last(events)["type"] == "error"
    assert _last(events)["code"] == "agent_unavailable"
    assert not [e for e in events if e["type"] == "answer"]


def _system_text(request: dict[str, Any]) -> str:
    return json.dumps(request["system"])


def test_primary_success_never_touches_haiku_or_its_key(world: World) -> None:
    world.luna.script = [luna_ok()]

    events = _turn(_runtime(world))

    assert LUNA_ANSWER in _answer(events)
    assert len(world.luna.requests) == 1
    assert world.haiku.requests == []
    assert "/nova-toll/anthropic-api" not in world.parameters


def _status(code: int) -> Callable[[FakeClock], Behavior]:
    return lambda clock: http_error(code, clock)


def _refused(_clock: FakeClock) -> Behavior:
    return raises(httpx2.ConnectError("refused"))


def _slow(clock: FakeClock) -> Behavior:
    return raises(httpx2.ReadTimeout("slow"), 5, clock)


@pytest.mark.parametrize(
    "failure",
    [_status(500), _status(503), _status(529), _status(429), _refused, _slow],
    ids=["500", "503", "529", "429", "connect", "timeout"],
)
def test_luna_outage_is_served_by_haiku(
    world: World, failure: Callable[[FakeClock], Behavior]
) -> None:
    world.luna.script = [failure(world.clock), failure(world.clock)]
    world.haiku.script = [haiku_ok()]

    events = _turn(_runtime(world))

    assert HAIKU_ANSWER in _answer(events)
    assert len(world.luna.requests) == (1 if failure is _slow else 2)
    assert len(world.haiku.requests) == 1
    request = world.haiku.requests[0]
    assert request["model"] == "claude-haiku-5-5"
    assert request["thinking"] == {"type": "disabled"}
    assert request["system"][0]["cache_control"] == {"type": "ephemeral"}
    assert "Leesburg" in _system_text(request)
    assert world.parameters == ["/nova-toll/openai_api_key", "/nova-toll/anthropic-api"]
    assert world.clock.now - 1000 < toll_agent.TURN_DEADLINE_SECONDS


def test_haiku_primary_outage_is_served_by_luna(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(toll_agent, "_PRIMARY_PROVIDER", "haiku")
    world.haiku.script = [http_error(500), http_error(500)]
    world.luna.script = [luna_ok()]

    events = _turn(_runtime(world))

    assert LUNA_ANSWER in _answer(events)
    assert len(world.haiku.requests) == 2
    assert len(world.luna.requests) == 1
    assert world.parameters == ["/nova-toll/anthropic-api", "/nova-toll/openai_api_key"]


def test_a_transient_failure_is_retried_on_the_same_provider(world: World) -> None:
    world.luna.script = [http_error(500), luna_ok()]

    events = _turn(_runtime(world))

    assert LUNA_ANSWER in _answer(events)
    assert world.haiku.requests == []


def test_the_turn_stops_attempting_at_the_deadline(world: World) -> None:
    world.luna.script = [raises(httpx2.ReadTimeout("slow"), 30, world.clock)]
    world.haiku.script = [raises(httpx2.ReadTimeout("slow"), 30, world.clock)]

    events = _turn(_runtime(world))

    _unavailable(events)
    assert len(world.luna.requests) == 1
    assert len(world.haiku.requests) == 1
    deadline = 1000 + toll_agent.TURN_DEADLINE_SECONDS
    assert all(start < deadline for start in world.luna.starts + world.haiku.starts)


def test_a_primary_stalled_after_a_tool_result_leaves_the_alternate_time_to_answer(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    exporter = InMemorySpanExporter()
    provider = TracerProvider()
    provider.add_span_processor(SimpleSpanProcessor(exporter))
    span = provider.get_tracer(__name__).start_span("turn")
    monkeypatch.setattr(
        toll_agent, "trace", SimpleNamespace(get_current_span=lambda: span)
    )
    world.luna.script = [_tool_use_after(world.clock, 15), _stalls_without_text]
    world.haiku.script = [haiku_ok()]

    events = _virtual_turn(world, _runtime(world))
    span.end()

    assert HAIKU_ANSWER in _answer(events)
    assert world.tool_calls == [{"route": "greenway"}]
    assert len(world.luna.requests) == 2
    assert len(world.haiku.requests) == 1
    handoff = json.dumps(world.haiku.requests[0]["messages"])
    assert "tool_result" in handoff
    assert "4.00" in handoff
    deadline = 1000 + toll_agent.TURN_DEADLINE_SECONDS
    assert world.haiku.starts[0] < deadline
    assert world.clock.now < deadline
    attributes = dict(exporter.get_finished_spans()[0].attributes or {})
    assert attributes["tollchat.model.answered"] == "claude-haiku-5-5"
    assert attributes["tollchat.model.fallback_reason"] != toll_agent.NO_FALLBACK


@pytest.mark.parametrize("status", [400, 401])
def test_invalid_request_and_auth_errors_do_not_switch(
    world: World, status: int
) -> None:
    world.luna.script = [http_error(status)]

    events = _turn(_runtime(world))

    _unavailable(events)
    assert len(world.luna.requests) == 1
    assert world.haiku.requests == []
    assert "/nova-toll/anthropic-api" not in world.parameters


def test_luna_safety_refusal_does_not_switch(world: World) -> None:
    refusal = [
        ("response.created", {"type": "response.created", "response": {"id": "r1"}}),
        (
            "response.failed",
            {
                "type": "response.failed",
                "response": {
                    "id": "r1",
                    "error": {"code": "content_filter", "message": "refused"},
                },
            },
        ),
    ]
    world.luna.script = [lambda _r: _stream_response(refusal)]

    events = _turn(_runtime(world))

    _unavailable(events)
    assert len(world.luna.requests) == 1
    assert world.haiku.requests == []


def test_haiku_safety_refusal_does_not_switch(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(toll_agent, "_PRIMARY_PROVIDER", "haiku")
    world.haiku.script = [haiku_ok("I cannot help with that.", "refusal")]

    _turn(_runtime(world))

    assert len(world.haiku.requests) == 1
    assert world.luna.requests == []


@pytest.mark.parametrize("provider", ["luna", "haiku"])
def test_failure_after_streamed_text_is_unavailable_without_a_second_answer(
    world: World, monkeypatch: pytest.MonkeyPatch, provider: str
) -> None:
    monkeypatch.setattr(toll_agent, "_PRIMARY_PROVIDER", provider)
    primary, other = (
        (world.luna, world.haiku) if provider == "luna" else (world.haiku, world.luna)
    )
    primary.script = [broken_after_text(provider)]
    other.script = [luna_ok() if provider == "haiku" else haiku_ok()]

    events = _turn(_runtime(world))

    _unavailable(events)
    assert [e for e in events if e["type"] == "text"]
    assert len(primary.requests) == 1
    assert other.requests == []


def test_outage_in_a_tool_loop_switches_without_replaying_the_tool(
    world: World,
) -> None:
    world.luna.script = [
        lambda _r: _stream_response(_luna_tool_events("call_1")),
        http_error(500),
        http_error(500),
    ]
    world.haiku.script = [haiku_ok()]

    events = _turn(_runtime(world))

    assert HAIKU_ANSWER in _answer(events)
    assert world.tool_calls == [{"route": "greenway"}]
    assert len(world.luna.requests) == 3
    handoff = json.dumps(world.haiku.requests[0]["messages"])
    assert "tool_use" in handoff
    assert "tool_result" in handoff
    assert "4.00" in handoff
    assert world.haiku.requests[0]["tools"][0]["name"] == "lookup_toll"
    assert QUESTION in handoff


def test_both_providers_failing_is_unavailable_and_the_next_turn_retries_primary(
    world: World,
) -> None:
    runtime = _runtime(world)
    world.luna.script = [http_error(500), http_error(500)]
    world.haiku.script = [http_error(500), http_error(500)]

    _unavailable(_turn(runtime))

    assert len(world.luna.requests) == 2
    assert len(world.haiku.requests) == 2

    world.luna.script = [luna_ok()]
    assert LUNA_ANSWER in _answer(_turn(runtime))
    assert len(world.luna.requests) == 3
    assert len(world.haiku.requests) == 2


def test_telemetry_records_the_route_and_never_keys_or_text(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    exporter = InMemorySpanExporter()
    provider = TracerProvider()
    provider.add_span_processor(SimpleSpanProcessor(exporter))
    span = provider.get_tracer(__name__).start_span("turn")
    monkeypatch.setattr(
        toll_agent,
        "trace",
        SimpleNamespace(get_current_span=lambda: span),
    )
    world.luna.script = [http_error(500, world.clock), http_error(500, world.clock)]
    world.haiku.script = [haiku_ok()]

    _answer(_turn(_runtime(world)))
    span.end()

    attributes = dict(exporter.get_finished_spans()[0].attributes or {})
    assert attributes["tollchat.model.primary"] == "gpt-6-luna"
    assert attributes["tollchat.model.answered"] == "claude-haiku-5-5"
    assert attributes["tollchat.model.fallback_reason"] == "server_error"
    assert attributes["tollchat.model.attempts"] == 3
    assert isinstance(attributes["tollchat.model.latency_ms"], int)
    serialized = json.dumps(attributes)
    for secret in (LUNA_SENTINEL, HAIKU_SENTINEL, QUESTION, "Leesburg", HAIKU_ANSWER):
        assert secret not in serialized

    guardrail_calls: list[object] = []

    class Guardrail:
        def apply_guardrail(self, **kwargs: object) -> dict[str, str]:
            guardrail_calls.append(kwargs)
            return {"action": "NONE"}

    redacted = Redactor(cast(Any, Guardrail()), "id", "1").attributes(
        cast(Any, attributes)
    )
    assert redacted == attributes
    assert guardrail_calls == []


def test_default_agent_first_request_goes_to_openai_luna_low(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    exporter = InMemorySpanExporter()
    provider = TracerProvider()
    provider.add_span_processor(SimpleSpanProcessor(exporter))
    span = provider.get_tracer(__name__).start_span("turn")
    monkeypatch.setattr(
        toll_agent, "trace", SimpleNamespace(get_current_span=lambda: span)
    )
    world.luna.script = [luna_ok()]

    _answer(_turn(_runtime(world)))
    span.end()

    assert len(world.luna.requests) == 1
    assert world.haiku.requests == []
    assert world.luna.requests[0]["model"] == "gpt-6-luna"
    assert world.luna.requests[0]["reasoning"] == {"effort": "low"}
    attributes = dict(exporter.get_finished_spans()[0].attributes or {})
    assert attributes["tollchat.model.primary"] == "gpt-6-luna"
    assert attributes["tollchat.model.answered"] == "gpt-6-luna"


def test_default_agent_sends_its_requests_to_luna(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    exporter = InMemorySpanExporter()
    provider = TracerProvider()
    provider.add_span_processor(SimpleSpanProcessor(exporter))
    span = provider.get_tracer(__name__).start_span("turn")
    monkeypatch.setattr(
        toll_agent, "trace", SimpleNamespace(get_current_span=lambda: span)
    )
    world.luna.script = [luna_ok()]

    _answer(_turn(_runtime(world)))
    span.end()

    assert [request["model"] for request in world.luna.requests] == ["gpt-6-luna"]
    assert world.haiku.requests == []
    attributes = dict(exporter.get_finished_spans()[0].attributes or {})
    assert attributes["tollchat.model.primary"] == "gpt-6-luna"
    assert attributes["tollchat.model.answered"] == "gpt-6-luna"


def test_a_luna_outage_is_answered_by_haiku(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    exporter = InMemorySpanExporter()
    provider = TracerProvider()
    provider.add_span_processor(SimpleSpanProcessor(exporter))
    span = provider.get_tracer(__name__).start_span("turn")
    monkeypatch.setattr(
        toll_agent, "trace", SimpleNamespace(get_current_span=lambda: span)
    )
    world.luna.script = [http_error(503), http_error(503)]
    world.haiku.script = [haiku_ok()]

    events = _turn(_runtime(world))
    span.end()

    assert HAIKU_ANSWER in _answer(events)
    assert [request["model"] for request in world.luna.requests] == [
        "gpt-6-luna",
        "gpt-6-luna",
    ]
    assert [request["model"] for request in world.haiku.requests] == [
        "claude-haiku-5-5"
    ]
    attributes = dict(exporter.get_finished_spans()[0].attributes or {})
    assert attributes["tollchat.model.primary"] == "gpt-6-luna"
    assert attributes["tollchat.model.answered"] == "claude-haiku-5-5"
