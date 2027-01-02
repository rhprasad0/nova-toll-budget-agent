"""Dashboard end to end: fake Anthropic and GitHub APIs, then ingest, then HTTP GET against a real database."""

import http.client
import json
import re
import subprocess
import sys
import threading
import urllib.error
import urllib.request
from collections.abc import Callable, Generator
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import TYPE_CHECKING, Any
from unittest.mock import Mock
from urllib.parse import parse_qs, urlsplit

import pytest

from dashboard.fake_client import FakeAnalytics, FakeGitHub, FakeManagedAgents

if TYPE_CHECKING:
    from dashboard.ingest import IngestResult

REPOSITORY = Path(__file__).resolve().parents[2]
DATABASE = "nova_toll_dashboard_test"
DATABASE_URL = f"postgresql:///{DATABASE}"
NOW = datetime(2026, 11, 23, 12, 0, tzinfo=UTC)
WORKSPACE = "wrkspc_01FDNWCYNuxbxcZhFsD76VoQ"
WORKER = "agent_01Y8aT4NryjgTqtipBqBssyY"
REVIEWER = "agent_011ssC4G41v97wCzCAjg8iQU"
UNMAPPED = "agent_01ZZunmapped"
DOCS = "agent_01N8SxzRnREt1Rzsu6LCRzPD"
REPO = "rhprasad0/nova-toll-budget-agent"
OPUS = "claude-opus-4-7"
SONNET = "claude-sonnet-4-6"
DAY_A = "2026-11-20"
DAY_B = "2026-11-21"


def usage_row(
    day: str,
    agent: str | None,
    session: str | None,
    model: str | None,
    uncached: int,
    cache_1h: int,
    cache_5m: int,
    read: int,
    output: int,
) -> dict[str, Any]:
    return {
        "starting_at": f"{day}T00:00:00Z",
        "ending_at": f"{day}T00:00:00Z",
        "group": {"agent_id": agent, "session_id": session, "model": model},
        "usage": {
            "uncached_input_tokens": uncached,
            "cache_creation": {
                "ephemeral_1h_input_tokens": cache_1h,
                "ephemeral_5m_input_tokens": cache_5m,
            },
            "cache_read_input_tokens": read,
            "output_tokens": output,
            "total_tokens": uncached + cache_1h + cache_5m + read + output,
            "requests": 3,
            "server_tool_use": {"web_search_requests": 0},
        },
    }


def cost_row(
    day: str,
    agent: str | None,
    session: str | None,
    cost_type: str,
    cents: str,
    model: str | None = OPUS,
    token_type: str | None = None,
) -> dict[str, Any]:
    return {
        "starting_at": f"{day}T00:00:00Z",
        "ending_at": f"{day}T00:00:00Z",
        "group": {
            "agent_id": agent,
            "session_id": session,
            "model": model,
            "cost_type": cost_type,
            "token_type": token_type,
        },
        "cost": {
            "amount": cents,
            "list_amount": cents,
            "currency": "USD",
            "requests": 1,
        },
    }


def usage_rows() -> list[dict[str, Any]]:
    return [
        usage_row(DAY_A, WORKER, "s1", OPUS, 1000, 0, 1000, 8000, 500),
        usage_row(DAY_B, WORKER, "s2", OPUS, 2000, 0, 0, 2000, 1000),
        usage_row(DAY_B, WORKER, "s3", SONNET, 1000, 0, 0, 0, 100),
        usage_row(DAY_B, REVIEWER, "s4", OPUS, 500, 500, 0, 4000, 200),
        usage_row(DAY_A, UNMAPPED, "s5", SONNET, 100, 0, 0, 0, 10),
        usage_row(DAY_A, None, None, None, 50, 0, 0, 0, 5),
    ]


def cost_rows() -> list[dict[str, Any]]:
    return [
        cost_row(DAY_A, WORKER, "s1", "tokens", "4120.000000", token_type="output"),
        cost_row(DAY_A, WORKER, "s1", "session_usage", "80.000000", None),
        cost_row(DAY_B, WORKER, "s2", "tokens", "1000.000000"),
        cost_row(DAY_B, WORKER, "s3", "tokens", "300.000000", SONNET),
        cost_row(DAY_B, WORKER, "s3", "web_search", "50.000000", SONNET),
        cost_row(DAY_B, REVIEWER, "s4", "tokens", "2500.000000"),
        cost_row(DAY_B, REVIEWER, "s4", "code_execution", "25.000000", None),
        cost_row(DAY_A, UNMAPPED, "s5", "tokens", "10.000000", SONNET),
        cost_row(DAY_A, None, None, "tokens", "5.000000", None),
    ]


def agent(agent_id: str, name: str, archived: str | None = None) -> dict[str, Any]:
    return {
        "id": agent_id,
        "name": name,
        "description": f"The {name}.",
        "archived_at": archived,
    }


def session(
    session_id: str,
    agent_id: str,
    created: str,
    metadata: dict[str, str],
    *,
    status: str = "terminated",
    graded: str | None = None,
    cents: str | None = "100",
    seconds: float | None = 600.0,
    name: str = "",
) -> dict[str, Any]:
    return {
        "id": session_id,
        "agent": {"id": agent_id, "name": name or agent_id, "description": ""},
        "created_at": created,
        "status": status,
        "title": f"title {session_id}",
        "metadata": metadata,
        "outcome_evaluations": [{"result": graded}] if graded else [],
        "stats": {"duration_seconds": 86400.0, "active_seconds": seconds},
        "usage": {"list_cost": None if cents is None else {"amount": cents}},
    }


def make_agents(shift_days: int = 0) -> FakeManagedAgents:
    return FakeManagedAgents(
        [
            agent(WORKER, "worker"),
            agent(REVIEWER, "reviewer"),
            agent(DOCS, "docs", archived="2026-11-01T00:00:00Z"),
        ],
        [
            session(
                "s1",
                WORKER,
                f"{DAY_A}T09:00:00Z",
                {"repo": REPO, "issue": "42", "role": "worker", "outcome": "success"},
                cents="4200",
                seconds=3720.0,
            ),
            session("s2", WORKER, f"{DAY_B}T08:00:00Z", {}, graded="satisfied"),
            session(
                "s3",
                WORKER,
                f"{DAY_B}T10:00:00Z",
                {"repo": REPO, "issues": "50,51"},
                status="running",
                cents=None,
                seconds=None,
            ),
            session(
                "s4",
                REVIEWER,
                f"{DAY_B}T11:00:00Z",
                {"repo": 'x"><script>', "issue": "42", "outcome": "approve"},
            ),
            session(
                "s9",
                "agent_01Retired",
                f"{DAY_B}T12:00:00Z",
                {"repo": REPO, "issue": "7)", "role": "rate-check-aaa"},
                name="rate-check",
            ),
            session(
                "old",
                WORKER,
                "2026-09-01T00:00:00Z",
                {"outcome": "flawed", "issue": "30"},
            ),
        ],
        page_size=2,
        shift_days=shift_days,
    )


