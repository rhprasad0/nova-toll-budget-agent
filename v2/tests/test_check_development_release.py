"""Offline release checks: fake AWS and HTTP only, including session lifecycle."""

import base64
import hashlib
import http.cookiejar
import importlib.util
import json
import signal
import socket
import time
from email.message import Message
from pathlib import Path
from typing import TYPE_CHECKING, Any, cast
from urllib.request import Request

import pytest

if TYPE_CHECKING:
    from scripts import check_development_release as check
else:
    spec = importlib.util.spec_from_file_location(
        "release_check",
        Path(__file__).parents[1] / "scripts/check_development_release.py",
    )
    assert spec and spec.loader
    check = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(check)


def no_sleep(_seconds: float) -> None:
    pass


def fixed_token_hex(_size: int) -> str:
    return "fixed"


def one_trace(_started: object) -> list[tuple[str, int]]:
    return [("trace", 50)]


@pytest.fixture
def release(
    monkeypatch: pytest.MonkeyPatch,
) -> tuple[dict[str, Any], dict[str, Any], dict[str, Any]]:
    monkeypatch.setenv("GITHUB_SHA", "a" * 40)
    digest = hashlib.sha256(b"static").hexdigest()
    paths = [
        f"v2/infra/build/{package}" for _, package in check.profile_functions.values()
    ]
    paths += [
        f"v2/agent/{name}"
        for name in (
            "dev_chat.html",
            "public_chat.mjs",
            "faq.html",
            "privacy.txt",
            "terms.txt",
            "assets/style.css",
        )
    ]
    manifest = {
        "commit_sha": "a" * 40,
        "files": [{"path": path, "sha256": digest} for path in paths],
    }
    resources: dict[str, Any] = {
        "aws_cloudfront_distribution.site": {"id": check.profile_distribution},
        "aws_bedrockagentcore_agent_runtime.tollchat": {
            "agent_runtime_id": check.profile_runtime,
            "agent_runtime_arn": check.profile_runtime_arn,
            "agent_runtime_version": "8",
        },
        "aws_bedrockagentcore_agent_runtime_endpoint.tollchat": {
            "agent_runtime_id": check.profile_runtime,
            "name": "preview",
            "agent_runtime_version": "8",
        },
        "aws_lambda_alias.tollchat_live": {
            "name": "live",
            "function_name": check.profile_functions["tollchat_proxy"][0],
            "function_version": "12",
        },
    }
    for resource, (name, _) in check.profile_functions.items():
        resources[f"aws_lambda_function.{resource}"] = {
            "function_name": name,
            "source_code_hash": base64.b64encode(bytes.fromhex(digest)).decode(),
            "version": "12",
        }
    for name in ("index", "faq", "privacy"):
        resources[f"aws_s3_object.{name}"] = {
            "content": "static",
            "source": "",
            "source_hash": "",
        }
    state = {
        "values": {
            "root_module": {
                "resources": [
                    {"address": address, "values": values}
                    for address, values in resources.items()
                ]
            },
            "outputs": {"public_site": {"value": {"url": check.profile_site}}},
        }
    }
    return state, manifest, resources


def test_expected_release_identity(release: tuple[dict[str, Any], ...]) -> None:
    state, manifest, _ = release
    assert check.expected(state, manifest)["version"] == "8"


def test_development_smoke_hashes_rendered_notice(
    release: tuple[dict[str, Any], ...],
) -> None:
    state, manifest, resources = release
    resources["aws_s3_object.index"]["content"] = "rendered development notice"
    values = check.expected(state, manifest)
    assert (
        values["hashes"]["v2/agent/dev_chat.html"]
        == hashlib.sha256(b"rendered development notice").hexdigest()
    )
    resources["aws_s3_object.index"]["source"] = "unexpected.html"
    with pytest.raises(check.CheckFailure, match="notice_content"):
        check.expected(state, manifest)


def test_fixed_profiles_switch_without_leaking_identifiers() -> None:
    check.configure("production")
    assert check.profile_production
    assert check.profile_functions["tollchat_proxy"][0] == "tollchat-v2-chat-proxy"
    check.configure("development")
    assert not check.profile_production
    assert check.profile_functions["tollchat_proxy"][0] == "tollchat-v2-chat-proxy-dev"


@pytest.mark.parametrize(
    "wrong",
    ["sha", "hash", "lambda", "runtime", "endpoint", "alias", "distribution", "site"],
)
def test_wrong_expected_identity_rejected(
    release: tuple[dict[str, Any], ...], wrong: str
) -> None:
    state, manifest, resources = release
    if wrong == "sha":
        manifest["commit_sha"] = "b" * 40
    elif wrong == "site":
        state["values"]["outputs"]["public_site"]["value"]["url"] = (
            "https://tollchat.ai"
        )
    else:
        target, key, value = {
            "hash": ("aws_lambda_function.loader", "source_code_hash", "wrong"),
            "lambda": ("aws_lambda_function.loader", "function_name", "production"),
            "runtime": (
                "aws_bedrockagentcore_agent_runtime.tollchat",
                "agent_runtime_id",
                "wrong",
            ),
            "endpoint": (
                "aws_bedrockagentcore_agent_runtime_endpoint.tollchat",
                "agent_runtime_version",
                "7",
            ),
            "alias": ("aws_lambda_alias.tollchat_live", "function_version", "11"),
            "distribution": ("aws_cloudfront_distribution.site", "id", "wrong"),
        }[wrong]
        resources[target][key] = value
    with pytest.raises(ValueError):
        check.expected(state, manifest)


