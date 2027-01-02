import gzip
import io
import logging
import traceback
import urllib.error
from datetime import UTC, datetime, timedelta
from email.message import Message
from unittest.mock import MagicMock

import handler
import pytest

TOKEN_I95 = "super-secret-i95-token"
TOKEN_I66 = "super-secret-i66-token"


@pytest.fixture(autouse=True)
def reset_module_state(monkeypatch: pytest.MonkeyPatch) -> None:
    """handler.py caches clients/tokens as module globals; isolate tests."""
    monkeypatch.setattr(handler, "_clients", {})
    monkeypatch.setattr(handler, "_tokens", {})
    monkeypatch.setenv("I95_TOKEN_PARAM", "/nova-toll/i95-token")
    monkeypatch.setenv("I66_TOKEN_PARAM", "/nova-toll/i66-token")
    monkeypatch.setenv("RAW_BUCKET", "nova-toll-raw-test")
    monkeypatch.setenv("RAW_KMS_KEY_ARN", "arn:aws:kms:us-east-1:123456789012:key/raw")


@pytest.fixture
def stub_aws(monkeypatch: pytest.MonkeyPatch) -> dict[str, MagicMock]:
    ssm = MagicMock()

    def _callback_1(Name: str, WithDecryption: object) -> object:
        return {
            "/nova-toll/i95-token": {"Parameter": {"Value": TOKEN_I95}},
            "/nova-toll/i66-token": {"Parameter": {"Value": TOKEN_I66}},
        }[Name]

    ssm.get_parameter.side_effect = _callback_1
    s3 = MagicMock()
    cloudwatch = MagicMock()
    handler._clients.update(ssm=ssm, s3=s3, cloudwatch=cloudwatch)
    return {"ssm": ssm, "s3": s3, "cloudwatch": cloudwatch}


def test_s3_key_matches_spec_examples() -> None:
    now = datetime(2026, 7, 21, 14, 40, 3, tzinfo=UTC)
    assert (
        handler._s3_key("i95", now, "csv", 10)
        == "raw/feed=i95/date=2026-07-21/1440Z.csv"
    )
    assert (
        handler._s3_key("i66", now, "xml", 6)
        == "raw/feed=i66/date=2026-07-21/1436Z.xml"
    )


def test_s3_key_rounds_down_to_schedule_tick() -> None:
    now = datetime(2026, 7, 21, 14, 47, 59, tzinfo=UTC)
    assert (
        handler._s3_key("i95", now, "csv", 10)
        == "raw/feed=i95/date=2026-07-21/1440Z.csv"
    )
    assert (
        handler._s3_key("i66", now, "xml", 6)
        == "raw/feed=i66/date=2026-07-21/1442Z.xml"
    )


def test_s3_key_buckets_never_collide_within_a_feeds_own_tick() -> None:
    """Two polls of one feed inside one tick would overwrite each other, so the
    key's bucket width has to match the rule that drives it."""
    for feed, cfg in handler.FEEDS.items():
        extension, tick = cfg["extension"], cfg["tick_minutes"]
        base = datetime(2026, 7, 21, 14, 0, tzinfo=UTC)
        keys = {
            handler._s3_key(feed, base.replace(minute=m), extension, tick)
            for m in range(60)
        }
        assert len(keys) == 60 // tick


@pytest.mark.parametrize(
    ("error", "reason"),
    [
        (
            urllib.error.HTTPError(
                f"https://example.com/?token={TOKEN_I95}",
                503,
                TOKEN_I95,
                Message(),
                None,
            ),
            "HTTP 503",
        ),
        (urllib.error.URLError(TimeoutError(TOKEN_I95)), "TimeoutError"),
        (urllib.error.URLError(f"refused for {TOKEN_I95}"), "URLError"),
        (ConnectionResetError(TOKEN_I95), "ConnectionResetError"),
    ],
)
def test_a_failed_poll_logs_why_without_the_token(
    monkeypatch: pytest.MonkeyPatch,
    stub_aws: dict[str, MagicMock],
    caplog: pytest.LogCaptureFixture,
    error: Exception,
    reason: str,
) -> None:
    monkeypatch.setattr(handler.urllib.request, "urlopen", MagicMock(side_effect=error))

    with pytest.raises(RuntimeError, match="i95"):
        handler.handler({"feeds": ["i95"]}, None)

    assert caplog.messages == [f"feed=i95 poll failed: i95 fetch failed: {reason}"]
    stub_aws["s3"].put_object.assert_not_called()


