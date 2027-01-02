"""toll-fetcher and road-feed-fetcher Lambdas.

Poll VDOT SmarterRoads feeds and land raw payloads in S3. Each function polls
only the feeds whose token parameter its environment names.

- A feed with no live url is polled from its archive, for the minute before the
  scheduled one. A late or retried poll then still stores the file it was due,
  and a backfill stores the same one. That archive skips some minutes and
  answers HTTP 403 for them forever, so such a poll is skipped, not failed. A
  rejected token answers the same, so a 403 is a skip only while one of the
  minutes just before it is stored.
- One attempt per feed per tick, no retries — WAF etiquette.
- Each feed is fetched, uploaded, and metriced independently: one feed
  failing must never stop the other's PUT.
- The token rides in the URL query string, so a failure is reported by its
  HTTP status or exception type, never by the exception's own text.
- A "backfill" event fetches the polls missing from S3 from VDOT's archive.
"""

import csv
import gzip
import io
import logging
import os
import re
import urllib.error
import urllib.request
from datetime import UTC, datetime, timedelta
from typing import Any, Literal, Protocol, TypedDict, cast
from zoneinfo import ZoneInfo

import boto3

logger = logging.getLogger()
logger.setLevel(logging.INFO)

TIMEOUT_SECONDS = 30
ARCHIVE_DELAY = timedelta(minutes=15)
MAX_SKIPPED_MINUTES = 5
BACKFILL_RESERVE_MILLIS = 70_000
I95_INTERVAL_END_COLUMN = 5
LAST_UPDATED = re.compile(rb'lastUpdated="(\d{4}-\d\d-\d\dT\d\d:\d\d:\d\d)')
_DRILL_ID = re.compile(r"[a-f0-9]{16}\Z")


class FetchError(RuntimeError):
    """A failure whose message is safe to log."""


class ForbiddenError(FetchError):
    """VDOT answered HTTP 403: the file does not exist, or the token is rejected."""


class SkippedError(FetchError):
    """VDOT's archive has no file for this minute, and never will."""


class FeedConfig(TypedDict):
    url: str | None
    archive_url: str
    token_param_env: str
    extension: str
    tick_minutes: int
    max_bytes: int


class SsmClient(Protocol):
    def get_parameter(self, *, Name: str, WithDecryption: bool) -> dict[str, Any]: ...


class S3Client(Protocol):
    def put_object(
        self,
        *,
        Bucket: str,
        Key: str,
        Body: bytes,
        ServerSideEncryption: str,
        SSEKMSKeyId: str,
    ) -> object: ...

    def list_objects_v2(
        self, *, Bucket: str, Prefix: str, ContinuationToken: str = ...
    ) -> dict[str, Any]: ...


class LambdaContext(Protocol):
    def get_remaining_time_in_millis(self) -> int: ...


class CloudWatchClient(Protocol):
    def put_metric_data(
        self, *, Namespace: str, MetricData: list[dict[str, Any]]
    ) -> object: ...


FEED_MARKERS = {"i95": b"ZONETOLLRATE", "i66": b"<opt "}
FEEDS: dict[str, FeedConfig] = {
    "i95": {
        "url": (
            "https://data.511-atis-ttrip-prod.iteriscloud.com/smarterRoads/"
            "tollRoad/I95/current/tollingTripPricing_I95.csv"
        ),
        "archive_url": (
            "https://data.511-atis-ttrip-prod.iteriscloud.com/smarterRoads/"
            "tollRoad/I95/archive/{0:%Y/%m/%d/%H/%M}/"
            "tollingTripPricing_I95_{0:%Y%m%d_%H%M}.csv"
        ),
        "token_param_env": "I95_TOKEN_PARAM",
        "extension": "csv",
        "tick_minutes": 5,
        "max_bytes": 5 * 1024 * 1024,
    },
    "i66": {
        "url": (
            "https://data.511-atis-ttrip-prod.iteriscloud.com/smarterRoads/"
            "tollRoad/I66/current/tollingTripPricing-I66.xml"
        ),
        "archive_url": (
            "https://data.511-atis-ttrip-prod.iteriscloud.com/smarterRoads/"
            "tollRoad/I66/archive/{0:%Y/%m/%d/%H/%M}/"
            "tollingTripPricing-I66_{0:%Y%m%d_%H%M}.xml"
        ),
        "token_param_env": "I66_TOKEN_PARAM",
        "extension": "xml",
        "tick_minutes": 6,
        "max_bytes": 5 * 1024 * 1024,
    },
    "travel-times": {
        "url": None,
        "archive_url": (
            "https://data.511-atis-ttrip-prod.iteriscloud.com/smarterRoads/"
            "travelTime/travelTimeTMDD/archive/{0:%Y/%m/%d/%H}/"
            "travelTime_tmdd_{0:%Y%m%d_%H%M}.xml"
        ),
        "token_param_env": "TRAVEL_TIMES_TOKEN_PARAM",
        "extension": "xml.gz",
        "tick_minutes": 1,
        "max_bytes": 10 * 1024 * 1024,
    },
}

