"""The committed fixture snapshot: generator, disposable database, views, builder."""

from __future__ import annotations

import argparse
from pathlib import Path
from typing import TYPE_CHECKING, Any

from markets import feed_rows, snapshot

if TYPE_CHECKING:
    from psycopg import Connection

FIXTURE_PATH = (
    Path(__file__).resolve().parents[1] / "tests/fixtures/markets/markets.json"
)


def build_fixture(
    connection: Connection[Any], rows: feed_rows.FeedRows | None = None
) -> dict[str, object]:
    """Load the seeded rows into the connection's empty pricing tables and build from them."""
    with connection.cursor() as cursor:
        cursor.execute(
            "SELECT (SELECT count(*) FROM pricing.trip_pricing_i95)"
            " + (SELECT count(*) FROM pricing.trip_pricing_i66)"
        )
        found = cursor.fetchone()
        if found is None or found[0]:
            raise RuntimeError(
                "the fixture needs empty pricing tables: use a disposable database"
            )
    feed_rows.load(connection, rows or feed_rows.feed_rows())
    return snapshot.build_snapshot(connection, feed_rows.FIXTURE_CLOCK, simulated=True)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="Regenerate the committed markets fixture."
    )
    parser.add_argument(
        "--check", action="store_true", help="fail when the file is stale"
    )
    arguments = parser.parse_args(argv)
    import psycopg

    with psycopg.connect("") as connection:
        try:
            document = build_fixture(connection)
        finally:
            connection.rollback()
    text = snapshot.dumps(document)
    if arguments.check:
        return 0 if FIXTURE_PATH.read_text(encoding="utf-8") == text else 1
    FIXTURE_PATH.parent.mkdir(parents=True, exist_ok=True)
    FIXTURE_PATH.write_text(text, encoding="utf-8")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
