"""The pricing.markets_* views against the disposable database built by run_db_tests.sh."""

from __future__ import annotations

from collections.abc import Iterator
from dataclasses import replace
from datetime import datetime, timedelta
from decimal import Decimal
from typing import Any, LiteralString

import psycopg
import pytest

from markets import feed_rows, fixture, snapshot

pytestmark = pytest.mark.live

DATABASE = "nova_toll_v2_bootstrap_test"
ZONES = {"A": 500, "B": 100, "C": 300}
OD_BASE = {"I-95-NB": 0, "I-95-SB": 100, "I-495-NB": 200}
BENCHMARK_OD = {"I-95-NB": 1279, "I-95-SB": 1289}
I66_ZONES = {"EB": (3100, 3130), "WB": (3200, 3230)}


@pytest.fixture
def connection() -> Iterator[psycopg.Connection[Any]]:
    with psycopg.connect(dbname=DATABASE) as opened:
        opened.execute(
            "TRUNCATE pricing.trip_pricing_i95, pricing.trip_pricing_i66 CASCADE"
        )
        yield opened
        opened.rollback()


def at(text: str) -> datetime:
    return datetime.fromisoformat(text)


def clock(connection: psycopg.Connection[Any], text: str) -> None:
    connection.execute("SELECT set_config('pricing.markets_clock', %s, true)", (text,))


def i95(
    connection: psycopg.Connection[Any],
    end: str,
    prices: dict[tuple[str, str], str],
    corridor: str = "I-95-NB",
    status: str = "NORTHBOUND_OPEN",
    delay: int = 5,
    benchmark: tuple[str, str] = ("A", "C"),
    unnamed: str | None = None,
) -> None:
    moment = at(end)
    for number, ((origin, destination), price) in enumerate(prices.items()):
        od_pair = OD_BASE[corridor] + number + 1
        if (origin, destination) == benchmark:
            od_pair = BENCHMARK_OD.get(corridor, od_pair)
        connection.execute(
            "INSERT INTO pricing.trip_pricing_i95 (interval_end_at, current_at, calculated_at,"
            " corridor_id, corridor_name, od_pair_id, od_pair_name, start_zone_id, start_zone_name,"
            " end_zone_id, end_zone_name, zone_toll_rate_usd, link_status, s3_key, ingested_at)"
            " VALUES (%s, %s, %s, 95, %s, %s, 'pair', %s, %s, %s, %s, %s, %s, 'test', %s)",
            (
                moment,
                moment,
                moment,
                corridor,
                od_pair,
                ZONES[origin],
                None if origin == unnamed else origin,
                ZONES[destination],
                destination,
                Decimal(price),
                status,
                moment + timedelta(seconds=delay),
            ),
        )


def i66(
    connection: psycopg.Connection[Any],
    end: str,
    price: str,
    direction: str = "EB",
    delay: int = 5,
    zones: tuple[int, int] | None = None,
) -> None:
    moment = at(end)
    start_zone, end_zone = zones or I66_ZONES[direction]
    connection.execute(
        "INSERT INTO pricing.trip_pricing_i66 (interval_start_at, interval_end_at, calculated_at,"
        " corridor_id, corridor_name, start_zone_id, start_zone_name, end_zone_id, end_zone_name,"
        " zone_toll_rate_usd, s3_key, ingested_at)"
        " VALUES (%s, %s, %s, 66, 'I-66', %s, 'Start', %s, 'End', %s, 'test', %s)",
        (
            moment - timedelta(minutes=6),
            moment,
            moment,
            start_zone,
            end_zone,
            Decimal(price),
            moment + timedelta(seconds=delay),
        ),
    )


def rows(
    connection: psycopg.Connection[Any], query: LiteralString
) -> list[tuple[Any, ...]]:
    return connection.execute(query).fetchall()


