"""Every pinned dependency is the newest release outside the 7-day cooldown.

Run with `pytest -m live tests/test_dependency_freshness.py`: it asks PyPI and npm.
"""

from __future__ import annotations

import json
import re
import shutil
import subprocess
import tomllib
import urllib.request
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any, cast

import pytest
from packaging.version import InvalidVersion, Version

pytestmark = pytest.mark.live

ROOT = Path(__file__).resolve().parents[2]
V2 = ROOT / "v2"
DASHBOARD = ROOT / "dashboard"
COOLDOWN = timedelta(days=7)
HELD_BACK_BY_HAND = {"playwright"}
PINNED_BY_DEPENDENT = {"opentelemetry-sdk": "aws-opentelemetry-distro"}
NPM_MANIFESTS = (V2 / "package.json", V2 / "lambdas/chat_proxy/package.json")
PIN = re.compile(r"^\s*\"?([A-Za-z0-9][A-Za-z0-9._-]*)(?:\[[^\]]*\])?==([^\s\";,]+)")


def fetch(url: str) -> dict[str, Any]:
    with urllib.request.urlopen(url, timeout=60) as response:
        return cast(dict[str, Any], json.load(response))


def stamp(text: str) -> datetime:
    return datetime.fromisoformat(text.replace("Z", "+00:00")).astimezone(UTC)


def newest_pypi(name: str) -> str:
    cutoff = datetime.now(UTC) - COOLDOWN
    releases = cast(
        dict[str, list[dict[str, Any]]],
        fetch(f"https://pypi.org/pypi/{name}/json")["releases"],
    )
    eligible: list[Version] = []
    for text, files in releases.items():
        try:
            version = Version(text)
        except InvalidVersion:
            continue
        usable = [f for f in files if not f["yanked"]]
        if version.is_prerelease or not usable:
            continue
        if min(stamp(f["upload_time_iso_8601"]) for f in usable) <= cutoff:
            eligible.append(version)
    return str(max(eligible))


def required_by_newest(dependent: str, name: str) -> str:
    version = newest_pypi(dependent)
    metadata = fetch(f"https://pypi.org/pypi/{dependent}/{version}/json")
    requires = cast(list[str], metadata["info"]["requires_dist"])
    pins = [m[2] for r in requires if (m := PIN.match(r)) and m[1] == name]
    assert pins, f"{dependent} {version} no longer pins {name}"
    return pins[0]


def newest_npm(name: str) -> str:
    cutoff = datetime.now(UTC) - COOLDOWN
    times = cast(
        dict[str, str],
        fetch(f"https://registry.npmjs.org/{name.replace('/', '%2F')}")["time"],
    )
    eligible = [
        tuple(int(part) for part in text.split("."))
        for text, released in times.items()
        if re.fullmatch(r"\d+\.\d+\.\d+", text) and stamp(released) <= cutoff
    ]
    return ".".join(str(part) for part in max(eligible))


def pins_in(lines: list[str]) -> list[tuple[str, str]]:
    return [(m[1], m[2]) for line in lines if (m := PIN.match(line))]


def pyproject_pins() -> list[tuple[str, str]]:
    project = tomllib.loads((V2 / "pyproject.toml").read_text(encoding="utf-8"))
    requirements = list(cast(list[str], project["project"]["dependencies"]))
    for group in cast(dict[str, list[str]], project["dependency-groups"]).values():
        requirements.extend(group)
    return pins_in(requirements)


def dashboard_pins() -> list[tuple[str, str]]:
    lines = (DASHBOARD / "lambda-requirements.in").read_text(encoding="utf-8")
    return pins_in(lines.splitlines())


def npm_pins() -> list[tuple[Path, str, str]]:
    pins: list[tuple[Path, str, str]] = []
    for manifest in NPM_MANIFESTS:
        document = json.loads(manifest.read_text(encoding="utf-8"))
        for section in ("dependencies", "devDependencies"):
            for name, version in document.get(section, {}).items():
                if name not in HELD_BACK_BY_HAND:
                    pins.append((manifest, name, version))
    return pins


def stale_message(where: str, name: str, pinned: str, newest: str) -> str:
    return f"{where}: {name}=={pinned} but {newest} is the newest release at least 7 days old"


@pytest.mark.parametrize(("name", "pinned"), pyproject_pins())
def test_pyproject_pin_is_newest_outside_cooldown(name: str, pinned: str) -> None:
    newest = (
        required_by_newest(PINNED_BY_DEPENDENT[name], name)
        if name in PINNED_BY_DEPENDENT
        else newest_pypi(name)
    )
    assert pinned == newest, stale_message("v2/pyproject.toml", name, pinned, newest)


@pytest.mark.parametrize(("name", "pinned"), dashboard_pins())
def test_dashboard_pin_is_newest_outside_cooldown(name: str, pinned: str) -> None:
    newest = newest_pypi(name)
    assert pinned == newest, stale_message(
        "dashboard/lambda-requirements.in", name, pinned, newest
    )


@pytest.mark.parametrize(
    ("manifest", "name", "pinned"),
    npm_pins(),
    ids=lambda value: value.parent.name if isinstance(value, Path) else str(value),
)
def test_npm_pin_is_newest_outside_cooldown(
    manifest: Path, name: str, pinned: str
) -> None:
    newest = newest_npm(name)
    assert pinned == newest, stale_message(
        str(manifest.relative_to(ROOT)), name, pinned, newest
    )


def test_uv_lock_has_nothing_left_to_upgrade(tmp_path: Path) -> None:
    for name in ("pyproject.toml", "uv.lock"):
        shutil.copy(V2 / name, tmp_path / name)
    result = subprocess.run(
        ["uv", "lock", "--upgrade", "--dry-run"],
        cwd=tmp_path,
        capture_output=True,
        text=True,
        check=True,
    )
    changes = [
        line
        for line in result.stderr.splitlines()
        if line.startswith(("Update ", "Add ", "Remove "))
    ]
    assert not changes, "uv lock --upgrade would change v2/uv.lock:\n" + "\n".join(
        changes
    )


def test_dashboard_requirements_match_a_fresh_compile(tmp_path: Path) -> None:
    shutil.copy(DASHBOARD / "lambda-requirements.in", tmp_path)
    subprocess.run(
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
        cwd=tmp_path,
        capture_output=True,
        text=True,
        check=True,
    )
    fresh = (tmp_path / "lambda-requirements.txt").read_text(encoding="utf-8")
    committed = (DASHBOARD / "lambda-requirements.txt").read_text(encoding="utf-8")
    assert fresh == committed, (
        "dashboard/lambda-requirements.txt is not what a fresh compile gives"
    )
