"""Seeded rows shaped like the two pricing feed tables, for fixtures and tests.

Integer arithmetic only, so the same seed gives the same cents on every platform.
"""

from __future__ import annotations

from collections.abc import Iterator
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import TYPE_CHECKING, Any
from zoneinfo import ZoneInfo

from psycopg.sql import SQL

if TYPE_CHECKING:
    from psycopg import Connection

EASTERN = ZoneInfo("America/New_York")
FIXTURE_CLOCK = datetime(2026, 12, 15, 12, 0, tzinfo=UTC)
HISTORY_DAYS = 90
I95_POLL = timedelta(minutes=10)
I66_POLL = timedelta(minutes=6)
I95_ZONES = (
    "Garrisonville Rd",
    "Dumfries Rd",
    "Prince William Pkwy",
    "Springfield",
    "Pentagon",
)
I66_ZONES = ("I-495", "Westmoreland St", "Fairfax Dr", "Rosslyn")
I66_FIRST_ZONE = {"I-66-EB": 3100, "I-66-WB": 3200}
I95_BENCHMARK_OD = {"NB": 1279, "SB": 1289}
I95_STRETCH_CENTS = (110, 130, 100, 90)
I66_STRETCH_CENTS = (120, 170, 150, 110)
I66_WINDOWS = {"I-66-EB": (330, 570), "I-66-WB": (900, 1140)}
I95_NORTHBOUND_UNTIL_MINUTE = 720
WEEKDAY_PERMILLE = (920, 1040, 1080, 1020, 780, 0, 0)
SPIKE_DAY = (2026, 12, 3)
SPIKE_MINUTES = (480, 510)
I95_OUTAGE_DAY = (2026, 11, 20)
I95_OUTAGE_MINUTES = (840, 1020)
I66_OUTAGE_DAY = (2026, 11, 18)
I66_OUTAGE_MINUTES = (960, 1020)
RECENT_I95_GAP = (370, 385)
RECENT_I66_GAP = (372, 384)

I95_COLUMNS = (
    "interval_end_at, current_at, calculated_at, corridor_id, corridor_name, od_pair_id,"
    " od_pair_name, start_zone_id, start_zone_name, end_zone_id, end_zone_name,"
    " zone_toll_rate_usd, link_status, s3_key, ingested_at"
)
I66_COLUMNS = (
    "interval_start_at, interval_end_at, calculated_at, corridor_id, corridor_name,"
    " start_zone_id, start_zone_name, end_zone_id, end_zone_name, zone_toll_rate_usd,"
    " s3_key, ingested_at"
)
I95_COPY = SQL("COPY pricing.trip_pricing_i95 ({}) FROM STDIN").format(SQL(I95_COLUMNS))
I66_COPY = SQL("COPY pricing.trip_pricing_i66 ({}) FROM STDIN").format(SQL(I66_COLUMNS))


@dataclass(frozen=True)
class FeedRows:
    i95: list[tuple[Any, ...]]
    i66: list[tuple[Any, ...]]


class Random:
    def __init__(self, seed: int) -> None:
        self.state = seed & 0xFFFFFFFFFFFFFFFF

    def between(self, low: int, high: int) -> int:
        self.state = (
            self.state * 6364136223846793005 + 1442695040888963407
        ) & 0xFFFFFFFFFFFFFFFF
        return low + (self.state >> 33) % (high - low + 1)


