"""The credential-free plan, and the check that keeps shared-resource changes out of releases."""

import shutil
from pathlib import Path
from typing import Any

import pytest

from scripts import infrastructure_plan

ROOT = Path(__file__).resolve().parents[2]
RUNTIME = 'aws_bedrockagentcore_agent_runtime.tollchat["green"]'


def test_release_check_blocks_the_rate_limit_change_that_stranded_delivery(
    tmp_path: Path, development_plan: dict[str, dict[str, Any]]
) -> None:
    """PR #697 passed every check, then delivery rejected it as phase_boundary."""
    (tmp_path / "v2").mkdir()
    shutil.copytree(
        ROOT / "v2/infra",
        tmp_path / "v2/infra",
        ignore=shutil.ignore_patterns(".terraform", "build"),
    )
    for name in ("v2/agent", "v2/analytics", "infra"):
        (tmp_path / name).symlink_to(ROOT / name, target_is_directory=True)
    environment = tmp_path / "v2/infra/environment.tf"
    source = environment.read_text()
    assert "local.is_production ? 20 : 10" in source
    environment.write_text(
        source.replace("local.is_production ? 20 : 10", "local.is_production ? 20 : 20")
    )
    changed = infrastructure_plan.planned(tmp_path)

    waf = "aws_wafv2_web_acl.public_chat"
    assert infrastructure_plan.blocked(development_plan, changed, set()) == {
        waf: {"rule"}
    }
    assert not infrastructure_plan.blocked(development_plan, changed, {waf})


def test_release_check_admits_only_what_the_gate_has_a_path_for() -> None:
    site = "aws_cloudfront_distribution.site"
    loader = "aws_lambda_function.loader"
    alarm = "aws_cloudwatch_metric_alarm.costs_errors"
    base: dict[str, dict[str, Any]] = {
        RUNTIME: {"environment_variables": {"A": "1"}},
        site: {"ordered_cache_behavior": [], "price_class": "PriceClass_100"},
        loader: {"timeout": 90},
    }

    def blocked(address: str, **fields: object) -> dict[str, set[str]]:
        head = {**base, address: {**base.get(address, {}), **fields}}
        return infrastructure_plan.blocked(base, head, set())

    # Both plans share their release inputs, so a slot difference is configuration.
    assert blocked(RUNTIME, environment_variables={"A": "2"})
    assert blocked(loader, timeout=900) == {loader: {"timeout"}}
    assert blocked(site, price_class="PriceClass_All") == {site: {"price_class"}}
    assert not blocked(site, ordered_cache_behavior=[{"path_pattern": "/costs.html"}])
    assert not blocked(alarm, threshold=1)
    assert infrastructure_plan.blocked(base, {}, set()).keys() == base.keys()


def test_listed_addresses_are_read_one_per_line(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    record = tmp_path / "applied"
    record.write_text("# applied by hand\naws_wafv2_web_acl.public_chat\n\n")
    monkeypatch.setattr(infrastructure_plan, "ADMINISTRATOR_APPLIED", record)

    assert infrastructure_plan.administrator_applied() == {
        "aws_wafv2_web_acl.public_chat"
    }


def test_a_listed_address_must_be_removed_once_it_no_longer_changes() -> None:
    waf = "aws_wafv2_web_acl.public_chat"
    base: dict[str, dict[str, Any]] = {RUNTIME: {"a": "1"}, waf: {"rule": "10"}}
    head: dict[str, dict[str, Any]] = {RUNTIME: {"a": "1"}, waf: {"rule": "20"}}
    listed = {RUNTIME, waf, "aws_lambda_function.removed_long_ago"}

    assert infrastructure_plan.stale(base, head, listed) == [
        RUNTIME,
        "aws_lambda_function.removed_long_ago",
    ]
    assert infrastructure_plan.stale(base, head, {waf}) == []
    assert infrastructure_plan.stale({}, {waf: {}}, {waf}) == []


def test_the_committed_list_names_nothing_the_plan_no_longer_changes(
    development_plan: dict[str, dict[str, Any]],
) -> None:
    listed = infrastructure_plan.administrator_applied()
    assert listed <= development_plan.keys()
