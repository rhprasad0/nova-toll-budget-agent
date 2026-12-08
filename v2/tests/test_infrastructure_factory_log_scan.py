"""The nightly log scan's role, read from root infra/'s development plan."""

import json
from typing import Any

from factory import log_scan


def test_the_log_scan_role_queries_only_the_groups_the_scan_reads(
    foundation_development_plan: dict[str, dict[str, Any]],
) -> None:
    policy = json.loads(
        foundation_development_plan["aws_iam_role_policy.factory_log_scan[0]"]["policy"]
    )
    query, read = policy["Statement"]
    assert query["Action"] == "logs:StartQuery"
    assert query["Resource"] == [
        f"arn:aws:logs:us-east-1:903859731897:log-group:{prefix}*"
        for prefix in (*log_scan.RUNTIMES, *log_scan.LAMBDAS)
    ]
    assert read["Action"] == ["logs:DescribeLogGroups", "logs:GetQueryResults"]
