"""Strands agent for current and annualized Northern Virginia toll pricing."""

from __future__ import annotations

import asyncio
import json
import logging
import re
import sys
import time
from collections.abc import AsyncGenerator, Callable, Mapping, Sequence
from copy import copy, deepcopy
from dataclasses import dataclass
from datetime import date, datetime
from hashlib import sha256
from itertools import pairwise
from pathlib import Path
from threading import Lock
from typing import Annotated, Any, Literal, cast, override
from zoneinfo import ZoneInfo

import anthropic
import boto3
import httpx2
import openai
from opentelemetry import trace
from pydantic import BaseModel, ConfigDict, Field, TypeAdapter, model_validator
from strands import Agent, ModelRetryStrategy
from strands.agent.agent_metadata import AgentMetadata
from strands.hooks import (
    AfterInvocationEvent,
    AfterModelCallEvent,
    AfterToolCallEvent,
    BeforeInvocationEvent,
    BeforeToolCallEvent,
    HookOrder,
    HookProvider,
    HookRegistry,
)
from strands.models import Model
from strands.models.anthropic import AnthropicModel
from strands.models.openai_responses import OpenAIResponsesModel
from strands.models.routing import ModelRouter, RoutingCandidate, RoutingContext
from strands.types.content import Messages, SystemContentBlock
from strands.types.exceptions import ModelThrottledException
from strands.types.streaming import StreamEvent
from strands.types.tools import ToolChoice, ToolSpec

from agent_tools import validate_toll_route as route_validation
from agent_tools.get_annual_toll_ballpark import get_annual_toll_ballpark
from agent_tools.get_current_toll_price import get_current_toll_price
from agent_tools.search_toll_documents import enabled as documents_enabled
from agent_tools.search_toll_documents import search_toll_documents

logger = logging.getLogger(__name__)
_AWS_REGION = "us-east-1"
_OPENAI_API_KEY_PARAMETER = "/nova-toll/openai_api_key"
_OPENAI_BASE_URL = "https://api.openai.com/v1"
_ANTHROPIC_API_KEY_PARAMETER = "/nova-toll/anthropic-api"
_TERRA_MODEL_ID = "gpt-6.1-terra"
_HAIKU_MODEL_ID = "claude-haiku-5-5"
_PRIMARY_PROVIDER = "terra"
_PROVIDER_TIMEOUT = httpx2.Timeout(connect=5.0, read=20.0, write=10.0, pool=5.0)
_PROMPT_POINTS_SQL = "SELECT oracle.get_toll_route_prompt_points() AS points"
SYSTEM_PROMPT_VERSION = "2.3.18"
SYSTEM_PROMPT_RENDERER_VERSION = "1.0.2"
DOCUMENTS_PROMPT_VERSION = "1.0.0"
_PROMPT_VARIANT = re.compile(
    r"^<!-- (with|without) documents -->\n(.*?)^<!-- end -->\n", re.M | re.S
)
_EASTERN = ZoneInfo("America/New_York")
_DUPLICATE_TOOL_STATE_KEY = "tollchat_v2_duplicate_tool_calls"
_DUPLICATE_HOOK_ORDER = HookOrder.SDK_LAST + 1
_DUPLICATE_TOOL_MESSAGE = (
    "This exact tool call already ran during this request. "
    "Use its previous result and continue."
)

_SEARCH_LABEL = "Searching toll documents"
_TOOL_LABELS = {
    "get_current_toll_price": "Checking current toll price",
    "get_annual_toll_ballpark": "Calculating annual toll-commute affordability",
    "search_toll_documents": _SEARCH_LABEL,
}


def _activity_rows(
    activities: Mapping[str, Mapping[str, object]],
) -> dict[object, dict[str, object]]:
    rows: dict[object, dict[str, object]] = {}
    for status in ("running", "completed", "failed"):
        for call in activities.values():
            if call["status"] == status:
                rows.setdefault(call["index"], dict(call))
    return dict(sorted(rows.items(), key=lambda row: cast(int, row[0])))


