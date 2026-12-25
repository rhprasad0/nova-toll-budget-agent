#!/usr/bin/env python3
"""Classify bounded private deployment diagnostics without printing them."""

from __future__ import annotations

import re
import sys
from pathlib import Path

MAX_BYTES = 64 * 1024
OBSERVATION_REASONS = (
    "canary_answer",
    "canary_contract",
    "canary_disclaimer",
    "canary_event",
    "canary_evidence",
    "canary_grounding",
    "canary_http",
    "canary_terminal",
    "canary_timeout",
    "invoked_release",
    "serving_identity",
    "http",
    "timeout",
    "response_size",
    "observation_failed",
    "observation_timeout",
)
GATE_REASONS = (
    "release_reused",
    "resume_claim",
    "resume_record",
    "resume_state",
    "resume_bundle",
    "incomplete_or_drift",
    "shared_package_boundary",
    "shared_package_evidence",
    "shared_package_path",
    "shared_package_hash",
    "shared_readback",
    "shared_compatibility",
    "public_chat_identity",
    "public_chat_code",
    "phase_boundary",
    "field_boundary",
    "cost_release_boundary",
    "unknown_target",
    "provider",
    "false_noop",
    "moved_or_duplicate",
    "action",
    "release_output",
    "gate_rejected",
    *OBSERVATION_REASONS,
)
REASONS = (
    "access_denied",
    "expired_credentials",
    "network",
    "dns",
    "tls",
    "backend_config",
    "state_lock",
    "provider_installation",
    "checksum",
    "malformed_input",
    "unclassified",
    "diagnostic_unavailable",
    *GATE_REASONS,
)

PATTERNS = (
    (
        "access_denied",
        (
            r"\baccess ?denied(?:exception)?\b",
            r"\bpermission denied\b",
            r"\bunauthori[sz]ed\b",
            r"\bforbidden\b",
        ),
    ),
    (
        "expired_credentials",
        (
            r"expired (?:credentials?|token)",
            r"\bexpired(?:token|credentials?)(?:exception)?\b",
            r"token (?:has )?expired",
            r"security token included in the request is expired",
        ),
    ),
    (
        "dns",
        (
            r"could not resolve host",
            r"name or service not known",
            r"no such host",
            r"temporary failure in name resolution",
            r"\bdns\b",
        ),
    ),
    ("tls", (r"\btls\b", r"\bssl\b", r"certificate verify failed", r"x509")),
    (
        "state_lock",
        (
            r"state lock",
            r"acquiring the state lock",
            r"conditionalcheckfailedexception",
            r"failed to lock",
        ),
    ),
    (
        "checksum",
        (r"checksum", r"doesn'?t match any of the checksums", r"integrity check"),
    ),
    (
        "provider_installation",
        (
            r"failed to install provider",
            r"provider installation",
            r"could not retrieve providers",
            r"could not find provider",
        ),
    ),
    (
        "backend_config",
        (
            r"backend configuration",
            r"configuring the backend",
            r"invalid backend",
            r"backend.*(?:bucket|key)",
        ),
    ),
    (
        "malformed_input",
        (
            r"malformed",
            r"invalid input",
            r"invalid character",
            r"unexpected end",
            r"(?:json|input).*invalid",
            r"invalid.*json",
            r"parse error",
        ),
    ),
    (
        "network",
        (
            r"\bnetwork\b",
            r"connection (?:reset|refused|timed out)",
            r"i/o timeout",
            r"timeout while connecting",
        ),
    ),
)


DETAIL = re.compile(
    r"deployment_gate_detail=("
    r"[a-z][a-z0-9_]{0,79}\.[A-Za-z_][A-Za-z0-9_-]{0,79}"
    r'(?:\["(?:blue|green)"\]|\[\*\])?'
    r": [a-z][a-z0-9_]{0,79}(?:, [a-z][a-z0-9_]{0,79}){0,39})"
)
MAX_DETAILS = 20


def _read(path: str) -> str:
    file_path = Path(path)
    with file_path.open("rb") as handle:
        data = handle.read(MAX_BYTES)
    return data.decode("utf-8")


def classify(paths: list[str]) -> str:
    if not paths:
        return "diagnostic_unavailable"
    try:
        text = "\n".join(_read(path) for path in paths)
    except (OSError, UnicodeError):
        return "diagnostic_unavailable"
    return classify_text(text)


def classify_text(text: str) -> str:
    # Only exact, finite markers emitted by the release gate may cross the
    # private-log boundary. Never echo exception text or arbitrary reason values.
    for line in text.splitlines():
        for reason in GATE_REASONS:
            if line == f"deployment_gate_reason={reason}":
                return reason
    lowered = text.casefold()
    for reason, patterns in PATTERNS:
        if any(re.search(pattern, lowered) for pattern in patterns):
            return reason
    return "unclassified"


def details(paths: list[str]) -> list[str]:
    try:
        text = "\n".join(_read(path) for path in paths)
    except (OSError, UnicodeError):
        return []
    matches = [DETAIL.fullmatch(line) for line in text.splitlines()]
    found = dict.fromkeys(match[1] for match in matches if match)
    return list(found)[:MAX_DETAILS]


def main(argv: list[str]) -> int:
    if argv[1:2] == ["--details"]:
        print("\n".join(details(argv[2:])))
        return 0
    reason = classify(argv[1:])
    print(reason)
    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv))
