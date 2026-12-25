# /// script
# requires-python = ">=3.13"
# dependencies = ["boto3==1.43.72"]
# ///
"""Write the errors TollChat's development logged in a window to one JSON file.

Issues the factory files are public, so this selects error fields and never a
runtime record's whole message, which can hold conversation text.
"""

import argparse
import json
import os
import re
import time
from collections import Counter
from collections.abc import Callable
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

type Logs = Any
type Row = dict[str, str]

REGION = "us-east-1"
RUNTIMES = ("/aws/bedrock-agentcore/runtimes/nova_toll_v2_development",)
LAMBDAS = (
    "/aws/lambda/tollchat-v2-",
    "/aws/lambda/toll-v2-pricing-loader-dev",
    "/aws/lambda/toll-fetcher",
    "/aws/lambda/road-feed-fetcher",
)
OVERLAP = timedelta(minutes=5)
ROW_LIMIT = 10000
QUERY_SECONDS = 120
MAX_ERRORS = 30
MAX_TRACES = 8
MAX_SPANS = 20
HEAD, TAIL = 800, 400
RUNTIME_ERRORS = r"""
fields @timestamp, @log, name, scope.name, status.message, traceId,
  attributes.failureStage, attributes.exceptionType
| parse @message /^(?!\{).*?(?<diagnostic>telemetry_(export|redaction)_failed|Traceback \(most recent call last\))/
| filter status.code = "ERROR" or severityNumber >= 17 or ispresent(diagnostic)
| sort @timestamp asc
"""
LAMBDA_ERRORS = r"""
fields @timestamp, @log, @message
| filter @message like /\[(ERROR|CRITICAL)\]|\tERROR\t|PROXY_FAILURE|Task timed out|Runtime exited|Runtime\.\w+Error|COST_\w+_FAILED/
| sort @timestamp asc
"""
TRACE_SPANS = """
fields @timestamp, traceId, name, status.code, status.message,
  attributes.tollchat.model.fallback_reason
| filter traceId in [{ids}] and ispresent(durationNano)
| filter status.code = "ERROR" or scope.name = "strands.telemetry.tracer"
| sort @timestamp asc
"""
VARIABLE = re.compile(
    r"\d{4}-\d\d-\d\d[T ][\d:.,]+Z?"
    r"|[0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12}"
    r"|\b[0-9a-f]{16,}\b|\b\d{5,}\b"
)


def log_groups(logs: Logs, prefixes: tuple[str, ...]) -> list[str]:
    pages = logs.get_paginator("describe_log_groups")
    found = [
        group["logGroupName"]
        for prefix in prefixes
        for page in pages.paginate(logGroupNamePrefix=prefix)
        for group in page["logGroups"]
    ]
    if not found:
        raise SystemExit(f"No log groups start with {', '.join(prefixes)}.")
    return found


def query(
    logs: Logs,
    groups: list[str],
    text: str,
    start: datetime,
    end: datetime,
    sleep: Callable[[float], None],
) -> list[Row]:
    query_id = logs.start_query(
        logGroupNames=groups,
        startTime=int(start.timestamp()),
        endTime=int(end.timestamp()),
        queryString=text,
        limit=ROW_LIMIT,
    )["queryId"]
    for _ in range(QUERY_SECONDS):
        reply = logs.get_query_results(queryId=query_id)
        if reply["status"] == "Complete":
            return [
                {f["field"]: f["value"] for f in row if f["field"] != "@ptr"}
                for row in reply["results"]
            ]
        if reply["status"] not in ("Scheduled", "Running"):
            raise SystemExit(f"The log query ended {reply['status']}.")
        sleep(1)
    raise SystemExit(f"The log query ran past {QUERY_SECONDS} seconds.")


def shorten(text: str) -> str:
    text = text.strip()
    if len(text) <= HEAD + TAIL:
        return text
    return f"{text[:HEAD]}\n(shortened)\n{text[-TAIL:]}"


def group_errors(rows: list[Row]) -> list[dict[str, Any]]:
    """Fold repeats, so one noisy error cannot crowd out the others."""
    groups: dict[str, dict[str, Any]] = {}
    for row in sorted(rows, key=lambda row: row["@timestamp"]):
        error = {
            key: shorten(value)
            for key, value in row.items()
            if key not in ("@timestamp", "@log", "traceId") and value
        }
        log_group = row["@log"].split(":", 1)[-1]
        signature = VARIABLE.sub("#", json.dumps([log_group, error], sort_keys=True))
        group = groups.setdefault(
            signature,
            {
                "log_group": log_group,
                "count": 0,
                "first": row["@timestamp"],
                "error": error,
                "trace_ids": [],
            },
        )
        group["count"] += 1
        group["last"] = row["@timestamp"]
        trace = row.get("traceId")
        if trace and trace not in group["trace_ids"] and len(group["trace_ids"]) < 3:
            group["trace_ids"].append(trace)
    return list(groups.values())


def scan(
    logs: Logs,
    start: datetime,
    end: datetime,
    sleep: Callable[[float], None] = time.sleep,
) -> dict[str, Any]:
    runtimes = log_groups(logs, RUNTIMES)
    lambdas = log_groups(logs, LAMBDAS)
    rows = query(logs, runtimes, RUNTIME_ERRORS, start, end, sleep)
    rows += query(logs, lambdas, LAMBDA_ERRORS, start, end, sleep)
    errors = group_errors(rows)
    kept = sorted(errors, key=lambda group: group["count"])[:MAX_ERRORS]
    ids = list(dict.fromkeys(t for group in kept for t in group["trace_ids"]))
    traces: dict[str, list[Row]] = {}
    if ids := ids[:MAX_TRACES]:
        quoted = ", ".join(json.dumps(trace) for trace in ids)
        spans = query(
            logs, runtimes, TRACE_SPANS.format(ids=quoted), start - OVERLAP, end, sleep
        )
        for span in spans:
            trace = traces.setdefault(span.pop("traceId"), [])
            if len(trace) < MAX_SPANS:
                trace.append({key: shorten(value) for key, value in span.items()})
    return {
        "window": {"start": start.isoformat(), "end": end.isoformat()},
        "lines": len(rows),
        "errors": kept,
        "errors_left_out": len(errors) - len(kept),
        "traces": traces,
    }


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--hours", type=float, default=24)
    parser.add_argument("--output", type=Path, required=True)
    args = parser.parse_args()

    import boto3

    end = datetime.now(UTC).replace(microsecond=0)
    start = end - timedelta(hours=args.hours) - OVERLAP
    logs: Logs = boto3.client("logs", region_name=REGION)  # pyright: ignore[reportUnknownMemberType]
    found = scan(logs, start, end)
    args.output.write_text(json.dumps(found))
    counts: Counter[str] = Counter()
    for error in found["errors"]:
        counts[error["log_group"]] += error["count"]
    report = [
        f"{found['lines']} error lines, {len(found['errors'])} distinct errors "
        f"from {start:%Y-%m-%dT%H:%MZ} to {end:%Y-%m-%dT%H:%MZ}",
        *(f"- `{group}`: {count}" for group, count in sorted(counts.items())),
    ]
    print("\n".join(report))
    for variable, text in (
        ("GITHUB_OUTPUT", f"errors={len(found['errors'])}"),
        ("GITHUB_STEP_SUMMARY", "\n".join(report)),
    ):
        if path := os.environ.get(variable):
            with open(path, "a") as file:
                file.write(text + "\n")


if __name__ == "__main__":
    main()
