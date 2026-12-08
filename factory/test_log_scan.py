import json
from datetime import UTC, datetime
from typing import Any

import pytest

from factory import log_scan

START = datetime(2026, 12, 5, tzinfo=UTC)
END = datetime(2026, 12, 6, tzinfo=UTC)
RUNTIME = "/aws/bedrock-agentcore/runtimes/nova_toll_v2_development-x-preview"
COSTS = "/aws/lambda/tollchat-v2-cost-publisher-dev"


class FakeLogs:
    def __init__(
        self,
        runtime: list[dict[str, str]],
        lambdas: list[dict[str, str]],
        spans: list[dict[str, str]],
        status: str = "Complete",
    ) -> None:
        self.rows = {"RUNTIME": runtime, "LAMBDA": lambdas, "SPANS": spans}
        self.status = status
        self.queries: list[str] = []

    def get_paginator(self, name: str) -> "FakeLogs":
        assert name == "describe_log_groups"
        return self

    def paginate(self, logGroupNamePrefix: str) -> list[dict[str, Any]]:
        names = [n for n in (RUNTIME, COSTS) if n.startswith(logGroupNamePrefix)]
        return [{"logGroups": [{"logGroupName": name} for name in names]}]

    def start_query(
        self,
        *,
        logGroupNames: list[str],
        startTime: int,
        endTime: int,
        queryString: str,
        limit: int,
    ) -> dict[str, str]:
        assert startTime < endTime and limit <= 10000
        self.queries.append(queryString)
        if "traceId in" in queryString:
            return {"queryId": "SPANS"}
        return {"queryId": "RUNTIME" if logGroupNames == [RUNTIME] else "LAMBDA"}

    def get_query_results(self, queryId: str) -> dict[str, Any]:
        rows = [
            [{"field": key, "value": value} for key, value in row.items()]
            for row in self.rows[queryId]
        ]
        return {"status": self.status, "results": rows}


def scan(logs: FakeLogs) -> dict[str, Any]:
    return log_scan.scan(logs, START, END, sleep=lambda _: None)


def cost_failure(second: int, request: str) -> dict[str, str]:
    stamp = f"2026-12-05T08:17:{second:02}.957Z"
    return {
        "@timestamp": f"2026-12-05 08:17:{second:02}.957",
        "@log": f"903859731897:{COSTS}",
        "@message": f"[WARNING]\t{stamp}\t{request}\tCOST_SOURCE_FAILED status=429\n",
        "@ptr": "x",
    }


def test_repeats_fold_into_one_error_and_failing_requests_bring_their_spans() -> None:
    runtime = {
        "@timestamp": "2026-12-05 21:14:50.376",
        "@log": f"903859731897:{RUNTIME}",
        "scope.name": "agent_tools.current_price_domain",
        "attributes.exceptionType": "OperationalError",
        "traceId": "6b147ec61996f1c106e40d4b4d0074eb",
    }
    span = {
        "@timestamp": "2026-12-05 21:14:51.000",
        "traceId": runtime["traceId"],
        "name": "chat",
        "status.code": "OK",
    }
    repeats = [
        cost_failure(11, "a9d399a1-65f5-420c-93a6-2ecf701140f0"),
        cost_failure(12, "ee6a4e37-65f5-420c-93a6-2ecf701140f0"),
    ]
    logs = FakeLogs([runtime], repeats, [span])
    found = scan(logs)
    assert found["lines"] == 3
    tool, costs = found["errors"]
    assert tool["error"] == {
        "scope.name": "agent_tools.current_price_domain",
        "attributes.exceptionType": "OperationalError",
    }
    assert (costs["log_group"], costs["count"]) == (COSTS, 2)
    assert (costs["first"], costs["last"]) == (
        "2026-12-05 08:17:11.957", "2026-12-05 08:17:12.957",
    )  # fmt: skip
    assert [s["name"] for s in found["traces"][runtime["traceId"]]] == ["chat"]


def test_a_quiet_window_finds_nothing_and_asks_for_no_traces() -> None:
    logs = FakeLogs([], [], [])
    assert scan(logs)["errors"] == []
    assert len(logs.queries) == 2


def test_a_flood_stays_within_what_the_kickoff_carries_and_says_what_it_left_out() -> (
    None
):
    rows = [
        cost_failure(1, "a9d399a1-65f5-420c-93a6-2ecf701140f0")
        | {"@message": f"[ERROR] kind{'x' * n} {'y' * 5000}"}
        for n in range(log_scan.MAX_ERRORS + 5)
    ]
    found = scan(FakeLogs([], rows, []))
    assert len(found["errors"]) == log_scan.MAX_ERRORS
    assert found["errors_left_out"] == 5
    assert len(json.dumps(found)) < 60000


def test_runtime_queries_never_return_a_whole_message() -> None:
    for text in (log_scan.RUNTIME_ERRORS, log_scan.TRACE_SPANS):
        fields = text.split("|")[0]
        assert "fields" in fields and "@message" not in fields


def test_a_failed_query_fails_the_scan() -> None:
    with pytest.raises(SystemExit, match="ended Failed"):
        scan(FakeLogs([], [], [], status="Failed"))