def user(login: str) -> dict[str, str]:
    return {"login": login, "type": "Bot" if login.endswith("[bot]") else "User"}


FACTORY_APP = user("tollchat-factory[bot]")
RYAN = user("rhprasad0")


def issue(
    number: int, title: str, author: dict[str, str], created: str
) -> dict[str, Any]:
    return {
        "number": number,
        "title": title,
        "user": author,
        "created_at": created,
        "updated_at": created,
        "closed_at": None,
    }


def pull(
    number: int,
    head: str,
    created: str,
    merged: str | None = None,
    merged_by: dict[str, str] | None = None,
    author: dict[str, str] = FACTORY_APP,
) -> dict[str, Any]:
    return {
        "number": number,
        "user": author,
        "head": {"ref": head},
        "created_at": created,
        "updated_at": merged or created,
        "merged_at": merged,
        "closed_at": merged,
        "merged_by": merged_by,
    }


def run(
    run_id: int,
    workflow: str,
    created: str,
    event: str = "schedule",
    conclusion: str = "success",
) -> dict[str, Any]:
    return {
        "id": run_id,
        "path": f".github/workflows/{workflow}",
        "event": event,
        "conclusion": conclusion,
        "created_at": created,
        "html_url": f"https://github.com/{REPO}/actions/runs/{run_id}",
    }


def make_github(*, unreachable: bool = False, shift_days: int = 0) -> FakeGitHub:
    return FakeGitHub(
        REPO,
        [
            issue(
                42,
                "[cves] Fix vulnerable dependencies",
                FACTORY_APP,
                f"{DAY_A}T07:00:00Z",
            ),
            issue(50, "Make the map load faster", RYAN, f"{DAY_B}T06:00:00Z"),
            issue(51, "[bug] Exits list is empty", FACTORY_APP, f"{DAY_B}T05:00:00Z"),
            issue(
                30,
                "Alarm: factory-dashboard-ingest-errors",
                user("tollchat-alarms[bot]"),
                "2026-09-01T00:00:00Z",
            ),
            {
                **issue(60, "pull 60", FACTORY_APP, f"{DAY_A}T10:00:00Z"),
                "pull_request": {},
            },
        ],
        [
            pull(
                60,
                "factory/issue-42",
                f"{DAY_A}T10:00:00Z",
                f"{DAY_B}T09:00:00Z",
                FACTORY_APP,
            ),
            pull(61, "factory/issue-50", f"{DAY_B}T12:00:00Z"),
            pull(62, "ryan/hand-written", f"{DAY_B}T13:00:00Z", author=RYAN),
            pull(63, "factory/issue-50", f"{DAY_B}T14:00:00Z", author=RYAN),
            pull(20, "factory/issue-19", "2000-01-01T00:00:00Z"),
        ],
        [
            run(1, "factory-cves.yml", f"{DAY_A}T12:00:00Z"),
            run(2, "factory-cves.yml", f"{DAY_B}T15:00:00Z", "workflow_dispatch"),
            run(3, "factory-log-scan.yml", f"{DAY_B}T09:00:00Z", conclusion="failure"),
            run(4, "factory-deps.yml", f"{DAY_B}T13:00:00Z", conclusion="skipped"),
            run(5, "factory-rate-check.yml", "2026-10-01T13:00:00Z"),
        ],
        unreachable=unreachable,
        shift_days=shift_days,
    )


@pytest.fixture
def database() -> Generator[str]:
    import psycopg

    with psycopg.connect(dbname="postgres", autocommit=True) as admin:
        admin.execute(f"DROP DATABASE IF EXISTS {DATABASE} WITH (FORCE)")
        admin.execute(f"CREATE DATABASE {DATABASE}")
        try:
            yield DATABASE_URL
        finally:
            admin.execute(f"DROP DATABASE IF EXISTS {DATABASE} WITH (FORCE)")


def ingest(
    database: str,
    fake: FakeAnalytics,
    *,
    now: datetime = NOW,
    days: int = 45,
    agents: FakeManagedAgents | None = None,
    github: FakeGitHub | None = None,
) -> "IngestResult":
    import psycopg

    from dashboard import ingest as ingest_module
    from dashboard import migrate

    with psycopg.connect(database) as connection:
        migrate.apply(connection)
        return ingest_module.run(
            fake,
            connection,
            agents_client=agents or make_agents(),
            github=github or make_github(),
            now=now,
            days=days,
            workspace_id=WORKSPACE,
        )


def make_fake(
    *, page_size: int = 1000, expire_cursor_once: bool = False
) -> FakeAnalytics:
    return FakeAnalytics(
        usage_rows(),
        cost_rows(),
        usage_refreshed_at="2026-11-23T08:00:00Z",
        cost_refreshed_at="2026-11-23T07:30:00Z",
        page_size=page_size,
        expire_cursor_once=expire_cursor_once,
    )


@pytest.fixture
def get(database: str) -> Generator[Callable[[str], tuple[int, str]]]:
    from dashboard import web

    server = web.make_server(database, "127.0.0.1", 0, now=lambda: NOW)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    port = server.server_address[1]

    def fetch(path: str) -> tuple[int, str]:
        try:
            with urllib.request.urlopen(f"http://127.0.0.1:{port}{path}") as response:
                return response.status, response.read().decode()
        except urllib.error.HTTPError as error:
            return error.code, error.read().decode()

    try:
        yield fetch
    finally:
        server.shutdown()
        server.server_close()


def cells(page: str) -> dict[str, str]:
    found = re.findall(r'data-k="([^"]+)"[^>]*>([^<]*)<', page)
    values = {key: text.strip() for key, text in found}
    assert len(values) == len(found), "duplicate data-k keys"
    return values