def activity_updates(
    message: object, activities: dict[str, dict[str, object]]
) -> list[dict[str, object]]:
    """Track tool progress without exposing tool inputs or result content."""
    if not isinstance(message, Mapping):
        return []
    content = cast(Mapping[object, object], message).get("content", [])
    if not isinstance(content, Sequence):
        return []
    before = _activity_rows(activities)
    for block in cast(Sequence[object], content):
        if not isinstance(block, Mapping):
            continue
        data = cast(Mapping[str, object], block)
        tool_use = data.get("toolUse")
        if isinstance(tool_use, Mapping):
            use = cast(Mapping[str, object], tool_use)
            tool_id = use.get("toolUseId")
            if isinstance(tool_id, str) and tool_id not in activities:
                label = _TOOL_LABELS.get(str(use.get("name")), "Checking toll data")
                index: object = len({call["index"] for call in activities.values()})
                if label == _SEARCH_LABEL:
                    index = next(
                        (
                            call["index"]
                            for call in activities.values()
                            if call["label"] == label
                        ),
                        index,
                    )
                activities[tool_id] = {
                    "index": index,
                    "label": label,
                    "status": "running",
                }
            continue
        tool_result = data.get("toolResult")
        if isinstance(tool_result, Mapping):
            result = cast(Mapping[str, object], tool_result)
            tool_id = result.get("toolUseId")
            if isinstance(tool_id, str) and tool_id in activities:
                duplicate = result.get("content") == [{"text": _DUPLICATE_TOOL_MESSAGE}]
                if duplicate and activities[tool_id]["label"] == _SEARCH_LABEL:
                    del activities[tool_id]
                    continue
                activities[tool_id]["status"] = (
                    "failed"
                    if result.get("status") == "error" and not duplicate
                    else "completed"
                )
    return [
        row
        for index, row in _activity_rows(activities).items()
        if row != before.get(index)
    ]


class _Model(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True, hide_input_in_errors=True)


class _GeoJSONPoint(_Model):
    type: Literal["Point"]
    coordinates: Annotated[list[float], Field(min_length=2, max_length=2)]

    @model_validator(mode="after")
    def _validate_range(self) -> _GeoJSONPoint:
        longitude, latitude = self.coordinates
        if not -180 <= longitude <= 180 or not -90 <= latitude <= 90:
            raise ValueError("prompt point coordinates are out of range")
        return self


class _PromptPoint(_Model):
    point_id: str = Field(min_length=1)
    network_id: Literal[
        "i95", "i495", "i66", "dtr", "greenway", "airport_iad", "airport_dca"
    ]
    source_node_id: str = Field(min_length=1)
    point_type: Literal["entry", "exit", "airport"]
    direction: Literal["NB", "SB", "EB", "WB"] | None
    label: str = Field(min_length=1)
    aliases: list[str]
    location: _GeoJSONPoint

    @model_validator(mode="after")
    def _validate_airport_direction(self) -> _PromptPoint:
        if (self.point_type == "airport") != (self.direction is None):
            raise ValueError("airport point and direction are inconsistent")
        return self


type _PromptPoints = Annotated[list[_PromptPoint], Field(min_length=1, max_length=500)]
_PROMPT_POINTS_ADAPTER: TypeAdapter[_PromptPoints] = TypeAdapter(_PromptPoints)


def parse_prompt_points(value: object) -> list[_PromptPoint]:
    """Validate the bounded, deterministic prompt payload returned by Oracle."""
    points = _PROMPT_POINTS_ADAPTER.validate_python(value)
    point_ids = [point.point_id for point in points]
    if any(first >= second for first, second in pairwise(point_ids)):
        raise ValueError("prompt point IDs must be unique and strictly ordered")
    return points


def load_prompt_points() -> list[_PromptPoint]:
    """Load prompt-only point data through the tollchat_agent database surface."""
    connection = cast(Any, route_validation.connect_to_database())
    error: Exception | None = None
    rows: list[dict[str, Any]] = []
    try:
        with connection.cursor() as cursor:
            cursor.execute(_PROMPT_POINTS_SQL)
            rows = cast(list[dict[str, Any]], cursor.fetchall())
    except Exception as query_error:
        error = query_error
    try:
        connection.close()
    except Exception as close_error:
        if error is None:
            error = close_error
        else:
            error.add_note(
                f"Connection close also failed: {type(close_error).__name__}"
            )
    if error is not None:
        raise error
    if len(rows) != 1 or set(rows[0]) != {"points"}:
        raise ValueError("prompt-point query must return exactly one points row")
    return parse_prompt_points(rows[0]["points"])


