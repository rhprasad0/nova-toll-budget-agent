import argparse
import http.client
import os
import re
import sys
from collections.abc import Iterator, Sequence
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from typing import Any, cast

import psycopg
from psycopg.types.json import Jsonb

from dashboard.alarm_issues import Api, http_api
from dashboard.analytics import (
    AGENTS_PATH,
    COST_PATH,
    DEFAULT_WORKSPACE_ID,
    SESSIONS_PATH,
    USAGE_PATH,
    AnalyticsClient,
    AnalyticsError,
    CursorExpired,
    HttpAnalyticsClient,
    managed_agents_client,
)
from dashboard.report import GITHUB_REPOSITORY, LANES

EARLIEST = datetime(2026, 1, 1, tzinfo=UTC)
CHUNK = timedelta(days=31)
PAGE_LIMIT = 1000
MAX_RESTARTS = 5
USAGE_GROUPS = ("agent_id", "session_id", "model")
COST_GROUPS = (*USAGE_GROUPS, "cost_type", "token_type")
GITHUB_PAGE = 100
FACTORY_BRANCH = re.compile(r"factory/issue-(\d+)")


@dataclass(frozen=True)
class IngestResult:
    window_start: datetime
    window_end: datetime
    usage_rows: int
    cost_rows: int
    agents: int
    sessions: int
    issues: int | None
    pulls: int | None


def _timestamp(text: str) -> datetime:
    value = datetime.fromisoformat(text)
    return value if value.tzinfo else value.replace(tzinfo=UTC)


def chunks(start: datetime, end: datetime) -> Iterator[tuple[datetime, datetime]]:
    cursor = start
    while cursor < end:
        yield cursor, min(cursor + CHUNK, end)
        cursor += CHUNK


