"""What v2/infra resolves to for development, read from a credential-free plan.

These assert on planned values, so they fail when the deployed behavior would
change and pass through renames, reformatting and refactors. IAM policy text
is unknown at plan time and stays in the text-based tests.
"""

import json
from typing import Any

import pytest

Plan = dict[str, dict[str, Any]]
ERRORS = ("AWS/Lambda", "Errors", "Sum", 300, 1, "GreaterThanOrEqualToThreshold")
QUEUED = (
    "AWS/SQS",
    "ApproximateNumberOfMessagesVisible",
    "Maximum",
    300,
    1,
    "GreaterThanOrEqualToThreshold",
)


def retries(target: dict[str, Any]) -> tuple[int, int]:
    (policy,) = target["retry_policy"]
    return policy["maximum_retry_attempts"], policy["maximum_event_age_in_seconds"]


def test_job_network_rules_are_exactly_the_reviewed_ones(
    development_plan: Plan,
) -> None:
    rules = {
        address.split(".", 1)[1]: (
            value["ip_protocol"],
            value["from_port"],
            value["to_port"],
            value["cidr_ipv4"]
            or value.get("referenced_security_group_id")
            or value.get("prefix_list_id")
            or value.get("security_group_id"),
        )
        for address, value in development_plan.items()
        if address.startswith("aws_vpc_security_group_") and "loader" in address
    }
    assert not [
        address
        for address, value in development_plan.items()
        if address.startswith("aws_vpc_security_group_")
        and value["ip_protocol"] == "-1"
    ]
    https, postgres = ("tcp", 443, 443), ("tcp", 5432, 5432)
    assert rules == {
        "loader_to_eventbridge": (*https, "sg-eventbridge"),
        "loader_to_rds": (*postgres, "sg-rds"),
        "loader_to_s3": (*https, "pl-s3"),
        "rds_from_loader": (*postgres, "sg-rds"),
    }


def test_every_failure_queue_is_encrypted_and_kept_for_fourteen_days(
    development_plan: Plan,
) -> None:
    queues = {
        address: value
        for address, value in development_plan.items()
        if address.startswith("aws_sqs_queue.")
    }
    assert {address.split(".")[1] for address in queues} >= {
        "invoke_failure",
        "delivery_failure",
    }
    for address, queue in queues.items():
        assert queue["sqs_managed_sse_enabled"] is True, address
        assert queue["message_retention_seconds"] == 1209600, address


def test_raw_objects_reach_the_loader_with_bounded_retries(
    development_plan: Plan,
) -> None:
    pattern = json.loads(
        development_plan["aws_cloudwatch_event_rule.raw_objects"]["event_pattern"]
    )
    assert pattern["source"] == ["aws.s3"]
    assert pattern["detail-type"] == ["Object Created"]
    assert pattern["detail"]["object"]["key"] == [
        {"prefix": "raw/feed=i95/"},
        {"prefix": "raw/feed=i66/"},
    ]
    target = development_plan["aws_cloudwatch_event_target.loader"]
    assert retries(target) == (185, 86400)
    invoke = development_plan["aws_lambda_function_event_invoke_config.loader"]
    assert invoke["maximum_retry_attempts"] == 2
    assert invoke["maximum_event_age_in_seconds"] == 21600


@pytest.mark.parametrize(
    ("address", "signal", "missing", "dimensions"),
    [
        (
            "loader_errors",
            ERRORS,
            "notBreaching",
            {"FunctionName": "toll-v2-pricing-loader-dev"},
        ),
        (
            'failure_queues["invoke"]',
            QUEUED,
            "notBreaching",
            {"QueueName": "toll-v2-pricing-loader-invoke-failure-dev"},
        ),
        (
            'failure_queues["delivery"]',
            QUEUED,
            "notBreaching",
            {"QueueName": "toll-v2-pricing-loader-delivery-failure-dev"},
        ),
        (
            'freshness["i95"]',
            ("NovaToll", "V2LoadSuccess", "Sum", 600, 3, "LessThanThreshold"),
            "breaching",
            {"Environment": "development", "feed": "i95"},
        ),
        (
            'freshness["i66"]',
            ("NovaToll", "V2LoadSuccess", "Sum", 600, 3, "LessThanThreshold"),
            "breaching",
            {"Environment": "development", "feed": "i66"},
        ),
    ],
)
def test_job_alarm_watches_its_signal(
    development_plan: Plan,
    address: str,
    signal: tuple[str, str, str, int, int, str],
    missing: str,
    dimensions: dict[str, str],
) -> None:
    alarm = development_plan[f"aws_cloudwatch_metric_alarm.{address}"]
    assert (
        alarm["namespace"],
        alarm["metric_name"],
        alarm["statistic"],
        alarm["period"],
        alarm["evaluation_periods"],
        alarm["comparison_operator"],
    ) == signal
    assert alarm["threshold"] == 1
    assert alarm["treat_missing_data"] == missing
    assert alarm["dimensions"] == dimensions


