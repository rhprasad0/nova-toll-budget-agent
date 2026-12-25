#!/usr/bin/env python3
"""Fail-closed boundaries for fixed-slot TollChat releases.

Artifact admission, approval, migrations, and Terraform backend locking remain
owned by the protected workflow. This additional gate limits each release phase.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import re
import sys
import time
from copy import deepcopy
from pathlib import Path
from typing import Any, cast
from zipfile import BadZipFile, ZipFile

try:
    from scripts import classify_deployment_error as diagnostics
    from scripts import cost_dashboard_release as cost_release
    from scripts import shared_packages
except ModuleNotFoundError:
    import classify_deployment_error as diagnostics
    import cost_dashboard_release as cost_release
    import shared_packages

# Review the environment expression again before updating this source pin.
AGENTCORE_SOURCE_SHA256 = (
    "57efe54c157f1e45779174a5bb6f416b7ab9b0ab2ef276ba23e8bb6a34b2e747"
)

SLOTS = ("blue", "green")
DESCRIPTOR_KEYS = {
    "release_id",
    "runtime_id",
    "runtime_key",
    "runtime_object_version",
    "runtime_sha256",
    "proxy_key",
    "proxy_object_version",
    "proxy_sha256",
    "runtime_environment",
    "proxy_environment",
    "asset_prefix",
}
CHECKS = {
    "readiness",
    "grounding",
    "guardrail",
    "redaction",
    "origin",
    "session",
    "identity",
    "assets",
}
SLOT_RESOURCES = {
    "aws_bedrockagentcore_agent_runtime.tollchat": {
        "agent_runtime_artifact",
        "environment_variables",
        "agent_runtime_version",
        "updated_at",
    },
    "aws_bedrockagentcore_agent_runtime_endpoint.tollchat": {
        "agent_runtime_version",
        "updated_at",
    },
    "aws_lambda_function.tollchat_proxy": {
        "s3_key",
        "s3_object_version",
        "source_code_hash",
        "environment",
        "version",
        "qualified_arn",
        "qualified_invoke_arn",
        "last_modified",
        "code_sha256",
        "source_code_size",
        "signing_job_arn",
        "signing_profile_version_arn",
    },
    "aws_lambda_alias.tollchat_live": {"function_version"},
}
ROUTING_RESOURCES = {
    "aws_cloudfront_distribution.site": {
        "origin",
        "etag",
        "last_modified_time",
        "status",
    },
    "aws_cloudfront_distribution.staging": {
        "origin",
        "etag",
        "last_modified_time",
        "status",
    },
    "aws_api_gateway_integration.tollchat_root": {"uri"},
    "aws_api_gateway_integration.tollchat_proxy": {"uri"},
    "aws_api_gateway_deployment.tollchat": {"id", "created_date", "triggers"},
    "aws_api_gateway_stage.tollchat": {"deployment_id"},
}
BOOTSTRAP_MOVES = {
    **{
        name: f'{name}["blue"]'
        for name in (
            *SLOT_RESOURCES,
            "aws_cloudwatch_log_group.tollchat_proxy",
            "aws_cloudwatch_log_metric_filter.proxy_failure",
            "aws_cloudwatch_metric_alarm.tollchat_proxy_errors",
            "aws_cloudwatch_metric_alarm.tollchat_proxy_failures",
            "aws_cloudwatch_metric_alarm.tollchat_proxy_latency",
            "aws_lambda_permission.tollchat_api",
            "aws_lambda_function_url.public_chat",
            "aws_lambda_permission.public_chat_url",
            "aws_lambda_permission.public_chat_invoke",
        )
    },
    **{
        f'aws_bedrockagentcore_resource_policy.tollchat["{name}"]': f'aws_bedrockagentcore_resource_policy.tollchat["blue-{name}"]'
        for name in ("runtime", "endpoint")
    },
}
BOOTSTRAP_FORGET = {
    f"aws_s3_object.{name}"
    for name in (
        "agentcore",
        "tollchat_proxy",
        "index",
        "chat",
        "faq",
        "privacy",
        "site_assets",
    )
}


class Rejected(ValueError):
    """Sanitized, fixed reason code; never include plan or response contents."""

    def __init__(self, reason: str, *details: str) -> None:
        super().__init__(reason)
        self.details = details


def require(value: bool, reason: str, item: dict[str, Any] | None = None) -> None:
    if not value:
        raise Rejected(reason, *([] if item is None else [describe(item)]))


def describe(item: dict[str, Any]) -> str:
    """Name a planned change for public logs: its address and fields, no values."""
    match = re.fullmatch(
        r"([a-z][a-z0-9_]*\.[A-Za-z_][A-Za-z0-9_-]*)(\[.*\])?",
        str(item.get("address")),
        re.DOTALL,
    )
    if match is None:
        address = "unknown_resource.unknown"
    elif match[2] is None or match[2] in {f'["{name}"]' for name in SLOTS}:
        address = match[0]
    else:
        address = f"{match[1]}[*]"
    change = item.get("change")
    values = cast(dict[str, Any], change) if isinstance(change, dict) else {}
    before, after = values.get("before"), values.get("after")
    if not isinstance(before, dict):
        return f"{address}: created"
    if not isinstance(after, dict):
        return f"{address}: deleted"
    fields = {
        field if re.fullmatch(r"[a-z][a-z0-9_]*", field) else "unknown_field"
        for field in changed(cast(dict[str, Any], before), cast(dict[str, Any], after))
    }
    return f"{address}: {', '.join(sorted(fields)) or 'metadata'}"


def report_rejection(error: BaseException, reason: str) -> None:
    """Print the only gate output that may leave the private runner log."""
    if isinstance(error, Rejected):
        for detail in error.details:
            print(f"deployment_gate_detail={detail}", file=sys.stderr)
    print(f"deployment_gate_reason={reason}", file=sys.stderr)


def digest(value: object) -> str:
    return hashlib.sha256(
        json.dumps(value, sort_keys=True, separators=(",", ":")).encode()
    ).hexdigest()


def descriptor(value: dict[str, Any]) -> dict[str, Any]:
    require(value.keys() >= DESCRIPTOR_KEYS, "descriptor_fields")
    result = {key: value[key] for key in DESCRIPTOR_KEYS}
    release = result["release_id"]
    require(
        isinstance(release, str)
        and re.fullmatch(r"[a-zA-Z0-9_-]{1,128}", release) is not None,
        "release_id",
    )
    require(result["asset_prefix"] == f"/releases/{release}", "asset_prefix")
    require(
        isinstance(result["runtime_id"], str)
        and re.fullmatch(
            r"nova_toll_v2(?:_development)?(?:_green)?-[A-Za-z0-9]+",
            result["runtime_id"],
        )
        is not None,
        "runtime_identity",
    )
    for kind, filename in (("runtime", "agentcore"), ("proxy", "chat-proxy")):
        require(
            result[f"{kind}_key"] == f"releases/{release}/{filename}.zip",
            "artifact_key",
        )
        require(
            isinstance(result[f"{kind}_object_version"], str)
            and result[f"{kind}_object_version"] not in ("", "null"),
            "artifact_version",
        )
    require(
        re.fullmatch(r"[a-f0-9]{64}", result["runtime_sha256"]) is not None,
        "artifact_hash",
    )
    require(
        re.fullmatch(r"[A-Za-z0-9+/]{43}=", result["proxy_sha256"]) is not None,
        "artifact_hash",
    )
    for key in ("runtime_environment", "proxy_environment"):
        require(
            isinstance(result[key], dict)
            and all(
                isinstance(k, str) and isinstance(v, str)
                for k, v in result[key].items()
            ),
            "configuration",
        )
    return result


def state(value: dict[str, Any]) -> None:
    require(
        value.get("active") in SLOTS and set(value.get("slots", {})) == set(SLOTS),
        "two_slots",
    )
    for name in SLOTS:
        descriptor(value["slots"][name])
    blue, green = (value["slots"][name] for name in SLOTS)
    require(
        blue["runtime_id"] != green["runtime_id"]
        and blue["release_id"] != green["release_id"],
        "slot_isolation",
    )


def desired(
    current: dict[str, Any],
    candidate: dict[str, Any] | None = None,
    *,
    promote: bool = False,
) -> dict[str, Any]:
    state(current)
    slots = {name: descriptor(value) for name, value in current["slots"].items()}
    active = current["active"]
    inactive = "green" if active == "blue" else "blue"
    if candidate is not None:
        require(
            not promote and candidate["runtime_id"] == slots[inactive]["runtime_id"],
            "slot_identity",
        )
        require(
            candidate["release_id"] != slots[active]["release_id"]
            and (
                candidate["release_id"] != slots[inactive]["release_id"]
                or descriptor(candidate) == slots[inactive]
            ),
            "release_reused",
        )
        slots[inactive] = descriptor(candidate)
    return {"active_slot": inactive if promote else active, "release_slots": slots}


def verify_serving(actual: dict[str, Any], expected: dict[str, Any]) -> None:
    for key in (
        "release_id",
        "proxy_arn",
        "proxy_version",
        "runtime_arn",
        "runtime_version",
        "endpoint",
    ):
        require(
            actual.get(key) == expected.get(key) and bool(actual.get(key)),
            "serving_identity",
        )
    require(
        actual.get("runtime_release_id") == expected["release_id"], "invoked_release"
    )


def verify_evidence(
    evidence: dict[str, Any],
    prepared: dict[str, Any],
    claim: str,
    now: float | None = None,
) -> None:
    state(prepared)
    require(
        bool(claim)
        and evidence.get("claim") == claim
        and evidence.get("state_sha256") == digest(prepared),
        "stale_evidence",
    )
    timestamp = evidence.get("checked_at")
    require(
        type(timestamp) is int
        and 0 <= (time.time() if now is None else now) - timestamp <= 900,
        "expired_evidence",
    )
    require(
        set(evidence.get("checks", {})) == CHECKS
        and all(v is True for v in evidence["checks"].values()),
        "candidate_checks",
    )
    inactive = "green" if prepared["active"] == "blue" else "blue"
    verify_serving(evidence.get("serving", {}), prepared["slots"][inactive])


def changed(before: dict[str, Any], after: dict[str, Any]) -> set[str]:
    return {
        key for key in before.keys() | after.keys() if before.get(key) != after.get(key)
    }


def has_unknown(value: object) -> bool:
    if isinstance(value, dict):
        return any(
            has_unknown(item) for item in cast(dict[str, object], value).values()
        )
    if isinstance(value, list):
        return any(has_unknown(item) for item in cast(list[object], value))
    if isinstance(value, bool):
        return value
    raise Rejected("unknown_shape")


def normalized_origins(values: list[dict[str, Any]]) -> list[dict[str, Any]]:
    result = deepcopy(values)
    # AWS provider 6.60 refreshes an omitted public-chat IP type as "".
    for origin in result:
        if origin["origin_id"] == "public-chat":
            for config in origin.get("custom_origin_config", []):
                if config.get("ip_address_type") in {None, ""}:
                    config.pop("ip_address_type", None)
    return result


def origins(
    before: list[dict[str, Any]], after: list[dict[str, Any]], *, api: str, prefix: str
) -> None:
    old, new = (
        {v["origin_id"]: v for v in normalized_origins(side)}
        for side in (before, after)
    )
    require(set(old) == set(new) == {"site", "documents", "public-chat"}, "origins")
    require(
        new["public-chat"]["domain_name"] == api
        and new["documents"]["origin_path"] == prefix,
        "route_target",
    )
    old["public-chat"]["domain_name"] = new["public-chat"]["domain_name"]
    old["documents"]["origin_path"] = new["documents"]["origin_path"]
    require(old == new, "shared_origin_changed")


def _validate_drift_entry(item: dict[str, Any], environment: str) -> None:
    change = item["change"]
    require(
        item["address"]
        in {
            "aws_cloudfront_distribution.site",
            "aws_cloudfront_distribution.staging",
            shared_packages.CHAT_ROUTES,
        }
        | cost_release.RESOURCES
        and item.get("mode") == "managed"
        and item.get("provider_name") == "registry.terraform.io/hashicorp/aws"
        and not any(key in item for key in ("previous_address", "deposed"))
        and change.get("importing") is None
        and change["actions"] == ["update"]
        and not has_unknown(change.get("after_unknown", {})),
        "incomplete_or_drift",
    )
    if item["address"] in cost_release.RESOURCES:
        try:
            cost_release.validate_drift(item, environment)
        except (ValueError, KeyError, TypeError) as error:
            raise Rejected("incomplete_or_drift") from error
        return
    if item["address"] == shared_packages.CHAT_ROUTES:
        try:
            shared_packages.validate_chat_drift(item, environment)
        except (ValueError, KeyError, TypeError) as error:
            raise Rejected("incomplete_or_drift") from error
        return
    before, after = (deepcopy(change[key]) for key in ("before", "after"))
    if before.get("etag") != after.get("etag"):
        try:
            shared_packages.validate_site_revision_drift(item, environment)
        except (ValueError, KeyError, TypeError) as error:
            raise Rejected("incomplete_or_drift") from error
        return
    for side in (before, after):
        side["origin"] = normalized_origins(side["origin"])
    require(before == after, "incomplete_or_drift")


def validate_drift(items: list[dict[str, Any]], environment: str) -> None:
    """The one drift rule: pull request plans and release plans both call it."""
    details: list[str] = []
    for item in items:
        try:
            _validate_drift_entry(item, environment)
        except (ValueError, KeyError, TypeError, AttributeError):
            details.append(describe(item))
    if details:
        raise Rejected("incomplete_or_drift", *details)


def validate_plan(
    plan: dict[str, Any],
    previous: dict[str, Any],
    phase: str,
    saved_plan: Path | None = None,
    package_evidence: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Gate the entire saved plan, including no-op moves and shared resources."""
    shared_packages.report(plan, phase)
    require(phase in {"prepare", "promote", "recover"}, "phase")
    state(previous)
    require(
        plan.get("errored") is False and plan.get("complete") is True,
        "incomplete_or_drift",
    )
    environment = next(
        (
            env
            for env, account in cost_release.ACCOUNTS.items()
            if f":{account}:" in previous["slots"][previous["active"]]["proxy_arn"]
        ),
        "",
    )
    if package_evidence is not None:
        shared_packages.check_evidence(package_evidence)
        require(
            package_evidence["environment"] == environment, "shared_package_evidence"
        )
        require(
            plan["variables"]["environment"]["value"] == environment,
            "shared_package_evidence",
        )
    validate_drift(plan.get("resource_drift", []), environment)
    variables = {key: item["value"] for key, item in plan["variables"].items()}
    slots, active = variables["release_slots"], variables["active_slot"]
    before_slots = {key: descriptor(value) for key, value in previous["slots"].items()}
    require(set(slots) == set(SLOTS) and active in SLOTS, "two_slots")
    for slot in slots.values():
        descriptor(slot)
    inactive = "green" if previous["active"] == "blue" else "blue"
    if package_evidence is not None:
        candidate_slot = previous["active"] if phase == "recover" else inactive
        require(
            slots[candidate_slot]["release_id"] == package_evidence["release"],
            "shared_package_evidence",
        )
    if phase == "prepare":
        require(
            active == previous["active"] and slots[active] == before_slots[active],
            "active_changed",
        )
        require(
            slots[inactive]["runtime_id"] == before_slots[inactive]["runtime_id"],
            "slot_identity",
        )
        require(
            slots[inactive]["release_id"] != before_slots[active]["release_id"]
            and (
                slots[inactive]["release_id"] != before_slots[inactive]["release_id"]
                or slots[inactive] == before_slots[inactive]
            ),
            "release_reused",
        )
    else:
        require(slots == before_slots and active == inactive, "routing_only")
    # Outputs are consumed as authority after apply; resource-only checks cannot
    # prevent a configuration change from forging a retained release identity.
    outputs = plan.get("output_changes", {})
    require("release_state" in outputs, "release_output")
    expected_state = deepcopy(previous)
    expected_state["active"] = active
    for name in SLOTS:
        expected_state["slots"][name].update(slots[name])
    expected_unknown: set[tuple[str, ...]] = set()
    if phase == "prepare":
        for field, resource, attribute in (
            (
                "runtime_version",
                "aws_bedrockagentcore_agent_runtime_endpoint.tollchat",
                "agent_runtime_version",
            ),
            ("proxy_version", "aws_lambda_alias.tollchat_live", "function_version"),
        ):
            matches = [
                item["change"]
                for item in plan.get("resource_changes", [])
                if item["address"] == f'{resource}["{inactive}"]'
            ]
            if matches:
                require(len(matches) == 1, "release_output")
                change = matches[0]
                if change.get("after_unknown", {}).get(attribute) is True:
                    expected_unknown.add(("slots", inactive, field))
                    expected_state["slots"][inactive][field] = None
                else:
                    expected_state["slots"][inactive][field] = change["after"][
                        attribute
                    ]

    def unknown_paths(
        value: object, path: tuple[str, ...] = ()
    ) -> set[tuple[str, ...]]:
        if isinstance(value, dict):
            return set[tuple[str, ...]]().union(
                *(
                    unknown_paths(child, (*path, key))
                    for key, child in cast(dict[str, object], value).items()
                )
            )
        require(type(value) is bool, "unknown_output")
        return {path} if value else set()

    for name, output in outputs.items():
        if name != "release_state":
            require(
                output["actions"] == ["no-op"]
                and output["before"] == output["after"]
                and not has_unknown(output.get("after_unknown", False)),
                "shared_output",
            )
            continue
        before_state = deepcopy(output["before"])
        if phase == "recover":
            # A failed routing apply can retain the pre-promotion output.
            require(before_state.get("active") in SLOTS, "release_output")
            before_state["active"] = previous["active"]
        require(
            before_state == previous
            and output["actions"] in (["no-op"], ["update"])
            and unknown_paths(output.get("after_unknown", False)) == expected_unknown,
            "release_output",
        )
        after_state = deepcopy(output["after"])
        for _, name, field in expected_unknown:
            require(after_state["slots"][name].get(field) is None, "release_output")
            after_state["slots"][name][field] = None
        require(after_state == expected_state, "release_output")

    seen: set[str] = set()
    count = 0
    for item in plan.get("resource_changes", []):
        address = item["address"]
        if "deposed" in item:
            # A failed create-before-destroy API deployment can leave its old
            # deployment in state. Only recovery may finish that exact cleanup.
            require(
                phase == "recover"
                and address == "aws_api_gateway_deployment.tollchat"
                and item.get("provider_name") == "registry.terraform.io/hashicorp/aws"
                and item.get("mode") == "managed"
                and item["change"]["actions"] == ["delete"]
                and "previous_address" not in item
                and "importing" not in item["change"],
                "deposed_resource",
            )
            api_ids = {
                resource["change"]["before"]["rest_api_id"]
                for resource in plan.get("resource_changes", [])
                if resource["address"]
                in {
                    "aws_api_gateway_integration.tollchat_root",
                    "aws_api_gateway_integration.tollchat_proxy",
                }
            }
            require(api_ids == {item["change"]["before"]["rest_api_id"]}, "deposed_api")
            key = address + ":" + item["deposed"]
            require(key not in seen, "moved_or_duplicate")
            seen.add(key)
            count += 1
            continue
        require(
            address not in seen
            and "previous_address" not in item
            and "deposed" not in item
            and "importing" not in item.get("change", {}),
            "moved_or_duplicate",
        )
        seen.add(address)
        change = item["change"]
        actions = change["actions"]
        if item.get("mode") == "data":
            require(actions in (["read"], ["no-op"]), "data_action")
            continue
        if address in shared_packages.VALIDATED_RESOURCES:
            require(phase == "prepare" or actions == ["no-op"], "phase_boundary", item)
            try:
                if address == "aws_lambda_function.costs":
                    cost_release.validate(item, environment, plan, package_evidence)
                else:
                    shared_packages.validate(item, plan, package_evidence)
            except (ValueError, KeyError, TypeError) as error:
                raise Rejected("shared_package_boundary", describe(item)) from error
            count += actions != ["no-op"]
            continue
        if (
            actions == ["no-op"]
            and address == "aws_cloudfront_function.public_chat_routes"
        ):
            try:
                shared_packages.validate_chat(
                    item,
                    environment,
                    legacy_recovery=(
                        phase == "recover"
                        and environment == "production"
                        and package_evidence is not None
                        and package_evidence["release"]
                        == shared_packages.LEGACY_RECOVERY_RELEASE
                    ),
                )
            except (ValueError, KeyError, TypeError) as error:
                raise Rejected("public_chat_code", describe(item)) from error
        if actions == ["no-op"]:
            require(
                item.get("provider_name")
                in {
                    "registry.terraform.io/hashicorp/aws",
                    "registry.terraform.io/cloudflare/cloudflare",
                },
                "provider",
            )
            require(change["before"] == change["after"], "false_noop")
            continue
        require(
            item.get("provider_name") == "registry.terraform.io/hashicorp/aws",
            "provider",
        )
        before: dict[str, Any] = change.get("before") or {}
        after: dict[str, Any] = change.get("after") or {}
        allow: set[str] = set()
        if phase == "prepare":
            if address in cost_release.RESOURCES:
                try:
                    cost_release.validate(item, environment, plan, package_evidence)
                except (ValueError, KeyError, TypeError) as error:
                    raise Rejected("cost_release_boundary", describe(item)) from error
                count += 1
                continue
            allow = next(
                (
                    fields
                    for name, fields in SLOT_RESOURCES.items()
                    if address == f'{name}["{inactive}"]'
                ),
                set[str](),
            )
            if address == "aws_cloudfront_function.public_chat_routes":
                try:
                    shared_packages.validate_chat(item, environment)
                except (ValueError, KeyError, TypeError) as error:
                    raise Rejected("public_chat_code", describe(item)) from error
                allow = {"code", "etag", "live_stage_etag", "status"}
            if address == "aws_cloudfront_distribution.staging":
                allow = {"origin", "etag", "last_modified_time", "status"}
            if address in {
                "aws_cloudfront_distribution.site",
                "aws_cloudfront_distribution.staging",
            } and before.get("ordered_cache_behavior") != after.get(
                "ordered_cache_behavior"
            ):
                try:
                    cost_release.routes(before, after, plan)
                except (ValueError, KeyError, TypeError) as error:
                    raise Rejected("cost_release_boundary", describe(item)) from error
                allow |= {
                    "ordered_cache_behavior",
                    "etag",
                    "last_modified_time",
                    "status",
                }
        else:
            allow = ROUTING_RESOURCES.get(address, set())
        require(bool(allow), "phase_boundary", item)
        require(
            actions == ["update"]
            or (
                phase != "prepare"
                and address == "aws_api_gateway_deployment.tollchat"
                and actions == ["create", "delete"]
            ),
            "action",
            item,
        )
        fields = changed(before, after)
        if (
            address == "aws_api_gateway_deployment.tollchat"
            and before.get("description") in {None, ""}
            and after.get("description") in {None, ""}
        ):
            # A replacement plans null for the provider's empty read-back default.
            fields.discard("description")
        require(fields <= allow, "field_boundary", item)
        unknown_values = deepcopy(change.get("after_unknown", {}))
        if address == f'aws_lambda_function.tollchat_proxy["{inactive}"]':
            target = slots[inactive]
            expected_environment = dict(
                target["proxy_environment"],
                RELEASE_ID=target["release_id"],
                AGENTCORE_RUNTIME_ARN=previous["slots"][inactive]["runtime_arn"],
                AGENTCORE_RUNTIME_ENDPOINT=previous["slots"][inactive]["endpoint"],
            )
            environment_unknown = unknown_values.pop("environment", [])
            if environment_unknown == [{"variables": True}]:
                require(
                    phase == "prepare" and after["environment"] == [{}],
                    "unknown_proxy_configuration",
                )
                require(saved_plan is not None, "proxy_source_proof")
                assert saved_plan is not None
                try:
                    with ZipFile(saved_plan) as archive:
                        names = archive.namelist()
                        source = "tfconfig/m-/agentcore.tf"
                        require(names.count(source) == 1, "proxy_source_proof")
                        require(
                            archive.getinfo(source).file_size == 28585,
                            "proxy_source_proof",
                        )
                        require(
                            not any(
                                Path(name).parent.as_posix() == "tfconfig/m-"
                                and (
                                    Path(name).name
                                    in {"override.tf", "override.tf.json"}
                                    or Path(name).name.endswith(
                                        ("_override.tf", "_override.tf.json")
                                    )
                                )
                                for name in names
                            ),
                            "proxy_source_proof",
                        )
                        require(
                            hashlib.sha256(archive.read(source)).hexdigest()
                            == AGENTCORE_SOURCE_SHA256,
                            "proxy_source_proof",
                        )
                except (BadZipFile, OSError) as error:
                    raise Rejected("proxy_source_proof") from error
            else:
                actual_environment = deepcopy(after["environment"][0]["variables"])
                actual_environment.pop("AGENTCORE_RUNTIME_VERSION", None)
                require(
                    actual_environment == expected_environment, "proxy_configuration"
                )
                require(
                    not has_unknown(environment_unknown)
                    or environment_unknown
                    == [{"variables": {"AGENTCORE_RUNTIME_VERSION": True}}],
                    "unknown_proxy_configuration",
                )
            require(
                after["s3_key"] == target["proxy_key"]
                and after["s3_object_version"] == target["proxy_object_version"]
                and after["source_code_hash"] == target["proxy_sha256"],
                "proxy_artifact",
            )
        if address == f'aws_bedrockagentcore_agent_runtime.tollchat["{inactive}"]':
            target = slots[inactive]
            require(
                after["environment_variables"]
                == dict(
                    target["runtime_environment"],
                    TOLLCHAT_RELEASE_ID=target["release_id"],
                ),
                "runtime_configuration",
            )
            expected_artifact = deepcopy(before["agent_runtime_artifact"])
            artifact = expected_artifact[0]["code_configuration"][0]["code"][0]["s3"][0]
            artifact.update(
                prefix=target["runtime_key"],
                version_id=target["runtime_object_version"],
            )
            require(
                after["agent_runtime_artifact"] == expected_artifact, "runtime_artifact"
            )
        unknown = {k for k, v in unknown_values.items() if has_unknown(v)}
        require(
            unknown <= allow
            and not (unknown & {"environment_variables", "origin", "uri"}),
            "unknown_target",
            item,
        )
        if address.startswith("aws_cloudfront_distribution."):
            target_slot = (
                (inactive if address.endswith(".staging") else previous["active"])
                if phase == "prepare"
                else (previous["active"] if address.endswith(".staging") else active)
            )
            target = slots[target_slot]
            # URLs are fixed slot identities, not candidate-supplied input.
            published = previous["slots"][target_slot]
            origins(
                before["origin"],
                after["origin"],
                api=published["proxy_url"].removeprefix("https://").rstrip("/"),
                prefix=target["asset_prefix"],
            )
        if address.startswith("aws_api_gateway_integration."):
            target = previous["slots"][active]["proxy_arn"] + ":live"
            require(
                after.get("uri")
                == before["uri"].replace(
                    previous["slots"][previous["active"]]["proxy_arn"] + ":live", target
                ),
                "private_target",
            )
        count += 1
    return {
        "phase": phase,
        "mutations": count,
        "inputs_sha256": digest({"release_slots": slots, "active_slot": active}),
    }


