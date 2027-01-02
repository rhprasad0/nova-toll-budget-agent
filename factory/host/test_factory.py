"""Checks that need no Docker: the toolchain image and the proxy allowlists keep their shape."""

import json
import os
import subprocess
from pathlib import Path

import yaml

FACTORY = Path(__file__).resolve().parents[1]
ROOT = FACTORY.parent


def test_only_main_publishes_the_toolchain_image_with_provenance() -> None:
    workflows = ROOT / ".github/workflows"
    publish_workflow = yaml.safe_load((workflows / "toolchain-image.yml").read_text())
    assert set(publish_workflow[True]) == {"push", "workflow_dispatch"}
    assert publish_workflow[True]["push"]["branches"] == ["main"]
    publish = publish_workflow["jobs"]["publish"]
    assert publish["if"] == "github.ref == 'refs/heads/main'"
    assert publish["permissions"]["attestations"] == "write"
    steps = [step.get("uses", "") + step.get("run", "") for step in publish["steps"]]
    builds = [step for step in steps if "docker build" in step]
    assert len(builds) == 1
    assert "--target toolchain --file factory/agent/Dockerfile" in builds[0]
    assert any(step.startswith("actions/attest-build-provenance@") for step in steps)
    build_workflow = yaml.safe_load(
        (workflows / "toolchain-image-build.yml").read_text()
    )
    assert set(build_workflow[True]) == {"pull_request"}
    assert build_workflow["permissions"] == {"contents": "read"}
    build_steps = build_workflow["jobs"]["build"]["steps"]
    assert all("push" not in step.get("run", "") for step in build_steps)
    assert all("login" not in step.get("run", "") for step in build_steps)


def test_proxy_allowlist_has_no_wildcards_and_github_only_by_path() -> None:
    paths: dict[str, list[str]] = {}
    for line in (FACTORY / "proxy/allowlist.txt").read_text().splitlines():
        if line.strip() and not line.startswith("#"):
            host, _, path = line.strip().partition("/")
            paths.setdefault(host, []).append(path)
    assert paths["api.anthropic.com"] == [""]
    assert not [host for host in paths if "*" in host]
    # GitHub only by path, and only for one repository's release downloads each.
    github = paths["github.com"]
    assert all(path.split("/")[2:4] == ["releases", "download"] for path in github)
    assert "" not in github


def test_sandbox_allowlist_reaches_only_the_worker_api_and_model_calls() -> None:
    hosts: dict[str, list[str]] = {}
    lines = (FACTORY / "proxy/sandbox-allowlist.txt").read_text().splitlines()
    for line in lines:
        if line.strip() and not line.startswith("#"):
            host, _, path = line.split()[0].partition("/")
            hosts.setdefault(host, []).append(path)
    assert sorted(hosts["api.anthropic.com"]) == [
        "v1/environments/",
        "v1/messages",
        "v1/sessions/",
        "v1/skills/",
    ]
    assert sorted(hosts["api.openai.com"]) == ["v1/chat/completions", "v1/responses"]
    assert "api.exa.ai" not in hosts
    assert "" not in hosts["github.com"] and "" not in hosts["api.github.com"]


def test_corpus_allowlist_has_no_wildcard_and_reads_only_publishers() -> None:
    entries: dict[str, list[str]] = {}
    for line in (FACTORY / "proxy/corpus-allowlist.txt").read_text().splitlines():
        if line.strip() and not line.startswith("#"):
            entry, *method = line.split()
            entries[entry] = method
    assert "*" not in entries
    publishers = json.loads((FACTORY.parent / "v2/corpus/publishers.json").read_text())
    hosts = {host for entry in publishers.values() for host in entry["hosts"]}
    assert {entry for entry in entries if entry in hosts} == hosts
    assert all(entries[host] == ["GET"] for host in hosts)
    writable = {entry for entry, method in entries.items() if method != ["GET"]}
    assert writable == {
        "api.anthropic.com/v1/environments/",
        "api.anthropic.com/v1/sessions/",
        "api.anthropic.com/v1/skills/",
        "api.exa.ai/search",
        "api.exa.ai/contents",
        "nova-toll-corpus-903859731897.s3.amazonaws.com",
        "nova-toll-corpus-903859731897.s3.us-east-1.amazonaws.com",
        "github.com/rhprasad0/nova-toll-budget-agent/",
        "github.com/rhprasad0/nova-toll-budget-agent.git/",
    }