def test_the_tick_is_the_longest_trip_and_the_candle_follows_the_feed(
    connection: psycopg.Connection[Any],
) -> None:
    clock(connection, "2026-12-16T15:00:00Z")
    for end, whole in (
        ("2026-12-16T13:05:00Z", "3.00"),
        ("2026-12-16T13:10:00Z", "5.50"),
        ("2026-12-16T13:15:00Z", "4.25"),
        ("2026-12-16T13:20:00Z", "6.75"),
        ("2026-12-16T13:25:00Z", "5.00"),
        ("2026-12-16T13:30:00Z", "9.00"),
        ("2026-12-16T13:35:00Z", "7.50"),
    ):
        i95(
            connection, end, {("A", "B"): "1.00", ("B", "C"): "2.00", ("A", "C"): whole}
        )
    ticks = rows(
        connection,
        "SELECT value FROM pricing.markets_ticks WHERE symbol = 'i95-nb'"
        " ORDER BY interval_end_at",
    )
    assert [tick[0] for tick in ticks] == [
        Decimal(price)
        for price in ("3.00", "5.50", "4.25", "6.75", "5.00", "9.00", "7.50")
    ]
    candles = rows(
        connection,
        "SELECT bucket_at, open, high, low, close, average_close, usual"
        " FROM pricing.markets_candles_30m WHERE symbol = 'i95-nb' ORDER BY bucket_at",
    )
    assert candles == [
        (
            at("2026-12-16T13:00:00Z"),
            Decimal("3.00"),
            Decimal("9.00"),
            Decimal("3.00"),
            Decimal("9.00"),
            None,
            None,
        ),
        (
            at("2026-12-16T13:30:00Z"),
            Decimal("7.50"),
            Decimal("7.50"),
            Decimal("7.50"),
            Decimal("7.50"),
            None,
            None,
        ),
    ]


def test_only_prices_the_feed_supplies_are_ticks(
    connection: psycopg.Connection[Any],
) -> None:
    clock(connection, "2026-12-16T15:00:00Z")
    i95(connection, "2026-12-16T13:05:00Z", {("A", "C"): "4.00"})
    i95(connection, "2026-12-16T13:05:00Z", {("A", "C"): "0.00"}, "I-95-SB", "CLOSED")
    i95(
        connection,
        "2026-12-16T13:05:00Z",
        {("A", "C"): "7.00"},
        "I-495-NB",
        "NORTHBOUND_OPEN",
    )
    i95(
        connection,
        "2026-12-16T13:10:00Z",
        {("A", "C"): "4.50"},
        "I-95-SB",
        "NORTHBOUND_OPEN",
    )
    assert rows(connection, "SELECT symbol, value FROM pricing.markets_ticks") == [
        ("i95-nb", Decimal("4.00"))
    ]


def test_i66_has_no_ticks_outside_its_windows(
    connection: psycopg.Connection[Any],
) -> None:
    clock(connection, "2026-12-19T15:00:00Z")
    for end, price, corridor in (
        ("2026-12-16T10:00:00Z", "1.00", "EB"),
        ("2026-12-16T10:36:00Z", "2.00", "EB"),
        ("2026-12-16T11:06:00Z", "3.00", "EB"),
        ("2026-12-16T14:36:00Z", "4.00", "EB"),
        ("2026-12-16T15:06:00Z", "5.00", "EB"),
        ("2026-12-16T20:06:00Z", "6.00", "WB"),
        ("2026-12-16T14:06:00Z", "7.00", "WB"),
        ("2026-12-19T11:06:00Z", "8.00", "EB"),
        ("2026-12-17T00:00:00Z", "9.00", "WB"),
    ):
        i66(connection, end, price, corridor)
    i66(connection, "2026-12-16T11:06:00Z", "0.75", zones=(3100, 3100))
    i66(connection, "2026-12-16T11:06:00Z", "1.25", zones=(3110, 3130))
    assert rows(
        connection,
        "SELECT symbol, interval_end_at, value FROM pricing.markets_ticks"
        " ORDER BY interval_end_at",
    ) == [
        ("i66-eb", at("2026-12-16T10:36:00Z"), Decimal("2.00")),
        ("i66-eb", at("2026-12-16T11:06:00Z"), Decimal("3.00")),
        ("i66-wb", at("2026-12-16T20:06:00Z"), Decimal("6.00")),
        ("i66-wb", at("2026-12-17T00:00:00Z"), Decimal("9.00")),
    ]
    assert rows(
        connection,
        "SELECT max(bucket_at) FROM pricing.markets_candles_30m WHERE symbol = 'i66-wb'",
    ) == [(at("2026-12-16T23:30:00Z"),)]
    assert rows(
        connection,
        "SELECT hour FROM pricing.markets_heatmap WHERE symbol = 'i66-wb' ORDER BY hour",
    ) == [(15,), (18,)]


def test_a_daylight_saving_day_is_one_local_day(
    connection: psycopg.Connection[Any],
) -> None:
    clock(connection, "2026-11-05T17:00:00Z")
    for end, price in (
        ("2026-10-31T16:00:00Z", "1.00"),
        ("2026-11-01T04:30:00Z", "2.00"),
        ("2026-11-01T17:00:00Z", "3.00"),
        ("2026-11-02T04:30:00Z", "4.00"),
        ("2026-11-02T17:00:00Z", "5.00"),
    ):
        i95(connection, end, {("A", "C"): price})
    days = rows(
        connection,
        "SELECT bucket_at, open, high, low, close FROM pricing.markets_candles_1d"
        " WHERE symbol = 'i95-nb' ORDER BY bucket_at",
    )
    assert days == [
        (
            at("2026-10-31T04:00:00Z"),
            Decimal("1.00"),
            Decimal("1.00"),
            Decimal("1.00"),
            Decimal("1.00"),
        ),
        (
            at("2026-11-01T04:00:00Z"),
            Decimal("2.00"),
            Decimal("4.00"),
            Decimal("2.00"),
            Decimal("4.00"),
        ),
        (
            at("2026-11-02T05:00:00Z"),
            Decimal("5.00"),
            Decimal("5.00"),
            Decimal("5.00"),
            Decimal("5.00"),
        ),
    ]
    assert days[1][0] - days[0][0] == timedelta(hours=24)
    assert days[2][0] - days[1][0] == timedelta(hours=25)