@pytest.mark.live
def test_ingest_then_page_shows_every_number(
    database: str,
    get: Callable[[str], tuple[int, str]],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from dashboard import ingest as ingest_module

    monkeypatch.setattr(ingest_module, "GITHUB_PAGE", 2)
    fake = make_fake(page_size=2, expire_cursor_once=True)
    ingest(database, fake)

    status, page = get("/spending")
    assert status == 200
    assert page.lower().count("<script") == 1
    assert "<script src" not in page.lower()
    assert 'name="viewport"' in page
    values = cells(page)

    assert values["total-cost"] == "$80.90"
    assert values["total-tokens"] == "21,965"
    assert values["cost:worker"] == "$55.50"
    assert values["cost:reviewer"] == "$25.25"
    assert "cost:docs" not in values
    assert values[f"cost:{UNMAPPED}"] == "$0.10"
    assert values["cost:other"] == "$0.05"
    assert values["tokens:worker"] == "16,600"
    assert values["tokens:reviewer"] == "5,200"
    assert values["tokens:other"] == "55"
    assert values["cost-share:worker"] == "68.6%"
    assert values["token-share:worker"] == "75.6%"

    assert values[f"daily:{DAY_A}:worker"] == "$42.00"
    assert values[f"daily:{DAY_B}:worker"] == "$13.50"
    assert values[f"daily:{DAY_B}:reviewer"] == "$25.25"
    assert values[f"daily:{DAY_A}:other"] == "$0.05"

    assert values[f"sessions:{DAY_A}:worker"] == "1"
    assert values[f"sessions:{DAY_B}:worker"] == "2"
    assert values[f"sessions:{DAY_B}:reviewer"] == "1"
    assert values[f"sessions:{DAY_A}:other"] == "0"
    assert values["session-cost:worker:median"] == "$10.00"
    assert values["session-cost:worker:p90"] == "$35.60"
    assert values["session-cost:worker:max"] == "$42.00"
    assert values["session-cost:reviewer:median"] == "$25.25"
    assert values["session-cost:other:max"] == "n/a"

    assert values[f"cache:{DAY_A}:worker"] == "80.0%"
    assert values[f"cache:{DAY_B}:worker"] == "40.0%"
    assert values[f"cache:{DAY_B}:reviewer"] == "80.0%"
    assert values[f"cache:{DAY_B}:{UNMAPPED}"] == "n/a"

    assert values["cost-type:tokens"] == "$79.35"
    assert values["cost-type:session_usage"] == "$0.80"
    assert values["cost-type:web_search"] == "$0.50"
    assert values["cost-type:code_execution"] == "$0.25"

    assert values[f"model:{OPUS}"] == "20,700"
    assert values[f"model:{SONNET}"] == "1,210"
    assert values["model:(none)"] == "55"

    top = [(values[f"top:{n}:session"], values[f"top:{n}:cost"]) for n in range(1, 6)]
    assert top == [
        ("s1", "$42.00"),
        ("s4", "$25.25"),
        ("s2", "$10.00"),
        ("s3", "$3.50"),
        ("s5", "$0.10"),
    ]
    assert values["top:1:agent"] == "worker"
    assert values["top:1:date"] == DAY_A
    assert values["top:1:tokens"] == "10,500"
    assert values["top:2:agent"] == "reviewer"
    assert values["top:2:date"] == DAY_B
    assert "top:6:session" not in values

    assert values["refreshed-at"] == "2026-11-23 07:30 UTC"

    assert values["agent:worker:does"] == "The worker."
    assert values["agent:worker:sessions"] == "3"
    assert values["agent:worker:last"] == DAY_B
    assert values["agent:worker:outcomes"] == "running 1 · satisfied 1 · success 1"
    assert values["agent:worker:cost"] == "$43.00"
    assert values["agent:reviewer:outcomes"] == "approve 1"
    assert values["agent:rate-check:sessions"] == "1"
    assert "agent:docs:name" not in values

    feed = [
        tuple(values.get(f"activity:{n}:{key}") for key in ("agent", "work", "outcome"))
        for n in range(1, 6)
    ]
    assert feed == [
        ("rate-check", "title s9", "terminated"),
        ("reviewer", "title s4", "approve"),
        ("worker", "#50", "running"),
        ("worker", "title s2", "satisfied"),
        ("worker", "#42", "success"),
    ]
    assert "activity:6:agent" not in values
    assert values["activity:3:work:2"] == "#51"
    assert values["activity:3:cost"] == "n/a"
    assert values["activity:3:active"] == "n/a"
    assert values["activity:5:date"] == DAY_A
    assert values["activity:5:cost"] == "$42.00"
    assert values["activity:5:active"] == "1h 02m"
    assert f'href="https://github.com/{REPO}/issues/51"' in page
    assert 'x"><script>' not in page

    assert values["results:pulls"] == "2"
    assert values["results:merged"] == "1"
    assert values["results:merged-by-factory"] == "1"
    assert values["results:filed-by-factory"] == "2"
    assert values["results:issue-to-pull"] == "4h 30m"
    assert values["github-refreshed-at"] == "2026-11-23 12:00 UTC"

    lanes = {
        key: tuple(
            values[f"lane:{key}:{column}"]
            for column in ("sessions", "pulls", "merged", "cost", "last")
        )
        for key in ("issue", "bug", "alarm", "rates", "deps", "cves", "other")
    }
    assert lanes == {
        "issue": ("1", "1", "0", "$0.00", DAY_B),
        "bug": ("0", "0", "0", "$0.00", "never"),
        "alarm": ("0", "0", "0", "$0.00", "never"),
        "rates": ("1", "0", "0", "$1.00", DAY_B),
        "deps": ("0", "0", "0", "$0.00", "never"),
        "cves": ("1", "1", "1", "$42.00", DAY_A),
        "other": ("2", "0", "0", "$2.00", DAY_B),
    }
    assert values["lane:cves:name"] == "Vulnerabilities"
    assert (
        f'href="https://github.com/{REPO}/blob/main/.github/workflows/factory-cves.yml"'
        in page
    )
    assert values["activity:5:pull"] == "#60 merged"
    assert values["activity:3:pull"] == "#61 open"
    assert values["activity:2:pull"] == "none"
    assert values["activity:4:pull"] == "none"
    assert f'href="https://github.com/{REPO}/pull/60"' in page


@pytest.mark.live
def test_charts_name_the_costliest_agents_and_fold_the_rest_into_other(
    database: str, get: Callable[[str], tuple[int, str]]
) -> None:
    from dashboard.agents import SLOTS

    ids = [f"agent_{n:02d}" for n in range(SLOTS + 2)]
    fake = FakeAnalytics(
        [usage_row(DAY_A, a, f"s{a}", OPUS, 10, 0, 0, 0, 1) for a in ids],
        [
            cost_row(DAY_A, a, f"s{a}", "tokens", f"{100 * (n + 1)}.000000")
            for n, a in enumerate(ids)
        ],
    )
    ingest(
        database,
        fake,
        agents=FakeManagedAgents([agent(a, f"name-{a}") for a in ids], []),
    )
    values = cells(get("/spending")[1])
    named = [a for a in ids if f"cost:name-{a}" in values]
    assert named == ids[2:]
    assert values["cost:other"] == "$3.00"
    assert values[f"sessions:{DAY_A}:other"] == "2"


@pytest.mark.live
def test_ingest_requests_are_filtered_chunked_and_survive_expired_cursor(
    database: str,
) -> None:
    fake = make_fake(page_size=2, expire_cursor_once=True)
    github = make_github()
    first = ingest(database, fake, github=github)
    assert (first.issues, first.pulls) == (4, 2)

    assert fake.requests
    spans: set[tuple[str, str]] = set()
    for path, params in fake.requests:
        assert params["workspace_ids[]"] == [WORKSPACE]
        assert params["time_bucket_width"] == ["1d"]
        start = datetime.fromisoformat(params["starting_at"][0])
        end = datetime.fromisoformat(params["ending_at"][0])
        assert (end - start).days <= 31
        assert start >= datetime(2026, 1, 1, tzinfo=UTC)
        spans.add((params["starting_at"][0], params["ending_at"][0]))
        assert path.rsplit("/", 1)[1] in {"usage", "cost"}
    assert len(spans) == 2
    assert fake.cursor_expirations == 1

    agents = make_agents()
    result = ingest(database, make_fake(), agents=agents, github=github)
    assert (result.agents, result.sessions) == (4, 5)
    assert (result.issues, result.pulls) == (0, 0)
    ingest(database, make_fake(), github=github)
    assert github.requests.count(f"/repos/{REPO}/pulls/60") == 1
    assert not any(path.endswith("/pulls/61") for path in github.requests)
    run_queries = [
        path.split("?")[0].split("/")[-2]
        + " "
        + parse_qs(urlsplit(path).query)["created"][0]
        for path in github.requests
        if "/actions/workflows/" in path
    ]
    from dashboard.report import LANES

    workflows = sorted(
        lane.source.rsplit("/", 1)[1] for lane in LANES.values() if lane.unit == "runs"
    )
    since = {
        "factory-cves.yml": "2026-11-18",
        "factory-log-scan.yml": "2026-11-18",
        "factory-rate-check.yml": "2026-09-28",
    }
    assert sorted(run_queries[: len(workflows)]) == [
        f"{name} >=2026-01-01" for name in workflows
    ]
    assert sorted(set(run_queries[len(workflows) :])) == [
        f"{name} >={since.get(name, '2026-01-01')}" for name in workflows
    ]
    pages = [
        query.get("page", [""])[0]
        for path, query in agents.requests
        if path == "/v1/sessions"
    ]
    assert pages == ["", "2", "4"]
    since = {
        query["created_at_gte"][0]
        for path, query in agents.requests
        if path == "/v1/sessions"
    }
    assert since == {"2026-10-09T00:00:00Z"}


@pytest.mark.live
def test_ingest_reads_more_issues_than_github_pages_by_number(database: str) -> None:
    import psycopg

    start = datetime(2026, 9, 1, tzinfo=UTC)
    issues = [
        issue(
            number,
            f"issue {number}",
            RYAN,
            f"{start + timedelta(minutes=0 if number <= 150 else number):%Y-%m-%dT%H:%M:%SZ}",
        )
        for number in range(1, 1206)
    ]
    github = FakeGitHub(
        REPO, issues, [pull(7, "factory/issue-3", "2026-09-02T00:00:00Z")]
    )
    result = ingest(database, make_fake(), github=github)
    assert result.issues == 1205
    first = len(github.requests)
    changed = f"{NOW - timedelta(hours=6):%Y-%m-%dT%H:%M:%SZ}"
    issues[2] = {**issues[2], "closed_at": changed, "updated_at": changed}
    github = FakeGitHub(
        REPO,
        issues,
        [pull(7, "factory/issue-3", "2026-09-02T00:00:00Z", changed, RYAN)],
    )
    ingest(database, make_fake(), github=github)
    assert first > 10 and len(github.requests) < first
    (listed,) = [path for path in github.requests if "/issues?" in path]
    assert f"since={NOW - timedelta(days=1):%Y-%m-%dT%H:%M:%SZ}" in listed
    with psycopg.connect(database) as connection:
        assert connection.execute(
            "SELECT count(*) FROM dashboard.github_issue"
        ).fetchone() == (1205,)
        assert connection.execute(
            "SELECT count(*), max(merged_by) FROM dashboard.github_pull "
            "WHERE merged_at IS NOT NULL"
        ).fetchone() == (1, RYAN["login"])
        assert connection.execute(
            "SELECT number FROM dashboard.github_issue WHERE closed_at IS NOT NULL"
        ).fetchall() == [(3,)]


@pytest.mark.live
def test_rerun_replaces_revised_values_and_keeps_history_outside_window(
    database: str, get: Callable[[str], tuple[int, str]]
) -> None:
    import psycopg

    history = [
        usage_row("2026-09-01", WORKER, "old", OPUS, 0, 0, 0, 0, 7),
    ]
    old_cost = [cost_row("2026-09-01", WORKER, "old", "tokens", "100.000000")]
    unreachable = ingest(
        database,
        FakeAnalytics(history, old_cost),
        now=datetime(2026, 10, 5, tzinfo=UTC),
        github=make_github(unreachable=True),
    )
    assert (unreachable.issues, unreachable.pulls) == (None, None)
    before = cells(get("/spending?range=all")[1])
    assert before["total-cost"] == "$1.00"
    assert before["github-refreshed-at"] == "never"
    assert before["lane:issue:sessions"] == "3"
    assert "lane:alarm:sessions" in before and before["lane:alarm:sessions"] == "0"

    ingest(database, make_fake())
    assert cells(get("/spending?range=all")[1])["lane:alarm:sessions"] == "1"
    ingest(database, make_fake())
    first = cells(get("/spending")[1])
    assert first["total-cost"] == "$80.90"

    revised_usage = usage_rows()
    revised_usage[0] = usage_row(DAY_A, WORKER, "s1", OPUS, 1000, 0, 1000, 8000, 900)
    revised_cost = cost_rows()
    revised_cost[0] = cost_row(
        DAY_A, WORKER, "s1", "tokens", "5120.000000", token_type="output"
    )
    ingest(database, FakeAnalytics(revised_usage, revised_cost))

    second = cells(get("/spending")[1])
    assert second["total-cost"] == "$90.90"
    assert second["total-tokens"] == "22,365"
    assert second["cost:worker"] == "$65.50"

    everything = cells(get("/spending?range=all")[1])
    assert everything["total-cost"] == "$91.90"
    assert everything["total-tokens"] == "22,372"

    with psycopg.connect(database) as connection:
        count = connection.execute(
            "SELECT count(*) FROM dashboard.cost_daily"
        ).fetchone()
    assert count == (len(cost_rows()) + 1,)


@pytest.mark.live
def test_reloading_fixtures_a_week_later_moves_every_issue(database: str) -> None:
    import psycopg

    from dashboard import load_fixtures, migrate

    dates = "SELECT created_at FROM dashboard.github_issue ORDER BY number"
    with psycopg.connect(database) as connection:
        migrate.apply(connection)
        load_fixtures.run(connection, now=NOW)
        before = connection.execute(dates).fetchall()
        load_fixtures.run(connection, now=NOW + timedelta(days=7))
        after = connection.execute(dates).fetchall()
    assert before and all(
        new == old + timedelta(days=7)
        for (old,), (new,) in zip(before, after, strict=True)
    )


@pytest.mark.live
def test_load_fixtures_command_matches_the_recorded_files(
    database: str, get: Callable[[str], tuple[int, str]]
) -> None:
    import psycopg

    from dashboard import load_fixtures, migrate

    with psycopg.connect(database) as connection:
        migrate.apply(connection)
        load_fixtures.run(connection, now=NOW, keep_dates=True)

    recorded = json.loads(
        (REPOSITORY / "dashboard/fixtures/cost.json").read_text(encoding="utf-8")
    )
    expected_cents = sum(Decimal(row["cost"]["amount"]) for row in recorded["data"])
    recorded_usage = json.loads(
        (REPOSITORY / "dashboard/fixtures/usage.json").read_text(encoding="utf-8")
    )
    expected_tokens = sum(
        row["usage"]["total_tokens"] for row in recorded_usage["data"]
    )

    values = cells(get("/spending?range=all")[1])
    assert values["total-cost"] == f"${expected_cents / 100:,.2f}"
    assert values["total-tokens"] == f"{expected_tokens:,}"
    assert values["cost:tollchat-factory-worker"] != "$0.00"
    assert values["cost:tollchat-factory-reviewer"] != "$0.00"
    assert values["cost:tollchat-docs"] != "$0.00"
    assert values["agent:tollchat-factory-worker:sessions"] != "0"
    assert values["agent:tollchat-docs:last"] != "never"
    assert "activity:25:agent" in values and "activity:26:agent" not in values
    assert values["results:merged-by-factory"] != "0"
    assert values["results:filed-by-factory"] != "0"
    assert all(
        values[f"lane:{key}:pulls"] != "0"
        for key in ("issue", "bug", "alarm", "rates", "deps", "cves")
    )
    november = cells(get("/automations/2026-11")[1])
    assert all(
        november[f"month:{key}:total"] not in ("0 runs", "0 sessions")
        for key in ("issue", "bug", "rates", "deps", "cves")
    )
    assert [
        key for key in values if key.startswith("top:") and key.endswith(":cost")
    ] == [f"top:{n}:cost" for n in range(1, 11)]


@pytest.mark.live
def test_page_without_data_and_unknown_range(
    database: str, get: Callable[[str], tuple[int, str]]
) -> None:
    import psycopg

    from dashboard import migrate

    with psycopg.connect(database) as connection:
        migrate.apply(connection)
    status, page = get("/spending")
    assert status == 200
    assert cells(page)["total-cost"] == "$0.00"
    assert cells(page)["refreshed-at"] == "never"
    assert get("/spending?range=bogus")[0] == 400
    assert get("/healthz")[0] == 200
    assert get("/nope")[0] == 404
    status, page = get("/automations")
    assert status == 200
    assert cells(page)["month:cves:total"] == "0 runs"
    assert cells(page)["month:issue:total"] == "0 sessions"
    for path in (
        "/automations/2025-12",
        "/automations/2026-12",
        "/automations/2026-13",
        "/automations/other",
        "/automations/bogus",
    ):
        assert get(path)[0] == 404, path
    assert get("/automations/cves")[0] == 200


@pytest.mark.live
def test_document_log_shows_what_each_agent_wrote_beside_its_evidence(
    database: str, get: Callable[[str], tuple[int, str]]
) -> None:
    def run(name: str, day: int, role: str, **metadata: str) -> dict[str, Any]:
        return session(
            name,
            DOCS,
            f"2026-11-{day}T09:30:00Z",
            {"repo": REPO, "role": role, **metadata},
        )

    assert get("/documents")[0] == 503
    runs = [
        run("d1", 10, "corpus-research", outcome="satisfied"),
        run("d2", 11, "corpus-quarantine", run="71", outcome="failed"),
        run(
            "d3",
            12,
            "corpus-research",
            run="72",
            pull="31",
            outcome="satisfied",
            log="Found <b>two</b> rate notices.",
        ),
        run(
            "d4",
            13,
            "corpus-remediate",
            run='7"',
            issue="60",
            issues="61",
            outcome="satisfied",
            log="One page moved.",
        ),
    ]
    agents = FakeManagedAgents([agent(DOCS, "docs")], runs)
    ingest(database, make_fake(), agents=agents)

    status, page = get("/documents")
    assert status == 200
    assert re.findall(r'data-k="log:\d+:agent">([^<]+)<', page) == [
        "Broken page assessment",
        "Document research",
        "Catalog repair",
        "Document research",
    ]
    entries = page.split("<li>")[1:]
    assert "One page moved." in entries[0] and "/issues/60" in entries[0]
    assert "/issues/61" in entries[0]
    assert "/actions/runs/" not in entries[0]
    assert "Found &lt;b&gt;two&lt;/b&gt; rate notices." in entries[1]
    assert "/actions/runs/72" in entries[1] and "/pull/31" in entries[1]
    assert "Grader: satisfied · Cost: $1.00" in entries[1]
    assert "its entry is withheld" in entries[2] and "Grader: failed" in entries[2]
    assert "Ran before the log existed" in entries[3]
    assert 'href="/documents"' in get("/")[1]
    assert "href='/documents'" in get("/automations/quarantine")[1]


@pytest.mark.live
def test_automation_pages_show_each_day_and_explain_each_lane(
    database: str, get: Callable[[str], tuple[int, str]]
) -> None:
    from dashboard.report import LANES, STEP_KINDS

    ingest(database, make_fake())

    status, page = get("/automations")
    assert status == 200
    values = cells(page)
    assert values["month:cves:20"] == "1"
    assert values["month:cves:21"] == "1"
    assert values["month:cves:total"] == "2 runs"
    assert values["month:bug:21"] == "1"
    assert values["month:bug:total"] == "1 run"
    assert values["month:deps:total"] == "0 runs"
    assert values["month:rates:total"] == "0 runs"
    assert values["month:issue:21"] == "1"
    assert values["month:issue:total"] == "1 session"
    assert values["month:alarm:total"] == "0 sessions"
    assert [values[f"month:{key}:doer"] for key in ("issue", "cves", "guard")] == [
        "Agent",
        "Agent if needed",
        "Deterministic",
    ]
    for number in (1002, 1010):
        assert f"/issues/{number}" in page
    spending = cells(get("/spending")[1])
    for key in ("pulls", "merged", "filed-by-factory", "issue-to-pull"):
        assert values[f"results:{key}"] == spending[f"results:{key}"]
    for key, lane in LANES.items():
        if key != "other":
            section = page.split(f"<h3>{lane.group}</h3>")[1].split("</section>")[0]
            assert f'data-k="month:{key}:name"' in section
    assert "month:other:total" not in values
    assert 'class="run manual" data-k="month:cves:21"' in page
    assert 'class="run fail" data-k="month:bug:21"' in page
    assert f'href="https://github.com/{REPO}/actions/runs/1"' in page
    assert 'href="/automations/2026-10"' in page
    assert 'href="/automations/2026-12"' not in page
    assert get("/automations/2026-11")[1] == page
    assert get("/")[1] == page
    assert page.count("cell future") == 7 * (len(LANES) - 1)

    october = cells(get("/automations/2026-10")[1])
    assert october["month:rates:1"] == "1"
    assert october["month:cves:total"] == "0 runs"

    for key, lane in LANES.items():
        if key == "other":
            continue
        status, page = get(f"/automations/{key}")
        assert status == 200, key
        values = cells(page)
        assert [values[f"step:{n}"] for n in range(1, len(lane.steps) + 1)] == [
            STEP_KINDS[kind] for kind, _ in lane.steps
        ]
        assert f"step:{len(lane.steps) + 1}" not in values
    values = cells(get("/automations/cves")[1])
    assert values["lane-page:this-month"] == "2 runs"
    assert values["lane-page:pulls"] == "1"
    assert values["lane-page:merged"] == "1"
    assert values["lane-page:last"] == DAY_B
    assert cells(get("/automations/rates")[1])["lane-page:last"] == "2026-10-01"
    assert cells(get("/automations/issue")[1])["lane-page:this-month"] == "1 session"


def test_http_client_sends_the_documented_request_and_maps_410() -> None:
    from dashboard.analytics import CursorExpired, HttpAnalyticsClient

    seen: list[tuple[str, dict[str, str]]] = []

    class Handler(BaseHTTPRequestHandler):
        def do_GET(self) -> None:
            seen.append((self.path, dict(self.headers)))
            if "page=stale" in self.path:
                self.send_response(410)
                self.end_headers()
                return
            body = json.dumps({"data": [], "has_more": False}).encode()
            self.send_response(200)
            self.send_header("content-type", "application/json")
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, format: str, *args: object) -> None:
            return

    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    try:
        client = HttpAnalyticsClient(
            "test-key", base_url=f"http://127.0.0.1:{server.server_address[1]}"
        )
        assert client.get(
            "/v1/organizations/analytics/usage",
            [("group_by[]", "agent_id"), ("group_by[]", "model"), ("limit", "1000")],
        ) == {"data": [], "has_more": False}
        with pytest.raises(CursorExpired):
            client.get("/v1/organizations/analytics/cost", [("page", "stale")])
    finally:
        server.shutdown()
        server.server_close()

    path, headers = seen[0]
    parts = urlsplit(path)
    assert parts.path == "/v1/organizations/analytics/usage"
    assert parse_qs(parts.query) == {
        "group_by[]": ["agent_id", "model"],
        "limit": ["1000"],
    }
    lowered = {key.lower(): value for key, value in headers.items()}
    assert lowered["x-api-key"] == "test-key"
    assert lowered["anthropic-version"] == "2026-10-21"
    assert lowered["anthropic-beta"] == "analytics-usage-cost-2026-08-24"


