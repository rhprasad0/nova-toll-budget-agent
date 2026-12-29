"""Build markets.json from the pricing.markets_* views. No AWS code: publishing is separate."""

from __future__ import annotations

import argparse
import json
import sys
from collections import defaultdict
from datetime import UTC, datetime, time
from decimal import Decimal
from pathlib import Path
from typing import TYPE_CHECKING, Any, LiteralString
from zoneinfo import ZoneInfo

from markets.contract import (
    SCHEMA_VERSION,
    SYMBOL_IDS,
    UNIT_LONGEST_TRIP,
    validate,
)

if TYPE_CHECKING:
    from psycopg import Connection

EASTERN = ZoneInfo("America/New_York")
CANDLES_KEPT = {"m30": 240, "h1": 240, "d1": 90}
CANDLE_QUERIES: dict[str, LiteralString] = {
    "m30": "SELECT symbol, bucket_at, open, high, low, close, average_close, usual"
    " FROM pricing.markets_candles_30m ORDER BY symbol, bucket_at",
    "h1": "SELECT symbol, bucket_at, open, high, low, close, average_close, usual"
    " FROM pricing.markets_candles_1h ORDER BY symbol, bucket_at",
    "d1": "SELECT symbol, bucket_at, open, high, low, close, average_close, usual"
    " FROM pricing.markets_candles_1d ORDER BY symbol, bucket_at",
}
MOVERS_SHOWN = 8
PRICED_WITHIN_SECONDS = 30 * 60
SYMBOLS = {
    "i95-nb": ("I95·NB", "I-95 / I-395 Express, northbound", "i95", None),
    "i95-sb": ("I95·SB", "I-95 / I-395 Express, southbound", "i95", None),
    "i66-eb": (
        "I66·EB",
        "I-66 Inside the Beltway, eastbound",
        "i66",
        (time(5, 30), time(9, 30)),
    ),
    "i66-wb": (
        "I66·WB",
        "I-66 Inside the Beltway, westbound",
        "i66",
        (time(15, 0), time(19, 0)),
    ),
}


I95_STARTS = {
    "i95-nb": {
        "1S-1 NB TP": "Garrisonville Rd",
        "1S-2 NB TP": "Courthouse Rd",
        "1S-3 NB TP": "Route 17",
        "2S-1 NB TP": "Dumfries Rd",
        "2N-0 NB TP": "Cardinal Dr",
        "2N-2 NB TP": "Opitz Blvd",
        "": "Prince William Pkwy",
        "3S-1 NB TP": "Gordon Blvd",
        "3S-2 NB TP": "US-1",
        "3N-1 NB TP": "I-95 near Fairfax County Pkwy",
        "3N-4 NB TP": "Franconia-Springfield Pkwy",
        "3N-5 NB TP": "I-95 near Franconia-Springfield Pkwy",
        "3N-6 NB TP": "Old Keene Mill Rd",
        "4-1 NB TP": "I-495",
        "5-1 NB TP": "I-395 near Edsall Rd",
        "5-2 NB TP": "Seminary Rd",
        "5-3 NB TP": "Shirlington Circle",
        "5-4 NB TP": "Pentagon",
    },
    "i95-sb": {
        "1S-1 SB TP": "I-95 near Quantico",
        "2N-0 SB TP": "Dale Blvd",
        "2N-1 SB TP": "Opitz Blvd",
        "3S-1 SB TP": "I-95 near US-1",
        "3N-1 SB TP": "I-95 near Franconia-Springfield Pkwy",
        "3N-2 SB TP": "Fairfax County Pkwy",
        "3N-3 SB TP": "Franconia-Springfield Pkwy",
        "3N-6 SB TP": "I-495",
        "4-1 SB TP": "I-395 near Edsall Rd",
        "5-1 SB TP": "Seminary Rd",
        "5-3 SB TP": "Washington / Pentagon",
    },
}
I95_ENDS = {
    "i95-nb": {
        "1S-1 NB TP": "I-95 near Quantico",
        "2N-0 NB TP": "Opitz Blvd",
        "2N-2 NB": "Gordon Blvd",
        "3N-1 NB TP": "I-95 near Old Keene Mill Rd",
        "3N-2 NB TP": "Fairfax County Pkwy",
        "3N-3 NB TP": "Franconia-Springfield Pkwy",
        "3N-6 NB TP": "I-495",
        "4-1 NB TP": "I-395 near Edsall Rd",
        "5-1 NB TP": "Seminary Rd",
        "5-3 NB TP": "Pentagon",
        "5-4 NB TP": "Washington",
    },
    "i95-sb": {
        "1S-1 SB TP": "Garrisonville Rd",
        "1S-2 SB TP": "Courthouse Rd",
        "1S-3 SB TP": "Route 17",
        "2S-1 SB TP": "Joplin Rd",
        "2N-0 SB TP": "Dumfries Rd",
        "2N-2 SB TP": "Dale Blvd",
        "2N-3 SB TP": "Prince William Pkwy",
        "3S-1 SB TP": "Gordon Blvd",
        "3S-2 SB TP": "US-1",
        "3N-4 NB TP": "Franconia-Springfield Pkwy",
        "3N-5 SB TP": "I-95 near Backlick Rd",
        "3N-6 SB TP": "Old Keene Mill Rd",
        "4-1 SB TP": "I-495",
        "5-1 SB TP": "I-395 near Edsall Rd",
        "5-2 SB TP": "Seminary Rd",
        "5-3 SB TP": "Shirlington Circle",
    },
}


