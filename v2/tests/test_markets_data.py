"""Seeded feed rows, the snapshot contract and the markets SQL files, with no database."""

from __future__ import annotations

import json
import re
from collections import Counter
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, cast

import pytest

from markets import feed_rows, fixture, snapshot
from markets.contract import SnapshotContractError, validate

ROOT = Path(__file__).resolve().parents[2]
DB = ROOT / "v2/db"


@pytest.fixture(scope="module")
def rows() -> feed_rows.FeedRows:
    return feed_rows.feed_rows()


def test_the_generator_is_deterministic(rows: feed_rows.FeedRows) -> None:
    again = feed_rows.feed_rows()
    assert again.i95 == rows.i95
    assert again.i66 == rows.i66
    assert feed_rows.feed_rows(seed=1).i95 != rows.i95


def test_i95_reverses_direction_every_day(rows: feed_rows.FeedRows) -> None:
    open_by_day: dict[tuple[str, str], set[str]] = {}
    for row in rows.i95:
        local = row[0].astimezone(feed_rows.EASTERN)
        open_by_day.setdefault((str(local.date()), row[4]), set()).add(row[12])
    assert open_by_day[("2026-12-08", "I-95-NB")] == {"NORTHBOUND_OPEN", "CLOSED"}
    assert open_by_day[("2026-12-08", "I-95-SB")] == {"SOUTHBOUND_OPEN", "CLOSED"}
    morning = [
        row
        for row in rows.i95
        if row[0] == datetime(2026, 12, 8, 13, 0, tzinfo=UTC) and row[12] != "CLOSED"
    ]
    assert {row[4] for row in morning} == {"I-95-NB"}


def test_i66_is_tolled_only_in_its_weekday_windows(rows: feed_rows.FeedRows) -> None:
    for row in rows.i66:
        start = row[0].astimezone(feed_rows.EASTERN)
        minute = start.hour * 60 + start.minute
        low, high = feed_rows.I66_WINDOWS[row[4]]
        assert start.weekday() < 5
        assert low <= minute < high


def test_the_rows_hold_a_weekend_a_daylight_saving_change_a_gap_and_a_spike(
    rows: feed_rows.FeedRows,
) -> None:
    days = {row[0].astimezone(feed_rows.EASTERN).date().isoformat() for row in rows.i95}
    assert {"2026-12-12", "2026-12-13", "2026-11-01"} <= days
    polls = Counter(row[0] for row in rows.i95 if row[4] == "I-95-NB")
    outage = [
        moment
        for moment in polls
        if moment.astimezone(feed_rows.EASTERN).date().isoformat() == "2026-11-20"
        and 14 <= moment.astimezone(feed_rows.EASTERN).hour < 17
    ]
    assert outage == []

    def window_peak(day: str) -> float:
        return max(
            float(row[11])
            for row in rows.i95
            if row[4] == "I-95-NB"
            and (local := row[0].astimezone(feed_rows.EASTERN)).date().isoformat()
            == day
            and 480 < local.hour * 60 + local.minute <= 510
        )

    spike = window_peak("2026-12-03")
    ordinary = window_peak("2026-12-10")
    assert spike > 1.8 * ordinary


def test_feed_rows_fit_the_pricing_tables(rows: feed_rows.FeedRows) -> None:
    assert {len(row) for row in rows.i95} == {15}
    assert {len(row) for row in rows.i66} == {12}
    assert len({(row[0], row[7], row[9], row[5]) for row in rows.i95}) == len(rows.i95)
    assert len({(row[1], row[5], row[7]) for row in rows.i66}) == len(rows.i66)


def test_the_committed_fixture_meets_the_contract() -> None:
    document = json.loads(fixture.FIXTURE_PATH.read_text(encoding="utf-8"))
    assert validate(document) == document
    assert document["simulated"] is True
    assert fixture.FIXTURE_PATH.read_text(encoding="utf-8") == snapshot.dumps(document)


def minimal_document() -> dict[str, object]:
    document = json.loads(fixture.FIXTURE_PATH.read_text(encoding="utf-8"))
    return document


def test_a_document_that_breaks_the_contract_is_refused(tmp_path: Path) -> None:
    broken = minimal_document()
    symbols: Any = broken["symbols"]
    candle = symbols[0]["candles"]["m30"][0]
    candle["high"], candle["low"] = candle["low"] - 1, candle["high"] + 1
    with pytest.raises(SnapshotContractError, match="candle prices"):
        validate(broken)
    output = tmp_path / "markets.json"
    with pytest.raises(SnapshotContractError):
        snapshot.write_snapshot(broken, output)
    assert not output.exists()


