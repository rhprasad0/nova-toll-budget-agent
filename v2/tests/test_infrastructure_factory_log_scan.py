"""The nightly log scan's role, read from root infra/'s development plan."""

import json
from typing import Any

from factory import log_scan, remediate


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


def test_the_remediation_role_can_only_read_and_invoke_the_fetchers(
    foundation_development_plan: dict[str, dict[str, Any]],
) -> None:
    trust = foundation_development_plan[
        "data.aws_iam_policy_document.factory_remediate_assume[0]"
    ]
    (statement,) = trust["statement"]
    assert statement["actions"] == ["sts:AssumeRoleWithWebIdentity"]
    claims = "token.actions.githubusercontent.com"
    assert {
        condition["variable"]: condition["values"]
        for condition in statement["condition"]
        if condition["test"] == "StringEquals"
    } == {
        f"{claims}:aud": ["sts.amazonaws.com"],
        f"{claims}:sub": [
            "repo:rhprasad0@91573985/nova-toll-budget-agent@1306930324:environment:factory"
        ],
        f"{claims}:job_workflow_ref": [
            "rhprasad0/nova-toll-budget-agent/.github/workflows/factory-remediate.yml@refs/heads/main"
        ],
    }
    raw = foundation_development_plan["aws_iam_role_policy.factory_remediate[0]"]
    logs, metrics, function = json.loads(raw["policy"])["Statement"]
    assert logs["Resource"] == [
        f"arn:aws:logs:us-east-1:903859731897:log-group:{group}:*"
        for group in (
            remediate.TOLLS.logs,
            remediate.ROADS.logs,
            remediate.TOLLS.loader_logs,
        )
    ]
    assert metrics["Action"] == [
        "cloudwatch:GetMetricStatistics",
        "cloudwatch:DescribeAlarms",
    ]
    assert function["Action"] == [
        "lambda:GetFunctionConfiguration",
        "lambda:GetFunctionConcurrency",
        "lambda:InvokeFunction",
    ]
    assert function["Resource"] == [
        f"arn:aws:lambda:us-east-1:903859731897:function:{pipeline.fetcher}"
        for pipeline in (remediate.TOLLS, remediate.ROADS)
    ]
