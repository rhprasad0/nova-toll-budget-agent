"""Every pinned dependency is the newest release that is at least seven days old."""

import json
import re
import tomllib
import urllib.parse
import urllib.request
from collections.abc import Iterable
from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, datetime, timedelta
from functools import cache
from pathlib import Path
from typing import Any, cast

import pytest
from packaging.requirements import Requirement
from packaging.specifiers import SpecifierSet
from packaging.utils import canonicalize_name
from packaging.version import InvalidVersion, Version

pytestmark = pytest.mark.live

ROOT = Path(__file__).resolve().parents[2]
V2 = ROOT / "v2"
COOLDOWN = timedelta(days=7)
PYTHON = Version("3.13")
HELD = {
    "opentelemetry-sdk": Version("1.45.2"),
    "pyyaml": Version("6.0.3"),
}


def cutoff() -> datetime:
    return datetime.now(UTC) - COOLDOWN


def fetch_json(url: str) -> dict[str, Any]:
    request = urllib.request.Request(url, headers={"Accept": "application/json"})
    with urllib.request.urlopen(request, timeout=60) as response:
        return cast(dict[str, Any], json.load(response))


def parse_time(stamp: str) -> datetime:
    parsed = datetime.fromisoformat(stamp.replace("Z", "+00:00"))
    return parsed if parsed.tzinfo else parsed.replace(tzinfo=UTC)


@cache
def pypi_newest(name: str, allowed: str) -> Version:
    releases = fetch_json(f"https://pypi.org/pypi/{name}/json")["releases"]
    limit = cutoff()
    specifier = SpecifierSet(allowed)
    candidates: list[Version] = []
    for text, files in releases.items():
        try:
            version = Version(text)
        except InvalidVersion:
            continue
        usable = [
            file
            for file in files
            if not file.get("yanked")
            and parse_time(file["upload_time_iso_8601"]) <= limit
            and PYTHON in SpecifierSet(file.get("requires_python") or "")
        ]
        if usable and not version.is_prerelease and version in specifier:
            candidates.append(version)
    return max(candidates)


@cache
def npm_newest(name: str) -> str:
    document = fetch_json(
        f"https://registry.npmjs.org/{urllib.parse.quote(name, safe='@')}"
    )
    limit = cutoff()
    candidates: list[tuple[int, ...]] = []
    for text, published in document["time"].items():
        if re.fullmatch(r"\d+\.\d+\.\d+", text) and parse_time(published) <= limit:
            candidates.append(tuple(int(part) for part in text.split(".")))
    return ".".join(str(part) for part in max(candidates))


def pin_specifier(requirement: Requirement) -> str:
    if any(spec.operator == "==" for spec in requirement.specifier):
        return ""
    return str(requirement.specifier)


def python_requirements(lines: Iterable[str]) -> list[Requirement]:
    return [Requirement(line) for line in lines]


def locked_versions() -> dict[str, str]:
    lock = tomllib.loads((V2 / "uv.lock").read_text(encoding="utf-8"))
    return {package["name"]: package["version"] for package in lock["package"]}


def stale_python(
    wanted: dict[str, str], newest: dict[str, Version], where: str
) -> list[str]:
    return [
        f"{where}: {name} is {have}, newest release outside the cooldown is {newest[name]}"
        for name, have in wanted.items()
        if Version(have) != newest[name]
    ]


def canonical(name: str) -> str:
    return str(canonicalize_name(name))


def newest_release(requirement: Requirement) -> Version:
    return pypi_newest(canonical(requirement.name), pin_specifier(requirement))


def newest_for(requirements: list[Requirement]) -> dict[str, Version]:
    with ThreadPoolExecutor(max_workers=8) as pool:
        results = list(pool.map(newest_release, requirements))
    return {
        canonical(requirement.name): version
        for requirement, version in zip(requirements, results, strict=True)
    }


def test_uv_lock_holds_the_newest_release_of_each_direct_dependency() -> None:
    project = tomllib.loads((V2 / "pyproject.toml").read_text(encoding="utf-8"))
    lines = list(project["project"]["dependencies"])
    for group in project["dependency-groups"].values():
        lines.extend(group)
    requirements = python_requirements(lines)
    newest = {**newest_for(requirements), **HELD}
    locked = locked_versions()
    stale = stale_python({name: locked[name] for name in newest}, newest, "v2/uv.lock")
    assert not stale, "\n".join(stale)


@pytest.mark.parametrize(
    "requirements",
    ["v2/scripts/loader-requirements", "dashboard/lambda-requirements"],
)
def test_hashed_requirements_hold_the_newest_release_of_each_pin(
    requirements: str,
) -> None:
    pinned = python_requirements(
        line.strip()
        for line in (ROOT / f"{requirements}.in")
        .read_text(encoding="utf-8")
        .splitlines()
        if line.strip() and not line.startswith("#")
    )
    newest = newest_for(pinned)
    compiled = {
        canonical(match["name"]): match["version"]
        for match in re.finditer(
            r"^(?P<name>[A-Za-z0-9_.\-]+)==(?P<version>\S+) \\$",
            (ROOT / f"{requirements}.txt").read_text(encoding="utf-8"),
            re.MULTILINE,
        )
    }
    every = newest_for([Requirement(name) for name in compiled])
    stale = stale_python(compiled, every, f"{requirements}.txt")
    stale += stale_python(
        {canonical(pin.name): str(next(iter(pin.specifier)).version) for pin in pinned},
        newest,
        f"{requirements}.in",
    )
    assert not stale, "\n".join(stale)


@pytest.mark.parametrize("directory", ["v2", "v2/lambdas/chat_proxy"])
def test_npm_packages_hold_the_newest_release_outside_the_cooldown(
    directory: str,
) -> None:
    package = json.loads(
        (ROOT / directory / "package.json").read_text(encoding="utf-8")
    )
    lock = json.loads(
        (ROOT / directory / "package-lock.json").read_text(encoding="utf-8")
    )
    declared: dict[str, str] = {
        **package.get("dependencies", {}),
        **package.get("devDependencies", {}),
    }
    with ThreadPoolExecutor(max_workers=8) as pool:
        newest = dict(zip(declared, pool.map(npm_newest, declared), strict=True))
    stale = [
        f"{directory}/package.json: {name} is {have}, newest release outside the cooldown is {newest[name]}"
        for name, have in declared.items()
        if have != newest[name]
    ]
    stale += [
        f"{directory}/package-lock.json: {name} is {lock['packages'][f'node_modules/{name}']['version']}, package.json wants {have}"
        for name, have in declared.items()
        if lock["packages"][f"node_modules/{name}"]["version"] != have
    ]
    assert not stale, "\n".join(stale)