@pytest.mark.parametrize(
    "wrong",
    [
        None,
        "missing_target",
        "matching_target",
        "conflicting_target",
        "missing_live",
        "transitional_missing_versions",
        "account",
        "hash",
        "lambda",
        "alias",
        "weighted",
        "distribution",
        "old_runtime",
        "failed_runtime",
        "unknown_runtime",
        "malformed",
    ],
)
def test_readiness_exact_versions_and_deadline(
    release: tuple[dict[str, Any], ...],
    monkeypatch: pytest.MonkeyPatch,
    wrong: str | None,
) -> None:
    state, manifest, _ = release
    values = check.expected(state, manifest)
    digest = base64.b64encode(
        bytes.fromhex(next(iter(values["hashes"].values())))
    ).decode()
    calls: list[tuple[str, ...]] = []

    def aws(*args: str) -> dict[str, Any]:
        calls.append(args)
        if wrong == "malformed":
            return {}
        if args[0] == "sts":
            return {"Account": "wrong" if wrong == "account" else check.profile_account}
        if args[1] == "get-function-configuration":
            name = args[3]
            return {
                "FunctionName": name,
                "FunctionArn": f"arn:aws:lambda:us-east-1:{check.profile_account}:function:{name}",
                "State": "Failed" if wrong == "lambda" else "Active",
                "LastUpdateStatus": "Successful",
                "CodeSha256": "wrong" if wrong == "hash" else digest,
            }
        if args[1] == "get-alias":
            return {
                "Name": "live",
                "FunctionVersion": "11" if wrong == "alias" else "12",
                "RoutingConfig": {
                    "AdditionalVersionWeights": {"11": 0.1}
                    if wrong == "weighted"
                    else {}
                },
            }
        if args[0] == "cloudfront":
            return {
                "Distribution": {
                    "Id": check.profile_distribution,
                    "Status": "InProgress" if wrong == "distribution" else "Deployed",
                }
            }
        endpoint = {
            "agentRuntimeArn": check.profile_runtime_arn,
            "name": "preview",
            "status": (
                "UPDATE_FAILED"
                if wrong == "failed_runtime"
                else "BROKEN"
                if wrong == "unknown_runtime"
                else "UPDATING"
                if wrong == "transitional_missing_versions"
                else "READY"
            ),
        }
        if wrong != "missing_live" and wrong != "transitional_missing_versions":
            endpoint["liveVersion"] = "7" if wrong == "old_runtime" else "8"
        if wrong not in {"missing_target", "transitional_missing_versions"}:
            endpoint["targetVersion"] = "7" if wrong == "conflicting_target" else "8"
        return endpoint

    monkeypatch.setattr(check, "aws", aws)
    monkeypatch.setattr(check.time, "sleep", no_sleep)
    clock = iter([0, 601])
    monkeypatch.setattr(check.time, "monotonic", lambda: next(clock))
    if wrong not in {None, "missing_target", "matching_target"}:
        with pytest.raises(check.CheckFailure):
            check.readiness(values)
    else:
        check.readiness(values)
    assert len(calls) <= 8


