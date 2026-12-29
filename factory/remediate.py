# /// script
# requires-python = ">=3.13"
# dependencies = ["boto3==1.43.72"]
# ///
"""Collect what AWS knows about a feed fetcher outage, then heal it once it ends.

The issue this reports on is public, so it writes only log lines and metrics of
the fetchers, which never log their feed tokens.
"""

import argparse
import json
import os
import time
from collections.abc import Callable
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any, cast

type Aws = Callable[[str], Any]

REGION = "us-east-1"
ALARM_PREFIX = "Alarm: "
LOOKBACK = timedelta(hours=7)
RECENT = timedelta(minutes=20)
LOAD_SECONDS = 600
MAX_LINES = 60
MAX_LISTED = 50
MAX_LINE = 500
CONFIGURATION = ("LastModified", "State", "StateReason", "LastUpdateStatus", "Timeout")


@dataclass(frozen=True)
class Pipeline:
    fetcher: str
    feeds: tuple[str, ...]
    loader_logs: str | None = None

    @property
    def alarm(self) -> str:
        return f"{self.fetcher}-errors"

    @property
    def logs(self) -> str:
        return f"/aws/lambda/{self.fetcher}"


TOLLS = Pipeline(
    "toll-fetcher", ("i95", "i66"), "/aws/lambda/toll-v2-pricing-loader-dev"
)
ROADS = Pipeline("road-feed-fetcher", ("travel-times",))
PIPELINES = {f"{ALARM_PREFIX}{pipeline.alarm}": pipeline for pipeline in (TOLLS, ROADS)}


def poll_successes(
    aws: Aws, feed: str, start: datetime, end: datetime
) -> list[datetime]:
    points = aws("cloudwatch").get_metric_statistics(
        Namespace="NovaToll",
        MetricName="PollSuccess",
        Dimensions=[{"Name": "feed", "Value": feed}],
        StartTime=start,
        EndTime=end,
        Period=300,
        Statistics=["Sum"],
    )["Datapoints"]
    return sorted(point["Timestamp"] for point in points if point["Sum"])


def lambda_metric(
    aws: Aws, fetcher: str, metric: str, start: datetime, end: datetime
) -> dict[str, int]:
    points = aws("cloudwatch").get_metric_statistics(
        Namespace="AWS/Lambda",
        MetricName=metric,
        Dimensions=[{"Name": "FunctionName", "Value": fetcher}],
        StartTime=start,
        EndTime=end,
        Period=300,
        Statistics=["Sum"],
    )["Datapoints"]
    return {
        f"{point['Timestamp']:%Y-%m-%dT%H:%MZ}": int(point["Sum"])
        for point in sorted(points, key=lambda point: point["Timestamp"])
        if point["Sum"]
    }


def log_lines(
    aws: Aws, group: str, pattern: str, start: datetime, end: datetime
) -> list[str]:
    pages = aws("logs").get_paginator("filter_log_events")
    return [
        event["message"].strip()
        for page in pages.paginate(
            logGroupName=group,
            startTime=int(start.timestamp() * 1000),
            endTime=int(end.timestamp() * 1000),
            filterPattern=pattern,
        )
        for event in page["events"]
    ]


def alarm_state(aws: Aws, name: str) -> str:
    (alarm,) = aws("cloudwatch").describe_alarms(AlarmNames=[name])["MetricAlarms"]
    return alarm["StateValue"]


def backfill(
    aws: Aws,
    fetcher: str,
    feeds: tuple[str, ...],
    start: datetime,
    end: datetime,
    dry_run: bool = False,
) -> dict[str, Any]:
    window = {"start": start.isoformat(), "end": end.isoformat(), "dry_run": dry_run}
    event = {"feeds": feeds, "backfill": window}
    reply = aws("lambda").invoke(
        FunctionName=fetcher, Payload=json.dumps(event).encode()
    )
    result = json.loads(reply["Payload"].read())
    if "FunctionError" in reply:
        raise RuntimeError(f"{fetcher} failed: {result.get('errorType')}")
    return result


