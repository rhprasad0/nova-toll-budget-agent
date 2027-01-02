"""Credential-free release boundary and recovery rehearsal."""

import base64
import hashlib
import json
import os
import re
import sys
from collections.abc import Callable, Iterable
from copy import deepcopy
from pathlib import Path
from typing import Any, NoReturn
from unittest.mock import MagicMock, Mock
from urllib.parse import urljoin

import pytest

from scripts import blue_green as gate
from scripts import release_blue_green as delivery
from scripts import shared_packages


def shared_fixture(bundle: Path, environment: str = "development") -> dict[str, Any]:
    files: list[dict[str, str]] = []
    for name in ("loader", "publisher", "markets"):
        path = bundle / f"v2/infra/build/{name}.zip"
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(name.encode())
        files.append(
            {
                "path": f"v2/infra/build/{name}.zip",
                "sha256": hashlib.sha256(name.encode()).hexdigest(),
            }
        )
    delivery.write(
        bundle / "release-manifest.json", {"commit_sha": "a" * 40, "files": files}
    )
    return shared_packages.from_bundle(
        bundle, environment, shared_packages.ACCOUNTS[environment], "a" * 40
    )


@pytest.mark.parametrize("separate_bundle", [False, True])
@pytest.mark.parametrize("phase", ["prepare", "promote", "recover"])
def test_plan_package_paths_are_workspace_independent(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, separate_bundle: bool, phase: str
) -> None:
    terraform = Mock(return_value='{"resource_changes": []}')
    monkeypatch.setattr(delivery, "terraform", terraform)
    monkeypatch.setattr(gate, "validate_plan", Mock())
    compatibility = Mock()
    monkeypatch.setattr(shared_packages, "compatibility", compatibility)
    monkeypatch.setenv("GITHUB_SHA", "a" * 40)
    delivery.configure("development")
    for workspace in ("bootstrap", "trusted", "release-overlay"):
        bundle = tmp_path / workspace
        root = bundle / "v2/infra"
        if separate_bundle:
            bundle = bundle / "release-overlay"
        packages = bundle / "v2/infra/build"
        packages.mkdir(parents=True)
        for name in ("loader", "publisher", "markets"):
            (packages / f"{name}.zip").write_bytes(name.encode())
        expected = shared_fixture(bundle)
        delivery.plan(
            root,
            bundle,
            tmp_path / "foundation.json",
            tmp_path,
            phase,
            previous(),
            {},
            expected,
        )
        if phase == "prepare":
            compatibility.assert_called_with(
                bundle,
                expected,
                previous()["slots"]["blue"]["release_id"],
                changing=False,
            )
        else:
            compatibility.assert_not_called()
        args = terraform.call_args_list[-2].args
        assert {arg for arg in args[1:] if arg.startswith("-var=")} == {
            "-var=loader_package_path=build/loader.zip",
            "-var=publisher_package_path=build/publisher.zip",
            "-var=markets_package_path=build/markets.zip",
        }
        for name in ("loader", "publisher", "markets"):
            assert (root / "build" / f"{name}.zip").read_bytes() == name.encode()


def slot(name: str, release: str) -> dict[str, Any]:
    return {
        "release_id": release,
        "runtime_id": "nova_toll_v2_development"
        + ("_green" if name == "green" else "")
        + "-123",
        "runtime_key": f"releases/{release}/agentcore.zip",
        "runtime_object_version": "runtime-object-1",
        "runtime_sha256": "a" * 64,
        "proxy_key": f"releases/{release}/chat-proxy.zip",
        "proxy_object_version": "proxy-object-1",
        "proxy_sha256": base64.b64encode(b"a" * 32).decode(),
        "runtime_environment": {"DB_USER": "agent"},
        "proxy_environment": {"SESSION_TABLE_NAME": "sessions"},
        "asset_prefix": f"/releases/{release}",
        "runtime_arn": f"arn:aws:bedrock-agentcore:us-east-1:903859731897:runtime/{name}",
        "runtime_version": "3",
        "endpoint": "preview",
        "proxy_arn": f"arn:aws:lambda:us-east-1:903859731897:function:{name}",
        "proxy_version": "7",
        "proxy_url": f"https://{name}.lambda-url.us-east-1.on.aws/",
    }


def previous(environment: str = "development") -> dict[str, Any]:
    result = {
        "active": "blue",
        "slots": {"blue": slot("blue", "release1"), "green": slot("green", "release0")},
    }
    if environment == "production":
        return json.loads(json.dumps(result).replace("903859731897", "920534282028"))
    return result


def plan(
    inputs: dict[str, Any],
    changes: Iterable[dict[str, Any]] = (),
    prior: dict[str, Any] | None = None,
) -> dict[str, Any]:
    before = prior or previous()
    after = deepcopy(before)
    if "release_slots" in inputs:
        after["active"] = inputs["active_slot"]
        for name, descriptor in inputs["release_slots"].items():
            after["slots"][name].update(descriptor)
    return {
        "complete": True,
        "errored": False,
        "resource_drift": [],
        "variables": {key: {"value": value} for key, value in inputs.items()},
        "resource_changes": list(changes),
        "output_changes": {
            "release_state": {
                "actions": ["update"] if before != after else ["no-op"],
                "before": before,
                "after": after,
                "after_unknown": False,
            }
        },
    }


def change(
    address: str,
    before: dict[str, Any],
    after: dict[str, Any],
    actions: list[str] | None = None,
    unknown: dict[str, Any] | None = None,
) -> dict[str, Any]:
    return {
        "address": address,
        "mode": "managed",
        "provider_name": "registry.terraform.io/hashicorp/aws",
        "change": {
            "actions": actions or ["update"],
            "before": before,
            "after": after,
            "after_unknown": unknown or {},
        },
    }


def test_two_successive_releases_preserve_active_descriptor() -> None:
    state = previous()
    for inactive, release in (("green", "release2"), ("blue", "release3")):
        original = deepcopy(state)
        candidate = slot(inactive, release)
        inputs = gate.desired(state, candidate)
        gate.validate_plan(plan(inputs, prior=state), state, "prepare")
        assert inputs["release_slots"][state["active"]] == gate.descriptor(
            original["slots"][state["active"]]
        )
        state["slots"][inactive] = candidate
        promotion = gate.desired(state, promote=True)
        gate.validate_plan(plan(promotion, prior=state), state, "promote")
        state["active"] = promotion["active_slot"]


@pytest.mark.parametrize(
    "address",
    [
        'aws_lambda_function.tollchat_proxy["blue"]',
        "aws_cloudfront_distribution.site",
        "aws_cloudfront_function.public_chat_routes",
        "aws_iam_role.tollchat_runtime",
        "aws_security_group.tollchat_runtime",
        "aws_lambda_function.loader",
    ],
)
def test_preparation_rejects_active_and_shared_mutations(address: str) -> None:
    before = previous()
    candidate = gate.desired(before, slot("green", "release2"))
    with pytest.raises(gate.Rejected):
        gate.validate_plan(
            plan(
                candidate, [change(address, {"memory_size": 256}, {"memory_size": 512})]
            ),
            before,
            "prepare",
        )


