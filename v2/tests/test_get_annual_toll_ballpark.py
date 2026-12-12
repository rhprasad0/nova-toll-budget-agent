import asyncio
from collections.abc import Callable
from datetime import date, datetime, time
from decimal import Decimal
from typing import Any, cast
from zoneinfo import ZoneInfo

import pytest
from pydantic import ValidationError
from strands.types.tools import ToolResult, ToolUse

from agent_tools import get_annual_toll_ballpark as ballpark
from agent_tools import rates

type JSON = str | int | float | bool | list[JSON] | dict[str, JSON] | None

_EASTERN = ZoneInfo("America/New_York")


def _input() -> dict[str, Any]:
    return {
        "outbound": {
            "origin_point_id": "airport_iad",
            "destination_point_id": "i66:6:entry:EB",
            "departure_time": "08:00:00",
        },
        "return": {
            "origin_point_id": "i66:6:exit:WB",
            "destination_point_id": "airport_iad",
            "departure_time": "17:30:00",
        },
        "weekdays": ["monday", "wednesday", "friday"],
        "planned_annual_commute_days": 144,
        "gross_annual_income_usd": "120000.00",
    }


def _route(
    *, status: str = "valid", facility_legs: list[dict[str, JSON]] | None = None
) -> ballpark._BallparkRouteDb:
    if status == "valid":
        return ballpark._BallparkRouteDb.model_validate(
            {
                "status": "valid",
                "reason": None,
                "point_ids": ["airport_iad", "i66:6:entry:EB"],
                "connection_ids": ["iad_to_i66"],
                "connection_types": ["airport_access"],
                "general_purpose_gaps": [],
                "facility_legs": facility_legs or [],
            }
        )
    return ballpark._BallparkRouteDb.model_validate(
        {
            "status": status,
            "reason": {
                "code": "no_supported_route",
                "details": {
                    "origin_point_id": "airport_iad",
                    "destination_point_id": "nowhere",
                },
            },
            "point_ids": [],
            "connection_ids": [],
            "connection_types": [],
            "general_purpose_gaps": [],
            "facility_legs": [],
        }
    )


def _i95_northbound_restart_route() -> ballpark._BallparkRouteDb:
    return ballpark._BallparkRouteDb.model_validate(
        {
            "status": "invalid_origin",
            "reason": {
                "code": "i95_northbound_requires_i495_restart",
                "details": {
                    "point_id": "i95:206NO",
                    "point_type": "entry",
                    "suggested_restart_point_id": "i495:192NO",
                    "suggested_destination_point_id": "i495:185ND",
                },
            },
            "point_ids": [],
            "connection_ids": [],
            "connection_types": [],
            "general_purpose_gaps": [],
            "facility_legs": [],
        }
    )


def test_ballpark_route_accepts_cross_direction_gap() -> None:
    route = ballpark._BallparkRouteDb.model_validate(
        {
            "status": "valid",
            "reason": None,
            "point_ids": ["i495:182SO", "i95:2239ND", "airport_dca"],
            "connection_ids": [
                "source:i95_shared:Southbound:182SO:2239ND",
                "i95_north_to_dca_from_i495_south",
            ],
            "connection_types": ["general_purpose_gap", "airport_access"],
            "general_purpose_gaps": [
                {
                    "connection_id": "source:i95_shared:Southbound:182SO:2239ND",
                    "boundary_point_id": "i495:192SD",
                    "role": "suffix",
                    "i95_direction": "NB",
                    "fallback_required": None,
                }
            ],
            "facility_legs": [],
        }
    )

    assert route.general_purpose_gaps[0].boundary_point_id == "i495:192SD"
    assert route.general_purpose_gaps[0].i95_direction == "NB"


def _greenway_route() -> ballpark._BallparkRouteDb:
    return ballpark._BallparkRouteDb.model_validate(
        {
            "status": "valid",
            "reason": None,
            "point_ids": ["greenway:1:entry:EB", "greenway:28:exit:EB"],
            "connection_ids": ["source:greenway:EB:1:28"],
            "connection_types": ["within_facility"],
            "general_purpose_gaps": [],
            "facility_legs": [
                {
                    "route_step_id": "step-1",
                    "facility": "greenway",
                    "point_ids": ["greenway:1:entry:EB", "greenway:28:exit:EB"],
                    "connection_ids": ["source:greenway:EB:1:28"],
                    "pricing_key": {"source_route_key": "EB:1:28", "charge_index": 1},
                }
            ],
        }
    )