def tick_of(key: str) -> datetime:
    """When the poll stored at raw/feed=<feed>/date=<date>/<HHMM>Z.<ext> was due."""
    day, name = key.split("/date=")[1].split("/")
    return datetime.strptime(f"{day} {name[:4]}+0000", "%Y-%m-%d %H%M%z")


def backfill_all(
    aws: Aws, pipeline: Pipeline, start: datetime, end: datetime
) -> tuple[list[str], dict[str, str], list[str]]:
    """Try every lost poll once, over as many fetcher runs as that takes."""
    filled: list[str] = []
    unfilled: dict[str, str] = {}
    skipped: list[str] = []
    for feed in pipeline.feeds:
        begin = start
        while True:
            result = backfill(aws, pipeline.fetcher, (feed,), begin, end)
            filled += result["filled"]
            unfilled |= result["unfilled"]
            passed = result.get("skipped", [])
            skipped += passed
            if not result["pending"]:
                break
            if not result["filled"] and not result["unfilled"] and not passed:
                unfilled |= dict.fromkeys(result["pending"], "not attempted")
                break
            begin = tick_of(result["pending"][0])
    return filled, unfilled, skipped


def collect(
    aws: Aws, pipeline: Pipeline, start: datetime, end: datetime
) -> dict[str, Any]:
    fetcher, feeds = pipeline.fetcher, pipeline.feeds
    configuration = aws("lambda").get_function_configuration(FunctionName=fetcher)
    concurrency = aws("lambda").get_function_concurrency(FunctionName=fetcher)
    try:
        reply = backfill(aws, fetcher, feeds, start, end, dry_run=True)
        lost: Any = reply["pending"]
    except Exception as error:
        lost = f"could not ask {fetcher}: {type(error).__name__}"
    successes = {feed: poll_successes(aws, feed, start, end) for feed in feeds}
    errors = log_lines(
        aws,
        pipeline.logs,
        '?"[ERROR]" ?"Task timed out" ?"Runtime exited" ?"Runtime."',
        start,
        end,
    )
    skipped = log_lines(aws, pipeline.logs, '"poll skipped"', start, end)
    return {
        "window": {"start": start.isoformat(), "end": end.isoformat()},
        "fetcher": fetcher,
        "alarm_state": alarm_state(aws, pipeline.alarm),
        "last_successful_poll": {
            feed: f"{times[-1]:%Y-%m-%dT%H:%MZ}" if times else None
            for feed, times in successes.items()
        },
        "metrics_by_5_minutes": {
            metric: lambda_metric(aws, fetcher, metric, start, end)
            for metric in ("Errors", "Throttles", "AsyncEventsDropped")
        },
        "function": {
            **{
                key: configuration[key] for key in CONFIGURATION if key in configuration
            },
            "ReservedConcurrentExecutions": concurrency.get(
                "ReservedConcurrentExecutions"
            ),
        },
        "error_lines": [line[:MAX_LINE] for line in errors[-MAX_LINES:]],
        "skipped_lines": [line[:MAX_LINE] for line in skipped[-MAX_LINES:]],
        "polls_lost_until_15_minutes_ago": lost,
    }


def unloaded(
    aws: Aws,
    loader_logs: str,
    keys: list[str],
    start: datetime,
    clock: Callable[[], datetime],
    sleep: Callable[[float], None],
) -> list[str]:
    deadline = clock() + timedelta(seconds=LOAD_SECONDS)
    while True:
        lines = log_lines(aws, loader_logs, "V2_LOAD_OBJECT_OK", start, clock())
        loaded = {line.rsplit(" ", 1)[-1] for line in lines}
        waiting = [key for key in keys if key not in loaded]
        if not waiting or clock() >= deadline:
            return waiting
        sleep(30)


def listed(keys: list[str]) -> str:
    lines = [f"- {key}" for key in keys[:MAX_LISTED]]
    if len(keys) > MAX_LISTED:
        lines.append(f"- and {len(keys) - MAX_LISTED} more")
    return "\n".join(lines)


