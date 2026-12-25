"""The road feeds beside the tolls (#1039), read from root infra/'s plans."""

import importlib.util
import json
from typing import Any

import pytest

from tests.infrastructure_support import REPO_ROOT

Plan = dict[str, dict[str, Any]]
FUNCTION = "aws_lambda_function.road_feed_fetcher[0]"
RAW = "arn:aws:s3:::nova-toll-raw-903859731897"


def fetcher_feeds() -> dict[str, dict[str, Any]]:
    path = REPO_ROOT / "v2/lambdas/fetcher/handler.py"
    spec = importlib.util.spec_from_file_location("road_feed_handler", path)
    assert spec and spec.loader
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module.FEEDS


def scheduled(plan: Plan) -> dict[str, str]:
    prefix = "aws_cloudwatch_event_target.road_feed["
    return {
        json.loads(target["input"])["feeds"][0]: address.removeprefix(prefix)[1:-2]
        for address, target in plan.items()
        if address.startswith(prefix)
    }


def test_every_scheduled_road_feed_can_be_polled_and_stored(
    foundation_development_plan: Plan,
) -> None:
    plan = foundation_development_plan
    feeds = scheduled(plan)
    assert "travel-times" in feeds
    variables = plan[FUNCTION]["environment"][0]["variables"]
    policy = {
        statement["sid"]: statement
        for statement in plan["data.aws_iam_policy_document.road_feed_fetcher[0]"][
            "statement"
        ]
    }
    for feed, key in feeds.items():
        assert feed == key
        config = fetcher_feeds()[feed]
        parameter = variables[config["token_param_env"]]
        assert any(
            arn.endswith(f":903859731897:parameter{parameter}")
            for arn in policy["ReadTokens"]["resources"]
        )
        assert f"{RAW}/raw/feed={feed}/*" in policy["PutRawObjects"]["resources"]
        tick = config["tick_minutes"]
        minutes = "*" if tick == 1 else f"0/{tick}"
        rule = plan[f'aws_cloudwatch_event_rule.road_feed["{feed}"]']
        assert rule["schedule_expression"] == f"cron({minutes} * * * ? *)"
    assert set(policy["PutRawObjects"]["resources"]) == {
        f"{RAW}/raw/feed={feed}/*" for feed in feeds
    }


def test_a_road_feed_failure_is_mailed_and_never_starts_a_toll_repair(
    foundation_development_plan: Plan,
) -> None:
    from dashboard.alarm_issues import REMEDIATED_ALARMS
    from factory import remediate

    plan = foundation_development_plan
    assert plan[FUNCTION]["function_name"] != remediate.FETCHER
    assert plan[FUNCTION]["memory_size"] == 512
    for feed in scheduled(plan):
        alarm = plan[f'aws_cloudwatch_metric_alarm.road_feed_stale["{feed}"]']
        assert alarm["alarm_name"] not in REMEDIATED_ALARMS
        assert (alarm["metric_name"], alarm["dimensions"]) == (
            "PollSuccess",
            {"feed": feed},
        )
        assert alarm["treat_missing_data"] == "breaching"
    invoke = plan["aws_lambda_function_event_invoke_config.road_feed_fetcher[0]"]
    assert invoke["maximum_retry_attempts"] == 0


def test_production_collects_no_road_feeds(foundation_production_plan: Plan) -> None:
    assert not [
        address for address in foundation_production_plan if "road_feed" in address
    ]


@pytest.mark.parametrize(
    ("environment", "gigabytes"), [("development", 200), ("production", 10)]
)
def test_the_raw_bucket_alarm_leaves_room_for_a_year_of_road_feeds(
    foundation_plans: dict[str, Plan], environment: str, gigabytes: int
) -> None:
    alarm = foundation_plans[environment][
        'aws_cloudwatch_metric_alarm.bucket_storage["raw"]'
    ]
    assert alarm["threshold"] == gigabytes * 1024**3