def _i95_to_greenway_route() -> ballpark._BallparkRouteDb:
    return ballpark._BallparkRouteDb.model_validate(
        {
            "status": "valid",
            "reason": None,
            "point_ids": [
                "i95:2232SO",
                "i495:1829ND",
                "dtr:1819:entry:WB",
                "dtr:28:exit:WB",
                "greenway:28:entry:WB",
                "greenway:1:exit:WB",
            ],
            "connection_ids": [
                "source:i95_shared:Southbound:2232SO:1829ND",
                "i495_1829_to_dulles_toll_road",
                "source:dtr:WB:1819:28",
                "dtr_to_greenway",
                "source:greenway:WB:28:1",
            ],
            "connection_types": [
                "general_purpose_gap",
                "toll_handoff",
                "within_facility",
                "toll_handoff",
                "within_facility",
            ],
            "general_purpose_gaps": [
                {
                    "connection_id": "source:i95_shared:Southbound:2232SO:1829ND",
                    "boundary_point_id": "i495:192SD",
                    "role": "prefix",
                    "i95_direction": "SB",
                    "fallback_required": None,
                }
            ],
            "facility_legs": [
                {
                    "route_step_id": "step-1",
                    "facility": "i95_i495",
                    "point_ids": ["i95:2232SO", "i495:192SD"],
                    "connection_ids": ["source:i95_shared:Southbound:2232SO:1829ND"],
                    "pricing_key": {
                        "source_route_key": "Southbound:2232SO:1829ND",
                        "od_pair_id": 1204,
                    },
                },
                {
                    "route_step_id": "step-2",
                    "facility": "i95_i495",
                    "point_ids": ["i495:192SD", "i495:1829ND"],
                    "connection_ids": ["source:i95_shared:Southbound:2232SO:1829ND"],
                    "pricing_key": {
                        "source_route_key": "Southbound:2232SO:1829ND",
                        "od_pair_id": 1007,
                    },
                },
                {
                    "route_step_id": "step-3",
                    "facility": "dtr",
                    "point_ids": ["dtr:1819:entry:WB", "dtr:28:exit:WB"],
                    "connection_ids": ["source:dtr:WB:1819:28"],
                    "pricing_key": {
                        "source_route_key": "WB:1819:28",
                        "charge_index": 1,
                    },
                },
                {
                    "route_step_id": "step-4",
                    "facility": "dtr",
                    "point_ids": ["dtr:28:exit:WB", "greenway:28:entry:WB"],
                    "connection_ids": ["dtr_to_greenway"],
                    "pricing_key": {
                        "source_route_key": "dtr_to_greenway",
                        "charge_index": 1,
                    },
                },
                {
                    "route_step_id": "step-5",
                    "facility": "greenway",
                    "point_ids": ["greenway:28:entry:WB", "greenway:1:exit:WB"],
                    "connection_ids": ["source:greenway:WB:28:1"],
                    "pricing_key": {"source_route_key": "WB:28:1", "charge_index": 1},
                },
            ],
        }
    )


def _summary(*, complete: int = 1) -> ballpark._SummaryRow:
    return ballpark._SummaryRow.model_validate(
        {
            "eligible_date_count": 1,
            "complete_pair_count": complete,
            "coverage_percent": "100.0" if complete else "0.0",
            "coverage_by_weekday": [
                {
                    "sample_isodow": 3,
                    "eligible_date_count": 1,
                    "complete_pair_count": complete,
                    "coverage_percent": "100.0" if complete else "0.0",
                }
            ],
            "available_start_date": date(2026, 8, 19) if complete else None,
            "available_end_date": date(2026, 8, 19) if complete else None,
            "sample_status": "complete" if complete else "partial",
            "uses_modeled": False,
            "uses_current_fixed_rates": False,
            "facility_scenarios": [
                {
                    "facility": "i66",
                    "sample_count": 1,
                    "uses_modeled": False,
                    "uses_current_fixed_rates": False,
                    "scenarios": {
                        key: {
                            "daily_round_trip_usd": "4.00",
                            "annualized_usd": "576.00",
                        }
                        for key in ("p25", "p50", "p90")
                    },
                }
            ]
            if complete
            else [],
            "p25_daily_usd": Decimal("7.00") if complete else None,
            "p50_daily_usd": Decimal("8.00") if complete else None,
            "p90_daily_usd": Decimal("9.00") if complete else None,
            "p25_annualized_usd": Decimal("1008.00") if complete else None,
            "p50_annualized_usd": Decimal("1152.00") if complete else None,
            "p90_annualized_usd": Decimal("1296.00") if complete else None,
        },
        context={
            "dates": [date(2026, 8, 19)],
            "annual_days": 144,
            "facilities": ["i66"],
        },
    )