@pytest.mark.parametrize("feed", handler.FEEDS)
def test_fetch_feed_enforces_the_feeds_byte_cap(
    monkeypatch: pytest.MonkeyPatch, feed: str
) -> None:
    oversized = io.BytesIO(b"x" * (handler.FEEDS[feed]["max_bytes"] + 1))

    def _callback_2(url: str, timeout: object = None) -> object:
        return oversized

    monkeypatch.setattr(handler.urllib.request, "urlopen", _callback_2)

    with pytest.raises(RuntimeError, match="byte cap"):
        handler._fetch_feed(feed, "https://example.com/feed", TOKEN_I95)


def test_one_feed_failing_does_not_block_the_other(
    monkeypatch: pytest.MonkeyPatch,
    stub_aws: dict[str, MagicMock],
    caplog: pytest.LogCaptureFixture,
) -> None:
    caplog.set_level(logging.INFO)

    def fake_urlopen(url: str, timeout: float | None = None) -> io.BytesIO:
        if "I95" in url:
            raise urllib.error.URLError(f"connection refused for {url}")
        return io.BytesIO(b'<opt ZoneTollRate="1.00" />')

    monkeypatch.setattr(handler.urllib.request, "urlopen", fake_urlopen)

    with pytest.raises(RuntimeError, match="i95"):
        handler.handler({}, None)

    assert not any(record.exc_info for record in caplog.records)

    # i66 still made it through despite i95 failing.
    stub_aws["s3"].put_object.assert_called_once()
    put_kwargs = stub_aws["s3"].put_object.call_args.kwargs
    assert put_kwargs["Key"] == handler._s3_key("i66", datetime.now(UTC), "xml", 6)
    assert put_kwargs["ServerSideEncryption"] == "aws:kms"
    assert put_kwargs["SSEKMSKeyId"].endswith("/raw")
    stub_aws["cloudwatch"].put_metric_data.assert_called_once()
    metric_call = stub_aws["cloudwatch"].put_metric_data.call_args.kwargs
    assert metric_call["MetricData"][0]["Dimensions"] == [
        {"Name": "feed", "Value": "i66"}
    ]


@pytest.mark.parametrize(
    "body",
    [b"", b"<html>Down for maintenance</html>", b"<select><option>x</option></select>"],
)
def test_a_reply_that_is_not_the_feed_is_a_failed_poll_and_is_not_stored(
    monkeypatch: pytest.MonkeyPatch, stub_aws: dict[str, MagicMock], body: bytes
) -> None:
    def fake_urlopen(url: str, timeout: float | None = None) -> io.BytesIO:
        return io.BytesIO(body)

    monkeypatch.setattr(handler.urllib.request, "urlopen", fake_urlopen)

    with pytest.raises(RuntimeError, match="i95, i66"):
        handler.handler({}, None)

    stub_aws["s3"].put_object.assert_not_called()


