from __future__ import annotations

import asyncio
import logging
import os
import re
import subprocess
import sys
from collections.abc import AsyncGenerator, AsyncIterator
from pathlib import Path
from typing import cast

import pytest
from opentelemetry.sdk.trace import ReadableSpan, TracerProvider
from opentelemetry.trace import StatusCode
from pytest import LogCaptureFixture
from strands import Agent, ModelRetryStrategy
from strands.models import Model
from strands.types.agent import Limits
from strands.types.exceptions import ModelThrottledException
from strands.types.streaming import StreamEvent

from agent import toll_agent
from agent.agentcore_entrypoint import (
    BLOCKED_MESSAGE,
    CANARY_MARKER,
    CANARY_PROMPT,
    DISCLAIMER,
    TollChatRuntime,
    _canary_event,  # pyright: ignore[reportPrivateUsage]
)
from agent.dev_chat import DevChat
from agent.telemetry import protect_console
from agent.toll_agent import _DUPLICATE_TOOL_MESSAGE, activity_updates


@pytest.mark.parametrize("enabled", ["", "false"])
def test_disabled_tracing_does_not_initialize_exporters(enabled: str) -> None:
    result = subprocess.run(
        [
            sys.executable,
            "-c",
            """
import agent.agentcore_entrypoint
import os
from opentelemetry import trace
from opentelemetry.sdk.trace import TracerProvider
provider = trace.get_tracer_provider()
assert not isinstance(provider, TracerProvider)
assert os.environ['OTEL_TRACES_SAMPLER'] == 'parentbased_always_on'
""",
        ],
        env=os.environ
        | {
            "UNIFIED_TRACES_DESTINATION_ENABLED": enabled,
            "AWS_EC2_METADATA_DISABLED": "true",
            "OTEL_TRACES_EXPORTER": "none",
            "OTEL_TRACES_SAMPLER": "parentbased_always_on",
            "OTEL_METRICS_EXPORTER": "none",
            "OTEL_LOGS_EXPORTER": "none",
            "OTEL_AWS_APPLICATION_SIGNALS_ENABLED": "false",
        },
        capture_output=True,
        text=True,
        timeout=30,
    )
    assert result.returncode == 0, result.stderr


class FakeAgent:
    def __init__(self, answer: str = "The toll is $4.25.") -> None:
        self.answer = answer
        self.prompts: list[str] = []
        self.limits: list[Limits | None] = []

    @property
    def model(self) -> object:
        class ConfiguredModel:
            def get_config(self) -> dict[str, object]:
                return {
                    "model_id": "actual-deployed-model",
                    "params": {
                        "reasoning": {"effort": "low"},
                        "max_output_tokens": 2048,
                    },
                    "client_args": {"api_key": "private-key"},
                }

        return ConfiguredModel()

    async def stream_async(
        self, prompt: str, *, limits: Limits | None = None
    ) -> AsyncIterator[dict[str, object]]:
        self.prompts.append(prompt)
        self.limits.append(limits)
        yield {
            "message": {
                "content": [
                    {
                        "toolUse": {
                            "toolUseId": "tool-1",
                            "name": "get_current_toll_price",
                            "input": {
                                "origin_point_id": "greenway:1:entry:EB",
                                "destination_point_id": "greenway:28:exit:EB",
                                "pricing_profile": {
                                    "vehicle_class": "two_axle_passenger",
                                    "payment_method": "e_zpass",
                                    "transponder_mode": "toll",
                                },
                            },
                        }
                    }
                ]
            }
        }
        yield {
            "message": {
                "content": [
                    {
                        "toolResult": {
                            "toolUseId": "tool-1",
                            "status": "success",
                            "content": [{"json": {"total_usd": "4.25"}}],
                        }
                    }
                ]
            },
            "result": self.answer,
        }


class StreamingAgent(FakeAgent):
    def __init__(
        self, events: list[dict[str, object]], answer: str = "Final answer."
    ) -> None:
        super().__init__(answer)
        self.events = events
        self.completed = False
        self.closed = False

    async def stream_async(
        self, prompt: str, *, limits: Limits | None = None
    ) -> AsyncIterator[dict[str, object]]:
        self.prompts.append(prompt)
        self.limits.append(limits)
        try:
            for event in self.events:
                yield event
            self.completed = True
            yield {"result": self.answer}
        finally:
            self.closed = True