@pytest.mark.parametrize(
    "fault",
    [
        None,
        "old_code",
        "new_code",
        "identity",
        "runtime",
        "unknown_code",
        "action",
        "production",
        "promote",
        "recover",
    ],
)
def test_only_reviewed_development_chat_annotation_transition(
    fault: str | None,
) -> None:
    code = (
        Path(__file__).resolve().parents[1] / "agent/public-api-gate.js"
    ).read_text()
    # The reviewed change adds exactly one JSDoc line to the original handler.
    original = code.split("\n", 1)[1]
    before = previous()
    if fault == "production":
        for value in before["slots"].values():
            value["proxy_arn"] = value["proxy_arn"].replace(
                "903859731897", "920534282028"
            )
    phase = fault if fault in {"promote", "recover"} else "prepare"
    inputs = (
        gate.desired(before, slot("green", "release2"))
        if phase == "prepare"
        else gate.desired(before, promote=True)
    )
    config = {
        "name": "tollchat-v2-public-chat-routes-dev",
        "arn": "arn:aws:cloudfront::903859731897:function/tollchat-v2-public-chat-routes-dev",
        "runtime": "cloudfront-js-2.0",
        "publish": True,
        "code": original,
        "etag": "old",
        "live_stage_etag": "old",
        "status": "DEPLOYED",
    }
    updated = dict(config, code=code, etag=None, live_stage_etag=None, status=None)
    mutation = change(
        "aws_cloudfront_function.public_chat_routes",
        config,
        updated,
        unknown={"etag": True, "live_stage_etag": True, "status": True},
    )
    if fault == "old_code":
        config["code"] = original + "\n"
    elif fault == "new_code":
        updated["code"] = code + "\n"
    elif fault == "identity":
        config["name"] = updated["name"] = "another-function"
    elif fault == "runtime":
        updated["runtime"] = "cloudfront-js-1.0"
    elif fault == "unknown_code":
        mutation["change"]["after_unknown"]["code"] = True
    elif fault == "action":
        mutation["change"]["actions"] = ["delete", "create"]
    document = plan(inputs, [mutation], prior=before)
    if fault is None:
        assert gate.validate_plan(document, before, phase)["mutations"] == 1
    else:
        with pytest.raises(gate.Rejected):
            gate.validate_plan(document, before, phase)


@pytest.mark.parametrize("phase", ["promote", "recover"])
def test_routing_phases_reject_rebuilds_and_unrelated_changes(phase: str) -> None:
    before = previous()
    with pytest.raises(gate.Rejected):
        gate.validate_plan(
            plan(
                gate.desired(before, promote=True),
                [
                    change(
                        'aws_lambda_function.tollchat_proxy["green"]',
                        {"source_code_hash": "old"},
                        {"source_code_hash": "new"},
                    )
                ],
            ),
            before,
            phase,
        )


def test_moves_are_bootstrap_only_even_when_noop() -> None:
    before = previous()
    name = "aws_lambda_function.tollchat_proxy"
    moved = change(name + '["blue"]', {}, {}, ["no-op"])
    moved["previous_address"] = name
    with pytest.raises(gate.Rejected):
        gate.validate_plan(
            plan(gate.desired(before, slot("green", "release2")), [moved]),
            before,
            "prepare",
        )
    bootstrap = plan({"environment": "development"}, [moved])
    import hashlib

    raw = b"reviewed saved plan"
    gate.validate_bootstrap(bootstrap, hashlib.sha256(raw).hexdigest(), raw)
    moved["previous_address"] = "aws_lambda_function.loader"
    with pytest.raises(gate.Rejected):
        gate.validate_bootstrap(bootstrap, hashlib.sha256(raw).hexdigest(), raw)


def test_identity_rejects_primary_fallback_and_wrong_invoked_release() -> None:
    expected = slot("green", "release2")
    serving = {
        key: expected[key]
        for key in (
            "release_id",
            "proxy_arn",
            "proxy_version",
            "runtime_arn",
            "runtime_version",
            "endpoint",
        )
    }
    serving["runtime_release_id"] = expected["release_id"]
    gate.verify_serving(serving, expected)
    for key in ("release_id", "proxy_version", "runtime_arn", "runtime_release_id"):
        with pytest.raises(gate.Rejected):
            gate.verify_serving(dict(serving, **{key: "blue"}), expected)
    prepared = previous()
    prepared["slots"]["green"] = expected
    record = {
        "claim": "claim-1",
        "state_sha256": gate.digest(prepared),
        "checked_at": 1000,
        "checks": {key: True for key in gate.CHECKS},
        "serving": serving,
    }
    gate.verify_evidence(record, prepared, "claim-1", 1050)
    for now, claim in ((2000, "claim-1"), (1050, "claim-2"), (999, "claim-1")):
        with pytest.raises(gate.Rejected):
            gate.verify_evidence(record, prepared, claim, now)


@pytest.mark.parametrize(
    "outcomes,expected_calls,expected_recovery",
    [
        ([False, False], 1, "recovered"),
        ([False, True, False, True, True], 0, "not_attempted"),
        ([False, True, False, True, False], 1, "recovered"),
        ([True, True, True, True, False], 1, "recovered"),
        ([True, True, True, False, True], 1, "recovered"),
        ([True, False, False], 1, "recovered"),
        ([True] * 5, 0, "not_attempted"),
    ],
)
def test_observation_resets_failures_and_restores_at_most_once(
    outcomes: list[bool], expected_calls: int, expected_recovery: str
) -> None:
    probes = iter(outcomes)
    calls: list[str] = []
    waits: list[float] = []
    result = delivery.observe(
        lambda: next(probes),
        lambda: calls.append("restore") or True,
        sleep=waits.append,
        clock=lambda: 0,
    )
    assert len(calls) == expected_calls
    assert result["recovery"] == expected_recovery
    assert all(value == 60 for value in waits)
    if calls:
        assert result["deployment"] == "failed"
    else:
        assert result["deployment"] == "succeeded"


def test_restore_failure_and_probe_exception_stay_failed() -> None:
    def fail() -> NoReturn:
        raise RuntimeError("private detail")

    result = delivery.observe(fail, fail, sleep=lambda _: None, clock=lambda: 0)
    assert result == {
        "deployment": "failed",
        "recovery": "failed",
        "probes": [False, False],
    }
    assert "private detail" not in json.dumps(result)