class _CachedResponsesModel(OpenAIResponsesModel):
    """Place the stable developer prompt before variable conversation input."""

    @override
    def _format_request(
        self,
        messages: Messages,
        tool_specs: list[ToolSpec] | None = None,
        system_prompt: str | None = None,
        tool_choice: ToolChoice | None = None,
        model_state: dict[str, Any] | None = None,
        agent_metadata: AgentMetadata | None = None,
        *,
        dynamic_trailing_blocks: int = 0,
    ) -> dict[str, Any]:
        request = super()._format_request(
            messages,
            tool_specs,
            None,
            tool_choice,
            model_state,
            agent_metadata,
            dynamic_trailing_blocks=dynamic_trailing_blocks,
        )
        if system_prompt:
            cast(list[dict[str, Any]], request["input"]).insert(
                0,
                {
                    "type": "message",
                    "role": "developer",
                    "content": [
                        {
                            "type": "input_text",
                            "text": system_prompt,
                            "prompt_cache_breakpoint": {"mode": "explicit"},
                        }
                    ],
                },
            )
        return request

    @override
    def _format_chunk(self, event: dict[str, Any]) -> StreamEvent:
        chunk = super()._format_chunk(event)
        if event["chunk_type"] == "metadata":
            usage = cast(dict[str, Any], cast(Any, chunk)["metadata"]["usage"])
            for key in ("cacheReadInputTokens", "cacheWriteInputTokens"):
                if usage.get(key) == 0:
                    del usage[key]
        return chunk


def _load_secure_parameter(name: str) -> str:
    ssm = cast(
        Any,
        boto3.client(  # pyright: ignore[reportUnknownMemberType]
            "ssm", region_name=_AWS_REGION
        ),
    )
    value = ssm.get_parameter(
        Name=name,
        WithDecryption=True,
    )["Parameter"]["Value"]
    if not isinstance(value, str) or not value:
        raise ValueError(f"{name} is empty")
    return value


def load_openai_api_key() -> str:
    return _load_secure_parameter(_OPENAI_API_KEY_PARAMETER)


def load_anthropic_api_key() -> str:
    return _load_secure_parameter(_ANTHROPIC_API_KEY_PARAMETER)


class _CachedAnthropicModel(AnthropicModel):
    """Cache the stable system prompt ahead of the variable conversation."""

    @override
    def format_request(
        self,
        messages: Messages,
        tool_specs: list[ToolSpec] | None = None,
        system_prompt: str | None = None,
        tool_choice: ToolChoice | None = None,
        dynamic_trailing_blocks: int = 0,
        *,
        system_prompt_content: list[SystemContentBlock] | None = None,
    ) -> dict[str, Any]:
        request = super().format_request(
            messages,
            tool_specs,
            None,
            tool_choice,
            dynamic_trailing_blocks,
            system_prompt_content=None,
        )
        if system_prompt:
            request["system"] = [
                {
                    "type": "text",
                    "text": system_prompt,
                    "cache_control": {"type": "ephemeral"},
                }
            ]
        return request


def _build_haiku_model() -> _CachedAnthropicModel:
    return _CachedAnthropicModel(
        model_id=_HAIKU_MODEL_ID,
        max_tokens=2048,
        client_args={
            "api_key": load_anthropic_api_key(),
            "timeout": _PROVIDER_TIMEOUT,
            "max_retries": 0,
        },
        params={"thinking": {"type": "disabled"}},
    )


def _build_model() -> _CachedResponsesModel:
    return _CachedResponsesModel(
        model_id="gpt-6.1-terra",
        client_args={
            "api_key": load_openai_api_key(),
            "base_url": _OPENAI_BASE_URL,
            "timeout": _PROVIDER_TIMEOUT,
            "max_retries": 0,
        },
        params={
            "max_output_tokens": 2048,
            "reasoning": {"effort": "low"},
            "prompt_cache_key": "tollchat-agent-v2",
            "prompt_cache_options": {"mode": "explicit", "ttl": "30m"},
        },
        stateful=False,
    )