def _rfc3339(value: datetime) -> str:
    return value.astimezone(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")


def fetch_all(
    client: AnalyticsClient, path: str, params: Sequence[tuple[str, str]]
) -> tuple[list[dict[str, Any]], datetime | None]:
    for _ in range(MAX_RESTARTS + 1):
        rows: list[dict[str, Any]] = []
        page: str | None = None
        try:
            while True:
                query = [*params, ("page", page)] if page else list(params)
                body = client.get(path, query)
                rows.extend(body.get("data") or [])
                if not body.get("has_more"):
                    refreshed = body.get("data_refreshed_at")
                    return rows, _timestamp(refreshed) if refreshed else None
                page = body.get("next_page")
                if not page:
                    raise AnalyticsError(
                        f"{path} reported more pages without next_page"
                    )
        except CursorExpired:
            continue
    raise AnalyticsError(f"{path} cursor kept expiring after {MAX_RESTARTS} restarts")


def fetch_pages(
    client: AnalyticsClient, path: str, params: Sequence[tuple[str, str]]
) -> list[dict[str, Any]]:
    rows: list[dict[str, Any]] = []
    page: str | None = None
    while True:
        body = client.get(path, [*params, ("page", page)] if page else list(params))
        rows.extend(body.get("data") or [])
        page = body.get("next_page")
        if not page:
            return rows


def _obj(value: object) -> dict[str, Any]:
    return cast(dict[str, Any], value) if isinstance(value, dict) else {}


def _count(value: object) -> int:
    return int(value) if isinstance(value, (int, float, str)) else 0


def _usage_record(row: dict[str, Any]) -> tuple[tuple[Any, ...], tuple[Any, ...]]:
    group = _obj(row.get("group"))
    usage = _obj(row.get("usage"))
    creation = _obj(usage.get("cache_creation"))
    uncached = _count(usage.get("uncached_input_tokens"))
    cache_1h = _count(creation.get("ephemeral_1h_input_tokens"))
    cache_5m = _count(creation.get("ephemeral_5m_input_tokens"))
    read = _count(usage.get("cache_read_input_tokens"))
    output = _count(usage.get("output_tokens"))
    total = usage.get("total_tokens")
    total = (
        uncached + cache_1h + cache_5m + read + output if total is None else int(total)
    )
    key = (
        _timestamp(row["starting_at"]),
        group.get("agent_id") or "",
        group.get("session_id") or "",
        group.get("model") or "",
    )
    searches = _count(_obj(usage.get("server_tool_use")).get("web_search_requests"))
    values = (
        uncached,
        cache_1h,
        cache_5m,
        read,
        output,
        total,
        _count(usage.get("requests")),
        searches,
    )
    return key, values


def _cost_record(row: dict[str, Any]) -> tuple[tuple[Any, ...], tuple[Any, ...]]:
    group = _obj(row.get("group"))
    cost = _obj(row.get("cost"))
    listed = cost.get("list_amount")
    key = (
        _timestamp(row["starting_at"]),
        group.get("agent_id") or "",
        group.get("session_id") or "",
        group.get("model") or "",
        group.get("cost_type") or "",
        group.get("token_type") or "",
    )
    values = (
        Decimal(str(cost.get("amount") or "0")),
        None if listed is None else Decimal(str(listed)),
        cost.get("currency") or "USD",
        _count(cost.get("requests")),
    )
    return key, values


def _agent_record(agent: dict[str, Any]) -> tuple[Any, ...]:
    archived = agent.get("archived_at")
    return (
        agent["id"],
        agent.get("name") or agent["id"],
        agent.get("description") or "",
        _timestamp(archived) if archived else None,
    )


def _session_record(session: dict[str, Any]) -> tuple[Any, ...]:
    metadata = {
        key: value
        for key, value in _obj(session.get("metadata")).items()
        if isinstance(value, str)
    }
    evaluations = session.get("outcome_evaluations")
    last = cast(list[object], evaluations)[-1:] if isinstance(evaluations, list) else []
    graded = _obj(last[0]).get("result") if last else None
    cost = _obj(_obj(session.get("usage")).get("list_cost")).get("amount")
    active = _obj(session.get("stats")).get("active_seconds")
    return (
        session["id"],
        _obj(session.get("agent")).get("id") or "",
        session.get("title") or "",
        session.get("status") or "",
        _timestamp(session["created_at"]),
        None if active is None else float(active),
        None if cost is None else Decimal(str(cost)),
        Jsonb(metadata),
        metadata.get("outcome") or graded or "",
    )


def _github_pages(
    github: Api, path: str, key: str | None = None
) -> Iterator[dict[str, Any]]:
    page = 1
    while True:
        body = github("GET", f"{path}&per_page={GITHUB_PAGE}&page={page}", None)
        rows = body[key] if key else body
        yield from rows
        if len(rows) < GITHUB_PAGE:
            return
        page += 1


def _github_issues(github: Api, repo: str, start: datetime) -> list[dict[str, Any]]:
    rows: dict[int, dict[str, Any]] = {}
    since, page = _rfc3339(start), 1
    while True:
        body = github(
            "GET",
            f"/repos/{repo}/issues?state=all&sort=updated&direction=asc"
            f"&since={since}&per_page={GITHUB_PAGE}&page={page}",
            None,
        )
        rows.update((row["number"], row) for row in body)
        if len(body) < GITHUB_PAGE:
            return list(rows.values())
        latest = body[-1]["updated_at"]
        since, page = (since, page + 1) if latest == since else (latest, 1)


def _optional_timestamp(value: object) -> datetime | None:
    return _timestamp(value) if isinstance(value, str) else None


def fetch_runs(
    github: Api, repo: str, since: dict[str, datetime]
) -> list[tuple[Any, ...]]:
    return [
        (
            row["id"],
            lane.source.rsplit("/", 1)[1],
            row["event"],
            row.get("conclusion"),
            _timestamp(row["created_at"]),
            row["html_url"],
        )
        for lane in LANES.values()
        if lane.unit == "runs"
        for row in _github_pages(
            github,
            f"/repos/{repo}/actions/workflows/{lane.source.rsplit('/', 1)[1]}/runs"
            f"?created=%3E%3D{since.get(lane.source.rsplit('/', 1)[1], EARLIEST):%Y-%m-%d}",
            "workflow_runs",
        )
        if row.get("conclusion") != "skipped"
    ]


def fetch_github(
    github: Api, repo: str, merger_known: set[int], since: datetime
) -> tuple[list[tuple[Any, ...]], list[tuple[Any, ...]]]:
    issues = [
        (
            row["number"],
            row["title"],
            _obj(row.get("user")).get("login") or "",
            _obj(row.get("user")).get("type") == "Bot",
            _timestamp(row["created_at"]),
            _optional_timestamp(row.get("closed_at")),
        )
        for row in _github_issues(github, repo, since)
        if "pull_request" not in row
    ]
    pulls: list[tuple[Any, ...]] = []
    for row in _github_pages(
        github, f"/repos/{repo}/pulls?state=all&sort=updated&direction=desc"
    ):
        if _timestamp(row["updated_at"]) < since:
            break
        branch = FACTORY_BRANCH.fullmatch(_obj(row.get("head")).get("ref") or "")
        if not branch or _obj(row.get("user")).get("type") != "Bot":
            continue
        merged = _optional_timestamp(row.get("merged_at"))
        merger: dict[str, Any] = {}
        if merged and row["number"] not in merger_known:
            detail = github("GET", f"/repos/{repo}/pulls/{row['number']}", None)
            merger = _obj(_obj(detail).get("merged_by"))
        pulls.append(
            (
                row["number"],
                int(branch[1]),
                _timestamp(row["created_at"]),
                merged,
                _optional_timestamp(row.get("closed_at")),
                merger.get("login"),
                merger.get("type") == "Bot" if merger else None,
            )
        )
    return issues, pulls


UPSERT_ISSUE = """
INSERT INTO dashboard.github_issue (number, title, author, bot, created_at, closed_at)
VALUES (%s, %s, %s, %s, %s, %s)
ON CONFLICT (number) DO UPDATE SET
    title = EXCLUDED.title,
    author = EXCLUDED.author,
    bot = EXCLUDED.bot,
    created_at = EXCLUDED.created_at,
    closed_at = EXCLUDED.closed_at,
    ingested_at = now()
"""

UPSERT_PULL = """
INSERT INTO dashboard.github_pull (
    number, issue, created_at, merged_at, closed_at, merged_by, merged_by_bot)
VALUES (%s, %s, %s, %s, %s, %s, %s)
ON CONFLICT (number) DO UPDATE SET
    issue = EXCLUDED.issue,
    created_at = EXCLUDED.created_at,
    merged_at = EXCLUDED.merged_at,
    closed_at = EXCLUDED.closed_at,
    merged_by = coalesce(EXCLUDED.merged_by, github_pull.merged_by),
    merged_by_bot = coalesce(EXCLUDED.merged_by_bot, github_pull.merged_by_bot),
    ingested_at = now()
"""

UPSERT_RUN = """
INSERT INTO dashboard.workflow_run (run_id, workflow, event, conclusion, created_at, url)
VALUES (%s, %s, %s, %s, %s, %s)
ON CONFLICT (run_id) DO UPDATE SET
    conclusion = EXCLUDED.conclusion,
    ingested_at = now()
"""

UPSERT_AGENT = """
INSERT INTO dashboard.agent (agent_id, name, description, archived_at)
VALUES (%s, %s, %s, %s)
ON CONFLICT (agent_id) DO UPDATE SET
    name = EXCLUDED.name,
    description = EXCLUDED.description,
    archived_at = EXCLUDED.archived_at,
    ingested_at = now()
"""

UPSERT_SESSION = """
INSERT INTO dashboard.session (
    session_id, agent_id, title, status, created_at, active_seconds,
    list_cost_cents, metadata, outcome)
VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s)
ON CONFLICT (session_id) DO UPDATE SET
    agent_id = EXCLUDED.agent_id,
    title = EXCLUDED.title,
    status = EXCLUDED.status,
    created_at = EXCLUDED.created_at,
    active_seconds = EXCLUDED.active_seconds,
    list_cost_cents = EXCLUDED.list_cost_cents,
    metadata = EXCLUDED.metadata,
    outcome = EXCLUDED.outcome,
    ingested_at = now()
"""

UPSERT_USAGE = """
INSERT INTO dashboard.usage_daily (
    bucket_start, agent_id, session_id, model, uncached_input_tokens,
    cache_creation_1h_input_tokens, cache_creation_5m_input_tokens,
    cache_read_input_tokens, output_tokens, total_tokens, requests,
    web_search_requests)
VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s)
ON CONFLICT (bucket_start, agent_id, session_id, model) DO UPDATE SET
    uncached_input_tokens = EXCLUDED.uncached_input_tokens,
    cache_creation_1h_input_tokens = EXCLUDED.cache_creation_1h_input_tokens,
    cache_creation_5m_input_tokens = EXCLUDED.cache_creation_5m_input_tokens,
    cache_read_input_tokens = EXCLUDED.cache_read_input_tokens,
    output_tokens = EXCLUDED.output_tokens,
    total_tokens = EXCLUDED.total_tokens,
    requests = EXCLUDED.requests,
    web_search_requests = EXCLUDED.web_search_requests,
    ingested_at = now()
"""

UPSERT_COST = """
INSERT INTO dashboard.cost_daily (
    bucket_start, agent_id, session_id, model, cost_type, token_type,
    amount_cents, list_amount_cents, currency, requests)
VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s)
ON CONFLICT (bucket_start, agent_id, session_id, model, cost_type, token_type)
DO UPDATE SET
    amount_cents = EXCLUDED.amount_cents,
    list_amount_cents = EXCLUDED.list_amount_cents,
    currency = EXCLUDED.currency,
    requests = EXCLUDED.requests,
    ingested_at = now()
"""


def run(
    client: AnalyticsClient,
    connection: psycopg.Connection,
    *,
    agents_client: AnalyticsClient,
    github: Api,
    now: datetime,
    days: int = 45,
    workspace_id: str = DEFAULT_WORKSPACE_ID,
    repo: str = GITHUB_REPOSITORY,
    github_since: datetime | None = None,
) -> IngestResult:
    end = now.astimezone(UTC).replace(microsecond=0)
    midnight = end.replace(hour=0, minute=0, second=0)
    start = max(midnight - timedelta(days=days), EARLIEST)
    if end <= start:
        raise AnalyticsError("the ingest window is empty")

    usage: dict[tuple[Any, ...], tuple[Any, ...]] = {}
    cost: dict[tuple[Any, ...], tuple[Any, ...]] = {}
    usage_refreshed: list[datetime] = []
    cost_refreshed: list[datetime] = []
    for chunk_start, chunk_end in chunks(start, end):
        window = [
            ("starting_at", _rfc3339(chunk_start)),
            ("ending_at", _rfc3339(chunk_end)),
            ("time_bucket_width", "1d"),
            ("workspace_ids[]", workspace_id),
            ("limit", str(PAGE_LIMIT)),
        ]
        for path, groups, rows, store, refreshed in (
            (USAGE_PATH, USAGE_GROUPS, usage, _usage_record, usage_refreshed),
            (COST_PATH, COST_GROUPS, cost, _cost_record, cost_refreshed),
        ):
            params = [*window, *(("group_by[]", name) for name in groups)]
            fetched, stamp = fetch_all(client, path, params)
            for row in fetched:
                key, values = store(row)
                rows[key] = values
            if stamp:
                refreshed.append(stamp)

    listed = [("include_archived", "true"), ("limit", "100")]
    agents = {
        record[0]: record
        for record in map(
            _agent_record, fetch_pages(agents_client, AGENTS_PATH, listed)
        )
    }
    sessions = fetch_pages(
        agents_client,
        SESSIONS_PATH,
        [*listed, ("created_at_gte", _rfc3339(start)), ("order", "desc")],
    )
    for session in sessions:
        agent = _obj(session.get("agent"))
        if agent.get("id") and agent["id"] not in agents:
            agents[agent["id"]] = _agent_record(agent)

    with connection.transaction():
        merger_known = {
            number
            for (number,) in connection.execute(
                "SELECT number FROM dashboard.github_pull WHERE merged_by IS NOT NULL"
            )
        }
        runs_since = {
            workflow: latest - timedelta(days=3)
            for workflow, latest in connection.execute(
                "SELECT workflow, max(created_at) FROM dashboard.workflow_run "
                "GROUP BY workflow"
            )
        }
        (refreshed,) = connection.execute(
            "SELECT max(github_refreshed_at) FROM dashboard.ingest_run"
        ).fetchone() or (None,)
    since = github_since or (
        max(refreshed - timedelta(days=1), EARLIEST) if refreshed else EARLIEST
    )
    try:
        issues, pulls = fetch_github(github, repo, merger_known, since)
        runs = fetch_runs(github, repo, runs_since)
        github_refreshed: datetime | None = end
    except (OSError, http.client.HTTPException, ValueError) as error:
        print(f"skipped GitHub: {error}", file=sys.stderr)
        issues, pulls, runs, github_refreshed = [], [], [], None

    with connection.transaction(), connection.cursor() as cursor:
        cursor.executemany(UPSERT_ISSUE, issues)
        cursor.executemany(UPSERT_PULL, pulls)
        cursor.executemany(UPSERT_RUN, runs)
        cursor.executemany(UPSERT_AGENT, list(agents.values()))
        cursor.executemany(UPSERT_SESSION, [_session_record(s) for s in sessions])
        cursor.executemany(
            UPSERT_USAGE, [(*key, *values) for key, values in usage.items()]
        )
        cursor.executemany(
            UPSERT_COST, [(*key, *values) for key, values in cost.items()]
        )
        cursor.execute(
            "INSERT INTO dashboard.ingest_run (window_start, window_end, "
            "usage_refreshed_at, cost_refreshed_at, github_refreshed_at) "
            "VALUES (%s, %s, %s, %s, %s)",
            (
                start,
                end,
                min(usage_refreshed, default=None),
                min(cost_refreshed, default=None),
                github_refreshed,
            ),
        )
    return IngestResult(
        start,
        end,
        len(usage),
        len(cost),
        len(agents),
        len(sessions),
        len(issues) if github_refreshed else None,
        len(pulls) if github_refreshed else None,
    )


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        prog="python -m dashboard.ingest",
        description=(
            "Pull a trailing window of Anthropic usage and cost analytics for the "
            "factory workspace into Postgres. The window is cut into 31-day chunks. "
            "Rows are upserted by bucket and group, so reruns are idempotent, pick "
            "up revised values and never delete history outside the window. "
            "Agents and the sessions they started in the window come from the "
            "Managed Agents API with a workspace API key. Issues and factory pull "
            "requests changed since the last GitHub refresh, or since "
            f"{EARLIEST:%Y-%m-%d} on a first run, come from GitHub's public API for "
            f"{GITHUB_REPOSITORY}; if GitHub cannot be reached the rest still loads. "
            "Needs DATABASE_URL, ANTHROPIC_ADMIN_KEY and ANTHROPIC_API_KEY; "
            "FACTORY_WORKSPACE_ID overrides the analytics workspace "
            f"(default {DEFAULT_WORKSPACE_ID}), and GITHUB_TOKEN, if set, raises "
            "GitHub's rate limit."
        ),
        epilog="Example: ANTHROPIC_ADMIN_KEY=sk-ant-admin... ANTHROPIC_API_KEY=sk-ant-api... DATABASE_URL=postgresql:///dashboard uv run --project v2 python -m dashboard.ingest --days 45",
    )
    parser.add_argument(
        "--days",
        type=int,
        default=45,
        help="trailing window in days, counted back from today 00:00 UTC (default 45)",
    )
    args = parser.parse_args(argv)
    url = os.environ.get("DATABASE_URL")
    key = os.environ.get("ANTHROPIC_ADMIN_KEY")
    api_key = os.environ.get("ANTHROPIC_API_KEY")
    if not url or not key or not api_key:
        print(
            "DATABASE_URL, ANTHROPIC_ADMIN_KEY and ANTHROPIC_API_KEY are required",
            file=sys.stderr,
        )
        return 2
    if args.days < 1:
        print("--days must be at least 1", file=sys.stderr)
        return 2
    workspace = os.environ.get("FACTORY_WORKSPACE_ID") or DEFAULT_WORKSPACE_ID
    try:
        with psycopg.connect(url) as connection:
            result = run(
                HttpAnalyticsClient(key),
                connection,
                agents_client=managed_agents_client(api_key),
                github=http_api(os.environ.get("GITHUB_TOKEN", "")),
                now=datetime.now(UTC),
                days=args.days,
                workspace_id=workspace,
            )
    except AnalyticsError as error:
        print(f"ingest failed: {error}", file=sys.stderr)
        return 1
    print(
        f"ingested {result.usage_rows} usage rows, {result.cost_rows} cost rows, "
        f"{result.agents} agents, {result.sessions} sessions, "
        f"{result.issues} issues and {result.pulls} factory pull requests "
        f"for {result.window_start:%Y-%m-%d} to {result.window_end:%Y-%m-%d %H:%M} UTC"
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