def test_the_rolling_average_waits_for_twenty_candles(
    connection: psycopg.Connection[Any],
) -> None:
    clock(connection, "2026-12-25T17:00:00Z")
    first = at("2026-12-01T17:00:00Z")
    for day in range(21):
        i95(
            connection,
            (first + timedelta(days=day)).isoformat(),
            {("A", "C"): f"{day + 1}.00"},
        )
    averages = [
        row[0]
        for row in rows(
            connection,
            "SELECT average_close FROM pricing.markets_candles_1d"
            " WHERE symbol = 'i95-nb' ORDER BY bucket_at",
        )
    ]
    assert averages[:19] == [None] * 19
    assert averages[19] == Decimal("10.5")
    assert averages[20] == Decimal("11.5")


def test_the_rolling_average_reaches_back_past_the_first_candle_shown(
    connection: psycopg.Connection[Any],
) -> None:
    clock(connection, "2026-12-25T17:00:00Z")
    first = at("2026-12-10T12:05:00Z")
    for step in range(19):
        i95(
            connection,
            (first + timedelta(minutes=30 * step)).isoformat(),
            {("A", "C"): f"{step + 1}.00"},
        )
    i95(connection, "2026-12-24T17:05:00Z", {("A", "C"): "20.00"})
    assert rows(
        connection,
        "SELECT bucket_at, open, average_close FROM pricing.markets_candles_30m"
        " WHERE symbol = 'i95-nb' ORDER BY bucket_at",
    ) == [(at("2026-12-24T17:00:00Z"), Decimal("20.00"), Decimal("10.5"))]


def test_the_usual_price_excludes_today_and_needs_three_days(
    connection: psycopg.Connection[Any],
) -> None:
    clock(connection, "2026-12-15T13:10:00Z")
    for day, price in (("08", "4.00"), ("01", "5.00"), ("24", "6.00"), ("17", "7.00")):
        month = "11" if day in {"24", "17"} else "12"
        i95(connection, f"2026-{month}-{day}T13:05:00Z", {("A", "C"): price})
    i95(connection, "2026-12-15T13:05:00Z", {("A", "C"): "100.00"})
    i95(connection, "2026-12-08T13:35:00Z", {("A", "C"): "8.00"})
    i95(connection, "2026-12-01T13:35:00Z", {("A", "C"): "6.00"})
    i95(connection, "2026-09-01T13:05:00Z", {("A", "C"): "50.00"})
    slots = rows(
        connection,
        "SELECT slot, days, usual FROM pricing.markets_usual_slots"
        " WHERE symbol = 'i95-nb' AND isodow = 2 ORDER BY slot",
    )
    assert slots == [(16, 4, Decimal("5.5")), (17, 2, None)]
    assert rows(
        connection,
        "SELECT usual FROM pricing.markets_candles_30m WHERE symbol = 'i95-nb'"
        " AND bucket_at = timestamptz '2026-12-15T13:00:00Z'",
    ) == [(Decimal("5.5"),)]
    heat = rows(
        connection,
        "SELECT hour, days, mean FROM pricing.markets_heatmap WHERE symbol = 'i95-nb'"
        " AND isodow = 2",
    )
    assert heat == [(8, 4, Decimal("6"))]


def test_polls_expected_today_follow_the_cadence(
    connection: psycopg.Connection[Any],
) -> None:
    clock(connection, "2026-12-16T15:00:00Z")
    i95(connection, "2026-12-16T05:10:00Z", {("A", "C"): "1.00"}, delay=10)
    i95(connection, "2026-12-16T13:00:00Z", {("A", "C"): "1.00"}, delay=20)
    i95(connection, "2026-12-16T14:50:00Z", {("A", "C"): "1.00"}, delay=30)
    i95(connection, "2026-12-15T14:55:00Z", {("A", "C"): "1.00"}, delay=999)
    i66(connection, "2026-12-16T11:06:00Z", "2.00", delay=40)
    i66(connection, "2026-12-16T11:12:00Z", "2.00", delay=50)
    i66(connection, "2026-12-16T14:42:00Z", "2.00", delay=900)
    pipeline = rows(
        connection,
        "SELECT last_interval_end_at, polls_received_today, polls_expected_today,"
        " median_ingest_delay_seconds FROM pricing.markets_pipeline",
    )
    assert pipeline == [(at("2026-12-16T14:50:00Z"), 5, 60 + 40, Decimal("30"))]