def validate_bootstrap(
    plan: dict[str, Any],
    approved_sha256: str,
    saved_plan: bytes,
    environment: str = "development",
) -> dict[str, Any]:
    """A separately human-reviewed *exact binary plan*, never an ordinary release."""
    require(
        re.fullmatch(r"[a-f0-9]{64}", approved_sha256) is not None
        and hashlib.sha256(saved_plan).hexdigest() == approved_sha256,
        "bootstrap_approval",
    )
    require(
        environment in {"development", "production"}
        and plan["variables"]["environment"]["value"] == environment,
        "bootstrap_environment",
    )
    require(
        plan.get("complete") is True
        and plan.get("errored") is False
        and not plan.get("resource_drift"),
        "incomplete_or_drift",
    )
    for item in plan.get("resource_changes", []):
        importing = item.get("change", {}).get("importing")
        if importing is not None:
            require(
                item["address"]
                == 'aws_bedrockagentcore_agent_runtime.tollchat["green"]'
                and importing.get("id")
                == plan["variables"]["release_slots"]["value"]["green"]["runtime_id"],
                "bootstrap_import",
            )
        if "previous_address" in item:
            require(
                BOOTSTRAP_MOVES.get(item["previous_address"]) == item["address"],
                "bootstrap_move",
            )
        if item["change"]["actions"] == ["forget"]:
            require(
                item["address"].split("[")[0] in BOOTSTRAP_FORGET, "bootstrap_forget"
            )
        require(
            "delete" not in item["change"]["actions"]
            or item["address"].split("[")[0]
            in {
                "aws_lambda_permission.tollchat_api",
                "aws_api_gateway_deployment.tollchat",
            },
            "bootstrap_delete",
        )
    return {"phase": "bootstrap", "saved_plan_sha256": approved_sha256}


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "phase", choices=["inputs", "bootstrap", "prepare", "promote", "recover"]
    )
    parser.add_argument("--plan", type=Path)
    parser.add_argument("--previous", type=Path)
    parser.add_argument("--saved-plan", type=Path)
    parser.add_argument("--approved-sha256")
    parser.add_argument("--package-evidence", type=Path)
    parser.add_argument(
        "--environment", choices=["development", "production"], default="development"
    )
    args = parser.parse_args()
    try:
        if args.phase == "inputs":
            require(args.previous is not None, "previous_state")
            print(
                json.dumps(
                    desired(json.loads(args.previous.read_text())), sort_keys=True
                )
            )
            return 0
        require(args.plan is not None, "saved_plan")
        plan = json.loads(args.plan.read_text())
        if args.phase == "bootstrap":
            if args.saved_plan is None or args.approved_sha256 is None:
                raise Rejected("bootstrap_approval")
            result = validate_bootstrap(
                plan,
                args.approved_sha256,
                args.saved_plan.read_bytes(),
                args.environment,
            )
        else:
            require(args.previous is not None, "previous_state")
            require(args.package_evidence is not None, "shared_package_evidence")
            package_evidence = json.loads(args.package_evidence.read_text())
            require(
                package_evidence["environment"] == args.environment,
                "shared_package_evidence",
            )
            result = validate_plan(
                plan,
                json.loads(args.previous.read_text()),
                args.phase,
                args.saved_plan,
                package_evidence,
            )
        print(json.dumps(result, sort_keys=True))
        return 0
    except (Rejected, KeyError, TypeError, ValueError, OSError) as error:
        reason = (
            str(error)
            if isinstance(error, ValueError) and str(error) in diagnostics.GATE_REASONS
            else "gate_rejected"
        )
        report_rejection(error, reason)
        print("blue-green gate: rejected", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