def heal(
    aws: Aws,
    pipeline: Pipeline,
    start: datetime,
    owner: str,
    clock: Callable[[], datetime],
    sleep: Callable[[float], None],
) -> tuple[str, str]:
    """Backfill the outage and say whether it is healed, stuck or not over yet."""
    if (state := alarm_state(aws, pipeline.alarm)) != "OK":
        return (
            "waiting",
            f"{pipeline.alarm} is {state} again, so the outage is not over.",
        )
    now = clock()
    quiet = [
        feed
        for feed in pipeline.feeds
        if not poll_successes(aws, feed, now - RECENT, now)
    ]
    if quiet:
        return "stuck", (
            f"@{owner} the alarm cleared, but no {' or '.join(quiet)} poll has "
            f"succeeded in the last {RECENT.seconds // 60} minutes, so nothing was "
            "backfilled. To check again, add the `recovered` label to this issue."
        )
    filled, unfilled, skipped = backfill_all(aws, pipeline, start, now)
    waiting: list[str] = []
    if pipeline.loader_logs:
        lines = log_lines(aws, pipeline.logs, '"backfill succeeded"', start, now)
        stored = sorted({line.rsplit("key=", 1)[-1] for line in lines} | set(filled))
        if stored:
            waiting = unloaded(aws, pipeline.loader_logs, stored, start, clock, sleep)
    if (state := alarm_state(aws, pipeline.alarm)) != "OK":
        return (
            "waiting",
            f"{pipeline.alarm} is {state} again, so the outage is not over.",
        )
    problems = {key: f"`{key}`: {why}" for key, why in unfilled.items()}
    problems |= {key: f"`{key}`: stored, but not loaded" for key in waiting}
    counts = " and ".join(
        f"{sum(f'/feed={feed}/' in key for key in filled)} {feed}"
        for feed in pipeline.feeds
    )
    report = (
        f"Polls are landing again. Backfilled {counts} lost polls from VDOT's archive."
        if filled
        else "Polls are landing again. No poll is missing that the archive could fill."
    )
    if skipped:
        report += (
            f" VDOT's archive skipped {len(skipped)} of the missing minutes, so "
            "no file exists for them.\n\n<details><summary>Skipped minutes</summary>"
            f"\n\n{listed([f'`{key}`' for key in skipped])}\n\n</details>\n\n"
        )
    if problems:
        return "stuck", (
            f"@{owner} {report}\n\nThese polls are still missing from the "
            f"data:\n\n{listed(sorted(problems.values()))}\n\n"
            "To check again, add the `recovered` label to this issue."
        )
    if filled:
        files = listed([f"`{key}`" for key in filled])
        done = "The loader loaded" if pipeline.loader_logs else "The bucket holds"
        gap = "." if skipped else ", so the data has no gap."
        report += (
            f"{'' if skipped else ' '}{done} every backfilled one{gap}\n\n"
            f"<details><summary>Backfilled files</summary>\n\n{files}\n\n</details>"
        )
    return "healed", report


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("command", choices=["collect", "heal"])
    parser.add_argument("--issue-title", choices=PIPELINES, required=True)
    parser.add_argument("--opened", type=datetime.fromisoformat, required=True)
    parser.add_argument("--owner", required=True)
    parser.add_argument("--output", type=Path, required=True)
    args = parser.parse_args()

    import boto3
    from botocore.config import Config

    session = cast(Any, boto3).Session(region_name=REGION)
    config = Config(read_timeout=120, retries={"total_max_attempts": 1})
    aws = {
        "cloudwatch": session.client("cloudwatch"),
        "logs": session.client("logs"),
        "lambda": session.client("lambda", config=config),
    }.__getitem__

    def clock() -> datetime:
        return datetime.now(UTC)

    start = args.opened - LOOKBACK
    pipeline = PIPELINES[args.issue_title]
    if args.command == "collect":
        args.output.write_text(
            json.dumps(collect(aws, pipeline, start, clock()), indent=1)
        )
        return
    outcome, report = heal(aws, pipeline, start, args.owner, clock, time.sleep)
    print(f"{outcome}: {report}")
    args.output.write_text(report)
    if path := os.environ.get("GITHUB_OUTPUT"):
        with open(path, "a") as file:
            file.write(f"outcome={outcome}\n")


if __name__ == "__main__":
    main()