def test_managed_agents_client_sends_the_managed_agents_headers(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from dashboard import analytics

    sent: list[urllib.request.Request] = []

    class Response:
        def __enter__(self) -> "Response":
            return self

        def __exit__(self, *args: object) -> None:
            return None

        def read(self, *args: object) -> bytes:
            return b'{"data": [], "next_page": null}'

    def urlopen(request: urllib.request.Request, timeout: float) -> Response:
        sent.append(request)
        return Response()

    monkeypatch.setattr(analytics.urllib.request, "urlopen", urlopen)
    client = analytics.managed_agents_client("sk-ant-api-x")
    assert client.get(analytics.SESSIONS_PATH, [("limit", "1")])["data"] == []
    (request,) = sent
    assert request.full_url == "https://api.anthropic.com/v1/sessions?limit=1"
    assert request.get_header("X-api-key") == "sk-ant-api-x"
    assert request.get_header("Anthropic-version") == "2023-06-01"
    assert request.get_header("Anthropic-beta") == "managed-agents-2026-04-01"


@pytest.mark.parametrize("command", ["migrate", "ingest", "load_fixtures", "serve"])
def test_every_command_documents_itself(command: str) -> None:
    result = subprocess.run(
        [sys.executable, "-m", f"dashboard.{command}", "--help"],
        cwd=REPOSITORY,
        capture_output=True,
        text=True,
        check=False,
    )
    assert result.returncode == 0, result.stderr
    assert "usage:" in result.stdout


class FakeSsm:
    def __init__(self, values: dict[str, str]) -> None:
        self.values = values

    def get_parameter(self, Name: str, WithDecryption: bool) -> dict[str, Any]:
        assert WithDecryption
        return {"Parameter": {"Value": self.values[Name]}}


def ssm(values: dict[str, str]) -> Callable[[str], FakeSsm]:
    return lambda name="": FakeSsm(values)


@pytest.mark.live
def test_lambdas_ingest_as_the_writer_and_serve_as_the_sandbox_reader(
    database: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    import psycopg

    from dashboard import aws
    from dashboard.analytics import AnalyticsError

    reader = "factory_sandbox_reader"
    users: list[str] = []

    def connect(user: str) -> psycopg.Connection:
        users.append(user)
        connection = psycopg.connect(database)
        if user == reader:
            connection.execute(f"SET ROLE {reader}")
            connection.commit()
        return connection

    keys: list[str] = []
    fake = FakeAnalytics(
        usage_rows(), cost_rows(), shift_days=(datetime.now(UTC) - NOW).days
    )
    monkeypatch.setattr(aws, "connect", connect)

    def client(key: str) -> FakeAnalytics:
        keys.append(key)
        return fake

    def managed(key: str) -> FakeManagedAgents:
        keys.append(key)
        return make_agents((datetime.now(UTC) - NOW).days)

    monkeypatch.setattr(
        aws.boto3,
        "client",
        ssm({"/admin-key": "sk-ant-admin-x", "/api-key": "sk-ant-api-x"}),
    )
    monkeypatch.setattr(aws, "HttpAnalyticsClient", client)
    monkeypatch.setattr(aws, "managed_agents_client", managed)

    def github(token: str) -> FakeGitHub:
        assert token == ""
        return make_github(shift_days=(datetime.now(UTC) - NOW).days)

    monkeypatch.setattr(aws, "http_api", github)
    monkeypatch.setenv("ADMIN_KEY_PARAMETER", "/admin-key")
    monkeypatch.setenv("API_KEY_PARAMETER", "/api-key")
    monkeypatch.setenv("DB_WRITER", "factory_sandbox")
    monkeypatch.setenv("DB_READER", reader)
    monkeypatch.setenv("FACTORY_WORKSPACE_ID", WORKSPACE)

    with psycopg.connect(dbname="postgres", autocommit=True) as admin:
        admin.execute(f"DROP ROLE IF EXISTS {reader}")
        admin.execute(f"CREATE ROLE {reader}")
    try:
        exercise_lambdas(fake, keys, users, reader)
    finally:
        with psycopg.connect(database, autocommit=True) as owner:
            owner.execute(f"DROP OWNED BY {reader}")
        with psycopg.connect(dbname="postgres", autocommit=True) as admin:
            admin.execute(f"DROP ROLE {reader}")

    for failure in (
        urllib.error.URLError("rate limit exceeded"),
        ConnectionResetError("reset"),
        http.client.IncompleteRead(b"["),
        json.JSONDecodeError("not JSON", "<html>", 0),
    ):
        with psycopg.connect(database, autocommit=True) as owner:
            owner.execute("DELETE FROM dashboard.usage_daily")
        monkeypatch.setattr(
            aws, "http_api", Mock(return_value=Mock(side_effect=failure))
        )
        with pytest.raises(RuntimeError, match="skipped GitHub"):
            aws.ingest_handler({}, None)
        with psycopg.connect(database) as owner:
            assert owner.execute("SELECT 1 FROM dashboard.usage_daily").fetchone()

    class Broken:
        def get(self, path: str, params: object) -> dict[str, Any]:
            raise AnalyticsError("upstream 500")

    monkeypatch.setattr(aws, "HttpAnalyticsClient", lambda key="": Broken())
    with pytest.raises(AnalyticsError):
        aws.ingest_handler({}, None)


def exercise_lambdas(
    fake: FakeAnalytics, keys: list[str], users: list[str], reader: str
) -> None:
    from dashboard import aws

    assert aws.ingest_handler({}, None) == {
        "usage_rows": len(usage_rows()),
        "cost_rows": len(cost_rows()),
        "agents": 4,
        "sessions": 5,
        "issues": 4,
        "pulls": 2,
    }
    assert keys == ["sk-ant-admin-x", "sk-ant-api-x"]
    assert all(params["workspace_ids[]"] == [WORKSPACE] for _, params in fake.requests)

    response = aws.web_handler(
        {"rawPath": "/spending", "rawQueryString": "range=all"}, None
    )
    assert response["statusCode"] == 200
    assert response["headers"]["content-type"] == "text/html; charset=utf-8"
    assert response["headers"]["cache-control"] == "max-age=300"
    assert cells(response["body"])["total-cost"] == "$80.90"
    assert cells(response["body"])["agent:worker:sessions"] == "3"
    missing = aws.web_handler({"rawPath": "/nope"}, None)
    assert missing["statusCode"] == 404
    assert missing["headers"]["cache-control"] == "no-store"
    assert users == ["factory_sandbox", reader]


def alarm(state: str = "ALARM") -> dict[str, Any]:
    return {
        "AlarmName": "factory-dashboard-ingest-errors",
        "AlarmDescription": "The daily ingest raised; logs are in /aws/lambda/factory-dashboard-ingest.",
        "NewStateValue": state,
        "NewStateReason": "Threshold Crossed: 1 datapoint [1.0] >= 1.0",
        "StateChangeTime": "2026-11-24T06:10:00.000+0000",
    }


@pytest.fixture
def github(monkeypatch: pytest.MonkeyPatch) -> Generator[dict[str, Any]]:
    import jwt
    from cryptography.hazmat.primitives import serialization
    from cryptography.hazmat.primitives.asymmetric import rsa

    from dashboard import alarm_issues

    key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    state: dict[str, Any] = {
        "private_key": key.private_bytes(
            serialization.Encoding.PEM,
            serialization.PrivateFormat.PKCS8,
            serialization.NoEncryption(),
        ).decode(),
        "issues": [],
        "labels": [],
        "auth": [],
        "label_failures": 0,
    }

    class Handler(BaseHTTPRequestHandler):
        def _reply(self, body: object) -> None:
            payload = json.dumps(body).encode()
            self.send_response(200)
            self.send_header("Content-Length", str(len(payload)))
            self.end_headers()
            self.wfile.write(payload)

        def _authorize(self) -> None:
            scheme, token = self.headers["Authorization"].split(" ", 1)
            if scheme == "Bearer":
                claims = jwt.decode(token, key.public_key(), algorithms=["RS256"])
                assert claims["iss"] == "Iv23client"
            else:
                assert (scheme, token) == ("token", "ghs_installation")
            state["auth"].append(scheme)

        def do_GET(self) -> None:
            self._authorize()
            parts = urlsplit(self.path)
            if parts.path == "/repos/o/r/installation":
                self._reply({"id": 42})
            elif parts.path.endswith("/events"):
                self._reply(
                    [
                        {"event": "labeled", "label": {"name": name}}
                        for path, body in state["labels"]
                        if path == parts.path.replace("/events", "/labels")
                        for name in body["labels"]
                    ]
                )
            else:
                assert parts.path == "/repos/o/r/issues"
                query = parse_qs(parts.query)
                assert query["state"] == ["open"]
                assert query["creator"] == ["tollchat-alarms[bot]"]
                self._reply(state["issues"])

        def do_POST(self) -> None:
            self._authorize()
            length = int(self.headers.get("Content-Length") or 0)
            body = json.loads(self.rfile.read(length) or b"null")
            if self.path == "/app/installations/42/access_tokens":
                self._reply({"token": "ghs_installation"})
            elif self.path == "/repos/o/r/issues":
                state["issues"].append({**body, "number": 900 + len(state["issues"])})
                self._reply(state["issues"][-1])
            elif state["label_failures"]:
                state["label_failures"] -= 1
                self.send_response(502)
                self.send_header("Content-Length", "0")
                self.end_headers()
            else:
                state["labels"].append((self.path, body))
                self._reply([])

        def log_message(self, format: str, *args: object) -> None:
            pass

    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    monkeypatch.setattr(
        alarm_issues, "GITHUB", f"http://127.0.0.1:{server.server_address[1]}"
    )
    try:
        yield state
    finally:
        server.shutdown()
        server.server_close()


def test_an_alarm_files_one_labeled_issue_as_the_alarm_app(
    github: dict[str, Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    from dashboard import alarm_issues

    monkeypatch.setattr(
        alarm_issues.boto3,
        "client",
        ssm({"/app-key": github["private_key"]}),
    )
    monkeypatch.setenv("APP_PRIVATE_KEY_PARAMETER", "/app-key")
    monkeypatch.setenv("APP_CLIENT_ID", "Iv23client")
    monkeypatch.setenv("APP_SLUG", "tollchat-alarms")
    monkeypatch.setenv("GITHUB_REPOSITORY", "o/r")

    def event(*alarms: dict[str, Any]) -> dict[str, Any]:
        return {"Records": [{"Sns": {"Message": json.dumps(a)}} for a in alarms]}

    assert alarm_issues.handler(event(alarm(), alarm("OK")), None) == [900]
    (issue,) = github["issues"]
    assert issue["title"] == "Alarm: factory-dashboard-ingest-errors"
    body = issue["body"]
    assert (
        body.index("## Change")
        < body.index("## Done when")
        < body.index("## Needs a human")
    )
    assert (
        "Threshold Crossed" in body and "/aws/lambda/factory-dashboard-ingest" in body
    )
    assert github["labels"] == [
        ("/repos/o/r/issues/900/labels", {"labels": ["factory"]})
    ]
    assert github["auth"][:2] == ["Bearer", "Bearer"]

    assert alarm_issues.handler(event(alarm()), None) == []
    assert len(github["issues"]) == 1


def test_an_alarm_issue_whose_label_was_lost_is_labeled_by_the_retry_and_only_once(
    github: dict[str, Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    from dashboard import alarm_issues

    monkeypatch.setattr(
        alarm_issues.boto3, "client", ssm({"/app-key": github["private_key"]})
    )
    monkeypatch.setenv("APP_PRIVATE_KEY_PARAMETER", "/app-key")
    monkeypatch.setenv("APP_CLIENT_ID", "Iv23client")
    monkeypatch.setenv("APP_SLUG", "tollchat-alarms")
    monkeypatch.setenv("GITHUB_REPOSITORY", "o/r")
    event = {"Records": [{"Sns": {"Message": json.dumps(alarm())}}]}
    labeled = [("/repos/o/r/issues/900/labels", {"labels": ["factory"]})]

    github["label_failures"] = 1
    with pytest.raises(urllib.error.HTTPError):
        alarm_issues.handler(event, None)
    assert len(github["issues"]) == 1 and github["labels"] == []

    assert alarm_issues.handler(event, None) == []
    assert len(github["issues"]) == 1 and github["labels"] == labeled
    assert alarm_issues.handler(event, None) == []
    assert github["labels"] == labeled


def test_a_lost_toll_poll_goes_to_the_remediation_agent_and_comes_back_when_it_clears(
    github: dict[str, Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    from dashboard import alarm_issues
    from dashboard.report import issue_lane

    monkeypatch.setattr(
        alarm_issues.boto3, "client", ssm({"/app-key": github["private_key"]})
    )
    monkeypatch.setenv("APP_PRIVATE_KEY_PARAMETER", "/app-key")
    monkeypatch.setenv("APP_CLIENT_ID", "Iv23client")
    monkeypatch.setenv("APP_SLUG", "tollchat-alarms")
    monkeypatch.setenv("GITHUB_REPOSITORY", "o/r")

    def fire(state: str) -> list[int]:
        message = {**alarm(state), "AlarmName": "toll-fetcher-errors"}
        event = {"Records": [{"Sns": {"Message": json.dumps(message)}}]}
        return alarm_issues.handler(event, None)

    labels = "/repos/o/r/issues/900/labels"
    assert fire("OK") == [] and github["labels"] == []
    assert fire("ALARM") == [900]
    assert github["labels"] == [(labels, {"labels": ["remediate"]})]
    assert fire("OK") == []
    assert github["labels"][1:] == [(labels, {"labels": ["recovered"]})]
    assert fire("ALARM") == []
    assert github["labels"][2:] == [(labels, {"labels": ["remediate"]})]
    (issue,) = github["issues"]
    assert issue_lane(issue["title"], bot=True) == "remediate"
    assert issue_lane("[heal] I-66 feed moved", bot=True) == "remediate"
    assert issue_lane("Alarm: factory-dashboard-web-5xx", bot=True) == "alarm"


@pytest.mark.parametrize(
    ("role", "lane"),
    [
        ("corpus-research", "corpus"),
        ("corpus-quarantine", "quarantine"),
        ("corpus-remediate", "refresh"),
        ("rate-check-aaa", "rates"),
        ("log-triage", "bug"),
        ("remediate", "remediate"),
        ("finops", "finops"),
    ],
)
def test_agent_sessions_land_on_their_lanes(role: str, lane: str) -> None:
    from dashboard.report import GITHUB_REPOSITORY, LANES, session_lane

    assert session_lane({"repo": GITHUB_REPOSITORY, "role": role}, {}) == lane
    assert lane in LANES