TURN_DEADLINE_SECONDS = 45.0
PRIMARY_ATTEMPT_SHARE = 0.5
ATTEMPTS_PER_PROVIDER = 2
RETRY_DELAY_SECONDS = 1.0
TURN_STATE_KEY = "tollchat_model_turn"
NO_FALLBACK = "none"
_OUTAGE_STATUS_REASONS = {408: "timeout", 429: "rate_limited", 529: "overloaded"}
_OUTAGE_ERROR_CODES = {
    "server_error": "server_error",
    "service_unavailable": "server_error",
    "overloaded_error": "overloaded",
    "api_error": "server_error",
    "rate_limit_exceeded": "rate_limited",
}
_MAX_CAUSE_DEPTH = 8

_clock: Callable[[], float] = time.monotonic
_sleep: Callable[[float], Any] = asyncio.sleep


class TurnDeadlineExceeded(Exception):
    """The turn used its whole deadline; nothing may start another attempt."""


class ModelAttemptStalled(TimeoutError):
    """The attempt used its share of the turn without text; the turn goes on."""


def _error_code(error: object) -> str | None:
    code = getattr(error, "code", None)
    if isinstance(code, str):
        return code
    body = getattr(error, "body", None)
    if isinstance(body, Mapping):
        fields = cast(Mapping[str, object], body)
        nested = fields.get("error", fields)
        if isinstance(nested, Mapping):
            kind = cast(Mapping[str, object], nested).get("type")
            if isinstance(kind, str):
                return kind
    return None


def outage_reason(error: BaseException) -> str | None:
    """Return a fixed label when the provider is down, else None."""
    pending: BaseException | None = error
    for _ in range(_MAX_CAUSE_DEPTH):
        if pending is None or isinstance(pending, TurnDeadlineExceeded):
            return None
        if isinstance(pending, ModelThrottledException):
            return "rate_limited"
        if isinstance(
            pending,
            (
                anthropic.APITimeoutError,
                openai.APITimeoutError,
                httpx2.TimeoutException,
                TimeoutError,
            ),
        ):
            return "timeout"
        if isinstance(
            pending,
            (
                anthropic.APIConnectionError,
                openai.APIConnectionError,
                httpx2.TransportError,
                ConnectionError,
            ),
        ):
            return "connection_error"
        if isinstance(pending, (anthropic.APIStatusError, openai.APIStatusError)):
            status = pending.status_code
            if status in _OUTAGE_STATUS_REASONS:
                return _OUTAGE_STATUS_REASONS[status]
            if status >= 500:
                return "server_error"
        code = _error_code(pending)
        if code in _OUTAGE_ERROR_CODES:
            return _OUTAGE_ERROR_CODES[code]
        pending = pending.__cause__ or pending.__context__
    return None


@dataclass
class TurnState:
    primary: str
    started: float
    deadline: float
    attempts: int = 0
    answered: str = "none"
    fallback_reason: str = NO_FALLBACK
    attempt_text: bool = False

    def remaining(self) -> float:
        return self.deadline - _clock()


def turn_state(invocation_state: dict[str, Any] | None, primary: str) -> TurnState:
    if invocation_state is None:
        return TurnState(primary, _clock(), _clock() + TURN_DEADLINE_SECONDS)
    state = invocation_state.get(TURN_STATE_KEY)
    if not isinstance(state, TurnState):
        started = _clock()
        state = TurnState(primary, started, started + TURN_DEADLINE_SECONDS)
        invocation_state[TURN_STATE_KEY] = state
    return state


@dataclass(frozen=True)
class Provider:
    name: str
    model_id: str
    factory: Callable[[], Model]