def test_event_selects_which_feeds_to_poll(
    monkeypatch: pytest.MonkeyPatch, stub_aws: dict[str, MagicMock]
) -> None:
    """The two feeds ride separate EventBridge rules, each naming its feed."""

    def selected_token(Name: str, WithDecryption: object) -> object:
        if Name != "/nova-toll/i66-token":
            raise RuntimeError("unselected feed token unavailable")
        return {"Parameter": {"Value": TOKEN_I66}}

    stub_aws["ssm"].get_parameter.side_effect = selected_token

    def _callback_3(url: str, timeout: object = None) -> object:
        return io.BytesIO(b'<opt ZoneTollRate="1.00" />')

    monkeypatch.setattr(
        handler.urllib.request,
        "urlopen",
        _callback_3,
    )

    result = handler.handler({"feeds": ["i66"], "drill_id": "0123456789abcdef"}, None)

    stub_aws["ssm"].get_parameter.assert_called_once_with(
        WithDecryption=True, Name="/nova-toll/i66-token"
    )
    stub_aws["s3"].put_object.assert_called_once()
    key = stub_aws["s3"].put_object.call_args.kwargs["Key"]
    assert key.endswith("-0123456789abcdef.xml")
    assert result == {"keys": [key]}


def test_failed_token_lookup_is_isolated_and_retried_while_successes_are_cached(
    monkeypatch: pytest.MonkeyPatch,
    stub_aws: dict[str, MagicMock],
    caplog: pytest.LogCaptureFixture,
) -> None:
    stub_aws["ssm"].get_parameter.side_effect = [
        RuntimeError(TOKEN_I95),
        {"Parameter": {"Value": TOKEN_I66}},
        {"Parameter": {"Value": TOKEN_I95}},
    ]
    fetch = MagicMock(
        side_effect=[
            io.BytesIO(b'ZONETOLLRATE <opt ZoneTollRate="1.00" />') for _ in range(5)
        ]
    )
    monkeypatch.setattr(handler.urllib.request, "urlopen", fetch)

    with pytest.raises(RuntimeError, match=r"poll failed for feed\(s\): i95"):
        handler.handler({}, None)

    stub_aws["s3"].put_object.assert_called_once()
    assert "/feed=i66/" in stub_aws["s3"].put_object.call_args.kwargs["Key"]
    assert TOKEN_I95 not in caplog.text
    for _ in range(2):
        assert len(handler.handler({}, None)["keys"]) == 2
    assert [
        call.kwargs["Name"] for call in stub_aws["ssm"].get_parameter.call_args_list
    ] == ["/nova-toll/i95-token", "/nova-toll/i66-token", "/nova-toll/i95-token"]
    assert fetch.call_count == 5
    assert stub_aws["s3"].put_object.call_count == 5
    assert stub_aws["cloudwatch"].put_metric_data.call_count == 5


def test_empty_event_still_polls_every_feed(
    monkeypatch: pytest.MonkeyPatch, stub_aws: dict[str, MagicMock]
) -> None:
    """A manual invoke and scripts/smoke.sh --fire both send {}."""

    def _callback_4(url: str, timeout: object = None) -> object:
        return io.BytesIO(
            b"ZONETOLLRATE" if "I95" in url else b'<opt ZoneTollRate="1.00" />'
        )

    monkeypatch.setattr(
        handler.urllib.request,
        "urlopen",
        _callback_4,
    )

    handler.handler({}, None)

    keys = [c.kwargs["Key"] for c in stub_aws["s3"].put_object.call_args_list]
    assert {"i95", "i66"} == {k.split("feed=")[1].split("/")[0] for k in keys}


def test_unknown_feed_is_rejected(stub_aws: dict[str, MagicMock]) -> None:
    with pytest.raises(RuntimeError, match="unknown feed"):
        handler.handler({"feeds": ["i495"]}, None)
    stub_aws["ssm"].get_parameter.assert_not_called()


@pytest.mark.parametrize("drill_id", ["", "ABCDEF0123456789", "../not-a-key"])
def test_drill_id_is_strictly_validated(
    stub_aws: dict[str, MagicMock], drill_id: str
) -> None:
    with pytest.raises(RuntimeError, match="drill_id"):
        handler.handler({"feeds": ["i66"], "drill_id": drill_id}, None)
    stub_aws["ssm"].get_parameter.assert_not_called()


