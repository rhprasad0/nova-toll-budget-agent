import importlib.util
import io
import json
import urllib.error
from datetime import UTC, datetime, timedelta
from email.message import Message
from pathlib import Path
from typing import Any

import pytest
import yaml

from dashboard.alarm_issues import (
    ALARM_PREFIX,
    RECOVERED_LABEL,
    REMEDIATE_LABEL,
    REMEDIATED_ALARMS,
)
from factory import remediate

FETCHER = Path(__file__).resolve().parents[1] / "v2/lambdas/fetcher/handler.py"
WORKFLOW = FETCHER.parents[3] / ".github/workflows/factory-remediate.yml"
OPENED = datetime(2026, 12, 17, 14, 15, tzinfo=UTC)
LOST = [
    "raw/feed=i66/date=2026-12-17/1406Z.xml",
    "raw/feed=i66/date=2026-12-17/1412Z.xml",
]
LOST_ROADS = [
    "raw/feed=travel-times/date=2026-12-17/1406Z.xml.gz",
    "raw/feed=travel-times/date=2026-12-17/1407Z.xml.gz",
]


class World:
    """Development's AWS account and VDOT, with the real fetcher as the Lambda."""

    def __init__(
        self,
        monkeypatch: pytest.MonkeyPatch,
        pipeline: remediate.Pipeline = remediate.TOLLS,
    ) -> None:
        self.pipeline = pipeline
        spec = importlib.util.spec_from_file_location("fetcher_handler", FETCHER)
        assert spec and spec.loader
        self.fetcher: Any = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(self.fetcher)
        self.now = OPENED + timedelta(minutes=40)
        self.request_seconds = 0
        self.spent_seconds = 0
        self.alarm = "OK"
        self.stopped = False
        self.archive_down = False
        self.skipped: set[str] = set()
        self.loader_down = False
        self.quiet: set[str] = set()
        self.loads: list[tuple[datetime, str]] = []
        self.fetcher_lines: list[tuple[datetime, str]] = []
        self.alarm_after_loading: str | None = None
        self.stored = {
            self.fetcher._s3_key(feed, tick, cfg["extension"], cfg["tick_minutes"])
            for feed, cfg in self.fetcher.FEEDS.items()
            for tick in (
                datetime(2026, 12, 17, 0, tzinfo=UTC) + timedelta(minutes=minute)
                for minute in range(0, 24 * 60, cfg["tick_minutes"])
            )
        } - {*LOST, *LOST_ROADS}
        world = self

        class Clock(datetime):
            @classmethod
            def now(cls, tz: object = None) -> datetime:
                return world.now

        monkeypatch.setattr(self.fetcher, "datetime", Clock)
        monkeypatch.setattr(self.fetcher.urllib.request, "urlopen", self.vdot)
        for feed, cfg in self.fetcher.FEEDS.items():
            if feed in pipeline.feeds:
                monkeypatch.setenv(cfg["token_param_env"], feed)
            else:
                monkeypatch.delenv(cfg["token_param_env"], raising=False)
        monkeypatch.setenv("RAW_BUCKET", "raw")
        monkeypatch.setenv("RAW_KMS_KEY_ARN", "key")
        self.fetcher._clients.update(ssm=self, s3=self)

    def aws(self, service: str) -> "World":
        assert service in ("cloudwatch", "logs", "lambda")
        return self

    def clock(self) -> datetime:
        return self.now

    def sleep(self, seconds: float) -> None:
        self.now += timedelta(seconds=seconds)
        self.alarm = self.alarm_after_loading or self.alarm

    def vdot(self, url: str, timeout: float) -> io.BytesIO:
        self.spent_seconds += self.request_seconds
        if self.archive_down or "/I95/" in url:
            raise urllib.error.HTTPError(url, 503, "down", Message(), None)
        if "/travelTimeTMDD/archive/2026/12/17/14/" in url:
            at = url.partition(".xml?")[0][-4:]
            if at in self.skipped:
                raise urllib.error.HTTPError(url, 403, "absent", Message(), None)
            stamp = f"2026-12-17T{at[:2]}:{at[2:]}:13.8Z"
            return io.BytesIO(f'<x lastUpdated="{stamp}"/>'.encode())
        assert "/I66/archive/2026/12/17/09/" in url
        return io.BytesIO(
            b'<opt IntervalEndDateTime="2026-12-17T14:06:00Z" />'
            b'<opt IntervalEndDateTime="2026-12-17T14:12:00Z" />'
        )

    def get_parameter(self, **_: object) -> dict[str, Any]:
        return {"Parameter": {"Value": "secret-token"}}

    def list_objects_v2(
        self, *, Bucket: str, Prefix: str, ContinuationToken: str = ""
    ) -> dict[str, Any]:
        keys = sorted(key for key in self.stored if key.startswith(Prefix))
        first = int(ContinuationToken or 0)
        page: dict[str, Any] = {
            "Contents": [{"Key": key} for key in keys[first : first + 1000]],
            "IsTruncated": len(keys) > first + 1000,
        }
        if page["IsTruncated"]:
            page["NextContinuationToken"] = str(first + 1000)
        return page

    def put_object(self, *, Key: str, **_: object) -> None:
        assert Key not in self.stored
        self.stored.add(Key)
        self.fetcher_lines.append((self.now, f"[INFO] backfill succeeded key={Key}"))
        if not self.loader_down:
            self.loads.append((self.now + timedelta(seconds=45), Key))

    def get_remaining_time_in_millis(self) -> int:
        return (90 - self.spent_seconds) * 1000

    def invoke(self, *, FunctionName: str, Payload: bytes) -> dict[str, Any]:
        assert FunctionName == self.pipeline.fetcher
        if self.stopped:
            raise ConnectionError("TooManyRequestsException")
        self.spent_seconds = 0
        result = self.fetcher.handler(json.loads(Payload), self)
        return {"Payload": io.BytesIO(json.dumps(result).encode())}

    def describe_alarms(self, *, AlarmNames: list[str]) -> dict[str, Any]:
        assert AlarmNames == [f"{self.pipeline.fetcher}-errors"]
        return {"MetricAlarms": [{"StateValue": self.alarm}]}

    def get_metric_statistics(
        self, *, MetricName: str, Dimensions: list[dict[str, str]], **window: object
    ) -> dict[str, Any]:
        if MetricName == "PollSuccess" and Dimensions[0]["Value"] in self.quiet:
            return {"Datapoints": []}
        count = 1 if MetricName in ("PollSuccess", "AsyncEventsDropped") else 0
        return {"Datapoints": [{"Timestamp": window["EndTime"], "Sum": count}]}

    def get_function_configuration(self, **_: object) -> dict[str, Any]:
        return {"State": "Active", "Environment": {"Variables": {"X": "private"}}}

    def get_function_concurrency(self, **_: object) -> dict[str, Any]:
        return {"ReservedConcurrentExecutions": 0} if self.stopped else {}

    def get_paginator(self, name: str) -> "World":
        assert name == "filter_log_events"
        return self

    def paginate(
        self, *, logGroupName: str, startTime: int, endTime: int, filterPattern: str
    ) -> list[dict[str, Any]]:
        if filterPattern == '"backfill succeeded"':
            assert logGroupName == f"/aws/lambda/{self.pipeline.fetcher}"
            return [
                {"events": [{"message": line}]}
                for at, line in self.fetcher_lines
                if startTime <= at.timestamp() * 1000 <= endTime
            ]
        if filterPattern == '"poll skipped"':
            line = "[INFO] feed=travel-times poll skipped: no file\n"
            roads = self.pipeline is remediate.ROADS
            return [{"events": [{"message": line}] if roads else []}]
        if logGroupName == "/aws/lambda/toll-fetcher":
            return [{"events": [{"message": "[ERROR] i66 fetch failed: HTTP 503\n"}]}]
        if logGroupName == "/aws/lambda/road-feed-fetcher":
            return [{"events": [{"message": "[ERROR] travel-times fetch failed\n"}]}]
        assert filterPattern == "V2_LOAD_OBJECT_OK"
        assert self.pipeline.loader_logs == logGroupName
        return [
            {"events": [{"message": f"[INFO] V2_LOAD_OBJECT_OK i66 {key}\n"}]}
            for at, key in self.loads
            if startTime <= at.timestamp() * 1000 <= endTime
        ]

    def heal(self) -> tuple[str, str]:
        start = OPENED - remediate.LOOKBACK
        return remediate.heal(
            self.aws, self.pipeline, start, "ryan", self.clock, self.sleep
        )