def collect(runtime: TollChatRuntime, payload: object) -> list[dict[str, object]]:
    async def run() -> list[dict[str, object]]:
        return [event async for event in runtime.stream(payload)]

    return asyncio.run(run())


@pytest.mark.parametrize(
    ("status", "content", "expected_status"),
    [
        ("success", [{"text": "private result"}], "completed"),
        ("error", [{"text": "private failure"}], "failed"),
        ("error", [{"text": _DUPLICATE_TOOL_MESSAGE}], "completed"),
        ("error", [{"text": _DUPLICATE_TOOL_MESSAGE + " extra"}], "failed"),
    ],
)
def test_local_and_public_tool_progress_agree(
    status: str, content: list[dict[str, str]], expected_status: str
) -> None:
    names = ["get_current_toll_price", "get_annual_toll_ballpark", "unknown"]
    uses = [
        {"toolUse": {"toolUseId": str(index), "name": name, "input": "private"}}
        for index, name in enumerate(names)
    ]
    events: list[dict[str, object]] = [
        {"message": {"content": [None, {}, *uses]}},
        {"message": {"content": uses}},  # Repeated starts do not add activities.
        {
            "message": {
                "content": [
                    {
                        "toolResult": {
                            "toolUseId": tool_id,
                            "status": status,
                            "content": content,
                        }
                    }
                    for tool_id in ["orphan", "0", "1", "2"]
                ]
            }
        },
    ]

    async def local_updates() -> list[dict[str, object]]:
        app = DevChat(lambda: StreamingAgent(events))
        return [
            update
            async for event in app.stream("browser", "price it")
            for update in cast(list[dict[str, object]], event.get("tool_updates", []))
        ]

    updates = asyncio.run(local_updates())
    expected = [
        {"index": index, "label": label, "status": state}
        for state in ["running", expected_status]
        for index, label in enumerate(
            [
                "Checking current toll price",
                "Calculating annual toll-commute affordability",
                "Checking toll data",
            ]
        )
    ]
    assert updates == expected
    public = collect(
        TollChatRuntime(lambda: StreamingAgent(events)),
        {"prompt": "price it"},
    )
    assert [event for event in public if event["type"] == "tool"] == [
        {"type": "tool", **update} for update in expected
    ]
    assert "private" not in str(public)


@pytest.mark.parametrize(
    ("first", "retry", "expected"),
    [
        (["success", "success"], "success", ["completed", "running", "completed"]),
        (["error", "success"], "error", ["completed", "running", "completed"]),
        (["error", "error"], "success", ["failed", "running", "completed"]),
        (["error", "error"], "error", ["failed", "running", "failed"]),
    ],
)
def test_document_searches_in_one_turn_share_one_activity_row(
    first: list[str], retry: str, expected: list[str]
) -> None:
    def use(tool_id: str, name: str) -> dict[str, object]:
        query = {"query": f"private {tool_id}"}
        return {"toolUse": {"toolUseId": tool_id, "name": name, "input": query}}

    def result(tool_id: str, status: str, text: str = "private") -> dict[str, object]:
        content = [{"text": text}]
        return {
            "toolResult": {"toolUseId": tool_id, "status": status, "content": content}
        }

    search, price = "search_toll_documents", "get_current_toll_price"
    contents = [
        [use("i66", search), use("price-1", price), use("i95", search)],
        [use("i66-again", search)],
        [result("price-1", "success")],
        [result("i66-again", "error", _DUPLICATE_TOOL_MESSAGE)],
        [result("i66", first[0])],
        [result("i95", first[1])],
        [use("reworded", search), use("price-2", price)],
        [result("reworded", retry), result("price-2", "error")],
    ]
    events: list[dict[str, object]] = [
        {"message": {"content": content}} for content in contents
    ]

    async def local_updates() -> list[dict[str, object]]:
        app = DevChat(lambda: StreamingAgent(events))
        return [
            update
            async for event in app.stream("browser", "Motorcycle rate?")
            for update in cast(list[dict[str, object]], event.get("tool_updates", []))
        ]

    public = collect(
        TollChatRuntime(lambda: StreamingAgent(events)), {"prompt": "Motorcycle rate?"}
    )
    updates = [event for event in public if event["type"] == "tool"]
    assert updates == [
        {"type": "tool", **update} for update in asyncio.run(local_updates())
    ]
    rows: dict[object, list[object]] = {}
    for update in updates:
        rows.setdefault((update["index"], update["label"]), []).append(update["status"])
    assert rows == {
        (0, "Searching toll documents"): ["running", *expected],
        (1, "Checking current toll price"): ["running", "completed"],
        (2, "Checking current toll price"): ["running", "failed"],
    }
    assert "private" not in str(public)


