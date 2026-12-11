import re
from collections import defaultdict
from dataclasses import dataclass
from datetime import UTC, date, datetime, time, timedelta
from decimal import Decimal

import psycopg

from dashboard.agents import OTHER, SLOTS, labeller

SINCE = date(2026, 1, 1)
RANGES = {"30d": "Last 30 days", "all": "All data since 2026-01-01"}
TOP_SESSIONS = 10
ACTIVITY = 25
ZERO = Decimal(0)
REPOSITORY = re.compile(r"[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+")
OUTCOME = "coalesce(nullif(outcome, ''), status)"


@dataclass(frozen=True)
class AgentSummary:
    name: str
    description: str
    sessions: int
    last_active: date | None
    outcomes: dict[str, int]
    cents: Decimal


@dataclass(frozen=True)
class Activity:
    day: date
    agent: str
    title: str
    repo: str
    issues: list[str]
    outcome: str
    cents: Decimal | None
    seconds: float | None


@dataclass(frozen=True)
class TopSession:
    session_id: str
    agent: str
    day: date
    tokens: int
    cents: Decimal


@dataclass(frozen=True)
class SessionStats:
    median: Decimal
    p90: Decimal
    maximum: Decimal


@dataclass(frozen=True)
class Report:
    range_key: str
    first_day: date
    last_day: date
    days: list[date]
    agents: list[str]
    cents_by_agent: dict[str, Decimal]
    tokens_by_agent: dict[str, int]
    daily_cents: dict[tuple[date, str], Decimal]
    sessions: dict[tuple[date, str], int]
    session_stats: dict[str, SessionStats]
    cache_efficiency: dict[tuple[date, str], Decimal | None]
    cents_by_cost_type: dict[str, Decimal]
    tokens_by_model: dict[str, int]
    top_sessions: list[TopSession]
    agent_summaries: list[AgentSummary]
    activity: list[Activity]
    refreshed_at: datetime | None

    @property
    def total_cents(self) -> Decimal:
        return sum(self.cents_by_agent.values(), ZERO)

    @property
    def total_tokens(self) -> int:
        return sum(self.tokens_by_agent.values())


def percentile(values: list[Decimal], fraction: Decimal) -> Decimal:
    ordered = sorted(values)
    position = fraction * (len(ordered) - 1)
    below = int(position)
    above = min(below + 1, len(ordered) - 1)
    return ordered[below] + (ordered[above] - ordered[below]) * (position - below)


def _window(range_key: str, today: date) -> tuple[date, date]:
    if range_key == "30d":
        return today - timedelta(days=29), today
    return SINCE, today