@pytest.mark.parametrize("feeds", ["i95", [1]])
def test_feed_selection_must_be_a_string_list(
    stub_aws: dict[str, MagicMock], feeds: str | list[int]
) -> None:
    with pytest.raises(RuntimeError, match="list of strings"):
        handler.handler({"feeds": feeds}, None)
    stub_aws["ssm"].get_parameter.assert_not_called()


@pytest.mark.parametrize("failure_stage", ["fetch", "ssm", "s3", "cloudwatch"])
def test_token_never_appears_in_logs_or_exception(
    monkeypatch: pytest.MonkeyPatch,
    stub_aws: dict[str, MagicMock],
    caplog: pytest.LogCaptureFixture,
    failure_stage: str,
) -> None:
    caplog.set_level(logging.INFO)

    def fake_urlopen(url: str, timeout: float | None = None) -> io.BytesIO:
        if failure_stage == "fetch":
            raise urllib.error.URLError(f"connection refused for {url}")
        return io.BytesIO(b"feed")

    monkeypatch.setattr(handler.urllib.request, "urlopen", fake_urlopen)
    failures = {
        "ssm": stub_aws["ssm"].get_parameter,
        "s3": stub_aws["s3"].put_object,
        "cloudwatch": stub_aws["cloudwatch"].put_metric_data,
    }
    if failure_stage in failures:
        failures[failure_stage].side_effect = RuntimeError(
            f"unsanitized failure: {TOKEN_I95} {TOKEN_I66}"
        )

    with pytest.raises(RuntimeError) as exc_info:
        handler.handler({}, None)

    assert TOKEN_I95 not in caplog.text
    assert TOKEN_I66 not in caplog.text
    assert TOKEN_I95 not in str(exc_info.value)
    assert TOKEN_I66 not in str(exc_info.value)
    rendered = "".join(traceback.format_exception(exc_info.value))
    assert TOKEN_I95 not in rendered
    assert TOKEN_I66 not in rendered
    assert not any(record.exc_info for record in caplog.records)


ARCHIVE = "https://data.511-atis-ttrip-prod.iteriscloud.com/smarterRoads/tollRoad"
I95_HEADER = (
    "ZONETOLLRATE,ODPAIRNAME,ODPAIRID,STARTZONENAME,STARTZONEID,INTERVALENDDATETI,"
    "CURRENTDATETIME,ENDZONENAME,ENDZONEID,CORRIDORN,CORRIDORID,CALULCATEDDATETIM,"
    "LINKSTATUS"
)


def i95_file(interval_end: str, calculated: str) -> bytes:
    return (
        f"\n{I95_HEADER}\n-----,-----\n 11.40,WESTPARK,1000,NB 495,495008,"
        f"{interval_end},{interval_end},I-495 N,495009,495,1,{calculated},OPEN\n"
    ).encode()


def i66_file(*interval_ends: str) -> bytes:
    return "".join(
        f'<opt IntervalEndDateTime="{end}" ZoneTollRate="1.0" />'
        for end in interval_ends
    ).encode()


class Vdot:
    """VDOT's archive: the files it holds by path, and 403 for anything else."""

    def __init__(self, files: dict[str, bytes]) -> None:
        self.files = files
        self.requests: list[str] = []

    def __call__(self, url: str, timeout: float | None = None) -> io.BytesIO:
        path, token = url.removeprefix(ARCHIVE).split("?token=")
        assert token == (TOKEN_I95 if path.startswith("/I95/") else TOKEN_I66)
        self.requests.append(path)
        if path not in self.files:
            raise urllib.error.HTTPError(url, 403, "Forbidden", Message(), None)
        return io.BytesIO(self.files[path])


