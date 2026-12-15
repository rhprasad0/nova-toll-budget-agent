"""Dependencies sit at the newest release that is outside the seven-day cooldown.

These tests ask PyPI and npm what is current, so they run with `-m live`.
"""

import json
import re
import shlex
import shutil
import subprocess
import tomllib
import urllib.request
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any, cast

import pytest

pytestmark = pytest.mark.live

ROOT = Path(__file__).resolve().parents[2]
COOLDOWN = timedelta(days=7)
NPM_DIRECTORIES = (ROOT / "v2", ROOT / "v2/lambdas/chat_proxy")
HELD_BACK_NPM = {"playwright"}
RELEASE = re.compile(r"^\d+\.\d+\.\d+$")
PIN = re.compile(r'==([0-9][^",]*)"')


def run(command: list[str], cwd: Path) -> str:
    done = subprocess.run(
        command, cwd=cwd, capture_output=True, text=True, timeout=600, check=False
    )
    assert done.returncode == 0, f"{' '.join(command)}\n{done.stdout}\n{done.stderr}"
    return done.stdout


def lock_versions(lock: Path) -> dict[str, str]:
    packages = cast("list[dict[str, Any]]", tomllib.loads(lock.read_text())["package"])
    return {package["name"]: package["version"] for package in packages}


def test_python_lock_is_current_and_pins_are_newest(tmp_path: Path) -> None:
    source = ROOT / "v2/pyproject.toml"
    pinned = PIN.findall(source.read_text())
    assert pinned
    (tmp_path / "pyproject.toml").write_text(
        PIN.sub(lambda match: f'>={match.group(1)}"', source.read_text())
    )
    shutil.copy(ROOT / "v2/uv.lock", tmp_path / "uv.lock")
    run(["uv", "lock", "--upgrade"], tmp_path)
    current = lock_versions(ROOT / "v2/uv.lock")
    newest = lock_versions(tmp_path / "uv.lock")
    behind = {
        name: f"{current.get(name)} -> {version}"
        for name, version in newest.items()
        if current.get(name) != version
    }
    assert not behind, f"v2/uv.lock is behind the newest allowed release: {behind}"


def published(name: str) -> dict[str, datetime]:
    url = f"https://registry.npmjs.org/{name.replace('/', '%2F')}"
    with urllib.request.urlopen(url, timeout=60) as response:
        times = cast("dict[str, str]", json.load(response)["time"])
    return {
        version: datetime.fromisoformat(stamp)
        for version, stamp in times.items()
        if RELEASE.match(version)
    }


def newest_outside_cooldown(name: str) -> str:
    cutoff = datetime.now(UTC) - COOLDOWN
    eligible = {
        version: stamp for version, stamp in published(name).items() if stamp <= cutoff
    }
    return max(eligible, key=lambda version: tuple(map(int, version.split("."))))


@pytest.mark.parametrize("directory", NPM_DIRECTORIES, ids=lambda path: path.name)
def test_npm_dependencies_are_newest_outside_cooldown(directory: Path) -> None:
    manifest = json.loads((directory / "package.json").read_text())
    lock = json.loads((directory / "package-lock.json").read_text())
    declared: dict[str, str] = {
        **manifest.get("dependencies", {}),
        **manifest.get("devDependencies", {}),
    }
    behind: dict[str, str] = {}
    for name, spec in declared.items():
        if name in HELD_BACK_NPM:
            continue
        newest = newest_outside_cooldown(name)
        locked = lock["packages"][f"node_modules/{name}"]["version"]
        if {spec, locked} != {newest}:
            behind[name] = f"package.json {spec}, lock {locked}, newest {newest}"
    assert not behind, (
        f"{directory.name} is behind the newest allowed release: {behind}"
    )


def test_lambda_requirements_are_current(tmp_path: Path) -> None:
    dashboard = ROOT / "dashboard"
    committed = (dashboard / "lambda-requirements.txt").read_text()
    command = re.search(r"#    (uv pip compile .*)", committed)
    assert command
    requirements = (dashboard / "lambda-requirements.in").read_text()
    (tmp_path / "lambda-requirements.in").write_text(requirements.replace("==", ">="))
    run(shlex.split(command.group(1).replace("7 days", '"7 days"')), tmp_path)
    regenerated = (tmp_path / "lambda-requirements.txt").read_text()

    def pins(text: str) -> dict[str, str]:
        return dict(re.findall(r"^([A-Za-z0-9_.-]+)==(\S+)", text, re.MULTILINE))

    old, new = pins(committed), pins(regenerated)
    behind = {
        name: f"{old.get(name)} -> {version}"
        for name, version in new.items()
        if old.get(name) != version
    }
    held = {
        re.split(r"[\[=]", line)[0].lower(): line.rpartition("==")[2]
        for line in requirements.splitlines()
        if "==" in line
    }
    held = {name: version for name, version in held.items() if new[name] != version}
    assert not behind and not held, (
        f"lambda-requirements is behind: {behind}; .in pins not at newest: {held}"
    )
    assert regenerated == committed