@pytest.fixture
def world(monkeypatch: pytest.MonkeyPatch) -> World:
    return World(monkeypatch)


def test_the_evidence_names_the_lost_polls_and_what_failed(world: World) -> None:
    world.alarm = "ALARM"
    before = set(world.stored)

    found = remediate.collect(
        world.aws, world.pipeline, OPENED - remediate.LOOKBACK, world.now
    )

    assert found["polls_lost_until_15_minutes_ago"] == LOST
    assert found["error_lines"] == ["[ERROR] i66 fetch failed: HTTP 503"]
    assert found["metrics_by_5_minutes"]["AsyncEventsDropped"]
    assert found["metrics_by_5_minutes"]["Throttles"] == {}
    assert "private" not in json.dumps(found)
    assert world.stored == before


@pytest.mark.parametrize("job", ["assess", "heal"])
def test_each_job_waits_until_the_poll_that_fired_the_alarm_can_be_seen(
    world: World, job: str
) -> None:
    steps = yaml.safe_load(WORKFLOW.read_text())["jobs"][job]["steps"]
    runs = [step.get("run", "") for step in steps]
    (wait,) = (at for at, run in enumerate(runs) if run.startswith("sleep "))
    (script,) = (at for at, run in enumerate(runs) if "remediate.py" in run)
    assert wait < script

    def lost(after: timedelta) -> list[str]:
        world.now = OPENED + after
        found = remediate.collect(
            world.aws, world.pipeline, OPENED - remediate.LOOKBACK, world.now
        )
        return found["polls_lost_until_15_minutes_ago"]

    assert lost(timedelta(minutes=2)) == []
    assert lost(timedelta(seconds=int(runs[wait].split()[1]))) == LOST


