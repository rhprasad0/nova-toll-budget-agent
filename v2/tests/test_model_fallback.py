"""Fault-injection tests for the Terra/Haiku fallback; no network, AWS or real keys."""

from __future__ import annotations

import asyncio
import json
from collections.abc import AsyncIterator, Callable
from dataclasses import dataclass, field
from types import SimpleNamespace
from typing import Any, cast

import httpx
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

TERRA_SENTINEL = "fixture-terra-0001"
HAIKU_SENTINEL = "fixture-haiku-0002"
QUESTION = "What is the toll from the Leesburg Bypass to Route 28 right now?"
TERRA_ANSWER = "Terra says the toll is four dollars."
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


class _Stream(httpx.AsyncByteStream):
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
) -> httpx.Response:
    return httpx.Response(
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


def _terra_events(text: str, partial: bool = False) -> list[tuple[str, dict[str, Any]]]:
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


def _terra_tool_events(call_id: str) -> list[tuple[str, dict[str, Any]]]:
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


Behavior = Callable[[httpx.Request], httpx.Response]


def terra_ok(text: str = TERRA_ANSWER) -> Behavior:
    return lambda _r: _stream_response(_terra_events(text))


def haiku_ok(text: str = HAIKU_ANSWER, stop_reason: str = "end_turn") -> Behavior:
    return lambda _r: _stream_response(_haiku_events(text, stop_reason))


def http_error(status: int, clock: FakeClock | None = None) -> Behavior:
    def respond(_request: httpx.Request) -> httpx.Response:
        if clock is not None:
            clock.now += 1
        return httpx.Response(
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
    def respond(_request: httpx.Request) -> httpx.Response:
        if clock is not None:
            clock.now += seconds
        raise error

    return respond


def broken_after_text(provider: str) -> Behavior:
    events = (
        _terra_events("Partial terra answer. Still going", partial=True)
        if provider == "terra"
        else _haiku_events("Partial haiku answer. Still going", partial=True)
    )
    return lambda _r: _stream_response(events, httpx.ReadError("connection reset"))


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
    terra: Provider
    haiku: Provider
    parameters: list[str]
    tool_calls: list[dict[str, Any]]


@pytest.fixture
def world(monkeypatch: pytest.MonkeyPatch) -> World:
    clock = FakeClock()
    terra, haiku = Provider(), Provider()
    parameters: list[str] = []
    monkeypatch.setattr(toll_agent, "_clock", clock)
    monkeypatch.setattr(toll_agent, "_sleep", clock.sleep)

    class Ssm:
        def get_parameter(self, Name: str, WithDecryption: bool) -> dict[str, Any]:
            assert WithDecryption is True
            parameters.append(Name)
            keys = {
                "/nova-toll/openai_api_key": TERRA_SENTINEL,
                "/nova-toll/anthropic-api": HAIKU_SENTINEL,
            }
            return {"Parameter": {"Value": keys[Name]}}

    def ssm_client(*_args: object, **_kwargs: object) -> Ssm:
        return Ssm()

    monkeypatch.setattr(toll_agent.boto3, "client", ssm_client)

    async def handle(_self: object, request: httpx.Request) -> httpx.Response:
        provider = {"api.openai.com": terra, "api.anthropic.com": haiku}[
            request.url.host
        ]
        provider.requests.append(json.loads(request.content))
        provider.starts.append(clock.now)
        assert provider.script, f"unexpected call to {request.url.host}"
        return provider.script.pop(0)(request)

    monkeypatch.setattr(httpx.AsyncHTTPTransport, "handle_async_request", handle)
    return World(clock, terra, haiku, parameters, [])


def _runtime(world: World) -> TollChatRuntime:
    @tool
    def lookup_toll(route: str) -> dict[str, str]:
        """Look up a toll."""
        world.tool_calls.append({"route": route})
        return {"total_usd": "4.00"}

    class Guardrail:
        def apply_guardrail(self, **_kwargs: object) -> dict[str, str]:
            return {"action": "NONE"}

    return TollChatRuntime(
        lambda: toll_agent.build_agent(
            prompt_points=cast(Any, [_POINT]), tools=[lookup_toll]
        ),
        cast(Any, Guardrail()),
    )


def _turn(runtime: TollChatRuntime) -> list[dict[str, object]]:
    async def collect() -> list[dict[str, object]]:
        return [e async for e in runtime.stream({"prompt": QUESTION})]

    return asyncio.run(collect())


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
    world.terra.script = [terra_ok()]

    events = _turn(_runtime(world))

    assert TERRA_ANSWER in _answer(events)
    assert len(world.terra.requests) == 1
    assert world.haiku.requests == []
    assert "/nova-toll/anthropic-api" not in world.parameters


def _status(code: int) -> Callable[[FakeClock], Behavior]:
    return lambda clock: http_error(code, clock)


def _refused(_clock: FakeClock) -> Behavior:
    return raises(httpx.ConnectError("refused"))


def _slow(clock: FakeClock) -> Behavior:
    return raises(httpx.ReadTimeout("slow"), 5, clock)


@pytest.mark.parametrize(
    "failure",
    [_status(500), _status(503), _status(529), _status(429), _refused, _slow],
    ids=["500", "503", "529", "429", "connect", "timeout"],
)
def test_terra_outage_is_served_by_haiku(
    world: World, failure: Callable[[FakeClock], Behavior]
) -> None:
    world.terra.script = [failure(world.clock), failure(world.clock)]
    world.haiku.script = [haiku_ok()]

    events = _turn(_runtime(world))

    assert HAIKU_ANSWER in _answer(events)
    assert len(world.terra.requests) == (1 if failure is _slow else 2)
    assert len(world.haiku.requests) == 1
    request = world.haiku.requests[0]
    assert request["model"] == "claude-haiku-5-5"
    assert request["thinking"] == {"type": "disabled"}
    assert request["system"][0]["cache_control"] == {"type": "ephemeral"}
    assert "Leesburg" in _system_text(request)
    assert world.parameters == ["/nova-toll/openai_api_key", "/nova-toll/anthropic-api"]
    assert world.clock.now - 1000 < toll_agent.TURN_DEADLINE_SECONDS


def test_haiku_primary_outage_is_served_by_terra(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(toll_agent, "_PRIMARY_PROVIDER", "haiku")
    world.haiku.script = [http_error(500), http_error(500)]
    world.terra.script = [terra_ok()]

    events = _turn(_runtime(world))

    assert TERRA_ANSWER in _answer(events)
    assert len(world.haiku.requests) == 2
    assert len(world.terra.requests) == 1
    assert world.parameters == ["/nova-toll/anthropic-api", "/nova-toll/openai_api_key"]


def test_a_transient_failure_is_retried_on_the_same_provider(world: World) -> None:
    world.terra.script = [http_error(500), terra_ok()]

    events = _turn(_runtime(world))

    assert TERRA_ANSWER in _answer(events)
    assert world.haiku.requests == []


def test_the_turn_stops_attempting_at_the_deadline(world: World) -> None:
    world.terra.script = [raises(httpx.ReadTimeout("slow"), 30, world.clock)]
    world.haiku.script = [raises(httpx.ReadTimeout("slow"), 30, world.clock)]

    events = _turn(_runtime(world))

    _unavailable(events)
    assert len(world.terra.requests) == 1
    assert len(world.haiku.requests) == 1
    deadline = 1000 + toll_agent.TURN_DEADLINE_SECONDS
    assert all(start < deadline for start in world.terra.starts + world.haiku.starts)


@pytest.mark.parametrize("status", [400, 401])
def test_invalid_request_and_auth_errors_do_not_switch(
    world: World, status: int
) -> None:
    world.terra.script = [http_error(status)]

    events = _turn(_runtime(world))

    _unavailable(events)
    assert len(world.terra.requests) == 1
    assert world.haiku.requests == []
    assert "/nova-toll/anthropic-api" not in world.parameters


def test_terra_safety_refusal_does_not_switch(world: World) -> None:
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
    world.terra.script = [lambda _r: _stream_response(refusal)]

    events = _turn(_runtime(world))

    _unavailable(events)
    assert len(world.terra.requests) == 1
    assert world.haiku.requests == []


def test_haiku_safety_refusal_does_not_switch(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(toll_agent, "_PRIMARY_PROVIDER", "haiku")
    world.haiku.script = [haiku_ok("I cannot help with that.", "refusal")]

    _turn(_runtime(world))

    assert len(world.haiku.requests) == 1
    assert world.terra.requests == []


@pytest.mark.parametrize("provider", ["terra", "haiku"])
def test_failure_after_streamed_text_is_unavailable_without_a_second_answer(
    world: World, monkeypatch: pytest.MonkeyPatch, provider: str
) -> None:
    monkeypatch.setattr(toll_agent, "_PRIMARY_PROVIDER", provider)
    primary, other = (
        (world.terra, world.haiku)
        if provider == "terra"
        else (world.haiku, world.terra)
    )
    primary.script = [broken_after_text(provider)]
    other.script = [terra_ok() if provider == "haiku" else haiku_ok()]

    events = _turn(_runtime(world))

    _unavailable(events)
    assert [e for e in events if e["type"] == "text"]
    assert len(primary.requests) == 1
    assert other.requests == []


def test_outage_in_a_tool_loop_switches_without_replaying_the_tool(
    world: World,
) -> None:
    world.terra.script = [
        lambda _r: _stream_response(_terra_tool_events("call_1")),
        http_error(500),
        http_error(500),
    ]
    world.haiku.script = [haiku_ok()]

    events = _turn(_runtime(world))

    assert HAIKU_ANSWER in _answer(events)
    assert world.tool_calls == [{"route": "greenway"}]
    assert len(world.terra.requests) == 3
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
    world.terra.script = [http_error(500), http_error(500)]
    world.haiku.script = [http_error(500), http_error(500)]

    _unavailable(_turn(runtime))

    assert len(world.terra.requests) == 2
    assert len(world.haiku.requests) == 2

    world.terra.script = [terra_ok()]
    assert TERRA_ANSWER in _answer(_turn(runtime))
    assert len(world.terra.requests) == 3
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
    world.terra.script = [http_error(500, world.clock), http_error(500, world.clock)]
    world.haiku.script = [haiku_ok()]

    _answer(_turn(_runtime(world)))
    span.end()

    attributes = dict(exporter.get_finished_spans()[0].attributes or {})
    assert attributes["tollchat.model.primary"] == "gpt-6.1-terra"
    assert attributes["tollchat.model.answered"] == "claude-haiku-5-5"
    assert attributes["tollchat.model.fallback_reason"] == "server_error"
    assert attributes["tollchat.model.attempts"] == 3
    assert isinstance(attributes["tollchat.model.latency_ms"], int)
    serialized = json.dumps(attributes)
    for secret in (TERRA_SENTINEL, HAIKU_SENTINEL, QUESTION, "Leesburg", HAIKU_ANSWER):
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


def test_default_agent_first_request_goes_to_openai_terra_low(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    exporter = InMemorySpanExporter()
    provider = TracerProvider()
    provider.add_span_processor(SimpleSpanProcessor(exporter))
    span = provider.get_tracer(__name__).start_span("turn")
    monkeypatch.setattr(
        toll_agent, "trace", SimpleNamespace(get_current_span=lambda: span)
    )
    world.terra.script = [terra_ok()]

    _answer(_turn(_runtime(world)))
    span.end()

    assert len(world.terra.requests) == 1
    assert world.haiku.requests == []
    assert world.terra.requests[0]["model"] == "gpt-6.1-terra"
    assert world.terra.requests[0]["reasoning"] == {"effort": "low"}
    attributes = dict(exporter.get_finished_spans()[0].attributes or {})
    assert attributes["tollchat.model.primary"] == "gpt-6.1-terra"
    assert attributes["tollchat.model.answered"] == "gpt-6.1-terra"