@pytest.mark.parametrize(
    "message", [None, [], {}, {"content": None}, {"content": "bad"}]
)
def test_activity_updates_ignore_malformed_messages(message: object) -> None:
    activities: dict[str, dict[str, object]] = {}
    assert activity_updates(message, activities) == []
    assert activities == {}


def test_text_arrives_before_generation_completes() -> None:
    agent = StreamingAgent([{"data": "The toll is $4.25. More to come"}])
    runtime = TollChatRuntime(lambda: agent)

    async def run() -> None:
        stream = runtime.stream({"prompt": "price it"})
        assert await anext(stream) == {"type": "text", "text": "The toll is $4.25."}
        assert not agent.completed
        remaining = [event async for event in stream]
        assert remaining[-1]["text"] == f"Final answer.\n\n{DISCLAIMER}"

    asyncio.run(run())
    assert agent.closed


@pytest.mark.parametrize("abandoned", ["Abandoned attempt. ", "Unfinished"])
def test_sdk_retry_replaces_abandoned_attempt_text(abandoned: str) -> None:
    class RetryingModel(Model):
        calls = 0

        def update_config(self, **model_config: object) -> None:
            pass

        def get_config(self) -> dict[str, object]:
            return {}

        async def structured_output(
            self, *args: object, **kwargs: object
        ) -> AsyncGenerator[dict[str, object]]:
            raise NotImplementedError
            yield {}  # pragma: no cover

        async def stream(
            self, *args: object, **kwargs: object
        ) -> AsyncIterator[StreamEvent]:
            self.calls += 1
            yield {"messageStart": {"role": "assistant"}}
            yield {"contentBlockStart": {"start": {}}}
            text = abandoned if self.calls == 1 else "Correct answer."
            yield {"contentBlockDelta": {"delta": {"text": text}}}
            if self.calls == 1:
                raise ModelThrottledException("rate limit")
            yield {"contentBlockStop": {}}
            yield {"messageStop": {"stopReason": "end_turn"}}

    model = RetryingModel()
    agent = Agent(
        model=model,
        callback_handler=None,
        retry_strategy=ModelRetryStrategy(initial_delay=0),
    )
    events = collect(TollChatRuntime(lambda: agent), {"prompt": "price it"})
    assert model.calls == 2
    snapshots = [event["text"] for event in events if event["type"] == "text"]
    assert snapshots == ([abandoned.strip()] if abandoned.endswith(" ") else []) + [
        "Correct answer."
    ]
    assert events[-1]["text"] == f"Correct answer.\n\n{DISCLAIMER}"


@pytest.mark.parametrize(
    ("text", "snapshots"),
    [
        ("Short answer", ["Short answer"]),
        ("Price: $4.25. More", ["Price: $4.25.", "Price: $4.25. More"]),
        (
            "First. " + "word " * 40 + "Done. Tail",
            [
                "First.",
                "First. " + "word " * 40 + "Done.",
                "First. " + "word " * 40 + "Done. Tail",
            ],
        ),
        ("word " * 90, ["word " * 81, "word " * 90]),
        ("x" * 450 + " end", ["x" * 450 + " ", "x" * 450 + " end"]),
    ],
)
def test_stream_batches_at_complete_boundaries(text: str, snapshots: list[str]) -> None:
    deltas: list[dict[str, object]] = [{"data": char} for char in text]
    deltas.append({"message": {"role": "assistant", "content": [{"text": text}]}})
    agent = StreamingAgent(deltas, text)
    events = collect(TollChatRuntime(lambda: agent), {"prompt": "price it"})
    assert [event["text"] for event in events if event["type"] == "text"] == snapshots
    assert events[-1]["text"] == f"{text.rstrip()}\n\n{DISCLAIMER}"