def _tool_use(data: object) -> ToolUse:
    return cast(
        ToolUse,
        {
            "name": "get_annual_toll_ballpark",
            "toolUseId": "ballpark-123",
            "input": data,
        },
    )


async def _invoke(data: object) -> tuple[list[dict[str, Any]], ToolResult]:
    events: list[dict[str, Any]] = []
    result = None
    async for event in ballpark.get_annual_toll_ballpark.stream(
        _tool_use(data), {"agent": object()}
    ):
        if event.get("type") == "tool_stream":
            value = event["tool_stream_event"]["data"]
            if isinstance(value, dict) and "stage" in value:
                events.append(cast(dict[str, Any], value))
        if "tool_result" in event:
            result = event["tool_result"]
    assert result is not None
    return events, result


def _callback_1(value: dict[str, JSON]) -> object:
    return value.update({"weekdays": ["monday", "monday"]})


def _callback_2(value: dict[str, JSON]) -> object:
    return value.update({"weekdays": []})


def _callback_3(value: dict[str, JSON]) -> object:
    return value.update({"planned_annual_commute_days": 160})


def _callback_4(value: dict[str, JSON]) -> object:
    return value.pop("gross_annual_income_usd")


def _callback_5(value: dict[str, JSON]) -> object:
    return value.update({"gross_annual_income_usd": "120000"})


def _callback_6(value: dict[str, JSON]) -> object:
    return cast(dict[str, JSON], value["outbound"]).update({"departure_time": "8am"})


def _callback_7(value: dict[str, JSON]) -> object:
    return value.update({"pricing_profile": {"vehicle_class": "truck"}})


def _strict_callback_1(value: dict[str, JSON]) -> object:
    return value.update({"extra": True})


@pytest.mark.parametrize(
    "mutation",
    [
        _strict_callback_1,
        _callback_1,
        _callback_2,
        _callback_3,
        _callback_4,
        _callback_5,
        _callback_6,
        _callback_7,
    ],
)
def test_request_is_strict_and_profile_is_implicit(
    mutation: Callable[[dict[str, JSON]], object],
) -> None:
    data = _input()
    mutation(data)
    with pytest.raises(ValidationError):
        ballpark._BallparkRequest.model_validate(data)