class RoutedModel(Model):
    """Build one provider on first use and bound every attempt by the turn."""

    def __init__(self, provider: Provider, primary: str) -> None:
        self.provider = provider
        self._primary = primary
        self._model: Model | None = None

    @property
    def config(self) -> dict[str, Any]:
        return {"model_id": self.provider.model_id}

    @override
    def update_config(self, **model_config: Any) -> None:
        self._inner().update_config(**model_config)

    @override
    def get_config(self) -> Any:
        return self.config

    def _inner(self) -> Model:
        if self._model is None:
            self._model = self.provider.factory()
        return self._model

    @override
    def structured_output(self, *args: Any, **kwargs: Any) -> Any:
        return self._inner().structured_output(*args, **kwargs)

    @override
    async def stream(
        self,
        messages: Messages,
        tool_specs: list[ToolSpec] | None = None,
        system_prompt: str | None = None,
        *,
        tool_choice: ToolChoice | None = None,
        invocation_state: dict[str, Any] | None = None,
        **kwargs: Any,
    ) -> AsyncGenerator[StreamEvent]:
        turn = turn_state(invocation_state, self._primary)
        turn.attempts += 1
        turn.attempt_text = False
        remaining = turn.remaining()
        if remaining <= 0:
            raise TurnDeadlineExceeded
        capped = (
            self.provider.model_id == turn.primary
            and turn.fallback_reason == NO_FALLBACK
        )
        attempt_seconds = remaining * PRIMARY_ATTEMPT_SHARE if capped else remaining
        budget = asyncio.timeout(attempt_seconds)
        try:
            async with budget:
                events = self._inner().stream(
                    messages,
                    tool_specs,
                    system_prompt,
                    tool_choice=tool_choice,
                    invocation_state=invocation_state,
                    **kwargs,
                )
                async for event in events:
                    delta = cast(Mapping[str, Any], event).get("contentBlockDelta")
                    is_text = isinstance(delta, Mapping) and "text" in cast(
                        Mapping[str, Any], delta
                    ).get("delta", {})
                    if is_text:
                        if not turn.attempt_text:
                            budget.reschedule(
                                asyncio.get_running_loop().time() + turn.remaining()
                            )
                        turn.attempt_text = True
                    yield event
        except TimeoutError as error:
            if budget.expired():
                if capped and not turn.attempt_text and turn.remaining() > 0:
                    logger.warning(
                        "model attempt stalled provider=%s attempt=%d after=%.1fs",
                        self.provider.name,
                        turn.attempts,
                        attempt_seconds,
                    )
                    raise ModelAttemptStalled(self.provider.name) from error
                raise TurnDeadlineExceeded from error
            raise
        turn.answered = self.provider.model_id


class OutageRetryStrategy(ModelRetryStrategy):
    """One short retry per provider, only for outages and never after text."""

    def __init__(self) -> None:
        super().__init__(
            max_attempts=ATTEMPTS_PER_PROVIDER,
            initial_delay=int(RETRY_DELAY_SECONDS),
            max_delay=int(RETRY_DELAY_SECONDS),
        )

    @override
    async def _handle_after_model_call(self, event: AfterModelCallEvent) -> None:
        self._backwards_compatible_event_to_yield = None
        if event.retry:
            return
        if event.stop_response is not None or event.exception is None:
            self._reset_retry_state()
            return
        turn = event.invocation_state.get(TURN_STATE_KEY)
        if (
            not isinstance(turn, TurnState)
            or turn.attempt_text
            or outage_reason(event.exception) in (None, "timeout")
        ):
            return
        self._current_attempt += 1
        if (
            self._current_attempt >= self._max_attempts
            or turn.remaining() <= RETRY_DELAY_SECONDS
        ):
            return
        await _sleep(RETRY_DELAY_SECONDS)
        event.retry = True


class OutageFallbackStrategy:
    """Primary first; the alternate only after an outage and before any text."""

    async def select(
        self, context: RoutingContext, **_kwargs: object
    ) -> RoutingCandidate | None:
        if not context.attempts:
            return context.candidates[0]
        failed = context.attempts[-1]
        turn = context.invocation_state.get(TURN_STATE_KEY)
        reason = None if failed.exception is None else outage_reason(failed.exception)
        if (
            reason is None
            or not isinstance(turn, TurnState)
            or turn.attempt_text
            or turn.remaining() <= 0
        ):
            return None
        alternates = [c for c in context.candidates if c is not failed.candidate]
        if not alternates:
            return None
        turn.fallback_reason = reason
        return alternates[0]


class TurnRecorder(HookProvider):
    """Start the turn deadline and record which model answered, without content."""

    def __init__(self, primary: str) -> None:
        self._primary = primary

    @override
    def register_hooks(self, registry: HookRegistry, **_kwargs: object) -> None:
        registry.add_callback(
            BeforeInvocationEvent, self.start, order=HookOrder.SDK_FIRST
        )
        registry.add_callback(
            AfterInvocationEvent, self.finish, order=HookOrder.SDK_LAST
        )

    def start(self, event: BeforeInvocationEvent) -> None:
        event.invocation_state.pop(TURN_STATE_KEY, None)
        turn_state(event.invocation_state, self._primary)

    def finish(self, event: AfterInvocationEvent) -> None:
        turn = event.invocation_state.pop(TURN_STATE_KEY, None)
        if isinstance(turn, TurnState):
            trace.get_current_span().set_attributes(telemetry_attributes(turn))