def test_stream_keeps_assistant_messages_separate_and_excludes_private_events() -> None:
    agent = StreamingAgent(
        [
            {"reasoningText": "private reasoning"},
            {"current_tool_use": {"input": "private arguments"}},
            {"data": "Checking now."},
            {"message": {"role": "assistant", "content": [{"text": "Checking now."}]}},
            {"message": {"role": "user", "content": [{"text": "private tool result"}]}},
            {"data": "The toll is $4.25."},
            {
                "message": {
                    "role": "assistant",
                    "content": [{"text": "The toll is $4.25."}],
                }
            },
        ]
    )
    events = collect(TollChatRuntime(lambda: agent), {"prompt": "price it"})
    assert [event["text"] for event in events if event["type"] == "text"] == [
        "Checking now.",
        "The toll is $4.25.",
    ]
    assert "private" not in str(events)
    assert events[-1]["text"] == f"Final answer.\n\n{DISCLAIMER}"


def test_runtime_validates_and_streams_without_a_conversation_guardrail() -> None:
    agent = FakeAgent()
    runtime = TollChatRuntime(lambda: agent)
    events = collect(runtime, {"prompt": "  Price my trip  "})
    assert events == [
        {
            "type": "tool",
            "index": 0,
            "label": "Checking current toll price",
            "status": "running",
        },
        {
            "type": "tool",
            "index": 0,
            "label": "Checking current toll price",
            "status": "completed",
        },
        {
            "type": "answer",
            "text": f"The toll is $4.25.\n\n{DISCLAIMER}",
            "blocked": False,
        },
    ]
    assert agent.prompts == ["Price my trip"]
    assert agent.limits == [
        {"turns": 6, "output_tokens": 8_192, "total_tokens": 200_000}
    ]


def test_runtime_rejects_invalid_input_and_enforces_turn_limit() -> None:
    runtime = TollChatRuntime(FakeAgent)
    for payload in ({}, {"prompt": " "}, {"prompt": "x" * 8001}):
        assert collect(runtime, payload)[-1]["code"] == "invalid_request"
    for turn in range(20):
        assert collect(runtime, {"prompt": f"turn {turn}"})[-1]["type"] == "answer"
    assert collect(runtime, {"prompt": "turn twenty-one"})[-1] == {
        "type": "error",
        "code": "turn_limit",
        "message": "Start a new chat to continue.",
    }


def test_runtime_canary_is_bounded_and_fails_bad_tool_facts() -> None:
    events = collect(
        TollChatRuntime(FakeAgent),
        {"prompt": CANARY_PROMPT, "canary_marker": CANARY_MARKER},
    )
    assert events[-2] == {
        "type": "canary",
        "schema_version": 1,
        "call_count": 1,
        "tool_name_match": True,
        "route_profile_match": True,
        "correlation_match": True,
        "result_success": True,
        "total_usd": "4.25",
        "success": True,
    }
    assert "toolUseId" not in str(events[-2]) and "pricing_profile" not in str(
        events[-2]
    )

    class BadAgent(FakeAgent):
        async def stream_async(
            self, prompt: str, *, limits: Limits | None = None
        ) -> AsyncIterator[dict[str, object]]:
            async for event in super().stream_async(prompt, limits=limits):
                message = event.get("message")
                if isinstance(message, dict):
                    content = cast(dict[str, object], message).get("content")
                    if (
                        isinstance(content, list)
                        and content
                        and isinstance(content[0], dict)
                    ):
                        tool_use = cast(dict[str, object], content[0]).get("toolUse")
                        if isinstance(tool_use, dict) and isinstance(
                            cast(dict[str, object], tool_use).get("input"), dict
                        ):
                            cast(
                                dict[str, object],
                                cast(dict[str, object], tool_use)["input"],
                            )["origin_point_id"] = "wrong"
                yield event

    assert (
        collect(
            TollChatRuntime(BadAgent),
            {"prompt": CANARY_PROMPT, "canary_marker": CANARY_MARKER},
        )[-2]["success"]
        is False
    )

    for result in (
        {
            "toolUseId": "other",
            "status": "success",
            "content": [{"json": {"total_usd": "4.25"}}],
        },
        {
            "toolUseId": "tool-1",
            "status": "error",
            "content": [{"json": {"total_usd": "4.25"}}],
        },
        {
            "toolUseId": "tool-1",
            "status": "success",
            "content": [{"json": {"total_usd": "4.257"}}],
        },
    ):
        messages = [
            {
                "content": [
                    {
                        "toolUse": {
                            "toolUseId": "tool-1",
                            "name": "get_current_toll_price",
                            "input": {
                                "origin_point_id": "greenway:1:entry:EB",
                                "destination_point_id": "greenway:28:exit:EB",
                                "pricing_profile": {
                                    "vehicle_class": "two_axle_passenger",
                                    "payment_method": "e_zpass",
                                    "transponder_mode": "toll",
                                },
                            },
                        }
                    }
                ]
            },
            {"content": [{"toolResult": result}]},
        ]
        assert _canary_event(messages)["success"] is False

    messages[0]["content"][0]["toolUse"]["toolUseId"] = ""
    messages[1]["content"][0]["toolResult"]["toolUseId"] = ""
    assert _canary_event(messages)["success"] is False