@pytest.mark.parametrize(
    "damage",
    ["drop-symbol", "extra-field", "bad-unit", "short-heatmap", "naive-time"],
)
def test_each_contract_rule_refuses_its_violation(damage: str) -> None:
    document = minimal_document()
    symbols: Any = document["symbols"]
    if damage == "drop-symbol":
        symbols.pop()
    elif damage == "extra-field":
        document["browser_math"] = True
    elif damage == "bad-unit":
        document["unit"] = "dollars"
    elif damage == "short-heatmap":
        symbols[1]["heatmap"] = symbols[1]["heatmap"][:6]
    else:
        document["generated_at"] = "2026-12-15 12:00:00"
    with pytest.raises(SnapshotContractError):
        validate(document)


def test_the_builder_needs_a_timezone_aware_clock() -> None:
    with pytest.raises(ValueError, match="timezone-aware"):
        snapshot.build_snapshot(
            cast(Any, None),
            datetime(2026, 12, 15, 12, 0, tzinfo=UTC).replace(tzinfo=None),
        )


def test_every_markets_view_is_installed_granted_and_migrated() -> None:
    analysis = (DB / "analysis.sql").read_text(encoding="utf-8")
    markets = analysis[
        analysis.index("CREATE OR REPLACE FUNCTION pricing.markets_clock") :
    ]
    views = re.findall(r"CREATE OR REPLACE VIEW pricing\.(\w+)", markets)
    assert len(views) == 11
    schema = (DB / "schema.sql").read_text(encoding="utf-8")
    roles = (DB / "roles.sql").read_text(encoding="utf-8")
    migration = (DB / "migrations/040_upgrade_pricing_1_6_0_to_1_7_0.sql").read_text(
        encoding="utf-8"
    )
    assert "\\ir analysis.sql" in schema
    assert markets in migration
    for view in views:
        assert f"pricing.{view}" in roles
        assert f"pricing.{view},\n" in migration or f"pricing.{view}\n" in migration


def words(label: str) -> set[str]:
    long = {"rd": "road", "blvd": "boulevard", "pkwy": "parkway", "dr": "drive"}
    found = cast(list[str], re.findall(r"[a-z0-9]+", label.lower()))
    return {long.get(word, word) for word in found} - {"near"}


def test_every_real_i95_zone_gets_the_name_the_oracle_gives_its_trips() -> None:
    trips = json.loads(
        (ROOT / "v2/tests/fixtures/markets/i95-feed-trips.json").read_text()
    )
    source = json.loads((ROOT / "v2/oracle/sources/i95.json").read_text())
    labels: dict[int, list[tuple[str, str]]] = {}
    for pair in source["pairs"]:
        if len(pair["ods"]) == 1:
            labels.setdefault(pair["ods"][0], []).append(
                (
                    source["nodes"][pair["entry"]]["label"],
                    source["nodes"][pair["exit"]]["label"],
                )
            )
    checked = 0
    for od_pair_id, symbol, start, end in trips:
        start_shown = snapshot.start_name(symbol, start)
        end_shown = snapshot.end_name(symbol, end)
        assert not re.search(r"\b[NS]B\b", start_shown + " " + end_shown)
        assert start_shown and end_shown
        known = labels.get(od_pair_id)
        if known is None:
            continue
        checked += 1
        assert words(start_shown) <= set().union(*(words(a) for a, _ in known)), start
        assert words(end_shown) <= set().union(*(words(b) for _, b in known)), end
    assert checked > 200


def test_a_zone_without_a_known_name_keeps_the_name_the_feed_gives_it() -> None:
    assert snapshot.start_name("i95-nb", "9-9 NB TP") == "9-9 NB TP"
    assert snapshot.end_name("i66-wb", "Leesburg Pike") == "Leesburg Pike"


def test_a_missing_start_zone_name_gets_a_label() -> None:
    assert snapshot.start_name("i95-nb", None) == "Prince William Pkwy"
    assert snapshot.start_name("i95-sb", None) == "Unnamed entry"
    assert snapshot.start_name("i66-eb", " ") == "Unnamed entry"