class Bucket:
    """The raw bucket: what is stored, by key."""

    def __init__(self, keys: set[str]) -> None:
        self.objects = dict.fromkeys(keys, b"live")

    def list_objects_v2(
        self, *, Bucket: str, Prefix: str, ContinuationToken: str = ""
    ) -> dict[str, object]:
        keys = sorted(key for key in self.objects if key.startswith(Prefix))
        first = int(ContinuationToken or 0)
        page: dict[str, object] = {
            "Contents": [{"Key": key} for key in keys[first : first + 1000]],
            "IsTruncated": len(keys) > first + 1000,
        }
        if page["IsTruncated"]:
            page["NextContinuationToken"] = str(first + 1000)
        return page

    def put_object(self, *, Key: str, Body: bytes, **_: object) -> None:
        assert Key not in self.objects
        self.objects[Key] = Body


def scheduled_keys(feed: str, start: datetime, end: datetime) -> set[str]:
    cfg = handler.FEEDS[feed]
    step = timedelta(minutes=cfg["tick_minutes"])
    ticks = (start + step * n for n in range((end - start) // step + 1))
    return {
        handler._s3_key(feed, tick, cfg["extension"], cfg["tick_minutes"])
        for tick in ticks
    }


@pytest.fixture
def outage(monkeypatch: pytest.MonkeyPatch) -> tuple[Bucket, Vdot]:
    """Dec 17, 04:54-05:06Z lost: midnight in Virginia falls inside it."""
    start, end = (datetime(2026, 12, 17, hour, tzinfo=UTC) for hour in (4, 6))
    bucket = Bucket(
        scheduled_keys("i95", start, end) | scheduled_keys("i66", start, end)
    )
    for lost in ("i95", "0455Z.csv"), ("i95", "0500Z.csv"), ("i95", "0505Z.csv"):
        del bucket.objects[f"raw/feed={lost[0]}/date=2026-12-17/{lost[1]}"]
    for lost in ("i66", "0454Z.xml"), ("i66", "0500Z.xml"), ("i66", "0506Z.xml"):
        del bucket.objects[f"raw/feed={lost[0]}/date=2026-12-17/{lost[1]}"]
    vdot = Vdot(
        {
            "/I95/archive/2026/12/16/23/50/tollingTripPricing_I95_20261216_2350.csv": i95_file(
                "16/12/26 23:50:00", "16/12/26 23:40:00"
            ),
            "/I95/archive/2026/12/17/00/00/tollingTripPricing_I95_20261217_0000.csv": i95_file(
                "17/12/26 00:00:00", "16/12/26 23:50:00"
            ),
            "/I66/archive/2026/12/16/23/55/tollingTripPricing-I66_20261216_2355.xml": i66_file(
                "2026-12-17T04:54:00Z", "2026-12-17T05:00:00Z"
            ),
            "/I66/archive/2026/12/17/00/01/tollingTripPricing-I66_20261217_0001.xml": i66_file(
                "2026-12-17T04:54:00Z", "2026-12-17T05:00:00Z"
            ),
            "/I66/archive/2026/12/17/00/07/tollingTripPricing-I66_20261217_0007.xml": i66_file(
                "2026-12-17T05:00:00Z", "2026-12-17T05:06:00Z"
            ),
        }
    )
    ssm = MagicMock()

    def parameter(Name: str, WithDecryption: bool) -> dict[str, dict[str, str]]:
        return {"Parameter": {"Value": TOKEN_I95 if "i95" in Name else TOKEN_I66}}

    ssm.get_parameter.side_effect = parameter
    handler._clients.update(ssm=ssm, s3=bucket, cloudwatch=MagicMock())
    monkeypatch.setattr(handler.urllib.request, "urlopen", vdot)
    return bucket, vdot


class Context:
    def __init__(self, *remaining: int) -> None:
        self.remaining = list(remaining)

    def get_remaining_time_in_millis(self) -> int:
        return self.remaining.pop(0) if self.remaining else 90_000


WINDOW = {"start": "2026-12-17T04:00:00+00:00", "end": "2026-12-17T06:00:00+00:00"}
LOST = [
    "raw/feed=i95/date=2026-12-17/0455Z.csv",
    "raw/feed=i95/date=2026-12-17/0500Z.csv",
    "raw/feed=i95/date=2026-12-17/0505Z.csv",
    "raw/feed=i66/date=2026-12-17/0454Z.xml",
    "raw/feed=i66/date=2026-12-17/0500Z.xml",
    "raw/feed=i66/date=2026-12-17/0506Z.xml",
]


def test_backfill_fills_exactly_the_lost_polls_from_the_archive(
    outage: tuple[Bucket, Vdot],
) -> None:
    bucket, vdot = outage

    result = handler.handler({"backfill": WINDOW}, Context())

    assert result == {"filled": LOST, "unfilled": {}, "skipped": [], "pending": []}
    assert b"17/12/26 00:00:00" in bucket.objects[LOST[1]]
    assert b"2026-12-17T05:06:00Z" in bucket.objects[LOST[5]]
    assert handler.handler({"backfill": WINDOW}, Context())["filled"] == []
    assert len(vdot.requests) == len(LOST)


def test_a_dry_run_lists_the_gaps_and_fetches_nothing(
    outage: tuple[Bucket, Vdot],
) -> None:
    bucket, vdot = outage
    before = dict(bucket.objects)

    result = handler.handler({"backfill": {**WINDOW, "dry_run": True}}, Context())

    assert result == {"filled": [], "unfilled": {}, "skipped": [], "pending": LOST}
    assert vdot.requests == []
    assert bucket.objects == before


def test_backfill_reports_what_the_archive_cannot_fill(
    outage: tuple[Bucket, Vdot], caplog: pytest.LogCaptureFixture
) -> None:
    bucket, vdot = outage
    (midnight,) = (path for path in vdot.files if path.endswith("_20261217_0000.csv"))
    vdot.files[midnight] = i95_file("17/12/26 00:10:00", "17/12/26 00:00:00")
    (late,) = (path for path in vdot.files if path.endswith("_20261217_0007.xml"))
    del vdot.files[late]

    result = handler.handler({"backfill": WINDOW}, Context())

    wrong = "i95 archive file does not hold the 2026-12-17T05:00Z interval"
    assert result["unfilled"] == {
        LOST[1]: wrong,
        LOST[2]: wrong,
        LOST[5]: "i66 fetch failed: HTTP 403",
    }
    assert result["filled"] == [LOST[0], LOST[3], LOST[4]]
    assert not set(result["unfilled"]) & set(bucket.objects)
    assert TOKEN_I95 not in caplog.text
    assert TOKEN_I66 not in caplog.text


def test_backfill_uses_the_next_i66_file_when_one_is_absent(
    outage: tuple[Bucket, Vdot],
) -> None:
    bucket, vdot = outage
    (path,) = (path for path in vdot.files if path.endswith("_20261217_0007.xml"))
    vdot.files[path.replace("07", "10")] = vdot.files.pop(path)

    result = handler.handler({"backfill": WINDOW}, Context())

    assert result == {"filled": LOST, "unfilled": {}, "skipped": [], "pending": []}
    assert b"2026-12-17T05:06:00Z" in bucket.objects[LOST[5]]


def test_backfill_stops_before_the_lambda_times_out(
    outage: tuple[Bucket, Vdot],
) -> None:
    result = handler.handler(
        {"backfill": WINDOW}, Context(90_000, 90_000, 30_000, 0, 0, 0)
    )

    assert result == {
        "filled": LOST[:2],
        "unfilled": {},
        "skipped": [],
        "pending": LOST[2:],
    }


def test_backfill_leaves_polls_that_may_still_be_retrying(
    outage: tuple[Bucket, Vdot],
) -> None:
    now = datetime.now(UTC)
    start = now - timedelta(minutes=40)

    result = handler.handler(
        {"backfill": {"start": start.isoformat(), "dry_run": True}}, Context()
    )

    stamps = {key.split("date=")[1][:15] for key in result["pending"]}
    assert stamps
    assert all(
        start
        <= datetime.strptime(stamp + "+0000", "%Y-%m-%d/%H%M%z")
        <= now - timedelta(minutes=15)
        for stamp in stamps
    )


def test_the_repeated_autumn_hour_is_reported_not_filled_with_the_wrong_hour(
    outage: tuple[Bucket, Vdot],
) -> None:
    _, vdot = outage
    vdot.files[
        "/I95/archive/2026/11/01/01/30/tollingTripPricing_I95_20261101_0130.csv"
    ] = i95_file("01/11/26 01:30:00", "01/11/26 01:20:00")
    tick = "2026-11-01T06:30:00+00:00"

    result = handler.handler(
        {"feeds": ["i95"], "backfill": {"start": tick, "end": tick}}, Context()
    )

    assert list(result["unfilled"]) == ["raw/feed=i95/date=2026-11-01/0630Z.csv"]


@pytest.mark.parametrize(
    "window", [{}, {"start": "yesterday"}, {"start": "2026-12-17T04:00:00"}, []]
)
def test_backfill_needs_a_start_with_a_timezone(
    stub_aws: dict[str, MagicMock], window: object
) -> None:
    with pytest.raises(RuntimeError, match="backfill"):
        handler.handler({"backfill": window}, Context())
    stub_aws["ssm"].get_parameter.assert_not_called()


TOKEN_TRAVEL_TIMES = "super-secret-travel-times-token"
LOST_MINUTES = ("0458", "0459", "2130", "2131")


@pytest.fixture
def road_fetcher(monkeypatch: pytest.MonkeyPatch) -> Bucket:
    """The road feed function: it holds the travel times token and no toll token."""
    monkeypatch.delenv("I95_TOKEN_PARAM")
    monkeypatch.delenv("I66_TOKEN_PARAM")
    monkeypatch.setenv("TRAVEL_TIMES_TOKEN_PARAM", "/nova-toll/travel-times")
    bucket = Bucket(set())
    ssm = MagicMock()
    ssm.get_parameter.return_value = {"Parameter": {"Value": TOKEN_TRAVEL_TIMES}}
    handler._clients.update(ssm=ssm, s3=bucket, cloudwatch=MagicMock())
    return bucket


def test_a_poll_and_a_backfill_of_a_minute_store_the_same_file_compressed(
    monkeypatch: pytest.MonkeyPatch, road_fetcher: Bucket
) -> None:
    body = b'<x lastUpdated="2026-12-17T23:59:13.8Z"/>' + b"<segment/>" * 600_000
    requests: list[str] = []

    def vdot(url: str, timeout: float | None = None) -> io.BytesIO:
        requests.append(url.partition("/smarterRoads/")[2])
        return io.BytesIO(body)

    monkeypatch.setattr(handler.urllib.request, "urlopen", vdot)
    key = "raw/feed=travel-times/date=2026-12-17/2359Z.xml.gz"

    for second in ("00", "59"):
        due = {"feeds": ["travel-times"], "time": f"2026-12-18T00:00:{second}Z"}
        road_fetcher.objects.clear()
        assert handler.handler(due, None) == {"keys": [key]}
    polled = road_fetcher.objects.pop(key)
    minute = "2026-12-17T23:59:00+00:00"
    window = {"start": minute, "end": minute}
    assert handler.handler({"backfill": window}, Context())["filled"] == [key]

    assert road_fetcher.objects == {key: polled}
    assert len(polled) < len(body) and gzip.decompress(polled) == body
    assert set(requests) == {
        "travelTime/travelTimeTMDD/archive/2026/12/17/23/"
        f"travelTime_tmdd_20261217_2359.xml?token={TOKEN_TRAVEL_TIMES}"
    }


def test_a_poll_with_an_unusable_time_stores_nothing(road_fetcher: Bucket) -> None:
    for time in ("soon", "2026-12-18T00:00:00", 5):
        with pytest.raises(RuntimeError, match="time must be an ISO time"):
            handler.handler({"feeds": ["travel-times"], "time": time}, None)
    assert road_fetcher.objects == {}


def test_backfill_fills_only_the_lost_minutes_of_a_day_longer_than_one_listing(
    monkeypatch: pytest.MonkeyPatch, road_fetcher: Bucket
) -> None:
    day = datetime(2026, 12, 17, tzinfo=UTC)
    stored = scheduled_keys("travel-times", day, day + timedelta(hours=23, minutes=59))
    lost = [
        f"raw/feed=travel-times/date=2026-12-17/{at}Z.xml.gz" for at in LOST_MINUTES
    ]
    road_fetcher.objects = dict.fromkeys(stored - set(lost), b"live")
    updated = {"0458": "04:57:41", "0459": "04:59:13", "2130": "21:12:13"}

    def archive(url: str, timeout: float | None = None) -> io.BytesIO:
        folder, name = url.partition("?")[0].split("/archive/")[1].rsplit("/", 1)
        at = name.removeprefix("travelTime_tmdd_20261217_").removesuffix(".xml")
        assert folder == f"2026/12/17/{at[:2]}"
        if at not in updated:
            raise urllib.error.HTTPError(url, 403, "Forbidden", Message(), None)
        return io.BytesIO(f'<x lastUpdated="2026-12-17T{updated[at]}.8Z"/>'.encode())

    monkeypatch.setattr(handler.urllib.request, "urlopen", archive)
    window = {"start": day.isoformat(), "end": (day + timedelta(days=1)).isoformat()}
    road_fetcher.objects["raw/feed=travel-times/date=2026-12-18/0000Z.xml.gz"] = b"live"

    result = handler.handler({"backfill": window}, Context())

    assert result["filled"] == lost[:2] and result["pending"] == []
    assert result["unfilled"] == {
        lost[2]: "travel-times archive file was not updated at 2026-12-17T21:30Z"
    }
    assert result["skipped"] == [lost[3]]
    assert b"04:57:41" in gzip.decompress(road_fetcher.objects[lost[0]])


def test_a_minute_vdot_skipped_is_not_a_failed_poll_but_an_outage_is(
    monkeypatch: pytest.MonkeyPatch,
    road_fetcher: Bucket,
    caplog: pytest.LogCaptureFixture,
) -> None:
    status = 403
    cloudwatch = MagicMock()
    handler._clients["cloudwatch"] = cloudwatch

    def vdot(url: str, timeout: float | None = None) -> io.BytesIO:
        raise urllib.error.HTTPError(url, status, "no", Message(), None)

    monkeypatch.setattr(handler.urllib.request, "urlopen", vdot)
    due = {"feeds": ["travel-times"], "time": "2026-12-18T00:03:00Z"}
    recent = "raw/feed=travel-times/date=2026-12-17/2357Z.xml.gz"
    stale = "raw/feed=travel-times/date=2026-12-17/2356Z.xml.gz"
    caplog.set_level("INFO")

    road_fetcher.objects = {recent: b"live"}
    assert handler.handler(due, None) == {"keys": []}
    assert "poll skipped: travel-times archive has no file for 2026-12-18T00:02Z" in (
        caplog.text
    )

    for failure in (401, 404, 503):
        status = failure
        with pytest.raises(RuntimeError, match="poll failed for feed"):
            handler.handler(due, None)

    status = 403
    road_fetcher.objects = {stale: b"live"}
    with pytest.raises(RuntimeError, match="poll failed for feed"):
        handler.handler(due, None)
    assert road_fetcher.objects == {stale: b"live"}
    cloudwatch.put_metric_data.assert_not_called()
    assert TOKEN_TRAVEL_TIMES not in caplog.text


def test_each_function_polls_only_the_feeds_it_holds_a_token_for(
    road_fetcher: Bucket,
) -> None:
    with pytest.raises(RuntimeError, match=r"unknown feed\(s\) requested: i95"):
        handler.handler({"feeds": ["travel-times", "i95"]}, None)
    assert road_fetcher.objects == {}