def test_the_workflow_acts_only_on_the_fetchers_alarm_and_always_reports() -> None:
    assert remediate.ALARM_PREFIX == ALARM_PREFIX
    assert {p.alarm for p in remediate.PIPELINES.values()} == REMEDIATED_ALARMS
    labels = {"assess": REMEDIATE_LABEL, "heal": RECOVERED_LABEL}
    jobs = yaml.safe_load(WORKFLOW.read_text())["jobs"]
    for name, label in labels.items():
        job = jobs[name]
        assert f"github.event.label.name == '{label}'" in job["if"]
        titles = job["if"].split("fromJSON('")[1].split("')")[0]
        assert set(json.loads(titles)) == set(remediate.PIPELINES)
        assert "github.event.issue.user.login == 'tollchat-alarms[bot]'" in job["if"]
        runs = [step.get("run", "") for step in job["steps"]]
        assert f'gh issue edit "$ISSUE" --remove-label {label}' in runs
        assert "failure() || cancelled()" in job["steps"][-1]["if"]


def test_evidence_is_still_collected_when_lambda_will_not_run_the_fetcher(
    world: World,
) -> None:
    world.stopped = True

    found = remediate.collect(
        world.aws, world.pipeline, OPENED - remediate.LOOKBACK, world.now
    )

    assert found["polls_lost_until_15_minutes_ago"] == (
        "could not ask toll-fetcher: ConnectionError"
    )
    assert found["function"]["ReservedConcurrentExecutions"] == 0


def test_recovery_backfills_every_lost_poll_and_waits_for_it_to_load(
    world: World,
) -> None:
    outcome, report = world.heal()

    assert outcome == "healed"
    assert "0 i95 and 2 i66" in report and "no gap" in report
    assert "@" not in report
    assert set(LOST) <= world.stored
    assert world.heal() == (
        "healed",
        "Polls are landing again. No poll is missing that the archive could fill.",
    )


def test_a_gap_that_cannot_be_filled_tags_ryan(world: World) -> None:
    world.archive_down = True

    outcome, report = world.heal()

    assert outcome == "stuck" and report.startswith("@ryan ")
    for key in LOST:
        assert f"`{key}`: i66 fetch failed: HTTP 503" in report
    assert "secret-token" not in report


def test_many_unfillable_polls_do_not_keep_the_rest_from_being_filled(
    world: World,
) -> None:
    absent = sorted(key for key in world.stored if "i95" in key and "/12" in key)
    absent = [key for key in absent if key.rsplit("/", 1)[1].startswith("12")]
    assert len(absent) == 12
    world.stored -= set(absent)
    world.request_seconds = 10

    outcome, report = world.heal()

    assert outcome == "stuck" and "0 i95 and 2 i66" in report
    assert set(LOST) <= world.stored
    assert report.count("i95 fetch failed: HTTP 503") == len(absent)
    assert "not attempted" not in report


