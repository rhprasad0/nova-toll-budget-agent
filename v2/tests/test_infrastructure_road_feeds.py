"""The road feeds beside the tolls (#1039), read from root infra/'s plans."""

import importlib.util
import json
from types import ModuleType
from typing import Any

import pytest

from tests.infrastructure_support import REPO_ROOT

Plan = dict[str, dict[str, Any]]
FUNCTION = "aws_lambda_function.road_feed_fetcher[0]"
RAW = "arn:aws:s3:::nova-toll-raw-903859731897"


def fetcher_module() -> ModuleType:
    path = REPO_ROOT / "v2/lambdas/fetcher/handler.py"
    spec = importlib.util.spec_from_file_location("road_feed_handler", path)
    assert spec and spec.loader
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def event_of(target: dict[str, Any]) -> dict[str, Any]:
    (transformer,) = target["input_transformer"]
    assert transformer["input_paths"] == {"time": "$.time"}
    fired = json.dumps("2026-12-17T14:06:41Z")
    return json.loads(transformer["input_template"].replace("<time>", fired))


def scheduled(plan: Plan) -> dict[str, str]:
    prefix = "aws_cloudwatch_event_target.road_feed["
    return {
        event_of(target)["feeds"][0]: address.removeprefix(prefix)[1:-2]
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
        target = plan[f'aws_cloudwatch_event_target.road_feed["{feed}"]']
        assert event_of(target)["time"] == "2026-12-17T14:06:41Z"
        config = fetcher_module().FEEDS[feed]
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


def test_one_lost_road_poll_starts_its_own_repair_and_silence_is_mailed(
    foundation_development_plan: Plan,
) -> None:
    from factory import remediate

    plan = foundation_development_plan
    function = plan[FUNCTION]
    assert function["function_name"] == remediate.ROADS.fetcher
    assert function["memory_size"] == 512
    assert set(remediate.ROADS.feeds) == set(scheduled(plan))
    lost = plan["aws_cloudwatch_metric_alarm.road_feed_fetcher_errors[0]"]
    assert lost["metric_name"] == "AsyncEventsDropped"
    assert lost["dimensions"] == {"FunctionName": remediate.ROADS.fetcher}
    assert (lost["statistic"], lost["threshold"]) == ("Sum", 1)
    invoke = plan["aws_lambda_function_event_invoke_config.road_feed_fetcher[0]"]
    assert invoke["maximum_retry_attempts"] == 1
    assert invoke["maximum_event_age_in_seconds"] >= 180
    assert (lost["period"], lost["treat_missing_data"]) == (300, "notBreaching")
    for feed in scheduled(plan):
        silent = plan[f'aws_cloudwatch_metric_alarm.road_feed_stale["{feed}"]']
        assert silent["dimensions"] == {"feed": feed}
        assert silent["treat_missing_data"] == "breaching"


def test_the_road_fetcher_can_list_and_has_time_to_backfill(
    foundation_development_plan: Plan,
) -> None:
    plan = foundation_development_plan
    reserve = fetcher_module().BACKFILL_RESERVE_MILLIS / 1000
    assert reserve + 30 <= plan[FUNCTION]["timeout"] < 120
    (listing,) = (
        statement
        for statement in plan["data.aws_iam_policy_document.road_feed_fetcher[0]"][
            "statement"
        ]
        if statement["actions"] == ["s3:ListBucket"]
    )
    assert listing["resources"] == [RAW]
    (condition,) = listing["condition"]
    assert set(condition["values"]) == {f"raw/feed={f}/*" for f in scheduled(plan)}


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