def triangle(minute: int, center: int, width: int) -> int:
    return max(0, 1000 - 1000 * abs(minute - center) // width)


def weekday_level(day: int) -> int:
    return WEEKDAY_PERMILLE[day]


def i95_level(direction: str, local: datetime) -> int:
    minute = local.hour * 60 + local.minute
    factor = weekday_level(local.weekday())
    if direction == "NB":
        if factor:
            return 400 + 3300 * triangle(minute, 450, 100) // 1000 * factor // 1000
        return 350 + 800 * triangle(minute, 660, 200) // 1000
    if factor:
        return 400 + 3000 * triangle(minute, 1020, 110) // 1000 * factor // 1000
    return 350 + 700 * triangle(minute, 780, 200) // 1000


def i66_level(corridor: str, local: datetime) -> int:
    minute = local.hour * 60 + local.minute
    if corridor == "I-66-EB":
        return 600 + 4400 * triangle(minute, 465, 70) // 1000
    return 500 + 3600 * triangle(minute, 1030, 80) // 1000


def trips(count: int) -> Iterator[tuple[int, int]]:
    for start in range(count):
        for end in range(start + 1, count):
            yield start, end


def zone_trips(count: int) -> Iterator[tuple[int, int]]:
    for start in range(count):
        for end in range(start, count):
            yield start, end


def in_minutes(local: datetime, window: tuple[int, int]) -> bool:
    return window[0] <= local.hour * 60 + local.minute < window[1]


def on_day(local: datetime, day: tuple[int, int, int]) -> bool:
    return (local.year, local.month, local.day) == day


def feed_rows(clock: datetime = FIXTURE_CLOCK, seed: int = 20261215) -> FeedRows:
    """Both feeds up to the last poll that ended at least three minutes before the clock."""
    random = Random(seed)
    first = (clock - timedelta(days=HISTORY_DAYS)).replace(
        hour=0, minute=0, second=0, microsecond=0
    )
    last = clock - timedelta(minutes=3)
    today = clock.astimezone(EASTERN).date()
    i95: list[tuple[Any, ...]] = []
    i66: list[tuple[Any, ...]] = []
    drift = {"NB": 0, "SB": 0, "I-66-EB": 0, "I-66-WB": 0}
    poll = first + I95_POLL
    while poll <= last:
        local = poll.astimezone(EASTERN)
        missed = on_day(local, I95_OUTAGE_DAY) and in_minutes(local, I95_OUTAGE_MINUTES)
        missed = missed or (local.date() == today and in_minutes(local, RECENT_I95_GAP))
        for direction, label, status, name in (
            ("NB", "NORTHBOUND_OPEN", "I-95-NB", I95_ZONES),
            ("SB", "SOUTHBOUND_OPEN", "I-95-SB", I95_ZONES[::-1]),
        ):
            drift[direction] = drift[direction] * 860 // 1000 + random.between(-60, 60)
            if missed:
                continue
            minute = local.hour * 60 + local.minute
            is_open = (minute < I95_NORTHBOUND_UNTIL_MINUTE) == (direction == "NB")
            level = i95_level(direction, local) * (1000 + drift[direction]) // 1000
            if (
                direction == "NB"
                and on_day(local, SPIKE_DAY)
                and in_minutes(local, SPIKE_MINUTES)
            ):
                level = level * 22 // 10
            cents = I95_STRETCH_CENTS if direction == "NB" else I95_STRETCH_CENTS[::-1]
            ingested = poll + timedelta(seconds=3 + random.between(0, 6))
            base_zone = 101 if direction == "NB" else 201
            for start, end in trips(len(name)):
                noise = 985 + random.between(0, 30)
                rate = (
                    sum(cents[start:end]) * level // 1000 * noise // 1000
                    if is_open
                    else 0
                )
                i95.append(
                    (
                        poll,
                        poll,
                        poll,
                        95,
                        status,
                        I95_BENCHMARK_OD[direction]
                        if end - start == len(name) - 1
                        else (1100 if direction == "NB" else 1200) + start * 10 + end,
                        f"{name[start]} to {name[end]}",
                        base_zone + start,
                        name[start],
                        base_zone + end,
                        name[end],
                        f"{rate // 100}.{rate % 100:02d}",
                        label if is_open else "CLOSED",
                        f"fixture/i95/{poll:%Y%m%dT%H%M}.csv",
                        ingested,
                    )
                )
        poll += I95_POLL
    poll = first + I66_POLL
    while poll <= last:
        start_at = poll - I66_POLL
        local = start_at.astimezone(EASTERN)
        missed = on_day(local, I66_OUTAGE_DAY) and in_minutes(local, I66_OUTAGE_MINUTES)
        missed = missed or (local.date() == today and in_minutes(local, RECENT_I66_GAP))
        for corridor, window in I66_WINDOWS.items():
            if local.weekday() > 4 or not in_minutes(local, window):
                continue
            drift[corridor] = drift[corridor] * 860 // 1000 + random.between(-60, 60)
            if missed:
                continue
            level = i66_level(corridor, local) * (1000 + drift[corridor]) // 1000
            names = I66_ZONES if corridor == "I-66-EB" else I66_ZONES[::-1]
            cents = (
                I66_STRETCH_CENTS if corridor == "I-66-EB" else I66_STRETCH_CENTS[::-1]
            )
            base_zone = I66_FIRST_ZONE[corridor]
            ingested = poll + timedelta(seconds=4 + random.between(0, 8))
            for start, end in zone_trips(len(names)):
                noise = 985 + random.between(0, 30)
                rate = sum(cents[start : end + 1]) * level // 1000 * noise // 1000
                i66.append(
                    (
                        start_at,
                        poll,
                        poll,
                        66,
                        corridor,
                        base_zone + start * 10,
                        names[start],
                        base_zone + end * 10,
                        names[end],
                        f"{rate // 100}.{rate % 100:02d}",
                        f"fixture/i66/{poll:%Y%m%dT%H%M}.xml",
                        ingested,
                    )
                )
        poll += I66_POLL
    return FeedRows(i95=i95, i66=i66)


def load(connection: Connection[Any], rows: FeedRows) -> None:
    """COPY the rows into pricing.trip_pricing_i95 and trip_pricing_i66."""
    with connection.cursor() as cursor:
        for statement, data in (
            (I95_COPY, rows.i95),
            (I66_COPY, rows.i66),
        ):
            with cursor.copy(statement) as copy:
                for row in data:
                    copy.write_row(row)
        cursor.execute("ANALYZE pricing.trip_pricing_i95, pricing.trip_pricing_i66")
