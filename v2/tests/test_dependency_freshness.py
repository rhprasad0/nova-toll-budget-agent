"""Dependencies sit at their newest release outside the 7-day cooldown.

Opt-in like the other live checks: it asks PyPI and npm what is newest today.
"""

from __future__ import annotations

import json
import re
import shutil
import subprocess
import tempfile
import tomllib
from datetime import UTC, datetime, timedelta
from pathlib import Path
from urllib.request import urlopen

import pytest

pytestmark = pytest.mark.live

ROOT = Path(__file__).resolve().parents[2]
V2 = ROOT / "v2"
DASHBOARD = ROOT / "dashboard"
COOLDOWN = timedelta(days=7)
HUMAN_OWNED_NPM = "playwright"


def _run(command: list[str], cwd: Path) -> str:
    done = subprocess.run(
        command, cwd=cwd, capture_output=True, text=True, timeout=600, check=False
    )
    assert done.returncode == 0, f"{command}: {done.stderr}"
    return done.stdout + done.stderr


def _version_key(version: str) -> tuple[int, ...]:
    return tuple(int(part) for part in version.split("."))


def _newest_outside_cooldown(package: str) -> str:
    with urlopen(f"https://pypi.org/pypi/{package}/json", timeout=60) as response:
        releases = json.load(response)["releases"]
    cutoff = datetime.now(UTC) - COOLDOWN
    eligible: list[str] = []
    for version, files in releases.items():
        live = [item for item in files if not item.get("yanked")]
        if not live or not re.fullmatch(r"\d+(\.\d+)*", version):
            continue
        first_upload = min(
            datetime.fromisoformat(item["upload_time_iso_8601"]) for item in live
        )
        if first_upload <= cutoff:
            eligible.append(version)
    return max(eligible, key=_version_key)


def _pins(requirements: list[str]) -> dict[str, str]:
    pins: dict[str, str] = {}
    for requirement in requirements:
        found = re.fullmatch(
            r"([A-Za-z0-9._-]+)(?:\[[^\]]*\])?==([0-9.]+)", requirement
        )
        if found:
            pins[found[1]] = found[2]
    return pins


def test_uv_lock_is_at_newest_release_outside_cooldown() -> None:
    output = _run(["uv", "lock", "--upgrade", "--dry-run"], V2)
    assert not re.findall(r"^(?:Update|Add|Remove) .*$", output, re.MULTILINE), output


def test_pyproject_pins_are_at_newest_release_outside_cooldown() -> None:
    project = tomllib.loads((V2 / "pyproject.toml").read_text(encoding="utf-8"))
    requirements = [
        *project["project"]["dependencies"],
        *(item for group in project["dependency-groups"].values() for item in group),
    ]
    behind = {
        name: (pinned, newest)
        for name, pinned in _pins(requirements).items()
        if (newest := _newest_outside_cooldown(name)) != pinned
    }
    assert not behind, f"pin -> newest outside the cooldown: {behind}"


@pytest.mark.parametrize("directory", [V2, V2 / "lambdas" / "chat_proxy"])
def test_npm_manifest_is_at_newest_release_outside_cooldown(directory: Path) -> None:
    output = _run(
        [
            "npx",
            "--yes",
            "npm-check-updates@23.1.1",
            "--cooldown",
            "7",
            "--reject",
            HUMAN_OWNED_NPM,
            "--jsonUpgraded",
        ],
        directory,
    )
    assert json.loads(output[output.index("{") :]) == {}, output


def test_dashboard_lambda_requirements_are_at_newest_release_outside_cooldown() -> None:
    with tempfile.TemporaryDirectory() as scratch:
        work = Path(scratch)
        shutil.copy(DASHBOARD / "lambda-requirements.in", work)
        _run(
            [
                "uv",
                "pip",
                "compile",
                "--generate-hashes",
                "--python-platform",
                "x86_64-manylinux2014",
                "--python-version",
                "3.13",
                "--exclude-newer",
                "7 days",
                "lambda-requirements.in",
                "-o",
                "lambda-requirements.txt",
            ],
            work,
        )
        fresh = (work / "lambda-requirements.txt").read_text(encoding="utf-8")
    assert fresh == (DASHBOARD / "lambda-requirements.txt").read_text(encoding="utf-8")


def test_release_manifest_matches_the_tracked_files() -> None:
    output = _run(["python3", "v2/scripts/update_release_manifest.py", "--check"], ROOT)
    assert "stale" not in output, output