def test_runtime_appends_a_terminal_disclaimer_after_an_inline_mention() -> None:
    answer = f"$4.25. Do not rely on this statement: {DISCLAIMER}"
    events = collect(
        TollChatRuntime(lambda: FakeAgent(answer)),
        {"prompt": CANARY_PROMPT, "canary_marker": CANARY_MARKER},
    )
    assert events[-1]["text"] == f"{answer}\n\n{DISCLAIMER}"


def test_runtime_treats_blank_final_results_as_safe_failures() -> None:
    for answer in ("", "   \t\n"):
        events = collect(
            TollChatRuntime(lambda answer=answer: FakeAgent(answer)),
            {"prompt": "price it"},
        )
        assert events[-1] == {
            "type": "error",
            "code": "agent_unavailable",
            "message": "TollChat could not complete that request. Please try again.",
        }
        assert all(event["type"] != "answer" for event in events)
        assert DISCLAIMER not in str(events)


@pytest.mark.parametrize("console_protected", [False, True])
def test_runtime_blocks_credentials_and_returns_safe_failures(
    caplog: LogCaptureFixture, console_protected: bool
) -> None:
    agent = FakeAgent()
    runtime = TollChatRuntime(lambda: agent)
    assert collect(runtime, {"prompt": "password: example"})[-1] == {
        "type": "answer",
        "text": BLOCKED_MESSAGE,
        "blocked": True,
    }
    assert agent.prompts == []

    pat_agent = FakeAgent()
    pat_runtime = TollChatRuntime(lambda: pat_agent)
    assert collect(
        pat_runtime,
        {"prompt": "github_pat_11AA22bb33CC44dd55EE"},
    )[-1] == {
        "type": "answer",
        "text": BLOCKED_MESSAGE,
        "blocked": True,
    }
    assert pat_agent.prompts == []

    class FailingAgent(FakeAgent):
        async def stream_async(
            self, prompt: str, *, limits: Limits | None = None
        ) -> AsyncIterator[dict[str, object]]:
            del limits
            del prompt
            raise RuntimeError("secret provider detail")
            yield  # pragma: no cover

    factory = logging.getLogRecordFactory()
    tracer = TracerProvider().get_tracer(__name__)
    try:
        if console_protected:
            protect_console()
        with tracer.start_as_current_span("request") as span:
            assert collect(
                TollChatRuntime(FailingAgent),
                {"prompt": "price it"},
            )[-1] == {
                "type": "error",
                "code": "agent_unavailable",
                "message": "TollChat could not complete that request. Please try again.",
            }
    finally:
        logging.setLogRecordFactory(factory)
    recorded = cast(ReadableSpan, span)
    assert recorded.status.status_code == StatusCode.ERROR
    assert recorded.status.description == "agent_unavailable"
    assert not recorded.events
    assert (
        "runtime_log_content_omitted" if console_protected else "RuntimeError"
    ) in caplog.text
    assert [vars(record).get("exceptionType") for record in caplog.records] == [
        "RuntimeError"
    ]
    assert "secret provider detail" not in caplog.text