def test_readiness_failure_output_is_local_and_bounded(
    release: tuple[dict[str, Any], ...],
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    state, manifest, _ = release
    values = check.expected(state, manifest)
    sentinel = "raw-response-body-with-secret"

    def aws(*args: str) -> dict[str, Any]:
        if args[0] == "sts":
            return {"Account": check.profile_account}
        if args[1] == "get-function-configuration":
            name = args[3]
            digest = base64.b64encode(
                bytes.fromhex(next(iter(values["hashes"].values())))
            ).decode()
            return {
                "FunctionName": name,
                "FunctionArn": f"arn:aws:lambda:us-east-1:{check.profile_account}:function:{name}",
                "State": "Active",
                "LastUpdateStatus": "Successful",
                "CodeSha256": digest,
            }
        if args[1] == "get-alias":
            return {
                "Name": "live",
                "FunctionVersion": "12",
                "RoutingConfig": {},
            }
        if args[0] == "cloudfront":
            return {
                "Distribution": {"Id": check.profile_distribution, "Status": "Deployed"}
            }
        return {
            "agentRuntimeArn": check.profile_runtime_arn,
            "name": "preview",
            "status": sentinel,
        }

    monkeypatch.setattr(check, "aws", aws)
    with pytest.raises(ValueError):
        check.readiness(values)
    output = capsys.readouterr().err
    assert "stage=readiness" in output
    assert "status=fail" in output
    assert "reason=invalid_state" in output
    assert sentinel not in output


@pytest.mark.parametrize(
    "events",
    [
        [],
        [{"type": "error"}],
        [{"type": "answer", "text": "", "blocked": False}],
        [{"type": "answer", "text": "x", "blocked": True}],
        [{"type": "answer", "text": "x", "blocked": False}, {"type": "tool"}],
        [{"type": "answer", "text": "x", "blocked": False}] * 2,
    ],
)
def test_invalid_ndjson_never_passes(events: list[dict[str, Any]]) -> None:
    with pytest.raises(ValueError):
        check.answer(
            (
                200,
                "application/x-ndjson",
                b"\n".join(json.dumps(item).encode() for item in events),
            )
        )


@pytest.mark.parametrize(
    ("response", "reason"),
    [
        ((500, "application/x-ndjson", b""), "answer_status"),
        ((200, "application/json", b""), "answer_content_type"),
        ((200, "application/x-ndjson", b""), "answer_lines"),
        ((200, "application/x-ndjson", b"[]"), "answer_event"),
        (
            (
                200,
                "application/x-ndjson",
                b'{"type":"answer","text":"sentinel-answer","blocked":true}',
            ),
            "answer_content",
        ),
        (
            (200, "application/x-ndjson", b'{"type":"tool"}'),
            "answer_terminal",
        ),
    ],
)
def test_answer_failures_have_fixed_reasons(
    response: tuple[int, str, bytes],
    reason: str,
    capsys: pytest.CaptureFixture[str],
) -> None:
    with pytest.raises(check.CheckFailure):
        check.answer(response)
    output = capsys.readouterr().err
    assert f"reason={reason}" in output
    assert "sentinel-answer" not in output


def _canary_body(answer: str, evidence: dict[str, Any] | None = None) -> bytes:
    values: list[dict[str, Any]] = [{"type": "text", "text": "Checking the toll."}]
    if evidence is not None:
        values.append(evidence)
    values.append({"type": "answer", "text": answer, "blocked": False})
    return b"\n".join(json.dumps(value).encode() for value in values)


@pytest.mark.parametrize(
    "event",
    [
        {"type": "text", "text": ""},
        {"type": "text", "text": 42},
        {"type": "text", "text": "Checked", "reasoning": "private"},
    ],
)
def test_canary_rejects_invalid_text_events(
    monkeypatch: pytest.MonkeyPatch, event: dict[str, object]
) -> None:
    def request(*_args: object, **_kwargs: object) -> tuple[int, str, bytes]:
        return 200, "application/x-ndjson", json.dumps(event).encode()

    monkeypatch.setattr(check, "request", request)
    with pytest.raises(check.CheckFailure, match="canary_event"):
        check.canary({"version": "8", "alias_version": "12"})


def test_canary_requires_all_observed_evidence_and_grounded_money(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    prompt_calls: list[tuple[dict[str, Any] | None, bool]] = []
    valid = {
        "type": "canary",
        "schema_version": 1,
        "call_count": 1,
        "tool_name_match": True,
        "route_profile_match": True,
        "correlation_match": True,
        "result_success": True,
        "total_usd": "4.25",
        "success": True,
    }

    def request(
        _jar: http.cookiejar.CookieJar,
        _path: str,
        body: dict[str, Any] | None = None,
        **kwargs: object,
    ) -> tuple[int, str, bytes]:
        prompt_calls.append((body, cast(bool, kwargs["canary"])))
        return (
            200,
            "application/x-ndjson",
            _canary_body(
                "The most recent toll is $4.25 (4.25 dollars).\n\n"
                + check.CANARY_DISCLAIMER,
                valid,
            ),
        )

    monkeypatch.setattr(check, "request", request)
    result = check.canary({"version": "8", "alias_version": "12"})
    assert prompt_calls == [({"message": check.CANARY_PROMPT}, True)]
    assert result["total_usd"] == "4.25" and result["success"] is True

    for evidence, answer, reason in (
        (valid, "$4.25 plus $99999.00. " + check.CANARY_DISCLAIMER, "canary_grounding"),
        (valid, "$4.25 plus $4.251. " + check.CANARY_DISCLAIMER, "canary_grounding"),
        (valid, "$4.25 plus usd 5.00. " + check.CANARY_DISCLAIMER, "canary_grounding"),
        (
            valid,
            "$4.25, plus fifty cents. Do not rely on this statement: "
            + check.CANARY_DISCLAIMER,
            "canary_grounding",
        ),
        (
            valid,
            "$4.25, plus four dollars.\n\n" + check.CANARY_DISCLAIMER,
            "canary_grounding",
        ),
        (
            valid,
            "$4.25, plus 50¢.\n\n" + check.CANARY_DISCLAIMER,
            "canary_grounding",
        ),
        (
            valid,
            "-$4.25.\n\n" + check.CANARY_DISCLAIMER,
            "canary_grounding",
        ),
        (valid, "$4.25", "canary_disclaimer"),
        (
            valid,
            "$4.25.\n\n" + check.CANARY_DISCLAIMER + "\n\nAdditional text.",
            "canary_disclaimer",
        ),
        (
            {**valid, "result_success": False, "success": False},
            "$4.25. " + check.CANARY_DISCLAIMER,
            "canary_evidence",
        ),
        (None, "$4.25. " + check.CANARY_DISCLAIMER, "canary_evidence"),
    ):

        def failed_request(
            _jar: http.cookiejar.CookieJar,
            _path: str,
            _body: dict[str, Any] | None = None,
            *,
            origin: str | None = None,
            cookie: str | None = None,
            canary: bool = False,
            answer: str = answer,
            evidence: dict[str, Any] | None = evidence,
        ) -> tuple[int, str, bytes]:
            del _jar, _path, _body, origin, cookie, canary
            return 200, "application/x-ndjson", _canary_body(answer, evidence)

        monkeypatch.setattr(
            check,
            "request",
            failed_request,
        )
        with pytest.raises(check.CheckFailure, match=reason):
            check.canary({"version": "8", "alias_version": "12"})


def test_canary_signal_interrupts_a_blocked_read_and_restores_state(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    previous_handler = signal.getsignal(signal.SIGALRM)
    timers: list[tuple[int, float, float]] = []
    reader, writer = socket.socketpair()
    real_setitimer = signal.setitimer

    class Response:
        status = 200
        headers = Message()

        def __enter__(self) -> "Response":
            return self

        def __exit__(self, *_args: object) -> bool:
            return False

        def read(self, _size: int) -> bytes:
            return reader.recv(_size)

    class Opener:
        def open(self, _request: Request, timeout: int) -> Response:
            assert timeout == 90
            return Response()

    def build_opener(*_handlers: object) -> Opener:
        return Opener()

    monkeypatch.setattr(check.urllib.request, "build_opener", build_opener)

    def short_timer(
        which: int, seconds: float, interval: float = 0.0
    ) -> tuple[float, float]:
        timers.append((which, seconds, interval))
        return real_setitimer(which, 0.05 if seconds == 60 else seconds, interval)

    monkeypatch.setattr(check.signal, "setitimer", short_timer)
    started = time.monotonic()
    try:
        with pytest.raises(check.CheckFailure, match="canary_timeout"):
            check.canary({"version": "8", "alias_version": "12"})
    finally:
        reader.close()
        writer.close()
    assert time.monotonic() - started < 1
    assert signal.getsignal(signal.SIGALRM) == previous_handler
    assert timers[0] == (signal.ITIMER_REAL, 60, 0.0)
    assert timers[-1] == (signal.ITIMER_REAL, 0.0, 0.0)


def test_canary_contract_versions_match_trusted_runtime_sources() -> None:
    assert check._canary_contract() == {
        "model": "gpt-6.1-terra",
        "tool_contract": "1.6.0",
        "prompt_version": "2.3.17",
        "renderer_version": "1.0.2",
    }


def test_security_checks_block_credential_and_find_redacted_address_trace(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    prompts: list[str] = []

    def request(
        _jar: http.cookiejar.CookieJar,
        _path: str,
        body: dict[str, Any] | None = None,
        **_kwargs: object,
    ) -> tuple[int, str, bytes]:
        assert body is not None
        prompt = str(body["message"])
        prompts.append(prompt)
        if prompt == check.CREDENTIAL_PROMPT:
            event = {
                "type": "answer",
                "text": check.BLOCKED_MESSAGE,
                "blocked": True,
            }
        else:
            event = {"type": "answer", "text": "Need a route.", "blocked": False}
        return 200, "application/x-ndjson", json.dumps(event).encode()

    def download(_key: str, destination: Path) -> None:
        records = [
            {"kind": "output", "body": "tollchat-address-redaction-v1-fixed"},
            {
                "kind": "input",
                "body": "tollchat-address-redaction-v1-fixed {ADDRESS}",
            },
        ]
        destination.write_text(
            "\n".join(json.dumps(record) for record in records), encoding="utf-8"
        )

    monkeypatch.setattr(check, "request", request)
    monkeypatch.setattr(check.secrets, "token_hex", fixed_token_hex)
    monkeypatch.setattr(check, "_trace_objects", one_trace)
    monkeypatch.setattr(check, "_download_trace", download)

    assert check.security_checks() == {
        "guardrail_blocked": True,
        "address_redacted": True,
    }
    assert prompts[0] == check.CREDENTIAL_PROMPT
    assert check.SYNTHETIC_ADDRESS in prompts[1]


def test_security_checks_fail_closed_when_archived_trace_exposes_address(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    def request(
        _jar: http.cookiejar.CookieJar,
        _path: str,
        body: dict[str, Any] | None = None,
        **_kwargs: object,
    ) -> tuple[int, str, bytes]:
        assert body is not None
        blocked = body["message"] == check.CREDENTIAL_PROMPT
        event = {
            "type": "answer",
            "text": check.BLOCKED_MESSAGE if blocked else "Need a route.",
            "blocked": blocked,
        }
        return 200, "application/x-ndjson", json.dumps(event).encode()

    def download(_key: str, destination: Path) -> None:
        records = [
            {
                "kind": "input",
                "body": "tollchat-address-redaction-v1-fixed {ADDRESS}",
            },
            {
                "kind": "input",
                "body": "tollchat-address-redaction-v1-fixed "
                + check.SYNTHETIC_ADDRESS,
            },
        ]
        destination.write_text(
            "\n".join(json.dumps(record) for record in records),
            encoding="utf-8",
        )

    monkeypatch.setattr(check, "request", request)
    monkeypatch.setattr(check.secrets, "token_hex", fixed_token_hex)
    monkeypatch.setattr(check, "_trace_objects", one_trace)
    monkeypatch.setattr(check, "_download_trace", download)

    with pytest.raises(check.CheckFailure, match="address_exposed"):
        check.security_checks()
    output = capsys.readouterr().err
    assert check.SYNTHETIC_ADDRESS not in output


def cookie(value: str, *, http_only: bool = True) -> http.cookiejar.Cookie:
    return http.cookiejar.Cookie(
        0,
        check.COOKIE,
        value,
        None,
        False,
        "dev.tollchat.ai",
        False,
        False,
        "/",
        True,
        True,
        None,
        True,
        None,
        None,
        {"HttpOnly": ""} if http_only else {},
        False,
    )


@pytest.mark.parametrize("failure", ["count", "attributes", "value"])
def test_session_cookie_failures_have_fixed_reasons(
    failure: str,
    capsys: pytest.CaptureFixture[str],
) -> None:
    jar = http.cookiejar.CookieJar()
    if failure != "count":
        item = cookie("sentinel-token", http_only=failure != "value")
        if failure == "attributes":
            item.secure = False
        jar.set_cookie(item)
    with pytest.raises(check.CheckFailure):
        check.token(jar)
    output = capsys.readouterr().err
    assert f"reason=session_cookie_{failure}" in output
    assert "sentinel-token" not in output


@pytest.mark.parametrize(
    ("code", "body", "with_cookie", "reason"),
    [
        (502, b"{}", False, "reset_response"),
        (200, b'{"ok": true}', True, "reset_cookie"),
    ],
)
def test_reset_failures_have_fixed_reasons(
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    code: int,
    body: bytes,
    with_cookie: bool,
    reason: str,
) -> None:
    def request_stub(
        _jar: http.cookiejar.CookieJar,
        _path: str,
        _body: dict[str, Any] | None = None,
        *,
        origin: str = check.profile_site,
        cookie: str | None = None,
        canary: bool = False,
    ) -> tuple[int, str, bytes]:
        del origin, cookie
        return code, "application/json", body

    monkeypatch.setattr(check, "request", request_stub)
    jar = http.cookiejar.CookieJar()
    if with_cookie:
        jar.set_cookie(cookie("sentinel-reset-token"))
    with pytest.raises(check.CheckFailure):
        check.reset(jar)
    output = capsys.readouterr().err
    assert f"reason={reason}" in output
    assert "sentinel-reset-token" not in output


@pytest.mark.parametrize(
    "wrong",
    [
        None,
        "static",
        "robots",
        "config",
        "origin",
        "shared",
        "revoked",
        "reset",
        "blocked",
        "cleanup",
    ],
)
def test_public_smoke_and_two_session_lifecycle(
    release: tuple[dict[str, Any], ...],
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    wrong: str | None,
) -> None:
    state, manifest, _ = release
    values = check.expected(state, manifest)
    created: list[int] = []
    reset_calls: list[int] = []

    def request(
        jar: http.cookiejar.CookieJar,
        path: str,
        body: dict[str, Any] | None = None,
        *,
        origin: str = check.profile_site,
        cookie: str | None = None,
        canary: bool = False,
    ) -> tuple[int, str, bytes]:
        if path == "/robots.txt":
            return (
                200,
                "text/plain",
                b"wrong" if wrong == "robots" else b"User-agent: *\nDisallow: /\n",
            )
        if path == "/api/config":
            return (
                200,
                "application/json",
                json.dumps(
                    {
                        "chatEnabled": wrong != "config",
                        "maxTurns": 20,
                        "maxMessageChars": 4000,
                    }
                ).encode(),
            )
        if path == "/api/reset":
            reset_calls.append(id(jar))
            if wrong == "reset" or (wrong == "cleanup" and len(reset_calls) > 1):
                return 502, "application/json", b"{}"
            jar.clear()
            return 200, "application/json", b'{"ok": true}'
        if path == "/api/chat":
            if origin != check.profile_site:
                return 200 if wrong == "origin" else 403, "application/json", b"{}"
            if canary:
                return (
                    200,
                    "application/x-ndjson",
                    b'{"type":"canary","schema_version":1,"call_count":1,"tool_name_match":true,"route_profile_match":true,"correlation_match":true,"result_success":true,"total_usd":"4.25","success":true}\n{"type":"answer","text":"$4.25.\\n\\nEstimates only. Verify current rates with the toll operator before travel.","blocked":false}',
                )
            if cookie is not None:
                return (
                    200 if wrong == "revoked" else 401,
                    "application/json",
                    b'{"error":{"code":"session_expired"}}',
                )
            if not list(jar):
                created.append(id(jar))
                jar.set_cookie(
                    globals()["cookie"](
                        "shared" if wrong == "shared" else str(len(created))
                    )
                )
            return (
                200,
                "application/x-ndjson",
                json.dumps(
                    {
                        "type": "answer",
                        "text": "Benign answer",
                        "blocked": wrong == "blocked",
                    }
                ).encode(),
            )
        return 200, "text/plain", b"wrong" if wrong == "static" else b"static"

    monkeypatch.setattr(check, "request", request)
    monkeypatch.setattr(
        check,
        "security_checks",
        lambda: {"guardrail_blocked": True, "address_redacted": True},
    )
    monkeypatch.setattr(check.time, "sleep", no_sleep)
    if wrong:
        with pytest.raises(ValueError):
            check.smoke(values)
        expected_reason = {
            "static": "content_mismatch",
            "robots": "http",
            "config": "malformed_response",
            "origin": "http",
            "shared": "session_distinct",
            "revoked": "session_revocation",
            "reset": "reset_response",
            "blocked": "answer_content",
            "cleanup": "reset_failed",
        }[wrong]
        output = capsys.readouterr().err
        assert f"reason={expected_reason}" in output
        if wrong == "cleanup":
            assert output.count("reason=reset_failed") == 1
    else:
        check.smoke(values)
        assert len(set(created)) == 2 and len(reset_calls) == 2


@pytest.mark.parametrize(
    (
        "failure_stage",
        "failure_kind",
        "expected_subcheck",
        "expected_resets",
        "cleanup_failure",
    ),
    [
        ("session_first", "answer", "session_first", 1, False),
        ("session_second", "answer", "session_second", 2, False),
        ("session_reuse", "revoked", "session_reuse", 2, False),
        ("session_first", "answer", "session_first", 1, True),
    ],
)
def test_main_preserves_original_smoke_diagnostic_after_cleanup(
    release: tuple[dict[str, Any], ...],
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    tmp_path: Path,
    failure_stage: str,
    failure_kind: str,
    expected_subcheck: str,
    expected_resets: int,
    cleanup_failure: bool,
) -> None:
    state, manifest, _ = release
    values = check.expected(state, manifest)
    state_path, manifest_path = tmp_path / "state.json", tmp_path / "manifest.json"
    state_path.write_text("{}")
    manifest_path.write_text("{}")
    reset_calls: list[int] = []
    created = 0
    sentinel = "raw-revoked-response-sentinel"

    def request(
        jar: http.cookiejar.CookieJar,
        path: str,
        body: dict[str, Any] | None = None,
        *,
        origin: str = check.profile_site,
        cookie: str | None = None,
        canary: bool = False,
    ) -> tuple[int, str, bytes]:
        nonlocal created
        if path == "/robots.txt":
            return 200, "text/plain", b"User-agent: *\nDisallow: /\n"
        if path == "/api/config":
            return (
                200,
                "application/json",
                b'{"chatEnabled": true, "maxTurns": 20, "maxMessageChars": 4000}',
            )
        if path == "/api/reset":
            reset_calls.append(id(jar))
            if cleanup_failure:
                return 502, "application/json", b"{}"
            jar.clear()
            return 200, "application/json", b'{"ok": true}'
        if path == "/api/chat":
            if origin != check.profile_site:
                return 403, "application/json", b"{}"
            if canary:
                return (
                    200,
                    "application/x-ndjson",
                    b'{"type":"canary","schema_version":1,"call_count":1,"tool_name_match":true,"route_profile_match":true,"correlation_match":true,"result_success":true,"total_usd":"4.25","success":true}\n{"type":"answer","text":"$4.25.\\n\\nEstimates only. Verify current rates with the toll operator before travel.","blocked":false}',
                )
            if cookie is not None:
                if failure_kind == "revoked":
                    raise json.JSONDecodeError(sentinel, sentinel, 0)
                return 401, "application/json", b'{"error":{"code":"session_expired"}}'
            if not list(jar):
                created += 1
                jar.set_cookie(globals()["cookie"](str(created)))
            if failure_kind == "answer" and created == (
                1 if failure_stage == "session_first" else 2
            ):
                return 200, "application/x-ndjson", b"\xff"
            return (
                200,
                "application/x-ndjson",
                b'{"type":"answer","text":"ok","blocked":false}',
            )
        return 200, "text/plain", b"static"

    def expected_stub(
        _state: dict[str, Any], _manifest: dict[str, Any]
    ) -> dict[str, Any]:
        return values

    def readiness_stub(_values: dict[str, Any]) -> None:
        return None

    monkeypatch.setattr(check, "expected", expected_stub)
    monkeypatch.setattr(check, "readiness", readiness_stub)
    monkeypatch.setattr(check, "request", request)
    monkeypatch.setattr(
        check,
        "security_checks",
        lambda: {"guardrail_blocked": True, "address_redacted": True},
    )
    monkeypatch.setattr(
        check.sys, "argv", ["check", str(state_path), str(manifest_path)]
    )

    assert check.main() == 1
    output = capsys.readouterr().err
    assert f"subcheck={expected_subcheck}" in output
    assert "status=fail" in output and "reason=malformed_response" in output
    assert sentinel not in output
    assert len(reset_calls) == expected_resets


def test_request_hashes_exact_json_bytes_and_skips_bodyless_hash(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    captured: list[Request] = []

    class Response:
        status = 200
        headers = Message()

        def __enter__(self) -> "Response":
            return self

        def __exit__(self, *_: object) -> bool:
            return False

        def read(self, _size: int) -> bytes:
            return b"ok"

    class Opener:
        def open(self, req: Request, timeout: int) -> Response:
            assert timeout <= 90
            captured.append(req)
            return Response()

    def build_opener_stub(*_handlers: object) -> Opener:
        return Opener()

    monkeypatch.setattr(
        check.urllib.request,
        "build_opener",
        build_opener_stub,
    )
    jar = http.cookiejar.CookieJar()
    body = {"message": "exact bytes", "items": [3, 1, 4], "nested": {"ok": True}}
    check.request(jar, "/api/chat", body)
    request_with_body = captured.pop()
    assert isinstance(request_with_body.data, bytes)
    assert request_with_body.data == json.dumps(body).encode()
    payload_hash = next(
        value
        for name, value in request_with_body.header_items()
        if name.lower() == "x-amz-content-sha256"
    )
    assert payload_hash == hashlib.sha256(request_with_body.data).hexdigest()
    assert len(payload_hash) == 64 and payload_hash == payload_hash.lower()
    assert all(char in "0123456789abcdef" for char in payload_hash)

    check.request(jar, "/api/config")
    bodyless_request = captured.pop()
    assert bodyless_request.data is None
    assert not any(
        name.lower() in {"content-type", "x-amz-content-sha256"}
        for name, _value in bodyless_request.header_items()
    )

    monkeypatch.setattr(check, "profile_site", "https://tollchat.ai")
    check.request(jar, "/api/config")
    production_request = captured.pop()
    assert production_request.full_url == "https://tollchat.ai/api/config"
    assert production_request.get_header("Origin") == "https://tollchat.ai"
    Response.headers["Cache-Control"] = "no-store"
    assert check.request(
        jar, "/assets/evals.css", expected_cache_control="no-store"
    ) == (200, "text/plain", b"ok")
    Response.headers.replace_header(
        "Cache-Control", "public, max-age=31536000, immutable"
    )
    with pytest.raises(check.CheckFailure, match="asset_content"):
        check.request(jar, "/assets/evals.css", expected_cache_control="no-store")


def test_request_path_failure_has_fixed_reason(
    capsys: pytest.CaptureFixture[str],
) -> None:
    with pytest.raises(check.CheckFailure):
        check.request(http.cookiejar.CookieJar(), "relative")
    assert "reason=request_path" in capsys.readouterr().err


def test_diagnostics_never_echo_sensitive_inputs(
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    response_body = "response-body-secret"
    cookie_token = "cookie-token-secret"
    prompt = "prompt-secret"
    request_header = "https://request-header-secret.example"
    response_header = "response-header-secret"
    exception_text = "exception-text-secret"

    monkeypatch.setattr(check, "PROMPT", prompt)
    with pytest.raises(check.CheckFailure):
        check.answer(
            (
                200,
                "application/x-ndjson",
                json.dumps(
                    {
                        "type": "answer",
                        "text": f"{response_body}:{check.PROMPT}",
                        "blocked": True,
                    }
                ).encode(),
            )
        )

    class FailingOpener:
        def open(self, req: Request, timeout: int) -> object:
            assert req.get_header("Origin") == request_header
            assert req.get_header("Cookie") == f"{check.COOKIE}={cookie_token}"
            raise check.urllib.error.URLError(exception_text)

    def build_failing_opener(*_handlers: object) -> FailingOpener:
        return FailingOpener()

    monkeypatch.setattr(
        check.urllib.request,
        "build_opener",
        build_failing_opener,
    )
    with pytest.raises(check.CheckFailure):
        check.request(
            http.cookiejar.CookieJar(),
            "/api/chat",
            {"message": check.PROMPT},
            origin=request_header,
            cookie=cookie_token,
        )

    jar = http.cookiejar.CookieJar()
    invalid_cookie = cookie(cookie_token, http_only=False)
    jar.set_cookie(invalid_cookie)
    with pytest.raises(check.CheckFailure):
        check.token(jar)

    class OversizedResponse:
        status = 200
        headers = Message()

        def __enter__(self) -> "OversizedResponse":
            self.headers["X-Response-Secret"] = response_header
            return self

        def __exit__(self, *_: object) -> bool:
            return False

        def read(self, size: int) -> bytes:
            return b"x" * size

    class OversizedOpener:
        def open(self, _req: Request, timeout: int) -> OversizedResponse:
            return OversizedResponse()

    def build_oversized_opener(*_handlers: object) -> OversizedOpener:
        return OversizedOpener()

    monkeypatch.setattr(
        check.urllib.request,
        "build_opener",
        build_oversized_opener,
    )
    with pytest.raises(check.CheckFailure):
        check.request(http.cookiejar.CookieJar(), "/api/config")

    output = capsys.readouterr().err
    for sentinel in (
        response_body,
        cookie_token,
        prompt,
        request_header,
        response_header,
        exception_text,
    ):
        assert sentinel not in output


def test_redirect_and_oversized_response_fail_closed(
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    with pytest.raises(ValueError):
        check.NoRedirect().redirect_request(
            None, None, 302, "", None, "https://evil.example"
        )

    class Response:
        status = 200
        headers = Message()

        def __enter__(self) -> "Response":
            return self

        def __exit__(self, *_: object) -> bool:
            return False

        def read(self, size: int) -> bytes:
            return b"x" * size

    class Opener:
        def open(self, req: Request, timeout: int) -> Response:
            assert req.full_url.startswith(check.profile_site + "/") and timeout <= 90
            return Response()

    def opener(*_handlers: object) -> Opener:
        return Opener()

    monkeypatch.setattr(check.urllib.request, "build_opener", opener)
    with pytest.raises(ValueError):
        check.request(http.cookiejar.CookieJar(), "/api/config")
    assert "reason=response_size" in capsys.readouterr().err


def test_development_private_transport_preserves_tls_hostname(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from unittest.mock import Mock

    hostname = "api123-vpce-0123.execute-api.us-east-1.amazonaws.com"
    monkeypatch.setattr(check, "profile_site", "https://" + hostname)
    monkeypatch.setattr(check, "profile_production", False)
    monkeypatch.setattr(check, "profile_path_prefix", "/preview")
    monkeypatch.setattr(
        check.socket, "gethostbyname", Mock(return_value="172.31.225.49")
    )
    connect = Mock()
    monkeypatch.setattr(check.socket, "create_connection", connect)
    connection = check.DevelopmentPrivateConnection(hostname, timeout=7)
    context = check.ssl.create_default_context()
    assert context.check_hostname and context.verify_mode == check.ssl.CERT_REQUIRED
    tls = Mock(wraps=context)
    tls.wrap_socket = Mock()
    monkeypatch.setattr(check.ssl, "create_default_context", Mock(return_value=tls))
    connection.connect()
    assert tls.minimum_version == check.ssl.TLSVersion.TLSv1_2
    connect.assert_called_once_with(("fd7a:115c:a1e0:b1a:0:1:ac1f:e131", 443), 7)
    tls.wrap_socket.assert_called_once_with(
        connect.return_value, server_hostname=hostname
    )

    connect.reset_mock()
    monkeypatch.setattr(check.socket, "gethostbyname", Mock(return_value="1.2.3.4"))
    with pytest.raises(check.CheckFailure, match="private_transport_ip"):
        connection.connect()
    connect.assert_not_called()
    monkeypatch.setattr(check, "profile_production", True)
    with pytest.raises(check.CheckFailure, match="private_transport_host"):
        connection.connect()


def test_public_post_pacing_leaves_private_transport_unpaced(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from unittest.mock import Mock

    sleep = Mock()
    monkeypatch.setattr(check.time, "sleep", sleep)
    monkeypatch.setattr(check.time, "monotonic", lambda: 110.0)
    monkeypatch.setattr(check, "public_post_spacing", 35.0)
    monkeypatch.setattr(check, "last_public_post", 100.0)
    monkeypatch.setattr(check, "profile_path_prefix", "")
    check.wait_for_public_post()
    sleep.assert_called_once_with(25.0)
    sleep.reset_mock()
    monkeypatch.setattr(check, "profile_path_prefix", "/preview")
    check.wait_for_public_post()
    sleep.assert_not_called()


def test_release_check_credential_message_matches_the_runtime_credential_pattern() -> (
    None
):
    from agent.agentcore_entrypoint import (
        _CREDENTIAL,  # pyright: ignore[reportPrivateUsage]
    )

    assert _CREDENTIAL.search(check.CREDENTIAL_PROMPT)