def test_overnight_fails_before_database(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(
        ballpark.route_validation,
        "connect_to_pricing_database",
        lambda: pytest.fail("database should not be opened"),
    )
    data = _input()
    data["return"]["departure_time"] = "07:30:00"
    events, result = asyncio.run(_invoke(data))
    assert events == []
    assert result["content"] == [
        {"json": {"error": "ballpark_unavailable", "reason": "overnight_schedule"}}
    ]


def test_wall_time_resolution_rejects_dst_gap_and_fold() -> None:
    assert (
        ballpark._resolve_unambiguous_eastern_datetime(date(2026, 3, 8), time(2, 30))
        is None
    )
    assert (
        ballpark._resolve_unambiguous_eastern_datetime(date(2025, 11, 2), time(1, 30))
        is None
    )
    assert ballpark._resolve_unambiguous_eastern_datetime(
        date(2026, 3, 9), time(8)
    ) == datetime(2026, 3, 9, 8, tzinfo=_EASTERN)


def test_fixed_rates_are_computed_for_each_sample_date() -> None:
    request = ballpark._BallparkRequest.model_validate(
        {
            **_input(),
            "weekdays": ["monday", "saturday"],
            "planned_annual_commute_days": 100,
        }
    )
    legs, prices = ballpark._build_summary_query_inputs(
        (_greenway_route(), _route()),
        request,
        [date(2026, 8, 17), date(2026, 8, 22)],
    )
    assert legs[0] == {
        "direction": "outbound",
        "route_step_id": "step-1",
        "facility": "greenway",
    }
    assert [item["price_usd"] for item in prices] == ["5.80", "5.25"]


def test_compact_response_uses_database_scenarios() -> None:
    request = ballpark._BallparkRequest.model_validate(_input())
    response = ballpark._build_ballpark_response(
        request,
        datetime(2026, 8, 20, 12, tzinfo=_EASTERN),
        _summary(),
        Decimal("20.00"),
    )
    output = response.model_dump(mode="json")
    assert output["income"] == {
        "gross_annual_usd": "120000.00",
        "estimated_tax_usd": "40000.00",
        "estimated_after_tax_usd": "80000.00",
    }
    assert output["tolled_distance"] == {
        "daily_round_trip_miles": "20.00",
        "annual_miles": "2880.00",
    }
    assert output["vehicle_cost"] == {"daily_usd": "17.16", "annual_usd": "2471.04"}
    assert output["scenarios"]["p50"] == {
        "daily_toll_usd": "8.00",
        "annual_toll_usd": "1152.00",
        "daily_total_tolled_commute_cost_usd": "25.16",
        "average_monthly_tolled_commute_cost_usd": "301.92",
        "annual_total_tolled_commute_cost_usd": "3623.04",
        "estimated_annual_income_after_tax_and_tolled_commute_usd": "76376.96",
        "tolled_commute_share_of_after_tax_income_percent": "4.5",
        "additional_gross_income_to_offset_usd": "5434.56",
    }
    assert output["facilities"][0]["scenarios"]["p25"]["daily_toll_usd"] == "4.00"
    assert not (
        {"complete_days", "excluded_dates", "routes", "pricing_profile"} & output.keys()
    )


def test_annual_vehicle_cost_rounds_only_after_annualizing() -> None:
    request = ballpark._BallparkRequest.model_validate(
        {
            **_input(),
            "weekdays": ["monday", "tuesday", "wednesday", "thursday", "friday"],
            "planned_annual_commute_days": 240,
        }
    )

    output = ballpark._build_ballpark_response(
        request,
        datetime(2026, 8, 20, 12, tzinfo=_EASTERN),
        _summary(),
        Decimal("23.114"),
    ).model_dump(mode="json")

    assert output["tolled_distance"] == {
        "daily_round_trip_miles": "23.11",
        "annual_miles": "5547.36",
    }
    assert output["vehicle_cost"] == {"daily_usd": "19.83", "annual_usd": "4759.63"}


def test_no_complete_response_keeps_compact_coverage() -> None:
    response = ballpark._build_ballpark_response(
        ballpark._BallparkRequest.model_validate(_input()),
        datetime(2026, 8, 20, 12, tzinfo=_EASTERN),
        _summary(complete=0),
        Decimal("20.00"),
    )
    assert isinstance(response, ballpark._NoCompleteResponse)
    assert response.coverage.complete_pair_count == 0
    assert response.facilities == []
    assert response.vehicle_cost.annual_usd == Decimal("2471.04")


def test_canonical_offer_decision_math() -> None:
    request = ballpark._BallparkRequest.model_validate(
        {
            **_input(),
            "weekdays": ["monday", "tuesday", "wednesday", "thursday", "friday"],
            "planned_annual_commute_days": 240,
        }
    )
    summary = _summary().model_copy(
        update={
            "p25_daily_usd": Decimal("12.00"),
            "p50_daily_usd": Decimal("18.00"),
            "p90_daily_usd": Decimal("31.00"),
            "p25_annualized_usd": Decimal("2880.00"),
            "p50_annualized_usd": Decimal("4320.00"),
            "p90_annualized_usd": Decimal("7440.00"),
        }
    )

    output = ballpark._build_ballpark_response(
        request,
        datetime(2026, 8, 20, 12, tzinfo=_EASTERN),
        summary,
        Decimal("20.00"),
    ).model_dump(mode="json")

    assert output["income"]["estimated_tax_usd"] == "40000.00"
    assert output["income"]["estimated_after_tax_usd"] == "80000.00"
    assert output["vehicle_cost"] == {"daily_usd": "17.16", "annual_usd": "4118.40"}
    assert output["scenarios"]["p50"] == {
        "daily_toll_usd": "18.00",
        "annual_toll_usd": "4320.00",
        "daily_total_tolled_commute_cost_usd": "35.16",
        "average_monthly_tolled_commute_cost_usd": "703.20",
        "annual_total_tolled_commute_cost_usd": "8438.40",
        "estimated_annual_income_after_tax_and_tolled_commute_usd": "71561.60",
        "tolled_commute_share_of_after_tax_income_percent": "10.5",
        "additional_gross_income_to_offset_usd": "12657.60",
    }


def test_cost_can_exceed_estimated_after_tax_income() -> None:
    request = ballpark._BallparkRequest.model_validate(
        {**_input(), "gross_annual_income_usd": "1000.00"}
    )

    output = ballpark._build_ballpark_response(
        request,
        datetime(2026, 8, 20, 12, tzinfo=_EASTERN),
        _summary(),
        Decimal("20.00"),
    ).model_dump(mode="json")

    assert (
        output["scenarios"]["p90"][
            "estimated_annual_income_after_tax_and_tolled_commute_usd"
        ]
        == "-3100.37"
    )
    assert (
        output["scenarios"]["p90"]["tolled_commute_share_of_after_tax_income_percent"]
        == "565.1"
    )


def test_database_summary_rejects_cross_field_inconsistency() -> None:
    inconsistent = _summary().model_dump(mode="python")
    inconsistent["complete_pair_count"] = 84
    with pytest.raises(ValidationError, match="coverage is inconsistent"):
        ballpark._SummaryRow.model_validate(
            inconsistent,
            context={
                "dates": [date(2026, 8, 19)],
                "annual_days": 144,
                "facilities": ["i66"],
            },
        )


def test_streams_stages_and_returns_summary(monkeypatch: pytest.MonkeyPatch) -> None:
    def _callback_15(self: object) -> object:
        return None

    def _callback_16(self: object) -> object:
        return None

    def _strict_callback_12(self: object) -> object:
        return None

    connection = type(
        "Connection",
        (),
        {
            "commit": _strict_callback_12,
            "rollback": _callback_15,
            "close": _callback_16,
        },
    )()
    monkeypatch.setattr(
        ballpark.route_validation, "connect_to_pricing_database", lambda: connection
    )

    def _callback_8(*_: object) -> object:
        return (
            datetime(2026, 8, 20, 12, tzinfo=_EASTERN),
            (_route(), _route()),
            [date(2026, 8, 19)],
            Decimal("20.00"),
        )

    monkeypatch.setattr(
        ballpark,
        "_start_transaction_and_fetch_routes_and_dates",
        _callback_8,
    )

    def _strict_callback_2(*_: object) -> object:
        return _summary()

    monkeypatch.setattr(ballpark, "_fetch_and_validate_summary", _strict_callback_2)
    events, result = asyncio.run(_invoke(_input()))
    assert [(event["stage"], event["status"]) for event in events] == [
        ("route_validation", "running"),
        ("route_validation", "completed"),
        ("historical_pricing", "running"),
        ("historical_pricing", "completed"),
        ("ballpark_calculation", "running"),
        ("ballpark_calculation", "completed"),
    ]
    output = cast(Any, result["content"])[0]["json"]
    assert output["scenarios"]["p90"]["annual_toll_usd"] == "1296.00"


def test_streams_i95_to_greenway_round_trip_to_summary(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    def _callback_17(self: object) -> object:
        return None

    def _callback_18(self: object) -> object:
        return None

    def _strict_callback_13(self: object) -> object:
        return None

    connection = type(
        "Connection",
        (),
        {
            "commit": _strict_callback_13,
            "rollback": _callback_17,
            "close": _callback_18,
        },
    )()
    outbound = _i95_to_greenway_route()
    monkeypatch.setattr(
        ballpark.route_validation, "connect_to_pricing_database", lambda: connection
    )

    def _callback_9(*_: object) -> object:
        return (
            datetime(2026, 8, 20, 12, tzinfo=_EASTERN),
            (outbound, _greenway_route()),
            [date(2026, 8, 19)],
            Decimal("20.00"),
        )

    monkeypatch.setattr(
        ballpark,
        "_start_transaction_and_fetch_routes_and_dates",
        _callback_9,
    )

    def summary(
        _: object,
        routes: tuple[ballpark._BallparkRouteDb, ballpark._BallparkRouteDb],
        *__: object,
    ) -> ballpark._SummaryRow:
        assert [leg.route_step_id for leg in routes[0].facility_legs] == [
            "step-1",
            "step-2",
            "step-3",
            "step-4",
            "step-5",
        ]
        assert "i495_1829_to_dulles_toll_road" not in [
            connection_id
            for leg in routes[0].facility_legs
            for connection_id in leg.connection_ids
        ]
        return _summary()

    monkeypatch.setattr(ballpark, "_fetch_and_validate_summary", summary)
    data = _input()
    data["outbound"].update(
        {
            "origin_point_id": "i95:2232SO",
            "destination_point_id": "greenway:1:exit:WB",
        }
    )
    data["return"].update(
        {
            "origin_point_id": "greenway:1:entry:EB",
            "destination_point_id": "greenway:28:exit:EB",
        }
    )
    _, result = asyncio.run(_invoke(data))
    assert (
        cast(Any, result["content"])[0]["json"]["scenarios"]["p90"]["annual_toll_usd"]
        == "1296.00"
    )


def test_route_unavailable_stops_before_summary(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    connection = object()
    monkeypatch.setattr(
        ballpark.route_validation, "connect_to_pricing_database", lambda: connection
    )

    def _callback_10(*_: object) -> object:
        return (
            datetime(2026, 8, 20, 12, tzinfo=_EASTERN),
            (_route(status="no_supported_route"), _route()),
            [date(2026, 8, 19)],
            None,
        )

    monkeypatch.setattr(
        ballpark,
        "_start_transaction_and_fetch_routes_and_dates",
        _callback_10,
    )

    def _strict_callback_3(*_: object) -> object:
        return pytest.fail("summary should not run")

    monkeypatch.setattr(
        ballpark,
        "_fetch_and_validate_summary",
        _strict_callback_3,
    )

    def _strict_callback_4(*_args: object, **_kwargs: object) -> object:
        return None

    monkeypatch.setattr(ballpark, "_close_connection", _strict_callback_4)
    _, result = asyncio.run(_invoke(_input()))
    output = cast(Any, result["content"])[0]["json"]
    assert output["reason"] == "route_unavailable"


def test_missing_priced_leg_distance_stops_before_summary(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    connection = object()
    monkeypatch.setattr(
        ballpark.route_validation, "connect_to_pricing_database", lambda: connection
    )

    def _callback_11(*_: object) -> object:
        return (
            datetime(2026, 8, 20, 12, tzinfo=_EASTERN),
            (_route(), _route()),
            [date(2026, 8, 19)],
            None,
        )

    monkeypatch.setattr(
        ballpark,
        "_start_transaction_and_fetch_routes_and_dates",
        _callback_11,
    )

    def _strict_callback_5(*_: object) -> object:
        return pytest.fail("summary should not run")

    monkeypatch.setattr(
        ballpark,
        "_fetch_and_validate_summary",
        _strict_callback_5,
    )

    def _strict_callback_6(*_args: object, **_kwargs: object) -> object:
        return None

    monkeypatch.setattr(ballpark, "_close_connection", _strict_callback_6)

    _, result = asyncio.run(_invoke(_input()))

    output = cast(Any, result["content"])[0]["json"]
    assert output == {
        "error": "ballpark_unavailable",
        "reason": "distance_unavailable",
    }


def test_northbound_i95_restart_stops_before_annual_summary(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    connection = object()
    monkeypatch.setattr(
        ballpark.route_validation, "connect_to_pricing_database", lambda: connection
    )

    def _callback_12(*_: object) -> object:
        return (
            datetime(2026, 8, 20, 12, tzinfo=_EASTERN),
            (_i95_northbound_restart_route(), _route()),
            [date(2026, 8, 19)],
            None,
        )

    monkeypatch.setattr(
        ballpark,
        "_start_transaction_and_fetch_routes_and_dates",
        _callback_12,
    )

    def _strict_callback_7(*_: object) -> object:
        return pytest.fail("summary should not run")

    monkeypatch.setattr(
        ballpark,
        "_fetch_and_validate_summary",
        _strict_callback_7,
    )

    def _strict_callback_8(*_args: object, **_kwargs: object) -> object:
        return None

    monkeypatch.setattr(ballpark, "_close_connection", _strict_callback_8)

    _, result = asyncio.run(_invoke(_input()))

    output = cast(Any, result["content"])[0]["json"]
    assert output["reason"] == "route_unavailable"
    assert output["outbound"]["reason"]["code"] == (
        "i95_northbound_requires_i495_restart"
    )


def test_history_failure_is_safe(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    secret = "private historical row"
    monkeypatch.setattr(
        ballpark.route_validation, "connect_to_pricing_database", lambda: object()
    )

    def _callback_13(*_: object) -> object:
        return (
            datetime(2026, 8, 20, 12, tzinfo=_EASTERN),
            (_route(), _route()),
            [date(2026, 8, 19)],
            Decimal("20.00"),
        )

    monkeypatch.setattr(
        ballpark,
        "_start_transaction_and_fetch_routes_and_dates",
        _callback_13,
    )

    def _strict_callback_9(*_: object) -> object:
        raise RuntimeError(secret)

    monkeypatch.setattr(
        ballpark,
        "_fetch_and_validate_summary",
        _strict_callback_9,
    )

    def _strict_callback_10(*_args: object, **_kwargs: object) -> object:
        return None

    monkeypatch.setattr(ballpark, "_close_connection", _strict_callback_10)
    with caplog.at_level("ERROR"):
        events, result = asyncio.run(_invoke(_input()))
    assert events[-1] == ballpark._progress_event("historical_pricing", "failed")
    assert result["status"] == "error"
    assert secret not in caplog.text


def test_cleanup_failure_is_safe(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    secret = "private cleanup detail"
    monkeypatch.setattr(
        ballpark.route_validation, "connect_to_pricing_database", lambda: object()
    )

    def _callback_14(*_: object) -> object:
        return (
            datetime(2026, 8, 20, 12, tzinfo=_EASTERN),
            (_route(status="no_supported_route"), _route()),
            [date(2026, 8, 19)],
            None,
        )

    monkeypatch.setattr(
        ballpark,
        "_start_transaction_and_fetch_routes_and_dates",
        _callback_14,
    )

    def _strict_callback_11(*_args: object, **_kwargs: object) -> object:
        raise RuntimeError(secret)

    monkeypatch.setattr(
        ballpark,
        "_close_connection",
        _strict_callback_11,
    )
    with caplog.at_level("ERROR"):
        asyncio.run(_invoke(_input()))
    assert secret not in caplog.text


def test_vehicle_cost_uses_the_aaa_2026_all_vehicle_average() -> None:
    request = ballpark._BallparkRequest.model_validate(_input())

    output = ballpark._build_ballpark_response(
        request,
        datetime(2026, 8, 20, 12, tzinfo=_EASTERN),
        _summary(),
        Decimal("20.00"),
    ).model_dump(mode="json")

    assert output["assumptions"]["vehicle_cost_per_mile_usd"] == "0.858"
    assert output["vehicle_cost"] == {"daily_usd": "17.16", "annual_usd": "2471.04"}
    assert output["scenarios"]["p50"]["annual_total_tolled_commute_cost_usd"] == (
        "3623.04"
    )


def test_vehicle_cost_rate_records_its_basis_source_and_retrieval_date() -> None:
    assert Decimal("0.858") == rates.VEHICLE_COST_PER_MILE_USD
    assert "2026 Weighted Average" in rates.VEHICLE_COST_BASIS
    assert rates.VEHICLE_COST_SOURCE_URL == (
        "https://newsroom.aaa.com/wp-content/uploads/2026/09/8-YDC-Brochure_2026-1.pdf"
    )
    assert date(2026, 12, 11) == rates.VEHICLE_COST_RETRIEVED_AT