def test_first_invocation_after_a_snapshot_restore_reseeds_random(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import random

    import agent.agentcore_entrypoint as entrypoint

    monkeypatch.setattr(entrypoint, "_runtime", None)

    random.seed(0)
    snapshot = random.getrandbits(64)
    random.seed(0)

    async def run() -> list[dict[str, object]]:
        events = cast(
            AsyncIterator[dict[str, object]], vars(entrypoint)["invoke"](None, None)
        )
        return [event async for event in events]

    assert asyncio.run(run())[-1]["code"] == "invalid_request"
    assert random.getrandbits(64) != snapshot


def test_invoke_runs_a_full_turn_without_guardrail_settings_or_bedrock_client(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import agent.agentcore_entrypoint as entrypoint

    monkeypatch.setattr(entrypoint, "_runtime", None)
    monkeypatch.delenv("TOLLCHAT_GUARDRAIL_ID", raising=False)
    monkeypatch.delenv("TOLLCHAT_GUARDRAIL_VERSION", raising=False)
    monkeypatch.setattr(entrypoint, "build_agent", FakeAgent)
    assert not hasattr(entrypoint, "boto3")

    async def run(prompt: str) -> list[dict[str, object]]:
        events = cast(
            AsyncIterator[dict[str, object]],
            vars(entrypoint)["invoke"]({"prompt": prompt}, None),
        )
        return [event async for event in events]

    events = asyncio.run(run("price it"))
    assert events[-1] == {
        "type": "answer",
        "text": f"The toll is $4.25.\n\n{DISCLAIMER}",
        "blocked": False,
    }
    assert any(event["type"] == "tool" for event in events)


def test_credential_in_the_message_is_blocked_before_the_model() -> None:
    agent = FakeAgent()
    events = collect(TollChatRuntime(lambda: agent), {"prompt": "my password: hunter2"})
    assert events == [{"type": "answer", "text": BLOCKED_MESSAGE, "blocked": True}]
    assert agent.prompts == []


@pytest.mark.parametrize(
    "prompt",
    [
        "sk-proj-abc123DEF456ghi789",
        "my key is sk_" + "live_" + "a1B2" * 6,
        'Bearer "eyJhbGciOiJIUzI1NiIsInR5cCI6IkpXVCJ9"',
        "Authorization: Bearer eyJhbGciOiJIUzI1NiIsInR5cCI6IkpXVCJ9",
        "use bearer eyJhbGciOiJIUzI1NiIsInR5cCI6IkpXVCJ9 please",
        "ghp_abcdefghijklmnopqrstuvwxyz0123456789",
        "AKIAIOSFODNN7EXAMPLE",
    ],
)
def test_each_credential_shape_is_blocked(prompt: str) -> None:
    agent = FakeAgent()
    events = collect(TollChatRuntime(lambda: agent), {"prompt": prompt})
    assert events == [{"type": "answer", "text": BLOCKED_MESSAGE, "blocked": True}]


@pytest.mark.parametrize(
    "prompt",
    [
        "Why have I-66 tolls skyrocketed this year?",
        "Who is the bearer of the toll cost, me or my employer?",
        "Is skateboarding allowed beside the Greenway, or is that a risk-assessment question?",
    ],
)
def test_an_ordinary_question_reaches_the_model(prompt: str) -> None:
    agent = FakeAgent()
    events = collect(TollChatRuntime(lambda: agent), {"prompt": prompt})
    assert agent.prompts == [prompt]
    assert events[-1]["type"] == "answer" and events[-1]["blocked"] is False


def test_a_request_cannot_ask_the_runtime_to_fail() -> None:
    agent = FakeAgent()
    events = collect(
        TollChatRuntime(lambda: agent),
        {"prompt": "price it", "failure_mode": "runtime_exception_v2"},
    )
    assert agent.prompts == ["price it"] and events[-1]["type"] == "answer"


def test_the_chat_proxy_accepts_every_tool_label() -> None:
    proxy = Path(__file__).resolve().parent.parent / "lambdas/chat_proxy/handler.mjs"
    source = proxy.read_text(encoding="utf-8")
    listed = source.split("const LABELS = new Set([", 1)[1].split("]);", 1)[0]
    missing = set(toll_agent._TOOL_LABELS.values()) - set(re.findall(r'"(.+)"', listed))
    assert not missing, f"add {missing} to LABELS in {proxy}"