def test_a_file_the_loader_never_loads_is_not_called_healed(world: World) -> None:
    world.loader_down = True

    outcome, report = world.heal()

    assert outcome == "stuck" and report.startswith("@ryan ")
    assert report.count("stored, but not loaded") == len(LOST)
    assert "`recovered`" in report

    outcome, report = world.heal()

    assert outcome == "stuck"
    assert report.count("stored, but not loaded") == len(LOST)

    world.loads += [(world.now, key) for key in LOST]
    assert world.heal()[0] == "healed"


def test_a_new_outage_while_healing_keeps_the_issue_open(world: World) -> None:
    world.alarm_after_loading = "ALARM"

    assert world.heal()[0] == "waiting"


def test_an_outage_that_is_not_over_backfills_nothing(world: World) -> None:
    before = set(world.stored)
    world.alarm = "ALARM"
    assert world.heal()[0] == "waiting"

    world.alarm, world.quiet = "OK", {"i95"}
    outcome, report = world.heal()

    assert outcome == "stuck" and "no i95 poll" in report and "@ryan" in report
    assert world.stored == before


def test_lost_travel_times_are_backfilled_without_waiting_for_a_loader(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    world = World(monkeypatch, remediate.ROADS)
    found = remediate.collect(
        world.aws, world.pipeline, OPENED - remediate.LOOKBACK, world.now
    )
    assert found["fetcher"] == "road-feed-fetcher"
    assert found["skipped_lines"] == ["[INFO] feed=travel-times poll skipped: no file"]
    assert found["polls_lost_until_15_minutes_ago"] == LOST_ROADS

    healed_at = world.now
    outcome, report = world.heal()

    assert outcome == "healed" and world.now == healed_at
    assert "Backfilled 2 travel-times lost polls" in report and "no gap" in report
    assert set(LOST_ROADS) <= world.stored


def test_a_long_travel_times_outage_heals_over_several_fetcher_runs(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    world = World(monkeypatch, remediate.ROADS)
    lost = {key for key in world.stored if "travel-times" in key and "/14" in key}
    lost = {key for key in lost if key < LOST_ROADS[0].replace("1406", "1440")}
    world.stored -= lost
    world.request_seconds = 1

    outcome, report = world.heal()

    assert outcome == "healed" and lost | set(LOST_ROADS) <= world.stored
    assert "not attempted" not in report


def test_minutes_vdot_skipped_do_not_keep_the_issue_open(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    world = World(monkeypatch, remediate.ROADS)
    world.skipped = {"1407"}

    outcome, report = world.heal()

    assert outcome == "healed" and "@" not in report
    assert "Backfilled 1 travel-times" in report and "no gap" not in report
    assert "skipped 1 of the missing minutes" in report
    assert f"- `{LOST_ROADS[1]}`" in report
    outcome, report = world.heal()
    assert outcome == "healed" and "skipped 1 of the missing minutes" in report


def test_a_run_of_skipped_minutes_does_not_stop_the_backfill(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    world = World(monkeypatch, remediate.ROADS)
    lost = {
        f"raw/feed=travel-times/date=2026-12-17/14{at:02}Z.xml.gz" for at in range(10)
    }
    world.stored -= lost
    world.skipped = {f"14{at:02}" for at in range(5)}
    world.request_seconds = 10

    outcome, report = world.heal()

    assert outcome == "healed" and "skipped 5 of the missing minutes" in report
    missing = {key for key in lost if key not in world.stored}
    assert {key.rsplit("/", 1)[1][:4] for key in missing} == world.skipped


def test_an_archive_that_refuses_everything_is_not_called_healed(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    world = World(monkeypatch, remediate.ROADS)
    world.stored -= {
        f"raw/feed=travel-times/date=2026-12-17/14{at:02}Z.xml.gz" for at in range(30)
    }
    world.skipped = {f"14{at:02}" for at in range(60)}

    outcome, report = world.heal()

    assert outcome == "stuck" and report.startswith("@ryan ")
    assert report.count("travel-times fetch failed: HTTP 403") == 25


def test_a_fetcher_deployed_before_skips_still_reports_its_gaps(world: World) -> None:
    reply: dict[str, Any] = {
        "filled": [],
        "unfilled": {LOST[0]: "HTTP 403"},
        "pending": [],
    }

    def old_fetcher(event: object, context: object) -> dict[str, Any]:
        return reply

    world.fetcher.handler = old_fetcher

    outcome, report = world.heal()

    assert outcome == "stuck" and LOST[0] in report
