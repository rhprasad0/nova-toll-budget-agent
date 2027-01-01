import re
import sys
from collections.abc import Callable
from datetime import UTC, date, datetime
from functools import partial
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qs, urlsplit

import psycopg

from dashboard import render, report

Response = tuple[int, str, str]
MONTH = re.compile(r"/automations/(\d{4})-(0[1-9]|1[0-2])")


def respond(
    connect: Callable[[], psycopg.Connection], path: str, query: str, now: datetime
) -> Response:
    if path == "/healthz":
        return 200, "ok\n", "text/plain"
    latest = now.astimezone(UTC).date().replace(day=1)
    page: Callable[[psycopg.Connection], str]
    if path == "/spending":
        range_key = parse_qs(query).get("range", ["30d"])[0]
        if range_key not in report.RANGES:
            return 400, "range must be 30d or all\n", "text/plain"
        page = partial(_overview, range_key=range_key, now=now)
    elif (match := MONTH.fullmatch(path)) or path in ("/", "/automations"):
        first = date(int(match[1]), int(match[2]), 1) if match else latest
        if not report.SINCE <= first <= latest:
            return 404, "no such month\n", "text/plain"
        page = partial(_month, first=first, now=now)
    elif path == "/documents":
        page = _documents
    elif (key := path.removeprefix("/automations/")) in report.LANES and key != "other":
        page = partial(_lane, key=key, now=now)
    else:
        return 404, "not found\n", "text/plain"
    try:
        with connect() as connection:
            connection.read_only = True
            body = page(connection)
    except psycopg.Error as error:
        print(f"database error: {error}", file=sys.stderr)
        return (
            503,
            "The dashboard database is unavailable or not set up; "
            "run python -m dashboard.migrate.\n",
            "text/plain",
        )
    return 200, body, "text/html"


def _overview(connection: psycopg.Connection, range_key: str, now: datetime) -> str:
    return render.render(report.build(connection, range_key, now))


def _month(connection: psycopg.Connection, first: date, now: datetime) -> str:
    return render.render_month(
        report.month(connection, first),
        report.build(connection, "30d", now).results,
        report.SINCE,
        now.astimezone(UTC).date(),
    )


def _documents(connection: psycopg.Connection) -> str:
    return render.render_documents(report.document_log(connection))


def _lane(connection: psycopg.Connection, key: str, now: datetime) -> str:
    return render.render_lane(report.lane_page(connection, key, now))


def make_server(
    database_url: str,
    host: str,
    port: int,
    *,
    now: Callable[[], datetime] = lambda: datetime.now(UTC),
) -> ThreadingHTTPServer:
    class Handler(BaseHTTPRequestHandler):
        def do_GET(self) -> None:
            parts = urlsplit(self.path)
            status, body, content_type = respond(
                lambda: psycopg.connect(database_url, connect_timeout=5),
                parts.path,
                parts.query,
                now(),
            )
            payload = body.encode()
            self.send_response(status)
            self.send_header("Content-Type", f"{content_type}; charset=utf-8")
            self.send_header("Content-Length", str(len(payload)))
            self.end_headers()
            self.wfile.write(payload)

        def log_message(self, format: str, *args: object) -> None:
            print(f"{self.address_string()} {format % args}", file=sys.stderr)

    return ThreadingHTTPServer((host, port), Handler)