def test_stale_recovery_does_not_plan(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    prepared = previous()
    newer = deepcopy(prepared)
    newer["slots"]["green"] = slot("green", "newer")
    monkeypatch.setattr(delivery, "current", Mock(return_value=(newer, {})))
    monkeypatch.setattr(
        delivery, "plan", Mock(side_effect=AssertionError("stale recovery planned"))
    )
    with pytest.raises(gate.Rejected, match="stale_recovery"):
        delivery.recover(
            tmp_path, tmp_path, tmp_path, tmp_path, prepared, shared_fixture(tmp_path)
        )


def test_old_and_candidate_pages_keep_their_immutable_assets() -> None:
    source = b'<script src="/chat.mjs"></script><img src="/assets/logo.png">'
    blue = delivery.render_asset("index.html", source, "blue1")
    green = delivery.render_asset("index.html", source, "green1")
    assert (
        b"/releases/blue1/chat.mjs" in blue
        and b"/releases/blue1/assets/logo.png" in blue
    )
    assert (
        b"/releases/green1/chat.mjs" in green
        and b"/releases/green1/assets/logo.png" in green
    )
    script = delivery.render_asset(
        "assets/commute-map.mjs", b'fetch("/assets/coverage.json")', "green1"
    )
    assert b"/releases/green1/assets/coverage.json" in script
    site = (Path(__file__).parents[1] / "infra/site.tf").read_text()
    assert site.count('target_origin_id           = "documents"') == 2
    assert site.count('path_pattern           = "/releases/*"') == 2


def test_released_chat_module_dependencies_resolve_to_uploaded_assets() -> None:
    agent = Path(__file__).parents[1] / "agent"
    prefix = "https://example.test/releases/green1/"
    for source, destination in (
        ("public_chat.mjs", "chat.mjs"),
        ("assets/commute-map.mjs", "assets/commute-map.mjs"),
    ):
        original = (agent / source).read_bytes()
        rendered = delivery.render_asset(destination, original, "green1").decode()
        references = re.findall(r"[\"\']((?:\./|/releases/)[^\"\']+)[\"\']", rendered)
        assert references
        for reference in references:
            url = urljoin(prefix + destination, reference)
            assert url.startswith(prefix)
            assert (agent / url.removeprefix(prefix)).is_file(), url


@pytest.mark.parametrize(
    "field", ["active", "runtime_arn", "proxy_url", "release_id", "runtime_version"]
)
def test_prepare_rejects_forged_release_outputs(field: str) -> None:
    before = previous()
    saved = plan(gate.desired(before, slot("green", "release2")))
    output = saved["output_changes"]["release_state"]["after"]
    if field == "active":
        output["active"] = "green"
    else:
        output["slots"]["green"][field] = "forged"
    with pytest.raises(gate.Rejected, match="release_output"):
        gate.validate_plan(saved, before, "prepare")


def test_outputs_allow_only_actual_candidate_version_unknowns() -> None:
    before = previous()
    saved = plan(
        gate.desired(before, slot("green", "release2")),
        [
            change(
                'aws_lambda_alias.tollchat_live["green"]',
                {"function_version": "7"},
                {},
                unknown={"function_version": True},
            )
        ],
    )
    output = saved["output_changes"]["release_state"]
    del output["after"]["slots"]["green"]["proxy_version"]
    output["after_unknown"] = {"slots": {"green": {"proxy_version": True}}}
    gate.validate_plan(saved, before, "prepare")
    output["after_unknown"]["slots"]["blue"] = {"proxy_version": True}
    with pytest.raises(gate.Rejected, match="release_output"):
        gate.validate_plan(saved, before, "prepare")


def test_private_preview_output_cannot_redirect_probes() -> None:
    before = previous()
    saved = plan(gate.desired(before, slot("green", "release2")))
    saved["output_changes"]["private_preview"] = {
        "actions": ["update"],
        "before": {"origin": "trusted"},
        "after": {"origin": "untrusted"},
        "after_unknown": False,
    }
    with pytest.raises(gate.Rejected, match="shared_output"):
        gate.validate_plan(saved, before, "prepare")


@pytest.mark.parametrize(
    "field,value",
    [("ContentType", "application/octet-stream"), ("CacheControl", "no-store")],
)
def test_existing_upload_requires_browser_metadata(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, field: str, value: str
) -> None:
    import hashlib

    source = tmp_path / "chat.mjs"
    source.write_bytes(b"export {}")
    metadata = {
        "VersionId": "version1",
        "ChecksumSHA256": base64.b64encode(
            hashlib.sha256(source.read_bytes()).digest()
        ).decode(),
        "ContentType": "text/javascript",
        "CacheControl": "immutable",
    }

    def head(*args: str) -> dict[str, str]:
        return metadata

    monkeypatch.setattr(delivery, "aws", head)
    delivery.upload(source, "bucket", "key", "text/javascript", "immutable")
    metadata[field] = value
    with pytest.raises(gate.Rejected, match="immutable_metadata"):
        delivery.upload(source, "bucket", "key", "text/javascript", "immutable")


@pytest.mark.parametrize("has_scorecard", [False, True])
def test_scorecard_is_checked_with_its_retained_release(
    monkeypatch: pytest.MonkeyPatch, has_scorecard: bool
) -> None:
    monkeypatch.setattr(delivery, "environment", "development")
    prefix = "/releases/release2"
    index = f'<link href="{prefix}/assets/evals.css">'.encode()
    if has_scorecard:
        index += b'<a href="/release-dashboard">Release</a>'
    scorecard = f'<link href="{prefix}/assets/releases.css">'.encode()
    payloads = {
        prefix + "/index.html": index,
        prefix + "/assets/releases.html": scorecard,
        prefix + "/assets/evals.css": b"body {}",
        prefix + "/assets/releases.css": b"svg {}",
    }
    observed: list[str] = []
    wrong_route = False

    def request(
        jar: object, path: str, *, expected_cache_control: str | None = None
    ) -> tuple[int, str, bytes]:
        observed.append(path)
        source = (
            prefix + "/index.html"
            if path == "/"
            else prefix + "/assets/releases.html"
            if path == "/release-dashboard"
            else path
        )
        body = (
            b"wrong"
            if wrong_route and path == "/release-dashboard"
            else payloads[source]
        )
        content_type = "text/html" if source.endswith(".html") else "text/css"
        return 200, content_type, body

    def head(*args: str) -> dict[str, str]:
        body = payloads["/" + args[args.index("--key") + 1]]
        return {
            "ChecksumSHA256": base64.b64encode(hashlib.sha256(body).digest()).decode()
        }

    monkeypatch.setattr(delivery.checks, "request", request)
    monkeypatch.setattr(delivery, "aws", head)
    delivery.assets(slot("green", "release2"), document=True)
    assert ("/release-dashboard" in observed) == has_scorecard
    assert (prefix + "/assets/releases.css" in observed) == has_scorecard
    if has_scorecard:
        wrong_route = True
        with pytest.raises(gate.Rejected, match="candidate_release_document"):
            delivery.assets(slot("green", "release2"), document=True)


def test_scorecard_is_uploaded_to_the_immutable_release(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    commit = "a" * 40
    sources = {
        "v2/infra/build/agentcore.zip": b"runtime",
        "v2/infra/build/chat-proxy.zip": b"proxy",
        "v2/agent/assets/releases.html": b'<link href="/assets/releases.css">',
        "v2/agent/assets/releases.css": b"svg {}",
    }
    for name, body in sources.items():
        path = tmp_path / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(body)
    delivery.write(
        tmp_path / "release-manifest.json",
        {
            "commit_sha": commit,
            "files": [
                {"path": name, "sha256": hashlib.sha256(body).hexdigest()}
                for name, body in sources.items()
            ],
        },
    )
    uploaded: dict[str, bytes] = {}

    def upload(
        path: Path, bucket: str, key: str, kind: str, cache: str
    ) -> dict[str, str]:
        uploaded[key] = path.read_bytes()
        return {
            "VersionId": "version1",
            "ChecksumSHA256": base64.b64encode(
                hashlib.sha256(uploaded[key]).digest()
            ).decode(),
        }

    monkeypatch.setenv("GITHUB_SHA", commit)
    monkeypatch.setattr(delivery, "upload", upload)
    delivery.prepare_descriptor(tmp_path, previous())
    assert (
        uploaded[f"releases/{commit}/assets/releases.html"]
        == f'<link href="/releases/{commit}/assets/releases.css">'.encode()
    )
    assert uploaded[f"releases/{commit}/assets/releases.css"] == b"svg {}"


@pytest.mark.parametrize(
    ("environment", "markets", "home"),
    [
        ("development", True, b"markets page"),
        ("development", False, b"chat page"),
        ("production", True, b"markets page"),
        ("production", False, b"chat page"),
    ],
)
def test_the_homepage_is_the_markets_page_when_the_release_holds_it(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    environment: str,
    markets: bool,
    home: bytes,
) -> None:
    commit = "a" * 40
    sources = {
        "v2/infra/build/agentcore.zip": b"runtime",
        "v2/infra/build/chat-proxy.zip": b"proxy",
        "v2/agent/dev_chat.html": b"chat page",
    } | ({"v2/agent/markets.html": b"markets page"} if markets else {})
    for name, body in sources.items():
        path = tmp_path / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(body)
    delivery.write(
        tmp_path / "release-manifest.json",
        {
            "commit_sha": commit,
            "files": [
                {"path": name, "sha256": hashlib.sha256(body).hexdigest()}
                for name, body in sources.items()
            ],
        },
    )
    uploaded: dict[str, bytes] = {}

    def upload(
        path: Path, bucket: str, key: str, kind: str, cache: str
    ) -> dict[str, str]:
        uploaded[key] = path.read_bytes()
        return {"VersionId": "version1", "ChecksumSHA256": "A" * 43 + "="}

    monkeypatch.setenv("GITHUB_SHA", commit)
    monkeypatch.setattr(delivery, "upload", upload)
    delivery.configure(environment)
    try:
        delivery.prepare_descriptor(tmp_path, previous(environment))
    finally:
        delivery.configure("development")
    assert uploaded[f"releases/{commit}/index.html"] == home


def test_assets_reject_correct_bytes_with_wrong_mime(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import hashlib

    page = b'<script src="/releases/release2/chat.mjs"></script>'
    script = b"export {}"

    def request(jar: object, path: str) -> tuple[int, str, bytes]:
        return (
            200,
            "text/html" if path.endswith(".html") else "application/octet-stream",
            page if path.endswith(".html") else script,
        )

    def head(*args: str) -> dict[str, str]:
        body = page if args[args.index("--key") + 1].endswith(".html") else script
        return {
            "ChecksumSHA256": base64.b64encode(hashlib.sha256(body).digest()).decode()
        }

    monkeypatch.setattr(delivery.checks, "request", request)
    monkeypatch.setattr(delivery, "aws", head)
    with pytest.raises(gate.Rejected, match="asset_content"):
        delivery.assets(slot("green", "release2"))


@pytest.mark.parametrize(
    "host",
    ["dev.tollchat.ai", "tollchat.ai", "api-vpce.execute-api.us-east-1.amazonaws.com"],
)
def test_session_cookie_uses_current_probe_host(
    host: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    import http.cookiejar

    monkeypatch.setattr(delivery.checks, "profile_site", "https://" + host)
    jar = http.cookiejar.CookieJar()
    cookie = http.cookiejar.Cookie(
        0,
        delivery.checks.COOKIE,
        "opaque",
        None,
        False,
        host,
        False,
        False,
        "/",
        True,
        True,
        None,
        True,
        None,
        None,
        {"HttpOnly": ""},
        False,
    )
    jar.set_cookie(cookie)
    assert delivery.checks.token(jar) == "opaque"
    cookie.domain_specified = True
    with pytest.raises(delivery.checks.CheckFailure):
        delivery.checks.token(jar)


def test_output_known_version_must_match_alias_and_noop_is_supported() -> None:
    before = previous()
    gate.validate_plan(plan(gate.desired(before)), before, "prepare")
    saved = plan(
        gate.desired(before, slot("green", "release2")),
        [
            change(
                'aws_lambda_alias.tollchat_live["green"]',
                {"function_version": "7"},
                {"function_version": "8"},
            )
        ],
    )
    with pytest.raises(gate.Rejected, match="release_output"):
        gate.validate_plan(saved, before, "prepare")
    saved["output_changes"]["release_state"]["after"]["slots"]["green"][
        "proxy_version"
    ] = "8"
    gate.validate_plan(saved, before, "prepare")


def test_recovery_accepts_pre_promotion_output_after_partial_apply() -> None:
    prepared = previous()
    promoted = dict(prepared, active="green")
    saved = plan(gate.desired(promoted, promote=True), prior=prepared)
    gate.validate_plan(saved, promoted, "recover")
    saved["output_changes"]["release_state"]["before"] = deepcopy(prepared)
    saved["output_changes"]["release_state"]["before"]["slots"]["blue"][
        "proxy_version"
    ] = "wrong"
    with pytest.raises(gate.Rejected, match="release_output"):
        gate.validate_plan(saved, promoted, "recover")


@pytest.mark.parametrize(
    "scenario,expected",
    [
        ("compatibility_failure", ("failed", "not_attempted", "blue")),
        ("tampered_package", ("failed", "not_attempted", "blue")),
        ("shared_preparation_failure", ("failed", "not_attempted", "blue")),
        ("shared_readback_failure", ("failed", "recovered", "blue")),
        ("healthy", ("succeeded", "not_attempted", "green")),
        ("invalid_candidate", ("failed", "not_attempted", "blue")),
        ("post_promotion_failure", ("failed", "recovered", "blue")),
        ("partial_switch", ("failed", "recovered", "blue")),
        ("restore_failure", ("failed", "failed", "green")),
        ("final_state_failure", ("failed", "not_attempted", "unverified")),
        ("stale_cutover", ("failed", "not_attempted", "blue")),
        ("changed_candidate", ("failed", "not_attempted", "blue")),
        ("unhealthy_after_approval", ("failed", "not_attempted", "blue")),
    ],
)
@pytest.mark.parametrize("target", ["development", "production"])
def test_complete_release_state_machine(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    scenario: str,
    expected: tuple[str, str, str],
    target: str,
) -> None:
    import hashlib
    import sys

    if target == "development" and scenario in {
        "stale_cutover",
        "changed_candidate",
        "unhealthy_after_approval",
    }:
        pytest.skip("Production approval boundary only")
    monkeypatch.setattr(
        delivery,
        "save_resume_pointer",
        Mock(return_value={"key": "record", "version_id": "record-v1"}),
    )
    initial = previous(target)
    claim = "12:1" if target == "development" else "12"
    monkeypatch.setenv("CANARY_ARTIFACT_ID", "42")
    monkeypatch.setenv("CANARY_ARTIFACT_DIGEST", "sha256:" + "a" * 64)
    account = "903859731897" if target == "development" else "920534282028"
    role = (
        "nova-toll-v2-development-delivery"
        if target == "development"
        else "nova-toll-production-deploy"
    )
    prepared = deepcopy(initial)
    prepared["slots"]["green"] = slot("green", "a" * 40)
    if target == "production":
        prepared = json.loads(
            json.dumps(prepared).replace("903859731897", "920534282028")
        )
    live = deepcopy(initial)
    serial = 10
    applied: list[str] = []
    probe_calls: list[str] = []
    work = tmp_path / "work"
    work.mkdir()
    saved = work / "prepare.tfplan"
    saved.write_bytes(b"approved-preparation")
    packages = tmp_path / "v2/infra/build"
    packages.mkdir(parents=True)
    for name in ("loader", "publisher"):
        (packages / f"{name}.zip").write_bytes(name.encode())
    expected_packages = shared_fixture(tmp_path, target)
    monkeypatch.setattr(
        shared_packages,
        "compatibility",
        Mock(return_value={"baseline": "release1", "status": "reviewed"}),
    )
    monkeypatch.setattr(
        delivery, "package_evidence", Mock(return_value=expected_packages)
    )
    monkeypatch.setattr(
        delivery,
        "shared_readiness",
        Mock(return_value=dict.fromkeys(shared_packages.FUNCTIONS, "verified")),
    )
    delivery.configure(target)
    delivery.stage_packages(tmp_path, tmp_path, expected_packages)
    if scenario == "compatibility_failure":
        monkeypatch.setattr(
            shared_packages,
            "compatibility",
            Mock(side_effect=ValueError("shared_compatibility")),
        )
    if scenario == "tampered_package":
        (tmp_path / "build/loader.zip").write_bytes(b"tampered")
        # Production stages verified bytes before validating the saved plan;
        # model tampering after staging and before the final byte check.
        if target == "production":
            monkeypatch.setattr(delivery, "stage_packages", Mock())
    if scenario in {"shared_preparation_failure", "shared_readback_failure"}:
        statuses = dict.fromkeys(shared_packages.FUNCTIONS, "unknown")
        verified = dict.fromkeys(shared_packages.FUNCTIONS, "verified")

        def readback(_expected: dict[str, Any], *, wait: bool = True) -> dict[str, str]:
            return (
                verified
                if scenario == "shared_readback_failure" and "promote" not in applied
                else statuses
            )

        monkeypatch.setattr(delivery, "shared_readiness", readback)
    delivery.write(
        work / "context.json",
        {
            "claim": claim,
            "previous": initial,
            "identity": {"lineage": "test-lineage", "serial": serial},
            "inputs": gate.desired(initial, prepared["slots"]["green"]),
            "plan_sha256": hashlib.sha256(saved.read_bytes()).hexdigest(),
            "shared_packages": expected_packages,
        },
    )

    def current(_root: Path) -> tuple[dict[str, Any], dict[str, Any]]:
        if scenario == "final_state_failure" and len(probe_calls) == 5:
            raise gate.Rejected("state_unavailable")
        return deepcopy(live), {"lineage": "test-lineage", "serial": serial}

    monkeypatch.setattr(delivery, "current", current)

    def terraform(_root: Path, *args: str) -> str:
        nonlocal serial
        if args[0] == "show":
            document = plan(
                gate.desired(initial, prepared["slots"]["green"]), prior=initial
            )
            document["variables"]["environment"] = {"value": target}
            document["prior_state"] = {
                "values": {"outputs": {"release_state": {"value": initial}}}
            }
            document["variables"]["foundation"] = {"value": {"vpc_id": "fixed"}}
            return json.dumps(document)
        assert args[0] == "apply"
        if target == "production":
            for name in ("loader", "publisher"):
                assert (_root / "build" / f"{name}.zip").read_bytes() == name.encode()
        phase = Path(args[-1]).stem
        applied.append(phase)
        if phase == "prepare":
            live.update(deepcopy(prepared))
        elif phase == "promote":
            live["active"] = "green"
            serial += 1
            if scenario == "partial_switch":
                raise gate.Rejected("terraform_failed")
        else:
            assert phase == "recover"
            if scenario == "restore_failure":
                raise gate.Rejected("terraform_failed")
            live.update(deepcopy(prepared))
        serial += 1
        return ""

    monkeypatch.setattr(delivery, "terraform", terraform)

    def planned(
        _root: Path,
        _bundle: Path,
        _foundation: Path,
        _work: Path,
        phase: str,
        before: dict[str, Any],
        inputs: dict[str, Any],
        _expected: dict[str, Any],
    ) -> Path:
        gate.validate_plan(plan(inputs, prior=before), before, phase)
        result = work / (phase + ".tfplan")
        result.write_bytes(phase.encode())
        return result

    monkeypatch.setattr(delivery, "plan", planned)
    monkeypatch.setattr(
        delivery,
        "aws",
        Mock(
            return_value={
                "Account": account,
                "Arn": f"arn:aws:sts::{account}:assumed-role/{role}/test",
            }
        ),
    )
    monkeypatch.setattr(delivery, "wait_routing", Mock(return_value=None))
    monkeypatch.setattr(delivery, "readiness", Mock(return_value=None))
    monkeypatch.setattr(delivery, "private_probe", Mock(return_value=None))
    monkeypatch.setattr(delivery, "assets", Mock(return_value=None))
    monkeypatch.setattr(
        delivery, "upload", Mock(return_value={"VersionId": "record-v1"})
    )

    candidate_checks = 0

    def candidate(state: dict[str, Any], claim: str) -> dict[str, Any]:
        nonlocal candidate_checks
        candidate_checks += 1
        if scenario == "invalid_candidate" or (
            scenario == "unhealthy_after_approval" and candidate_checks == 2
        ):
            raise gate.Rejected("serving_identity")
        serving = {
            key: state["slots"]["green"][key]
            for key in (
                "release_id",
                "proxy_arn",
                "proxy_version",
                "runtime_arn",
                "runtime_version",
                "endpoint",
            )
        }
        return {
            "claim": claim,
            "state_sha256": gate.digest(state),
            "checked_at": int(delivery.time.time()),
            "checks": {key: True for key in gate.CHECKS},
            "serving": dict(serving, runtime_release_id="a" * 40),
        }

    monkeypatch.setattr(delivery, "validate_candidate", candidate)

    def probe_once(target: dict[str, Any]) -> dict[str, Any]:
        probe_calls.append(target["release_id"])
        if target["release_id"] == "a" * 40 and scenario in {
            "post_promotion_failure",
            "restore_failure",
        }:
            raise gate.Rejected("canary_terminal")
        return {"release_id": target["release_id"]}

    monkeypatch.setattr(delivery, "probe", probe_once)
    observe = delivery.observe

    def observing(
        probe: Callable[[], bool], restore: Callable[[], bool]
    ) -> dict[str, Any]:
        return observe(
            probe,
            restore,
            sleep=lambda _: None,
            clock=lambda: 0,
        )

    monkeypatch.setattr(delivery, "observe", observing)
    output = tmp_path / "result.json"
    monkeypatch.setattr(
        sys,
        "argv",
        [
            "release_blue_green.py",
            "prepare-production" if target == "production" else "finish",
            "--environment",
            target,
            "--terraform-root",
            str(tmp_path),
            "--bundle-root",
            str(tmp_path),
            "--foundation-vars",
            str(tmp_path / "foundation.json"),
            "--work-dir",
            str(work),
            "--output",
            str(output),
            "--claim",
            claim,
        ]
        + (["--saved-plan", str(saved)] if target == "production" else []),
    )
    status = delivery.main()
    result = json.loads(output.read_text())
    if target == "production" and scenario not in {
        "invalid_candidate",
        "compatibility_failure",
        "tampered_package",
        "shared_preparation_failure",
    }:
        assert status == 0
        assert result["deployment"] == "prepared"
        assert result["active"] == "blue"
        assert applied == ["prepare"]
        assert not probe_calls
        context = json.loads((work / "context.json").read_text())
        assert context["bundle"] == {"id": "42", "digest": "sha256:" + "a" * 64}
        assert context["prepared_identity"]["serial"] == serial
        if scenario == "stale_cutover":
            serial += 1
        if scenario == "changed_candidate":
            live["slots"]["green"]["runtime_version"] = "99"
        monkeypatch.setattr(delivery, "load_recovery", Mock(return_value=context))
        delivery.write(tmp_path / "release-manifest.json", {"commit_sha": "a" * 40})
        monkeypatch.setenv("GITHUB_SHA", "a" * 40)
        resume_args = sys.argv[:-2]
        resume_args[1] = "promote-production"
        monkeypatch.setattr(
            sys,
            "argv",
            [*resume_args, "--release-id", "a" * 40, "--record-version", "record-v1"],
        )
        status = delivery.main()
        result = json.loads(output.read_text())
    assert (result["deployment"], result["recovery"], result["active"]) == expected
    assert status == (0 if scenario == "healthy" else 1)
    assert applied.count("recover") <= 1
    assert applied == (
        []
        if scenario in {"compatibility_failure", "tampered_package"}
        else ["prepare"]
        if scenario
        in {
            "invalid_candidate",
            "shared_preparation_failure",
            "stale_cutover",
            "changed_candidate",
            "unhealthy_after_approval",
        }
        else ["prepare", "promote"]
        if scenario in {"healthy", "final_state_failure"}
        else ["prepare", "promote", "recover"]
    )
    assert live["slots"]["blue"] == initial["slots"]["blue"]
    if scenario == "healthy":
        assert probe_calls == ["a" * 40] * 5
        assert candidate_checks == (2 if target == "production" else 1)
    if scenario == "post_promotion_failure":
        assert probe_calls == ["a" * 40, "a" * 40, "release1"]
    delivery.write(
        tmp_path / "demonstration.json",
        {
            "mode": "simulated",
            "scenario": scenario,
            "applied_phases": applied,
            "deployment": result["deployment"],
            "recovery": result["recovery"],
            "active": result["active"],
            "probes": result.get("probes", []),
        },
    )


def test_production_cannot_use_automatic_finish(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    import sys

    arguments = [
        "release_blue_green.py",
        "finish",
        "--environment",
        "production",
        "--claim",
        "12",
    ]
    for flag in ("terraform-root", "bundle-root", "foundation-vars", "work-dir"):
        arguments.extend(["--" + flag, str(tmp_path)])
    output = tmp_path / "result.json"
    arguments.extend(["--output", str(output)])
    monkeypatch.setattr(sys, "argv", arguments)
    aws = Mock(
        side_effect=AssertionError("Legacy production finish must not reach AWS")
    )
    monkeypatch.setattr(delivery, "aws", aws)
    assert delivery.main() == 1
    assert json.loads(output.read_text())["deployment"] == "failed"
    aws.assert_not_called()


def test_recovery_rechecks_state_serial_after_plan(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    prepared = previous()
    states = iter([(prepared, {"serial": 10}), (prepared, {"serial": 11})])
    monkeypatch.setattr(delivery, "current", Mock(side_effect=states))
    monkeypatch.setattr(
        delivery, "plan", Mock(return_value=tmp_path / "recover.tfplan")
    )
    monkeypatch.setattr(
        delivery, "terraform", Mock(side_effect=AssertionError("stale plan applied"))
    )
    with pytest.raises(gate.Rejected, match="stale_recovery"):
        delivery.recover(
            tmp_path, tmp_path, tmp_path, tmp_path, prepared, shared_fixture(tmp_path)
        )


@pytest.mark.parametrize(
    "change", [None, "legacy", "id", "digest", "commit", "package"]
)
def test_production_recovery_requires_exact_original_bundle(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, change: str | None
) -> None:
    import base64
    import hashlib

    monkeypatch.setenv("CANARY_ARTIFACT_ID", "42")
    monkeypatch.setenv("CANARY_ARTIFACT_DIGEST", "sha256:" + "a" * 64)
    prepared = previous()
    packages = tmp_path / "v2/infra/build"
    packages.mkdir(parents=True)
    for kind, name in (("runtime", "agentcore"), ("proxy", "chat-proxy")):
        raw = name.encode()
        (packages / f"{name}.zip").write_bytes(raw)
        digest = hashlib.sha256(raw)
        prepared["slots"]["green"][f"{kind}_sha256"] = (
            digest.hexdigest()
            if kind == "runtime"
            else base64.b64encode(digest.digest()).decode()
        )
    identity = {"id": "42", "digest": "sha256:" + "a" * 64}
    context = {"bundle": identity, "prepared": prepared}
    if change == "legacy":
        context.pop("bundle")
    if change == "id":
        identity["id"] = "43"
    if change == "digest":
        identity["digest"] = "sha256:" + "b" * 64
    if change == "package":
        (packages / "agentcore.zip").write_bytes(b"rebuilt")
    delivery.write(
        tmp_path / "release-manifest.json",
        {"commit_sha": "other" if change == "commit" else "release1"},
    )
    if change is None:
        delivery.verify_recovery_bundle(context, tmp_path, "release1")
    else:
        with pytest.raises(gate.Rejected):
            delivery.verify_recovery_bundle(context, tmp_path, "release1")


@pytest.mark.parametrize(
    "release,claim",
    [("../release", "12:1"), ("release2", "../12"), ("release2", "12/1")],
)
def test_recovery_record_keys_reject_arbitrary_paths(release: str, claim: str) -> None:
    with pytest.raises(gate.Rejected):
        delivery.recovery_key(release, claim)


def test_probe_deadline_counts_as_failure_even_if_http_completed(
    capsys: pytest.CaptureFixture[str],
) -> None:
    clock_values = iter([0, 61, 61, 61, 122])
    result = delivery.observe(
        lambda: True,
        lambda: True,
        sleep=lambda _: None,
        clock=lambda: next(clock_values),
    )
    assert result["probes"] == [False, False]
    assert result["deployment"] == "failed"
    assert result["recovery"] == "recovered"
    assert (
        delivery.diagnostics.classify_text(capsys.readouterr().err)
        == "observation_timeout"
    )


def test_manual_recovery_rechecks_reviewed_identity_before_planning(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    prepared = previous()
    monkeypatch.setattr(
        delivery,
        "current",
        Mock(return_value=(prepared, {"lineage": "same", "serial": 12})),
    )
    planning = Mock()
    monkeypatch.setattr(delivery, "plan", planning)
    with pytest.raises(gate.Rejected, match="stale_recovery"):
        delivery.recover(
            tmp_path,
            tmp_path,
            tmp_path,
            tmp_path,
            prepared,
            shared_fixture(tmp_path),
            expected_identity={"lineage": "same", "serial": 11},
        )
    planning.assert_not_called()


def test_recovery_verifies_restored_public_document(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    prepared = previous()
    monkeypatch.setattr(
        delivery, "current", Mock(return_value=(prepared, {"serial": 1}))
    )
    monkeypatch.setattr(
        delivery, "plan", Mock(return_value=tmp_path / "recover.tfplan")
    )
    for name in ("terraform", "wait_routing", "readiness", "probe", "private_probe"):
        monkeypatch.setattr(delivery, name, Mock())

    def assets(slot: dict[str, Any], *, document: bool = False) -> None:
        if slot == prepared["slots"]["blue"] and document:
            raise gate.Rejected("candidate_document")

    monkeypatch.setattr(delivery, "assets", assets)
    with pytest.raises(gate.Rejected, match="candidate_document"):
        delivery.recover(
            tmp_path, tmp_path, tmp_path, tmp_path, prepared, shared_fixture(tmp_path)
        )


def test_failed_manual_restore_is_reported_as_attempted(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    import sys

    state = previous()
    identity = {"lineage": "same", "serial": 10}
    expected_packages = shared_fixture(tmp_path)
    monkeypatch.setattr(
        delivery, "package_evidence", Mock(return_value=expected_packages)
    )
    monkeypatch.setattr(delivery, "current", Mock(return_value=(state, identity)))
    monkeypatch.setattr(
        delivery,
        "load_recovery",
        Mock(
            return_value={
                "prepared": state,
                "identity": identity,
                "shared_packages": expected_packages,
                "shared_identities": shared_packages.identities(expected_packages),
            }
        ),
    )
    monkeypatch.setattr(
        delivery, "recover", Mock(side_effect=gate.Rejected("terraform_failed"))
    )
    monkeypatch.setattr(
        delivery,
        "aws",
        Mock(
            return_value={
                "Account": "903859731897",
                "Arn": "arn:aws:sts::903859731897:assumed-role/nova-toll-v2-development-delivery/test",
            }
        ),
    )
    output = tmp_path / "result.json"
    monkeypatch.setattr(
        sys,
        "argv",
        [
            "release_blue_green.py",
            "recover",
            "--claim",
            "12:1",
            "--release-id",
            "release2",
            "--record-version",
            "version1",
            "--expected-state-sha256",
            gate.digest(identity),
            "--terraform-root",
            str(tmp_path),
            "--bundle-root",
            str(tmp_path),
            "--foundation-vars",
            str(tmp_path),
            "--work-dir",
            str(tmp_path),
            "--output",
            str(output),
        ],
    )
    assert delivery.main() == 1
    assert json.loads(output.read_text())["recovery"] == "failed"


@pytest.mark.parametrize("environment", ["development", "production"])
def test_private_probe_restores_transport_after_failure(
    monkeypatch: pytest.MonkeyPatch, environment: str
) -> None:
    preview = {
        "origin": "https://api-vpce-0123.execute-api.us-east-1.amazonaws.com",
        "stage": "preview",
    }
    monkeypatch.setattr(delivery, "environment", environment)
    monkeypatch.setattr(delivery, "terraform", Mock(return_value=json.dumps(preview)))
    monkeypatch.setattr(delivery.checks, "profile_site", "https://public.example")
    monkeypatch.setattr(delivery.checks, "profile_private_via6", False)
    monkeypatch.setattr(delivery.checks, "profile_path_prefix", "")

    def failed_probe(slot: dict[str, Any]) -> NoReturn:
        assert delivery.checks.profile_private_via6 == (environment == "development")
        assert delivery.checks.profile_site == preview["origin"]
        assert delivery.checks.profile_path_prefix == "/preview"
        raise ValueError("probe failed")

    monkeypatch.setattr(delivery, "probe", failed_probe)
    with pytest.raises(ValueError, match="probe failed"):
        delivery.private_probe(Path("root"), {})
    assert delivery.checks.profile_site == "https://public.example"
    assert delivery.checks.profile_path_prefix == ""
    assert delivery.checks.profile_private_via6 is False


@pytest.mark.parametrize(
    "proof", ["reviewed", "missing", "changed", "override", "invalid", "duplicate"]
)
def test_unknown_proxy_environment_requires_saved_reviewed_source(
    tmp_path: Path, proof: str
) -> None:
    from zipfile import ZipFile

    before = previous()
    target = slot("green", "release2")
    saved = plan(
        gate.desired(before, target),
        [
            change(
                'aws_lambda_function.tollchat_proxy["green"]',
                {"environment": [{"variables": {"RELEASE_ID": "release0"}}]},
                {
                    "environment": [{}],
                    "s3_key": target["proxy_key"],
                    "s3_object_version": target["proxy_object_version"],
                    "source_code_hash": target["proxy_sha256"],
                },
                unknown={"environment": [{"variables": True}]},
            )
        ],
    )
    binary = tmp_path / "prepare.tfplan"
    source = (Path(__file__).parents[1] / "infra/agentcore.tf").read_bytes()
    if proof == "changed":
        source = source.replace(b"RELEASE_ID", b"UNTRUSTED_ID")
    with ZipFile(binary, "w") as archive:
        archive.writestr("tfconfig/m-/agentcore.tf", source)
        if proof == "duplicate":
            with pytest.warns(UserWarning, match="Duplicate name"):
                archive.writestr("tfconfig/m-/agentcore.tf", source)
        if proof == "override":
            archive.writestr("tfconfig/m-/environment_override.tf", "")
    if proof == "invalid":
        binary.write_bytes(b"not a saved plan")
    if proof == "reviewed":
        gate.validate_plan(saved, before, "prepare", binary)
    else:
        with pytest.raises(gate.Rejected, match="proxy_source_proof"):
            gate.validate_plan(
                saved, before, "prepare", None if proof == "missing" else binary
            )


@pytest.mark.parametrize(
    "mutation", [{"EXTRA": "unexpected"}, {"AGENTCORE_RUNTIME_VERSION": "999"}]
)
def test_readiness_rejects_any_proxy_environment_mismatch(
    monkeypatch: pytest.MonkeyPatch, mutation: dict[str, str]
) -> None:
    target = slot("green", "release2")
    environment = dict(
        target["proxy_environment"],
        RELEASE_ID=target["release_id"],
        AGENTCORE_RUNTIME_ARN=target["runtime_arn"],
        AGENTCORE_RUNTIME_ENDPOINT=target["endpoint"],
        AGENTCORE_RUNTIME_VERSION=target["runtime_version"],
    )
    environment.update(mutation)
    aws = Mock(
        return_value={
            "Configuration": {
                "CodeSha256": target["proxy_sha256"],
                "Version": target["proxy_version"],
                "State": "Active",
                "Environment": {"Variables": environment},
            }
        }
    )
    monkeypatch.setattr(delivery, "aws", aws)
    with pytest.raises(gate.Rejected, match="proxy_pairing"):
        delivery.readiness(target)
    assert aws.call_count == 1


@pytest.mark.parametrize("ip_type", [None, "", "ipv4", "ipv6", "dualstack"])
def test_origins_only_normalizes_omitted_ip_type(ip_type: str | None) -> None:
    before: list[dict[str, Any]] = [
        {"origin_id": "site"},
        {"origin_id": "documents", "origin_path": "/releases/old"},
        {
            "origin_id": "public-chat",
            "domain_name": "api.example.test",
            "custom_origin_config": [{"ip_address_type": ""}],
        },
    ]
    after = deepcopy(before)
    after[1]["origin_path"] = "/releases/new"
    after[2]["custom_origin_config"][0]["ip_address_type"] = ip_type
    if ip_type in {None, ""}:
        gate.origins(before, after, api="api.example.test", prefix="/releases/new")
    else:
        with pytest.raises(gate.Rejected, match="shared_origin_changed"):
            gate.origins(before, after, api="api.example.test", prefix="/releases/new")


@pytest.mark.parametrize("distribution", ["site", "staging"])
@pytest.mark.parametrize("phase", ["prepare", "promote", "recover"])
def test_plan_only_accepts_omitted_cloudfront_ip_type_drift(
    distribution: str, phase: str
) -> None:
    prior = previous()
    inputs = (
        gate.desired(prior, slot("green", "release2"))
        if phase == "prepare"
        else gate.desired(prior, promote=True)
    )
    document = plan(inputs)
    before: dict[str, Any] = {
        "etag": "same",
        "origin": [
            {
                "origin_id": "public-chat",
                "domain_name": "api.example.test",
                "custom_origin_config": [{"ip_address_type": None}],
            }
        ],
    }
    after = deepcopy(before)
    after["origin"][0]["custom_origin_config"][0]["ip_address_type"] = ""
    drift = change(f"aws_cloudfront_distribution.{distribution}", before, after)
    document["resource_drift"] = [drift]
    original = deepcopy(document)
    gate.validate_plan(document, prior, phase)
    assert document == original
    # The real refresh shape must not hide any neighboring drift or move.
    for path, value in [
        (("address",), "aws_lambda_function.loader"),
        (("mode",), "data"),
        (("provider_name",), "untrusted"),
        (("previous_address",), "aws_cloudfront_distribution.old"),
        (("deposed",), "old"),
        (("change", "importing"), {"id": "unexpected"}),
        (("change", "actions"), ["delete", "create"]),
        (("change", "after_unknown"), {"etag": True}),
        (("change", "after", "etag"), "changed"),
        (("change", "after", "origin", 0, "domain_name"), "other.example.test"),
        (
            (
                "change",
                "after",
                "origin",
                0,
                "custom_origin_config",
                0,
                "ip_address_type",
            ),
            "ipv4",
        ),
        (
            (
                "change",
                "after",
                "origin",
                0,
                "custom_origin_config",
                0,
                "ip_address_type",
            ),
            "ipv6",
        ),
        (("change", "after", "origin", 0, "origin_id"), "site"),
    ]:
        modified = deepcopy(drift)
        target: Any = modified
        for key in path[:-1]:
            target = target[key]
        target[path[-1]] = value
        document["resource_drift"] = [modified]
        with pytest.raises(gate.Rejected, match="incomplete_or_drift"):
            gate.validate_plan(document, prior, phase)


@pytest.mark.parametrize("phase", ["promote", "recover"])
@pytest.mark.parametrize("description", [None, "", "changed"])
def test_routing_replacement_only_normalizes_empty_description(
    phase: str, description: str | None
) -> None:
    before = previous()
    saved = plan(
        gate.desired(before, promote=True),
        [
            change(
                "aws_api_gateway_deployment.tollchat",
                {
                    "description": "",
                    "id": "old",
                    "created_date": "then",
                    "triggers": {"redeployment": "old"},
                },
                {"description": description, "triggers": {"redeployment": "new"}},
                actions=["create", "delete"],
                unknown={"id": True, "created_date": True},
            )
        ],
    )
    if description in {None, ""}:
        gate.validate_plan(saved, before, phase)
    else:
        with pytest.raises(gate.Rejected, match="field_boundary"):
            gate.validate_plan(saved, before, phase)


def test_a_terraform_run_that_times_out_is_interrupted_so_it_releases_its_lock(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    import subprocess

    fake = tmp_path / "terraform"
    fake.write_text(
        f"#!{sys.executable}\n"
        "import pathlib, signal, sys, time\n"
        "def released(*_):\n"
        f"    pathlib.Path({str(tmp_path / 'lock-released')!r}).touch()\n"
        "    sys.exit(130)\n"
        "signal.signal(signal.SIGINT, released)\n"
        "time.sleep(60)\n"
    )
    fake.chmod(0o755)
    monkeypatch.setenv("PATH", f"{tmp_path}:{os.environ['PATH']}")
    monkeypatch.setattr(delivery, "TERRAFORM_TIMEOUT_SECONDS", 1)
    monkeypatch.setattr(delivery, "TERRAFORM_INTERRUPT_SECONDS", 5)

    with pytest.raises(subprocess.TimeoutExpired):
        delivery.terraform(tmp_path, "apply")
    assert (tmp_path / "lock-released").exists()


def test_terraform_failure_classification_survives_private_stage_without_leaks(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], tmp_path: Path
) -> None:
    import subprocess

    real_run, real_popen = subprocess.run, subprocess.Popen
    failed = MagicMock(returncode=1)
    failed.__enter__.return_value = failed
    failed.communicate.return_value = (
        "private-state-marker",
        "Error: AccessDeniedException private-key-marker",
    )
    monkeypatch.setattr(delivery.subprocess, "Popen", Mock(return_value=failed))
    with pytest.raises(gate.Rejected, match="terraform_failed"):
        delivery.terraform(tmp_path, "plan")
    captured = capsys.readouterr()
    assert captured.out == ""
    assert "Terraform failed: access denied\n" in captured.err
    assert "stage=terraform-plan status=fail" in captured.err
    assert "private-" not in captured.err
    monkeypatch.setattr(delivery.subprocess, "Popen", real_popen)
    script = Path(__file__).parents[1] / "scripts/run_private_stage.sh"
    result = real_run(
        [
            "bash",
            "-c",
            'source "$1"; run_private_stage plan "$2" "$3" bash -c \'echo "$1" >&2; exit 1\' -- "$4"',
            "check",
            str(script),
            str(tmp_path / "out"),
            str(tmp_path / "err"),
            captured.err,
        ],
        capture_output=True,
        text=True,
        check=False,
    )
    assert result.returncode == 1
    assert "reason=access_denied" in result.stdout + result.stderr
    assert "private-" not in result.stdout + result.stderr


@pytest.mark.parametrize("ending", ["success", "returned_failure", "exception"])
def test_substep_timings_are_bounded_and_preserve_failures(
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    tmp_path: Path,
    ending: str,
) -> None:
    summary = tmp_path / "summary"
    monkeypatch.setenv("GITHUB_STEP_SUMMARY", str(summary))
    elapsed = 0.0
    monkeypatch.setattr(delivery.time, "monotonic", lambda: elapsed)
    error = RuntimeError("private-state-and-credential-marker")
    try:
        with delivery.timed_stage("promotion") as outcome:
            elapsed = 7.0
            if ending == "exception":
                raise error
            outcome["ok"] = ending == "success"
    except RuntimeError as caught:
        assert caught is error
    else:
        assert ending != "exception"
    captured = capsys.readouterr()
    status = "pass" if ending == "success" else "fail"
    code = 0 if ending == "success" else 1
    assert captured.out == ""
    assert (
        summary.read_text()
        == captured.err
        == (
            "stage=promotion status=start elapsed=0 exit=0 reason=unclassified\n"
            f"stage=promotion status={status} elapsed=7 exit={code} reason=unclassified\n"
        )
    )


@pytest.mark.parametrize("destination", ["missing", "unwritable", "broken_stderr"])
def test_timing_output_failures_do_not_change_control_flow(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    destination: str,
) -> None:
    monkeypatch.delenv("GITHUB_STEP_SUMMARY", raising=False)
    if destination == "unwritable":
        monkeypatch.setenv("GITHUB_STEP_SUMMARY", str(tmp_path))
    if destination == "broken_stderr":
        monkeypatch.setattr(
            delivery.sys, "stderr", Mock(write=Mock(side_effect=OSError))
        )
    with delivery.timed_stage("planning"):
        pass
    error = RuntimeError("original failure")
    with pytest.raises(RuntimeError) as caught, delivery.timed_stage("planning"):
        raise error
    assert caught.value is error


def test_unknown_timing_label_is_not_exposed(
    capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.delenv("GITHUB_STEP_SUMMARY", raising=False)
    with delivery.timed_stage("private-command-and-path"):
        pass
    output = capsys.readouterr().err
    assert "stage=unknown" in output
    assert "private-" not in output


@pytest.mark.parametrize("recovered", [True, False])
def test_observation_timings_report_returned_failure_and_recovery(
    capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
    recovered: bool,
) -> None:
    monkeypatch.delenv("GITHUB_STEP_SUMMARY", raising=False)
    result = delivery.observe(
        lambda: False,
        lambda: recovered,
        sleep=lambda _: None,
        clock=lambda: 0,
    )
    assert result == {
        "deployment": "failed",
        "recovery": "recovered" if recovered else "failed",
        "probes": [False, False],
    }
    output = capsys.readouterr().err
    assert "stage=observation status=fail" in output
    assert (
        f"stage=observation-recovery status={'pass' if recovered else 'fail'}" in output
    )