def test_text_matching_infrastructure_assertions_only_shrink() -> None:
    """A text match passes when behavior breaks and fails on reformatting."""
    from pathlib import Path

    uses = sum(
        path.read_text().count(helper)
        for path in Path(__file__).parent.glob("test_*.py")
        if path != Path(__file__)
        for helper in ("assert_assignment(", "terraform_block(")
    )
    assert uses <= 118, (
        "Assert on the development_plan fixture's planned values instead of "
        "adding assert_assignment or terraform_block text matches."
    )


def test_both_runtime_slots_run_on_platform_v2(development_plan: Plan) -> None:
    assert {
        address: value["platform_version"]
        for address, value in development_plan.items()
        if address.startswith("aws_bedrockagentcore_agent_runtime.tollchat[")
    } == {
        'aws_bedrockagentcore_agent_runtime.tollchat["blue"]': "V2",
        'aws_bedrockagentcore_agent_runtime.tollchat["green"]': "V2",
    }


def test_the_turn_deadline_ends_before_the_chat_proxy_gives_up(
    development_plan: Plan,
) -> None:
    from agent.toll_agent import TURN_DEADLINE_SECONDS

    proxies = [
        value["timeout"]
        for address, value in development_plan.items()
        if address.startswith("aws_lambda_function.tollchat_proxy")
    ]
    assert proxies
    for timeout in proxies:
        assert timeout >= TURN_DEADLINE_SECONDS + 5, (
            "Lower TURN_DEADLINE_SECONDS in v2/agent/toll_agent.py below the chat proxy timeout"
        )


@pytest.mark.parametrize(
    ("plan_name", "reader"),
    [
        ("development_plan", "pricing_reader_development"),
        ("production_plan", "pricing_reader"),
    ],
)
def test_the_markets_publisher_runs_alone_every_five_minutes(
    request: pytest.FixtureRequest, plan_name: str, reader: str
) -> None:
    plan: Plan = request.getfixturevalue(plan_name)
    function = plan["aws_lambda_function.markets[0]"]
    assert function["reserved_concurrent_executions"] == 1
    assert function["timeout"] == 300
    (environment,) = function["environment"]
    assert environment["variables"]["DB_USER"] == reader
    assert environment["variables"]["MARKETS_KEY"] == "releases/live/markets.json"

    rule = plan["aws_cloudwatch_event_rule.markets[0]"]
    assert (rule["schedule_expression"], rule["state"]) == (
        "rate(5 minutes)",
        "ENABLED",
    )
    invoke = plan["aws_lambda_function_event_invoke_config.markets[0]"]
    assert invoke["maximum_retry_attempts"] == 0

    alarm = plan["aws_cloudwatch_metric_alarm.markets_errors[0]"]
    assert alarm["dimensions"] == {"FunctionName": function["function_name"]}
    assert (alarm["evaluation_periods"], alarm["datapoints_to_alarm"]) == (3, 3)
    assert alarm["alarm_actions"]


@pytest.mark.parametrize("plan_name", ["development_plan", "production_plan"])
def test_the_markets_publisher_reaches_only_the_database_and_s3(
    request: pytest.FixtureRequest, plan_name: str
) -> None:
    plan: Plan = request.getfixturevalue(plan_name)
    rules = {
        address.split(".", 1)[1]: (
            value["ip_protocol"],
            value["from_port"],
            value["to_port"],
            value.get("referenced_security_group_id")
            or value.get("prefix_list_id")
            or value.get("security_group_id"),
        )
        for address, value in plan.items()
        if address.startswith("aws_vpc_security_group_") and "markets" in address
    }
    assert rules == {
        "markets_to_rds[0]": ("tcp", 5432, 5432, "sg-rds"),
        "markets_to_s3[0]": ("tcp", 443, 443, "pl-s3"),
        "rds_from_markets[0]": ("tcp", 5432, 5432, "sg-rds"),
    }


def test_production_releases_can_read_the_markets_publisher_but_only_change_its_code(
    foundation_production_plan: Plan,
) -> None:
    def statements(name: str) -> list[dict[str, Any]]:
        policy = foundation_production_plan[f"aws_iam_role_policy.{name}[0]"]["policy"]
        return json.loads(policy)["Statement"]

    planner = statements("production_markets_plan")
    delivery = statements("production_markets_delivery")
    assert delivery[:-1] == planner
    assert delivery[-1]["Action"] == ["lambda:UpdateFunctionCode"]
    assert "-dev" not in json.dumps(delivery)
    assert "903859731897" not in json.dumps(delivery)
    for statement in planner:
        for action in statement["Action"]:
            assert action.split(":")[1].startswith(("Get", "List", "Describe"))


def test_the_rate_limit_counts_every_api_request_not_only_posts(
    development_plan: Plan,
) -> None:
    (rule,) = [
        rule
        for rule in development_plan["aws_wafv2_web_acl.public_chat"]["rule"]
        if rule["name"] == "rate-limit-chat-and-reset"
    ]
    (scope,) = rule["statement"][0]["rate_based_statement"][0]["scope_down_statement"]
    (match,) = scope["byte_match_statement"]
    assert scope["and_statement"] == []
    assert match["field_to_match"][0]["uri_path"] == [{}]
    assert (match["positional_constraint"], match["search_string"]) == (
        "STARTS_WITH",
        "/api/",
    )