def telemetry_attributes(turn: TurnState) -> dict[str, str | int]:
    return {
        "tollchat.model.primary": turn.primary,
        "tollchat.model.answered": turn.answered,
        "tollchat.model.fallback_reason": turn.fallback_reason,
        "tollchat.model.attempts": turn.attempts,
        "tollchat.model.latency_ms": round((_clock() - turn.started) * 1000),
    }


def build_router(providers: Sequence[Provider]) -> ModelRouter:
    """Route among providers; the first is primary and the only switch is to the other."""
    primary = providers[0].model_id
    return ModelRouter(
        [
            RoutingCandidate(RoutedModel(provider, primary), name=provider.name)
            for provider in providers
        ],
        strategy=OutageFallbackStrategy(),
        max_switches=1,
    )


def _provider_order() -> list[Provider]:
    providers = {
        "terra": Provider("terra", _TERRA_MODEL_ID, lambda: _build_model()),
        "haiku": Provider("haiku", _HAIKU_MODEL_ID, lambda: _build_haiku_model()),
    }
    return [
        providers[_PRIMARY_PROVIDER],
        *(p for name, p in providers.items() if name != _PRIMARY_PROVIDER),
    ]


class _DuplicateToolUseState:
    def __init__(self) -> None:
        self.owners: dict[tuple[str, str], str] = {}
        self.lock = Lock()


class DuplicateToolUseGuard(HookProvider):
    """Suppress exact repeated successful tool calls within one invocation."""

    def register_hooks(self, registry: HookRegistry, **_kwargs: object) -> None:
        registry.add_callback(
            BeforeInvocationEvent, self.before_invocation, order=HookOrder.SDK_FIRST
        )
        registry.add_callback(
            BeforeToolCallEvent, self.before_tool, order=_DUPLICATE_HOOK_ORDER
        )
        registry.add_callback(
            AfterToolCallEvent, self.after_tool, order=_DUPLICATE_HOOK_ORDER
        )

    def before_invocation(self, event: BeforeInvocationEvent) -> None:
        event.invocation_state[_DUPLICATE_TOOL_STATE_KEY] = _DuplicateToolUseState()

    @staticmethod
    def _signature(event: BeforeToolCallEvent | AfterToolCallEvent) -> tuple[str, str]:
        return (
            event.tool_use["name"],
            json.dumps(
                event.tool_use["input"],
                sort_keys=True,
                separators=(",", ":"),
                ensure_ascii=False,
            ),
        )

    @staticmethod
    def _state(
        event: BeforeToolCallEvent | AfterToolCallEvent,
    ) -> _DuplicateToolUseState:
        return cast(
            _DuplicateToolUseState,
            event.invocation_state[_DUPLICATE_TOOL_STATE_KEY],
        )

    def before_tool(self, event: BeforeToolCallEvent) -> None:
        if event.cancel_tool:
            return
        state = self._state(event)
        signature = self._signature(event)
        with state.lock:
            if signature in state.owners:
                event.cancel_tool = _DUPLICATE_TOOL_MESSAGE
                return
            state.owners[signature] = event.tool_use["toolUseId"]

    def after_tool(self, event: AfterToolCallEvent) -> None:
        if event.result.get("status") == "success" and not event.retry:
            return
        state = self._state(event)
        signature = self._signature(event)
        with state.lock:
            if state.owners.get(signature) == event.tool_use["toolUseId"]:
                state.owners.pop(signature)


_AGENT_TOOLS = (get_current_toll_price, get_annual_toll_ballpark)


def _agent_tools() -> list[Any]:
    tools: list[Any] = []
    registered = (*_AGENT_TOOLS, search_toll_documents)
    for tool in registered if documents_enabled() else _AGENT_TOOLS:
        cloned = copy(tool)
        cloned.tool_spec = deepcopy(tool.tool_spec)
        tools.append(cloned)
    return tools