def test_setup_pushes_with_a_stored_token_and_stops_without_one(tmp_path: Path) -> None:
    setup = (FACTORY / "sandbox/setup.sh").read_text()
    assert "gh auth token" not in setup
    assert 'GITHUB_TOKEN="$push_token"' in setup
    start = setup.index('push_token="$(')
    guard = setup[start : setup.index("\nfi\n", start) + 4]
    token = tmp_path / "github-write-token"
    script = f'write_token={token}\n{guard}printf "%s" "$push_token"'

    def run() -> subprocess.CompletedProcess[str]:
        return subprocess.run(
            ["bash", "-c", script], capture_output=True, text=True, check=False
        )

    missing = run()
    assert missing.returncode == 1 and str(token) in missing.stderr
    token.write_text("\n")
    assert run().returncode == 1
    token.write_text(" github_pat_test\r\n")
    assert (run().returncode, run().stdout) == (0, "github_pat_test")


def test_setup_keeps_one_environment_key_from_an_edited_file(tmp_path: Path) -> None:
    setup = (FACTORY / "sandbox/setup.sh").read_text().splitlines()
    reads = [line.strip() for line in setup if line.strip().startswith(("key=", "id="))]
    environment = tmp_path / "factory-corpus.env"
    environment.write_text(
        "ANTHROPIC_ENVIRONMENT_ID=env_1\nANTHROPIC_ENVIRONMENT_KEY=\n"
        "ANTHROPIC_ENVIRONMENT_KEY=sk-ant-oat01-test\n"
    )
    script = "\n".join(
        [f"environment={environment}", *reads, 'printf "%s|%s" "$id" "$key"']
    )
    result = subprocess.run(
        ["bash", "-c", script], capture_output=True, text=True, check=True
    )
    assert result.stdout == "env_1|sk-ant-oat01-test"


def test_setup_removes_every_toolchain_image_but_the_pinned_one(tmp_path: Path) -> None:
    setup = (FACTORY / "sandbox/setup.sh").read_text()
    start = setup.index('  as_user "$user" docker images --digests')
    end = setup.index("  systemctl daemon-reload", start)
    (pin,) = [line for line in setup.splitlines() if line.startswith("toolchain=")]
    dockerfile = (FACTORY / "sandbox/Dockerfile").read_text()
    pinned = dockerfile.splitlines()[0].removeprefix("FROM ")
    repository = pinned.partition("@")[0]
    old = [f"{repository}@sha256:{digit * 64}" for digit in "12"]
    listed = tmp_path / "listed"
    removed = tmp_path / "removed"
    docker = tmp_path / "docker"
    docker.write_text(
        "#!/usr/bin/env bash\n"
        f'[[ "$1" == images && "${{@: -1}}" == "{repository}" ]] && cat {listed}\n'
        f'[[ "$1 $2" == "image rm" ]] && printf "%s\\n" "${{@:3}}" >> {removed}\n'
        "exit 0\n"
    )
    docker.chmod(0o755)
    script = "\n".join(
        [
            "set -euo pipefail",
            f"here={FACTORY / 'sandbox'} user=factory-read",
            'as_user() { shift; "$@"; }',
            pin,
            setup[start:end],
        ]
    )
    env = {"PATH": f"{tmp_path}:{os.environ['PATH']}"}
    listed.write_text(f"{pinned}\n")
    subprocess.run(["bash", "-c", script], env=env, check=True)
    assert not removed.exists()
    listed.write_text("\n".join([old[0], pinned, old[1]]) + "\n")
    subprocess.run(["bash", "-c", script], env=env, check=True)
    assert removed.read_text().split() == old