TOLL_FEEDS = ("i95", "i66")

# Lazy singletons: created on first use, not at import time, so tests can
# stub them without a real AWS region/credentials configured.
_clients: dict[str, object] = {}
_tokens: dict[str, str] = {}


def _client(name: Literal["ssm", "s3", "cloudwatch"]) -> object:
    if name not in _clients:
        _clients[name] = cast(
            object,
            boto3.client(name),  # pyright: ignore[reportUnknownMemberType]
        )
    return _clients[name]


def _load_token(feed: str) -> str:
    """Cache each feed's successful SSM lookup independently."""
    if feed not in _tokens:
        ssm = cast(SsmClient, _client("ssm"))
        _tokens[feed] = cast(
            str,
            ssm.get_parameter(
                Name=os.environ[FEEDS[feed]["token_param_env"]], WithDecryption=True
            )["Parameter"]["Value"],
        )
    return _tokens[feed]


def _reason(exc: Exception) -> str:
    if isinstance(exc, FetchError):
        return str(exc)
    if isinstance(exc, urllib.error.HTTPError):
        return f"HTTP {exc.code}"
    if isinstance(exc, urllib.error.URLError) and isinstance(exc.reason, Exception):
        return type(exc.reason).__name__
    return type(exc).__name__


def _s3_key(
    feed: str,
    now: datetime,
    extension: str,
    tick_minutes: int,
    drill_id: str | None = None,
) -> str:
    """Build the tick-rounded raw key, with an optional unique drill suffix.

    tick_minutes is the feed's own cadence, so I-66's buckets are 6 minutes
    wide (…0000Z, 0006Z, 0012Z) and I-95's are 5.
    """
    tick_minute = (now.minute // tick_minutes) * tick_minutes
    tick = now.replace(minute=tick_minute, second=0, microsecond=0)
    date = tick.strftime("%Y-%m-%d")
    stamp = tick.strftime("%H%M") + "Z"
    suffix = f"-{drill_id}" if drill_id else ""
    return f"raw/feed={feed}/date={date}/{stamp}{suffix}.{extension}"


def _fetch_feed(feed: str, url: str, token: str) -> bytes:
    """Single-attempt GET, 30s timeout, response capped at the feed's max_bytes.

    urllib exceptions can echo the request URL and its token, so only the
    status or type leaves here.
    """
    full_url = f"{url}?token={token}"
    max_bytes = FEEDS[feed]["max_bytes"]
    try:
        with urllib.request.urlopen(full_url, timeout=TIMEOUT_SECONDS) as resp:
            body = resp.read(max_bytes + 1)
    except (urllib.error.URLError, OSError, ValueError) as exc:
        forbidden = isinstance(exc, urllib.error.HTTPError) and exc.code == 403
        error = ForbiddenError if forbidden else FetchError
        raise error(f"{feed} fetch failed: {_reason(exc)}") from None
    if len(body) > max_bytes:
        raise FetchError(f"{feed} fetch failed: response exceeded {max_bytes} byte cap")
    return body


def _put_raw(key: str, body: bytes) -> None:
    if key.endswith(".gz"):
        body = gzip.compress(body, mtime=0)
    cast(S3Client, _client("s3")).put_object(
        Bucket=os.environ["RAW_BUCKET"],
        Key=key,
        Body=body,
        ServerSideEncryption="aws:kms",
        SSEKMSKeyId=os.environ["RAW_KMS_KEY_ARN"],
    )


def _poll_feed(
    feed: str,
    cfg: FeedConfig,
    token: str,
    now: datetime,
    drill_id: str | None = None,
) -> str:
    if cfg["url"] is None:
        now = now.replace(second=0, microsecond=0) - timedelta(minutes=1)
        body = _fetch_archived_snapshot(feed, now, token)
    else:
        body = _fetch_feed(feed, cfg["url"], token)
    if feed in FEED_MARKERS and FEED_MARKERS[feed] not in body:
        raise FetchError(f"{feed} fetch failed: the reply is not the feed")
    key = _s3_key(feed, now, cfg["extension"], cfg["tick_minutes"], drill_id)
    _put_raw(key, body)
    cast(CloudWatchClient, _client("cloudwatch")).put_metric_data(
        Namespace="NovaToll",
        MetricData=[
            {
                "MetricName": "PollSuccess",
                "Dimensions": [{"Name": "feed", "Value": feed}],
                "Value": 1,
                "Unit": "Count",
            }
        ],
    )
    logger.info("poll succeeded feed=%s key=%s", feed, key)
    return key


def _stored_keys(prefix: str) -> list[str]:
    s3 = cast(S3Client, _client("s3"))
    page = s3.list_objects_v2(Bucket=os.environ["RAW_BUCKET"], Prefix=prefix)
    keys = [stored["Key"] for stored in page.get("Contents", [])]
    while page.get("IsTruncated"):
        page = s3.list_objects_v2(
            Bucket=os.environ["RAW_BUCKET"],
            Prefix=prefix,
            ContinuationToken=page["NextContinuationToken"],
        )
        keys += [stored["Key"] for stored in page.get("Contents", [])]
    return keys


def _missing_ticks(
    feed: str, start: datetime, end: datetime
) -> list[tuple[datetime, str]]:
    cfg = FEEDS[feed]
    step = timedelta(minutes=cfg["tick_minutes"])
    midnight = start.replace(hour=0, minute=0, second=0, microsecond=0)
    tick = midnight + -(-(start - midnight) // step) * step
    expected: list[tuple[datetime, str]] = []
    while tick <= end:
        key = _s3_key(feed, tick, cfg["extension"], cfg["tick_minutes"])
        expected.append((tick, key))
        tick += step
    present = {
        key
        for day in sorted({key.rpartition("/")[0] for _, key in expected})
        for key in _stored_keys(f"{day}/")
    }
    return [(tick, key) for tick, key in expected if key not in present]


def _holds_interval(feed: str, body: bytes, interval_end: datetime) -> bool:
    text = body.decode("utf-8", "replace")
    if feed == "i66":
        return f'IntervalEndDateTime="{interval_end:%Y-%m-%dT%H:%M:%SZ}"' in text
    local = interval_end.astimezone(ZoneInfo("America/New_York"))
    return not local.fold and f"{local:%d/%m/%y %H:%M:%S}" in {
        row[I95_INTERVAL_END_COLUMN].strip()
        for row in csv.reader(io.StringIO(text))
        if len(row) > I95_INTERVAL_END_COLUMN
    }


def _fetch_archived_snapshot(feed: str, tick: datetime, token: str) -> bytes:
    """The archived file VDOT published in the minute of `tick`.

    The archive is named in UTC and has a file for most minutes. Its contents
    were last updated up to a minute either side of that name.
    """
    try:
        body = _fetch_feed(feed, FEEDS[feed]["archive_url"].format(tick), token)
    except ForbiddenError:
        minute = timedelta(minutes=1)
        before = _missing_ticks(
            feed, tick - MAX_SKIPPED_MINUTES * minute, tick - minute
        )
        if len(before) == MAX_SKIPPED_MINUTES:
            raise
        raise SkippedError(
            f"{feed} archive has no file for {tick:%Y-%m-%dT%H:%MZ}"
        ) from None
    updated = LAST_UPDATED.search(body)
    if updated is None or abs(
        datetime.fromisoformat(f"{updated[1].decode()}+00:00") - tick
    ) >= timedelta(minutes=1):
        raise FetchError(
            f"{feed} archive file was not updated at {tick:%Y-%m-%dT%H:%MZ}"
        )
    return body


def _fetch_archived_interval(feed: str, tick: datetime, token: str) -> bytes:
    """The archived file that holds the toll interval the poll at `tick` captures.

    The archive is named in Eastern time. I-95 has a file every 10 minutes,
    named for the interval's end. I-66 has one every 3 minutes from :01 that
    holds the current interval and the one before. VDOT can publish a new interval
    minutes late, so the two files named just after `tick` are sure to hold it.
    """
    interval_end = tick
    offsets = [1, 4]
    if feed == "i95":
        interval_end = tick.replace(minute=tick.minute // 10 * 10)
        offsets = [0]
    failure = FetchError(
        f"{feed} archive file does not hold the {interval_end:%Y-%m-%dT%H:%MZ} interval"
    )
    for offset in offsets:
        named = (interval_end + timedelta(minutes=offset)).astimezone(
            ZoneInfo("America/New_York")
        )
        url = FEEDS[feed]["archive_url"].format(named)
        try:
            body = _fetch_feed(feed, url, token)
        except FetchError as exc:
            failure = exc
            continue
        if _holds_interval(feed, body, interval_end):
            return body
    raise failure


def _backfill(
    request: object, feeds: list[str], now: datetime, context: LambdaContext
) -> dict[str, Any]:
    """Fill the polls missing from S3 between start and end from VDOT's archive.

    Returns the keys filled, the keys the archive could not fill with the
    reason, the keys of minutes the archive skipped, and the keys still pending
    because time ran out or it was a dry run.
    """
    try:
        window = cast(dict[str, Any], request)
        start = datetime.fromisoformat(window["start"])
        end = datetime.fromisoformat(window.get("end", now.isoformat()))
        if start.tzinfo is None or end.tzinfo is None:
            raise ValueError
        dry_run = window.get("dry_run") is True
    except (AttributeError, KeyError, TypeError, ValueError):
        raise RuntimeError(
            "backfill needs a start, and optionally an end, as ISO times with a timezone"
        ) from None
    end = min(end, now - ARCHIVE_DELAY).astimezone(UTC)
    filled: list[str] = []
    unfilled: dict[str, str] = {}
    skipped: list[str] = []
    pending: list[str] = []
    for feed in feeds:
        fetch_archived = (
            _fetch_archived_interval if feed in TOLL_FEEDS else _fetch_archived_snapshot
        )
        for tick, key in _missing_ticks(feed, start.astimezone(UTC), end):
            if (
                dry_run
                or context.get_remaining_time_in_millis() < BACKFILL_RESERVE_MILLIS
            ):
                pending.append(key)
                continue
            try:
                _put_raw(key, fetch_archived(feed, tick, _load_token(feed)))
            except SkippedError as exc:
                skipped.append(key)
                logger.info("backfill skipped key=%s: %s", key, exc)
            except Exception as exc:
                unfilled[key] = _reason(exc)
                logger.error("backfill failed key=%s: %s", key, unfilled[key])
            else:
                filled.append(key)
                logger.info("backfill succeeded key=%s", key)
    return {
        "filled": filled,
        "unfilled": unfilled,
        "skipped": skipped,
        "pending": pending,
    }


def handler(event: dict[str, Any] | None, context: object) -> dict[str, Any]:
    """Poll the feeds named in event["feeds"], or every configured feed if unspecified.

    The feeds publish on different cadences, so each has its own EventBridge
    rule that names the feed in the target input. An empty event still means
    "all of this function's feeds" -- that's what a manual invoke and
    scripts/smoke.sh --fire send.
    """
    now = datetime.now(UTC)
    configured = [
        feed for feed in FEEDS if FEEDS[feed]["token_param_env"] in os.environ
    ]
    requested_value = (event or {}).get("feeds")
    if requested_value is None:
        requested = configured
    elif not isinstance(requested_value, list):
        raise RuntimeError("feeds must be a list of strings")
    else:
        requested_objects = cast(list[object], requested_value)
        if not all(isinstance(feed, str) for feed in requested_objects):
            raise RuntimeError("feeds must be a list of strings")
        requested = cast(list[str], requested_objects)
    unknown = [feed for feed in requested if feed not in configured]
    if unknown:
        raise RuntimeError(f"unknown feed(s) requested: {', '.join(unknown)}")
    if "backfill" in (event or {}):
        return _backfill(
            (event or {})["backfill"], requested, now, cast(LambdaContext, context)
        )
    drill_id = (event or {}).get("drill_id")
    if drill_id is not None and (
        not isinstance(drill_id, str) or not _DRILL_ID.fullmatch(drill_id)
    ):
        raise RuntimeError("drill_id must be 16 lowercase hexadecimal characters")

    try:
        due = datetime.fromisoformat((event or {}).get("time", now.isoformat()))
        if due.tzinfo is None:
            raise ValueError
    except (TypeError, ValueError):
        raise RuntimeError("time must be an ISO time with a timezone") from None

    failed_feeds: list[str] = []
    keys: list[str] = []
    for feed in requested:
        cfg = FEEDS[feed]
        try:
            token = _load_token(feed)
            keys.append(_poll_feed(feed, cfg, token, due.astimezone(UTC), drill_id))
        except SkippedError as exc:
            logger.info("feed=%s poll skipped: %s", feed, exc)
        except Exception as exc:
            # Messages and tracebacks can contain a token, including before lookup succeeds.
            logger.error("feed=%s poll failed: %s", feed, _reason(exc))
            failed_feeds.append(feed)
    if failed_feeds:
        # Surfaces as a Lambda Errors metric
        # without ever touching the other feed's attempt above.
        raise RuntimeError(f"poll failed for feed(s): {', '.join(failed_feeds)}")
    return {"keys": keys}


# Explicit exports for the offline handler contract tests.
__all__ = ("_clients", "_fetch_feed", "_s3_key")