def build(connection: psycopg.Connection, range_key: str, now: datetime) -> Report:
    today = now.astimezone(UTC).date()
    first, last = _window(range_key, today)
    start = datetime.combine(first, time(), tzinfo=UTC)
    end = datetime.combine(last + timedelta(days=1), time(), tzinfo=UTC)
    span = (start, end)
    day = "(bucket_start AT TIME ZONE 'UTC')::date"

    names: dict[str, str] = dict(
        connection.execute("SELECT agent_id, name FROM dashboard.agent").fetchall()
    )
    charted = [
        agent_id
        for (agent_id,) in connection.execute(
            "SELECT agent_id FROM ("
            "SELECT agent_id, amount_cents AS cents FROM dashboard.cost_daily "
            "WHERE bucket_start >= %s AND bucket_start < %s UNION ALL "
            "SELECT agent_id, 0 FROM dashboard.usage_daily "
            "WHERE bucket_start >= %s AND bucket_start < %s) AS seen "
            "WHERE agent_id <> '' GROUP BY agent_id "
            "ORDER BY sum(cents) DESC, agent_id LIMIT %s",
            (*span, *span, SLOTS),
        )
    ]
    agent_label = labeller(names, charted)

    cents_by_agent: dict[str, Decimal] = defaultdict(lambda: ZERO)
    daily_cents: dict[tuple[date, str], Decimal] = defaultdict(lambda: ZERO)
    for agent_id, bucket, cents in connection.execute(
        f"SELECT agent_id, {day}, sum(amount_cents) FROM dashboard.cost_daily "
        "WHERE bucket_start >= %s AND bucket_start < %s GROUP BY 1, 2",
        span,
    ):
        label = agent_label(agent_id)
        cents_by_agent[label] += cents
        daily_cents[(bucket, label)] += cents

    tokens_by_agent: dict[str, int] = defaultdict(int)
    cache_parts: dict[tuple[date, str], list[int]] = defaultdict(lambda: [0, 0])
    for agent_id, bucket, tokens, uncached, created, read in connection.execute(
        f"SELECT agent_id, {day}, sum(total_tokens), sum(uncached_input_tokens), "
        "sum(cache_creation_1h_input_tokens + cache_creation_5m_input_tokens), "
        "sum(cache_read_input_tokens) FROM dashboard.usage_daily "
        "WHERE bucket_start >= %s AND bucket_start < %s GROUP BY 1, 2",
        span,
    ):
        label = agent_label(agent_id)
        tokens_by_agent[label] += int(tokens)
        parts = cache_parts[(bucket, label)]
        parts[0] += int(read)
        parts[1] += int(uncached) + int(created) + int(read)

    sessions: dict[tuple[date, str], int] = {}
    for agent_id, bucket, count in connection.execute(
        f"SELECT agent_id, {day}, count(DISTINCT session_id) FROM dashboard.usage_daily "
        "WHERE bucket_start >= %s AND bucket_start < %s AND session_id <> '' "
        "GROUP BY 1, 2",
        span,
    ):
        sessions[(bucket, agent_label(agent_id))] = int(count)

    per_session: dict[str, list[Decimal]] = defaultdict(list)
    for agent_id, cents in connection.execute(
        "SELECT agent_id, sum(amount_cents) FROM dashboard.cost_daily "
        "WHERE bucket_start >= %s AND bucket_start < %s AND session_id <> '' "
        "GROUP BY agent_id, session_id",
        span,
    ):
        per_session[agent_label(agent_id)].append(cents)
    session_stats = {
        label: SessionStats(
            percentile(values, Decimal("0.5")),
            percentile(values, Decimal("0.9")),
            max(values),
        )
        for label, values in per_session.items()
    }

    cents_by_cost_type = {
        cost_type or "unknown": cents
        for cost_type, cents in connection.execute(
            "SELECT cost_type, sum(amount_cents) FROM dashboard.cost_daily "
            "WHERE bucket_start >= %s AND bucket_start < %s GROUP BY 1 ORDER BY 2 DESC, 1",
            span,
        )
    }
    tokens_by_model = {
        model or "(none)": int(tokens)
        for model, tokens in connection.execute(
            "SELECT model, sum(total_tokens) FROM dashboard.usage_daily "
            "WHERE bucket_start >= %s AND bucket_start < %s GROUP BY 1 ORDER BY 2 DESC, 1",
            span,
        )
    }

    top_rows = connection.execute(
        f"SELECT session_id, agent_id, min({day}), sum(amount_cents) "
        "FROM dashboard.cost_daily "
        "WHERE bucket_start >= %s AND bucket_start < %s AND session_id <> '' "
        "GROUP BY session_id, agent_id ORDER BY 4 DESC, 1 LIMIT %s",
        (*span, TOP_SESSIONS),
    ).fetchall()
    session_tokens = dict(
        connection.execute(
            "SELECT session_id, sum(total_tokens) FROM dashboard.usage_daily "
            "WHERE bucket_start >= %s AND bucket_start < %s AND session_id = ANY(%s) "
            "GROUP BY session_id",
            (*span, [row[0] for row in top_rows]),
        )
    )
    top_sessions = [
        TopSession(
            session_id,
            agent_label(agent_id),
            first_day,
            int(session_tokens.get(session_id, 0)),
            cents,
        )
        for session_id, agent_id, first_day, cents in top_rows
    ]

    outcomes: dict[str, dict[str, int]] = defaultdict(dict)
    for agent_id, outcome, count in connection.execute(
        f"SELECT agent_id, {OUTCOME}, count(*) FROM dashboard.session "
        "WHERE created_at >= %s AND created_at < %s GROUP BY 1, 2 ORDER BY 3 DESC, 2",
        span,
    ):
        outcomes[agent_id][outcome] = int(count)
    agent_summaries = [
        AgentSummary(
            name,
            description,
            int(count),
            last.astimezone(UTC).date() if last else None,
            outcomes.get(agent_id, {}),
            cents,
        )
        for agent_id, name, description, count, last, cents in connection.execute(
            "SELECT a.agent_id, a.name, a.description, count(s.session_id), "
            "max(s.created_at), coalesce(sum(s.list_cost_cents), 0) "
            "FROM dashboard.agent a LEFT JOIN dashboard.session s "
            "ON s.agent_id = a.agent_id AND s.created_at >= %s AND s.created_at < %s "
            "WHERE a.archived_at IS NULL OR s.session_id IS NOT NULL "
            "GROUP BY a.agent_id, a.name, a.description ORDER BY 4 DESC, 2",
            span,
        )
    ]
    activity = [
        Activity(
            created.astimezone(UTC).date(),
            name,
            title,
            repo if REPOSITORY.fullmatch(repo) else "",
            [
                number
                for number in (
                    metadata.get("issue") or metadata.get("issues") or ""
                ).split(",")
                if number.isdigit()
            ],
            outcome,
            cents,
            seconds,
        )
        for created, name, title, repo, metadata, outcome, cents, seconds in connection.execute(
            f"SELECT s.created_at, coalesce(a.name, s.agent_id), s.title, "
            f"coalesce(s.metadata ->> 'repo', ''), s.metadata, {OUTCOME}, "
            "s.list_cost_cents, s.duration_seconds "
            "FROM dashboard.session s LEFT JOIN dashboard.agent a USING (agent_id) "
            "WHERE s.created_at >= %s AND s.created_at < %s "
            "ORDER BY s.created_at DESC, s.session_id LIMIT %s",
            (*span, ACTIVITY),
        )
    ]

    refreshed = connection.execute(
        "SELECT least(usage_refreshed_at, cost_refreshed_at) FROM dashboard.ingest_run "
        "ORDER BY run_id DESC LIMIT 1"
    ).fetchone()

    present = set(cents_by_agent) | set(tokens_by_agent)
    seen_days = {key[0] for key in daily_cents} | {key[0] for key in cache_parts}
    if range_key == "all" and seen_days:
        first = min(seen_days)
    days = [first + timedelta(days=offset) for offset in range((last - first).days + 1)]
    return Report(
        range_key=range_key,
        first_day=first,
        last_day=last,
        days=days,
        agents=[
            *dict.fromkeys(agent_label(agent_id) for agent_id in charted),
            *([OTHER] if OTHER in present else []),
        ],
        cents_by_agent=dict(cents_by_agent),
        tokens_by_agent=dict(tokens_by_agent),
        daily_cents=dict(daily_cents),
        sessions=sessions,
        session_stats=session_stats,
        cache_efficiency={
            key: (Decimal(read) / Decimal(total) if total else None)
            for key, (read, total) in cache_parts.items()
        },
        cents_by_cost_type=cents_by_cost_type,
        tokens_by_model=tokens_by_model,
        top_sessions=top_sessions,
        agent_summaries=agent_summaries,
        activity=activity,
        refreshed_at=refreshed[0] if refreshed else None,
    )