def start_name(symbol: str, zone: str | None) -> str:
    label = (zone or "").strip()
    return I95_STARTS.get(symbol, {}).get(label, label or "Unnamed entry")


def end_name(symbol: str, zone: str) -> str:
    return I95_ENDS.get(symbol, {}).get(zone.strip(), zone)


def number(value: object) -> float | None:
    if value is None:
        return None
    return round(float(Decimal(str(value))), 4)


def required(value: object) -> float:
    result = number(value)
    if result is None:
        raise ValueError("a view returned a null where a price is required")
    return result


def instant(moment: datetime) -> str:
    return moment.astimezone(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")


def tolled_hours(window: tuple[time, time] | None) -> dict[str, str] | None:
    if window is None:
        return None
    return {
        "days": "weekdays",
        "start": window[0].strftime("%H:%M"),
        "end": window[1].strftime("%H:%M"),
    }


def in_window(window: tuple[time, time] | None, local: datetime) -> bool:
    if window is None:
        return True
    return local.weekday() < 5 and window[0] <= local.time() < window[1]


def build_snapshot(
    connection: Connection[Any], now: datetime, *, simulated: bool = False
) -> dict[str, object]:
    """Read the views as of `now` and return a validated snapshot document."""
    if now.tzinfo is None:
        raise ValueError("the clock must be timezone-aware")
    local_now = now.astimezone(EASTERN)
    slot = local_now.hour * 2 + local_now.minute // 30
    with connection.cursor() as cursor:
        cursor.execute(
            "SELECT set_config('pricing.markets_clock', %s, true)", (now.isoformat(),)
        )
        candles: dict[str, dict[str, list[dict[str, object]]]] = {
            symbol: {key: [] for key in CANDLE_QUERIES} for symbol in SYMBOL_IDS
        }
        for key, query in CANDLE_QUERIES.items():
            cursor.execute(query)
            for (
                symbol,
                bucket,
                first,
                high,
                low,
                close,
                average,
                usual,
            ) in cursor.fetchall():
                candles[symbol][key].append(
                    {
                        "time": int(bucket.timestamp()),
                        "open": required(first),
                        "high": required(high),
                        "low": required(low),
                        "close": required(close),
                        "average": number(average),
                        "usual": number(usual),
                    }
                )
        heatmap: dict[str, list[list[float | None]]] = defaultdict(
            lambda: [[None] * 24 for _ in range(7)]
        )
        cursor.execute("SELECT symbol, isodow, hour, mean FROM pricing.markets_heatmap")
        for symbol, isodow, hour, mean in cursor.fetchall():
            heatmap[symbol][isodow - 1][hour] = number(mean)
        cursor.execute(
            "SELECT symbol, usual FROM pricing.markets_usual_slots"
            " WHERE isodow = %s AND slot = %s",
            (local_now.isoweekday(), slot),
        )
        usual_now = {symbol: number(usual) for symbol, usual in cursor.fetchall()}
        cursor.execute(
            "SELECT DISTINCT ON (symbol) symbol, interval_end_at, value"
            " FROM pricing.markets_ticks"
            " WHERE interval_end_at > pricing.markets_clock() - interval '14 days'"
            " ORDER BY symbol, interval_end_at DESC"
        )
        last = {
            symbol: (at, required(value)) for symbol, at, value in cursor.fetchall()
        }
        cursor.execute(
            "SELECT symbol, start_zone_name, end_zone_name, toll_usd"
            " FROM pricing.markets_stretches ORDER BY symbol, position"
        )
        stretches: dict[str, list[dict[str, object]]] = defaultdict(list)
        for symbol, origin, destination, toll in cursor.fetchall():
            stretches[symbol].append(
                {
                    "from": start_name(symbol, origin),
                    "to": end_name(symbol, destination),
                    "price": required(toll),
                }
            )
        cursor.execute(
            "SELECT symbol, start_zone_name, end_zone_name, current_usd, usual_usd"
            " FROM pricing.markets_top_movers"
        )
        quotes = cursor.fetchall()
        cursor.execute(
            "SELECT last_interval_end_at, first_interval_end_at, polls_received_today,"
            " polls_expected_today, median_ingest_delay_seconds FROM pricing.markets_pipeline"
        )
        pipeline = cursor.fetchone()
        if pipeline is None:
            raise RuntimeError("pricing.markets_pipeline returned no row")
        cursor.execute("SELECT set_config('pricing.markets_clock', '', true)")
    symbols: list[dict[str, object]] = []
    priced: set[str] = set()
    for identifier in SYMBOL_IDS:
        code, name, corridor, window = SYMBOLS[identifier]
        seen = last.get(identifier)
        age = (now - seen[0]).total_seconds() if seen else None
        is_priced = (
            seen is not None
            and age is not None
            and age <= PRICED_WITHIN_SECONDS
            and in_window(window, local_now)
        )
        if is_priced:
            priced.add(identifier)
        symbols.append(
            {
                "id": identifier,
                "code": code,
                "name": name,
                "corridor": corridor,
                "priced_now": is_priced,
                "tolled_hours": tolled_hours(window),
                "last": {"time": int(seen[0].timestamp()), "value": seen[1]}
                if seen
                else None,
                "usual_now": usual_now.get(identifier),
                "candles": {
                    key: series[-CANDLES_KEPT[key] :]
                    for key, series in candles[identifier].items()
                },
                "heatmap": heatmap[identifier],
                "stretches": stretches[identifier] if is_priced else [],
            }
        )
    movers: list[dict[str, object]] = [
        {
            "symbol": symbol,
            "from": start_name(symbol, origin),
            "to": end_name(symbol, destination),
            "price": required(price),
            "usual": number(usual),
            "distance_miles": None,
        }
        for symbol, origin, destination, price, usual in quotes
        if symbol in priced
    ]
    movers.sort(
        key=lambda mover: (
            mover["usual"] is None,
            -abs(float(str(mover["price"])) / float(str(mover["usual"])) - 1)
            if mover["usual"]
            else 0.0,
            str(mover["symbol"]),
            str(mover["from"]),
            str(mover["to"]),
        )
    )
    last_poll, first_poll, received, expected, delay = pipeline
    document: dict[str, object] = {
        "schema_version": SCHEMA_VERSION,
        "generated_at": instant(now),
        "simulated": simulated,
        "unit": UNIT_LONGEST_TRIP,
        "symbols": symbols,
        "movers": movers[:MOVERS_SHOWN],
        "pipeline": {
            "last_poll_at": instant(last_poll) if last_poll else None,
            "polls_received_today": received,
            "polls_expected_today": expected,
            "ingest_delay_seconds": round(float(delay), 1)
            if delay is not None
            else None,
            "history_days": (now - first_poll).days if first_poll else 0,
        },
    }
    return validate(document)


def dumps(document: dict[str, object]) -> str:
    return json.dumps(document, ensure_ascii=False, separators=(",", ":")) + "\n"


def write_snapshot(document: dict[str, object], output: Path) -> None:
    text = dumps(validate(document))
    partial = output.with_name(f".{output.name}.partial")
    partial.write_text(text, encoding="utf-8")
    partial.replace(output)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="Write markets.json from the pricing views."
    )
    parser.add_argument("output", type=Path)
    parser.add_argument(
        "--now", help="ISO clock with offset; default is the current time"
    )
    parser.add_argument(
        "--simulated", action="store_true", help="mark the data as simulated"
    )
    arguments = parser.parse_args(argv)
    now = datetime.fromisoformat(arguments.now) if arguments.now else datetime.now(UTC)
    import psycopg

    with psycopg.connect("") as connection:
        document = build_snapshot(connection, now, simulated=arguments.simulated)
    write_snapshot(document, arguments.output)
    print(f"wrote {arguments.output}", file=sys.stderr)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