def test_a_mover_compares_with_the_same_half_hour_on_earlier_weeks(
    connection: psycopg.Connection[Any],
) -> None:
    clock(connection, "2026-12-16T13:12:00Z")
    i95(
        connection,
        "2026-12-16T13:10:00Z",
        {("A", "C"): "9.00", ("A", "B"): "4.00"},
    )
    for end, prices in (
        ("2026-12-09T13:10:00Z", {("A", "C"): "2.00", ("A", "B"): "1.00"}),
        ("2026-12-09T13:20:00Z", {("A", "C"): "4.00"}),
        ("2026-12-02T13:10:00Z", {("A", "C"): "6.00", ("A", "B"): "1.00"}),
        ("2026-11-25T13:30:00Z", {("A", "C"): "8.00"}),
        ("2026-11-25T13:40:00Z", {("A", "C"): "99.00"}),
        ("2026-12-08T13:10:00Z", {("A", "C"): "99.00"}),
    ):
        i95(connection, end, prices)
    assert rows(
        connection,
        "SELECT start_zone_name, end_zone_name, current_usd, usual_usd"
        " FROM pricing.markets_top_movers ORDER BY end_zone_name",
    ) == [
        ("A", "B", Decimal("4.00"), None),
        ("A", "C", Decimal("9.00"), Decimal("5")),
    ]


def test_the_stretches_follow_travel_order_not_zone_numbers(
    connection: psycopg.Connection[Any],
) -> None:
    clock(connection, "2026-12-16T13:10:00Z")
    i95(
        connection,
        "2026-12-16T13:05:00Z",
        {("A", "C"): "6.00", ("C", "B"): "2.50", ("A", "B"): "3.50"},
        benchmark=("A", "B"),
    )
    assert rows(
        connection,
        "SELECT position, start_zone_name, end_zone_name, toll_usd"
        " FROM pricing.markets_stretches ORDER BY position",
    ) == [
        (0, "A", "C", Decimal("6.00")),
        (1, "C", "B", Decimal("2.50")),
    ]
    assert rows(connection, "SELECT value FROM pricing.markets_ticks") == [
        (Decimal("3.50"),)
    ]


def test_a_trip_without_a_start_zone_name_still_reaches_the_snapshot(
    connection: psycopg.Connection[Any],
) -> None:
    i95(
        connection,
        "2026-12-16T13:05:00Z",
        {("A", "C"): "6.00", ("C", "B"): "2.50", ("A", "B"): "3.50"},
        benchmark=("A", "B"),
        unnamed="A",
    )
    document: Any = snapshot.build_snapshot(connection, at("2026-12-16T13:10:00Z"))
    assert [
        (stretch["from"], stretch["to"], stretch["price"])
        for stretch in document["symbols"][0]["stretches"]
    ] == [("Prince William Pkwy", "C", 6.0), ("C", "B", 2.5)]
    assert sorted(
        (mover["from"], mover["to"], mover["price"]) for mover in document["movers"]
    ) == [
        ("C", "B", 2.5),
        ("Prince William Pkwy", "B", 3.5),
        ("Prince William Pkwy", "C", 6.0),
    ]


def test_the_committed_fixture_is_what_the_pipeline_produces(
    connection: psycopg.Connection[Any],
) -> None:
    built = snapshot.dumps(fixture.build_fixture(connection))
    assert built == fixture.FIXTURE_PATH.read_text(encoding="utf-8")
    assert rows(
        connection, "SELECT current_setting('pricing.markets_clock', true)"
    ) == [("",)]


def test_changing_one_generated_price_changes_the_fixture(
    connection: psycopg.Connection[Any],
) -> None:
    generated = feed_rows.feed_rows()
    latest = max(row[0] for row in generated.i95 if row[12] == "NORTHBOUND_OPEN")
    changed = [
        (*row[:11], "99.99", *row[12:])
        if row[0] == latest
        and row[12] == "NORTHBOUND_OPEN"
        and row[7] == 101
        and row[9] == 105
        else row
        for row in generated.i95
    ]
    assert changed != generated.i95
    built = snapshot.dumps(
        fixture.build_fixture(connection, replace(generated, i95=changed))
    )
    assert built != fixture.FIXTURE_PATH.read_text(encoding="utf-8")