def _render_prompt_points(points: list[_PromptPoint]) -> str:
    """Supplement endpoint records with same-facility directed topology only."""
    # Source-node order from oracle/sources; exact pair equivalence is tested.
    eastbound = {
        "dtr": ("28", "10", "11", "12", "13", "14", "15", "16", "17", "1819", "66"),
        "greenway": ("1", "2A", "2B", "3", "4", "5", "6", "7", "8", "28"),
    }
    records = [point.model_dump(mode="json") for point in points]
    # ponytail: bounded 500-point scan; index exits if the catalog limit grows.
    for point, record in zip(points, records, strict=True):
        order = eastbound.get(point.network_id, ())
        if (
            point.point_type != "entry"
            or point.direction not in ("EB", "WB")
            or point.source_node_id not in order
        ):
            continue
        entry_index = order.index(point.source_node_id)
        record["same_facility_exit_point_ids"] = [
            exit_point.point_id
            for exit_point in points
            if exit_point.network_id == point.network_id
            and exit_point.direction == point.direction
            and exit_point.point_type == "exit"
            and exit_point.source_node_id in order
            and (
                order.index(exit_point.source_node_id) > entry_index
                if point.direction == "EB"
                else order.index(exit_point.source_node_id) < entry_index
            )
        ]
    return json.dumps(records, indent=2)


def _render_system_prompt_values(
    prompt_points: list[dict[str, object]] | list[_PromptPoint] | None = None,
    *,
    current_date: date,
) -> dict[str, str]:
    points = (
        load_prompt_points()
        if prompt_points is None
        else parse_prompt_points(
            [
                point.model_dump(mode="python")
                if isinstance(point, _PromptPoint)
                else point
                for point in prompt_points
            ]
        )
    )
    return {
        "PROMPT_POINTS_JSON": _render_prompt_points(points),
        "CURRENT_DATE": current_date.strftime("%-m/%-d/%Y"),
    }


def build_system_prompt(
    prompt_points: list[dict[str, object]] | list[_PromptPoint] | None = None,
    *,
    current_date: date | None = None,
) -> str:
    template = (
        Path(__file__).resolve().parent.parent
        / "agent-sops"
        / "nova-toll-pricing-assistant.sop.md"
    ).read_text(encoding="utf-8")
    keep = "with" if documents_enabled() else "without"
    template = _PROMPT_VARIANT.sub(
        lambda block: block[2] if block[1] == keep else "", template
    )
    return template.format(
        **_render_system_prompt_values(
            prompt_points,
            current_date=current_date or datetime.now(_EASTERN).date(),
        )
    )


def build_agent(
    *,
    prompt_points: list[dict[str, object]] | list[_PromptPoint] | None = None,
    current_date: date | None = None,
    model: object | None = None,
    tools: list[Any] | None = None,
    hooks: list[object] | None = None,
) -> Agent:
    system_prompt = build_system_prompt(prompt_points, current_date=current_date)
    trace_attributes = {
        "tollchat.system_prompt_version": SYSTEM_PROMPT_VERSION
        + (f"+documents.{DOCUMENTS_PROMPT_VERSION}" if documents_enabled() else ""),
        "tollchat.system_prompt_renderer_version": SYSTEM_PROMPT_RENDERER_VERSION,
        "tollchat.system_prompt_sha256": sha256(system_prompt.encode()).hexdigest(),
    }
    extra_hooks: list[object] = []
    routing: dict[str, Any] = {}
    if model is None:
        providers = _provider_order()
        model = build_router(providers)
        routing["retry_strategy"] = OutageRetryStrategy()
        extra_hooks.append(TurnRecorder(providers[0].model_id))
    return Agent(
        model=cast(Any, model),
        **routing,
        tools=_agent_tools() if tools is None else tools,
        system_prompt=system_prompt,
        callback_handler=None,
        trace_attributes=trace_attributes,
        hooks=cast(Any, [DuplicateToolUseGuard(), *extra_hooks, *(hooks or [])]),
    )


if __name__ == "__main__":
    agent = build_agent()
    prompt = (
        " ".join(sys.argv[1:]) or "What is the current toll from Leesburg to Route 28?"
    )
    print(agent(prompt))


# Explicit helper API exercised by the offline contract tests.
__all__ = (
    "_DUPLICATE_TOOL_MESSAGE",
    "_PROMPT_POINTS_ADAPTER",
    "_TOOL_LABELS",
    "_CachedResponsesModel",
    "_agent_tools",
    "_build_model",
    "_render_system_prompt_values",
)
