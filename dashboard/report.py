import re
from collections import defaultdict
from dataclasses import dataclass
from datetime import UTC, date, datetime, time, timedelta
from decimal import Decimal

import psycopg

from dashboard.agents import OTHER, SLOTS, labeller
from dashboard.alarm_issues import ALARM_PREFIX, REMEDIATED_ALARMS

SINCE = date(2026, 1, 1)
RANGES = {"30d": "Last 30 days", "all": "All data since 2026-01-01"}
TOP_SESSIONS = 10
ACTIVITY = 25
ZERO = Decimal(0)
REPOSITORY = re.compile(r"[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+")
OUTCOME = "coalesce(nullif(outcome, ''), status)"


GITHUB_REPOSITORY = "rhprasad0/nova-toll-budget-agent"
STEP_KINDS = {
    "when": "Trigger",
    "bot": "Automation",
    "agent": "Agent",
    "check": "Check",
    "human": "Ryan",
    "ship": "Result",
}


GROUPS = {
    "Build and fix TollChat": "Work that starts from an issue, an alarm or an error in the logs.",
    "Keep it current": "Published toll rates, dependencies and security fixes.",
    "Keep the data healthy": "The toll prices and documents TollChat answers from, and the travel times it collects.",
    "Watch the spend": "What TollChat costs to run on AWS.",
    "Keep the factory safe": "Checks on the factory itself.",
}
DOERS = {
    "agent": ("Agent", "An agent does part of the work"),
    "if-needed": (
        "Agent if needed",
        "A script runs; an agent joins if it finds a problem",
    ),
    "script": ("Deterministic", "A script, same steps every time"),
}


@dataclass(frozen=True)
class Lane:
    name: str
    description: str
    source: str
    trigger: str = ""
    steps: tuple[tuple[str, str], ...] = ()
    unit: str = "runs"
    group: str = ""
    doer: str = ""


BUILD = (
    ("agent", "A worker writes a failing test, then builds the fix"),
    ("check", "A grader and a separate reviewer check it"),
)
LANES = {
    "issue": Lane(
        "Labelled issues",
        "Ryan labels an issue; a worker writes a failing test, builds the change, is graded, then an independent reviewer checks it before a pull request.",
        ".github/workflows/factory-dispatch.yml",
        "When Ryan labels an issue",
        unit="sessions",
        steps=(
            ("human", "Ryan writes an issue and labels it factory"),
            *BUILD,
            ("check", "Required CI on the pull request"),
            ("human", "Ryan reviews and merges"),
        ),
        group="Build and fix TollChat",
        doer="agent",
    ),
    "bug": Lane(
        "Log triage",
        "Each night, reads the errors TollChat's development deployment logged and files a [bug] issue for each new one.",
        ".github/workflows/factory-log-scan.yml",
        "Every night",
        (
            ("when", "Every night"),
            ("bot", "Collects the errors TollChat's development deployment logged"),
            ("agent", "A triage agent files a [bug] issue for each new one"),
            ("check", "A rubric grades each filed issue"),
            ("human", "Ryan labels the ones to build"),
        ),
        group="Build and fix TollChat",
        doer="if-needed",
    ),
    "alarm": Lane(
        "Alarms",
        "A CloudWatch alarm on this dashboard files an issue, and the factory starts on it without waiting for Ryan.",
        "dashboard/alarm_issues.py",
        "When an alarm fires",
        unit="sessions",
        steps=(
            ("when", "A CloudWatch alarm on this dashboard fires"),
            ("bot", "The alarm app files an issue and labels it factory"),
            *BUILD,
            ("human", "Ryan reviews and merges"),
        ),
        group="Build and fix TollChat",
        doer="agent",
    ),
    "remediate": Lane(
        "Data healing",
        "When a poll of VDOT's toll or travel time feeds is lost for good, an agent assesses the outage; once polls succeed again, the lost data is backfilled from VDOT's archive and the issue closes.",
        ".github/workflows/factory-remediate.yml",
        "When a VDOT feed poll is lost",
        (
            ("when", "A poll of a VDOT feed fails, and so does its retry"),
            ("bot", "The alarm app files an issue"),
            ("agent", "Assesses the outage from its logs and metrics"),
            ("agent", "If our code is at fault, the factory builds a fix"),
            ("human", "Ryan merges the fix, or steps in when no code can help"),
            ("check", "Polls succeed again and the alarm clears"),
            ("bot", "Backfills every lost poll from VDOT's archive"),
            ("ship", "Checks the data arrived and closes the issue"),
        ),
        group="Keep the data healthy",
        doer="agent",
    ),
    "rates": Lane(
        "Rate check",
        "Each month, agents check published toll and mileage rates; a second agent re-reads the source before the change is built.",
        ".github/workflows/factory-rate-check.yml",
        "First of every month",
        (
            ("when", "First of every month"),
            ("agent", "One agent per publisher compares its rates with TollChat's"),
            ("check", "A second agent re-reads the publisher before approving"),
            *BUILD,
            ("human", "Ryan reviews and merges"),
        ),
        group="Keep it current",
        doer="agent",
    ),
    "deps": Lane(
        "Dependencies",
        "Each week, upgrades the application's dependencies past a short cooldown; the factory merges once required CI passes.",
        ".github/workflows/factory-deps.yml",
        "Every Monday",
        (
            ("when", "Every Monday"),
            ("bot", "Files a [deps] work order"),
            ("agent", "A worker upgrades the dependencies"),
            ("check", "A grader and a separate reviewer check it"),
            ("check", "Required CI on the pull request"),
            ("ship", "The factory merges it"),
        ),
        group="Keep it current",
        doer="agent",
    ),
    "cves": Lane(
        "Vulnerabilities",
        "Each day, Trivy scans for fixable HIGH and CRITICAL CVEs; the factory fixes them and merges once the scan passes.",
        ".github/workflows/factory-cves.yml",
        "Every day",
        (
            ("when", "Every day"),
            ("check", "Trivy scans main for fixable HIGH and CRITICAL CVEs"),
            ("bot", "Files a [cves] work order"),
            ("agent", "A worker moves each package to its fixed release"),
            ("check", "A grader and a separate reviewer check it"),
            ("check", "Required CI, including the Trivy scan"),
            ("ship", "The factory merges it"),
        ),
        group="Keep it current",
        doer="if-needed",
    ),
    "corpus": Lane(
        "Document research",
        "Each month, an agent searches for public toll documents TollChat does not track yet and proposes them in a pull request.",
        ".github/workflows/factory-corpus.yml",
        "First of every month",
        (
            ("when", "First of every month, or when Ryan runs it with a request"),
            ("agent", "Searches Exa, sitemaps and agency meeting pages"),
            ("check", "The dispatcher checks each URL against the allowed publishers"),
            ("bot", "Opens a pull request that edits only v2/corpus/sources.json"),
            ("human", "Ryan reviews and merges"),
            ("ship", "The document refresh fetches what was added"),
        ),
        group="Keep the data healthy",
        doer="agent",
    ),
    "refresh": Lane(
        "Document refresh",
        "Each month, fetches every tracked document again and writes new versions of the ones that changed into the development data lake; when a page stays broken, an agent finds out why and the job repairs its list or asks Ryan.",
        ".github/workflows/factory-corpus-refresh.yml",
        "Second of every month",
        (
            ("when", "Second of every month, or when the list of sources changes"),
            ("bot", "Fetches every URL in v2/corpus/sources.json"),
            ("check", "Compares each PDF's bytes and each page's visible text"),
            ("bot", "Writes changed and new documents, and retires unlisted ones"),
            ("ship", "Starts the silver audit, which hands their catalogs to an agent"),
            ("agent", "If a page stays broken, an agent finds where it moved or why"),
            ("check", "Merges a new address only if it serves the same content"),
            ("human", "Ryan merges any other fix, or steps in when no code can help"),
        ),
        group="Keep the data healthy",
        doer="if-needed",
    ),
    "silver": Lane(
        "Silver audit",
        "Each day, audits every current bronze document: complete catalogs go to silver.documents and the rest to silver.quarantine, and the current commuter documents are promoted to gold.documents.",
        ".github/workflows/factory-corpus-silver.yml",
        "Every day",
        (
            ("when", "Every day, and after an agent writes to the lake"),
            ("check", "Checks each document's catalog and provenance"),
            ("bot", "Writes silver.documents and silver.quarantine on an audit branch"),
            ("check", "Checks every current document landed in exactly one table"),
            ("bot", "Publishes both tables"),
            (
                "ship",
                "Promotes current commuter documents to gold.documents, replicated to production",
            ),
        ),
        group="Keep the data healthy",
        doer="script",
    ),
    "quarantine": Lane(
        "Quarantine repair",
        "When the silver audit quarantines a document for catalog problems, an agent reads the document, rewrites its catalog and has silver audit it again.",
        ".github/workflows/factory-corpus-quarantine.yml",
        "When the silver audit quarantines a document",
        (
            ("when", "When silver quarantines documents for catalog problems"),
            (
                "agent",
                "Reads each document and rewrites its catalog with the writer's repair action",
            ),
            (
                "check",
                "Silver audits again and publishes nothing if any other document changed",
            ),
            ("ship", "Repaired documents reach silver, and commuter ones gold"),
            (
                "bot",
                "Posts an issue for a failed repair or documents still quarantined",
            ),
        ),
        group="Keep the data healthy",
        doer="agent",
    ),
    "finops": Lane(
        "FinOps report",
        "Each month, reports what the development and production AWS accounts cost in a public issue; an agent explains what needs attention and ranks what could cost less.",
        ".github/workflows/factory-finops.yml",
        "Fifth of every month",
        (
            (
                "when",
                "Fifth of every month, once most of last month's bill has settled",
            ),
            ("bot", "Totals both AWS accounts' spend from Cost Explorer"),
            ("agent", "Explains the changes and ranks what could cost less"),
            ("check", "A rubric grades the report"),
            ("check", "Rejects a report that holds a private detail"),
            ("ship", "Posts the month's [finops] issue"),
            ("human", "Ryan decides what to change"),
        ),
        group="Watch the spend",
        doer="agent",
    ),
    "guard": Lane(
        "Guard",
        "On every factory pull request, checks that the factory changed no protected path, wrote no closing keyword and committed no secret.",
        ".github/workflows/factory-guard.yml",
        "When the factory opens or updates a pull request",
        (
            ("when", "The factory opens or updates a pull request"),
            ("check", "Rejects changes to protected paths and closing keywords"),
            ("check", "Scans the change for secrets"),
            ("ship", "The pull request can merge only if it passes"),
        ),
        group="Keep the factory safe",
        doer="script",
    ),
    "sync": Lane(
        "Factory sync",
        "When a merge changes an agent, environment or vault, applies factory/main.tf so the running agents match main.",
        ".github/workflows/factory-sync.yml",
        "When a merge changes an agent",
        (
            ("when", "A merge to main changes factory/agents or factory/main.tf"),
            ("bot", "Terraform applies factory/main.tf"),
            ("ship", "The running agents match main"),
        ),
        group="Keep the factory safe",
        doer="script",
    ),
    "other": Lane(
        "Other",
        "Sessions outside these lanes, such as withdrawn issues, other repositories and agents that are not part of the factory.",
        "",
        unit="sessions",
    ),
}
PREFIXES = {
    "[deps] ": "deps",
    "[cves] ": "cves",
    "[rates] ": "rates",
    "[bug] ": "bug",
    "[heal] ": "remediate",
    "[refresh] ": "refresh",
    "[finops] ": "finops",
    **{f"{ALARM_PREFIX}{name}": "remediate" for name in REMEDIATED_ALARMS},
    ALARM_PREFIX: "alarm",
}


def issue_lane(title: str, bot: bool) -> str:
    for prefix, lane in PREFIXES.items():
        if title.startswith(prefix):
            return lane
    return "other" if bot else "issue"


def session_issues(metadata: dict[str, str]) -> list[str]:
    return [
        number
        for number in (metadata.get("issue") or metadata.get("issues") or "").split(",")
        if number.isdigit()
    ]


def session_lane(metadata: dict[str, str], lanes: dict[int, str]) -> str:
    if metadata.get("repo", GITHUB_REPOSITORY) != GITHUB_REPOSITORY:
        return "other"
    role = metadata.get("role") or ""
    if role.startswith("rate"):
        return "rates"
    if role in ("remediate", "finops"):
        return role
    if role.startswith("log"):
        return "bug"
    if role == "corpus-remediate":
        return "refresh"
    if role == "corpus-research":
        return "corpus"
    if role == "corpus-quarantine":
        return "quarantine"
    numbers = session_issues(metadata)
    for number in numbers:
        if int(number) in lanes:
            return lanes[int(number)]
    return "issue" if numbers else "other"


@dataclass(frozen=True)
class LaneSummary:
    key: str
    lane: Lane
    sessions: int
    cents: Decimal
    last_active: date | None
    pulls: int
    merged: int


@dataclass(frozen=True)
class Results:
    pulls: int
    merged: int
    merged_by_factory: int
    filed_by_factory: int
    issue_to_pull_seconds: float | None


@dataclass(frozen=True)
class PullLink:
    number: int
    state: str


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
    pull: PullLink | None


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
    lanes: list[LaneSummary]
    results: Results
    github_refreshed_at: datetime | None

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

    sessions: dict[tuple[date, str], int] = defaultdict(int)
    for agent_id, bucket, count in connection.execute(
        f"SELECT agent_id, {day}, count(DISTINCT session_id) FROM dashboard.usage_daily "
        "WHERE bucket_start >= %s AND bucket_start < %s AND session_id <> '' "
        "GROUP BY 1, 2",
        span,
    ):
        sessions[(bucket, agent_label(agent_id))] += int(count)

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
    issues = _issues(connection)
    lane_of = {number: lane for number, (lane, _, _) in issues.items()}
    latest_pull: dict[int, PullLink] = {}
    for number, issue, merged, closed in connection.execute(
        "SELECT number, issue, merged_at, closed_at FROM dashboard.github_pull "
        "ORDER BY number"
    ):
        latest_pull[issue] = PullLink(
            number, "merged" if merged else "closed" if closed else "open"
        )

    lane_sessions: dict[str, int] = defaultdict(int)
    lane_cents: dict[str, Decimal] = defaultdict(lambda: ZERO)
    lane_last: dict[str, date] = {}
    for created, metadata, cents in connection.execute(
        "SELECT created_at, metadata, list_cost_cents FROM dashboard.session "
        "WHERE created_at >= %s AND created_at < %s",
        span,
    ):
        lane = session_lane(metadata, lane_of)
        lane_sessions[lane] += 1
        lane_cents[lane] += cents or ZERO
        lane_last[lane] = max(
            created.astimezone(UTC).date(), lane_last.get(lane, first)
        )

    lane_pulls: dict[str, int] = defaultdict(int)
    lane_merged: dict[str, int] = defaultdict(int)
    merged_by_factory = 0
    waits: list[Decimal] = []
    for issue, created, merged, by_bot in connection.execute(
        "SELECT issue, created_at, merged_at, merged_by_bot FROM dashboard.github_pull "
        "WHERE (created_at >= %s AND created_at < %s) "
        "OR (merged_at >= %s AND merged_at < %s)",
        (*span, *span),
    ):
        lane = lane_of.get(issue, "issue")
        if start <= created < end:
            lane_pulls[lane] += 1
            if issue in issues:
                waits.append(Decimal((created - issues[issue][2]).total_seconds()))
        if merged and start <= merged < end:
            lane_merged[lane] += 1
            merged_by_factory += bool(by_bot)
    lanes = [
        LaneSummary(
            key,
            lane,
            lane_sessions[key],
            lane_cents[key],
            lane_last.get(key),
            lane_pulls[key],
            lane_merged[key],
        )
        for key, lane in LANES.items()
        if key != "other" or lane_sessions[key] or lane_pulls[key]
    ]
    results = Results(
        sum(lane_pulls.values()),
        sum(lane_merged.values()),
        merged_by_factory,
        sum(1 for _, bot, created in issues.values() if bot and start <= created < end),
        float(percentile(waits, Decimal("0.5"))) if waits else None,
    )

    activity = [
        Activity(
            created.astimezone(UTC).date(),
            name,
            title,
            repo if REPOSITORY.fullmatch(repo) else "",
            numbers,
            outcome,
            cents,
            seconds,
            next(
                (latest_pull[int(n)] for n in numbers if int(n) in latest_pull),
                None,
            )
            if repo == GITHUB_REPOSITORY
            else None,
        )
        for created, name, title, repo, metadata, outcome, cents, seconds in connection.execute(
            f"SELECT s.created_at, coalesce(a.name, s.agent_id), s.title, "
            f"coalesce(s.metadata ->> 'repo', ''), s.metadata, {OUTCOME}, "
            "s.list_cost_cents, s.active_seconds "
            "FROM dashboard.session s LEFT JOIN dashboard.agent a USING (agent_id) "
            "WHERE s.created_at >= %s AND s.created_at < %s "
            "ORDER BY s.created_at DESC, s.session_id LIMIT %s",
            (*span, ACTIVITY),
        )
        for numbers in [session_issues(metadata)]
    ]

    refreshed = connection.execute(
        "SELECT least(usage_refreshed_at, cost_refreshed_at) FROM dashboard.ingest_run "
        "ORDER BY run_id DESC LIMIT 1"
    ).fetchone()
    github_refreshed = connection.execute(
        "SELECT max(github_refreshed_at) FROM dashboard.ingest_run"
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
        lanes=lanes,
        results=results,
        github_refreshed_at=github_refreshed[0] if github_refreshed else None,
    )


def _issues(connection: psycopg.Connection) -> dict[int, tuple[str, bool, datetime]]:
    return {
        number: (issue_lane(title, bot), bot, created)
        for number, title, bot, created in connection.execute(
            "SELECT number, title, bot, created_at FROM dashboard.github_issue"
        )
    }


@dataclass(frozen=True)
class DayRuns:
    count: int
    failed: int
    manual: int
    url: str


@dataclass(frozen=True)
class MonthRow:
    key: str
    lane: Lane
    unit: str
    days: dict[date, DayRuns]

    @property
    def total(self) -> int:
        return sum(day.count for day in self.days.values())


@dataclass(frozen=True)
class Month:
    first: date
    days: list[date]
    rows: list[MonthRow]
    refreshed_at: datetime | None


@dataclass(frozen=True)
class LogEntry:
    at: datetime
    lane: str
    text: str
    outcome: str
    cents: Decimal | None
    run: str
    pull: str
    issues: list[str]


@dataclass(frozen=True)
class DocumentLog:
    entries: list[LogEntry]
    refreshed_at: datetime | None


DOCUMENT_ROLES = ("corpus-research", "corpus-remediate", "corpus-quarantine")


def _number(metadata: dict[str, str], key: str) -> str:
    value = metadata.get(key, "")
    return value if value.isdigit() else ""


def document_log(connection: psycopg.Connection) -> DocumentLog:
    entries = [
        LogEntry(
            created.astimezone(UTC),
            session_lane(metadata, {}),
            metadata.get("log", ""),
            outcome,
            cents,
            _number(metadata, "run"),
            _number(metadata, "pull"),
            [
                number
                for key in ("issue", "issues")
                for number in session_issues({key: metadata.get(key, "")})
            ],
        )
        for created, metadata, outcome, cents in connection.execute(
            "SELECT created_at, metadata, outcome, list_cost_cents "
            "FROM dashboard.session WHERE metadata ->> 'role' = ANY(%s) "
            "AND metadata ->> 'repo' = %s ORDER BY created_at DESC, session_id",
            (list(DOCUMENT_ROLES), GITHUB_REPOSITORY),
        )
    ]
    refreshed = connection.execute(
        "SELECT max(finished_at) FROM dashboard.ingest_run"
    ).fetchone()
    return DocumentLog(entries, refreshed[0] if refreshed else None)


def next_month(first: date) -> date:
    return (first + timedelta(days=32)).replace(day=1)


def month(connection: psycopg.Connection, first: date) -> Month:
    end = next_month(first)
    span = (
        datetime.combine(first, time(), tzinfo=UTC),
        datetime.combine(end, time(), tzinfo=UTC),
    )
    workflows = {
        lane.source.rsplit("/", 1)[1]: key
        for key, lane in LANES.items()
        if lane.unit == "runs"
    }
    runs: dict[str, dict[date, list[tuple[str, str | None, str]]]] = defaultdict(
        lambda: defaultdict(list)
    )
    for workflow, created, event, conclusion, url in connection.execute(
        "SELECT workflow, created_at, event, conclusion, url FROM dashboard.workflow_run "
        "WHERE created_at >= %s AND created_at < %s ORDER BY created_at",
        span,
    ):
        if workflow in workflows:
            runs[workflows[workflow]][created.astimezone(UTC).date()].append(
                (event, conclusion, url)
            )
    lane_of = {number: lane for number, (lane, _, _) in _issues(connection).items()}
    sessions: dict[str, dict[date, int]] = defaultdict(lambda: defaultdict(int))
    for created, metadata in connection.execute(
        "SELECT created_at, metadata FROM dashboard.session "
        "WHERE created_at >= %s AND created_at < %s",
        span,
    ):
        sessions[session_lane(metadata, lane_of)][created.astimezone(UTC).date()] += 1
    rows = [
        MonthRow(
            key,
            lane,
            "runs",
            {
                day: DayRuns(
                    len(found),
                    sum(
                        conclusion not in (None, "success")
                        for _, conclusion, _ in found
                    ),
                    sum(event == "workflow_dispatch" for event, _, _ in found),
                    found[0][2],
                )
                for day, found in runs[key].items()
            },
        )
        if lane.unit == "runs"
        else MonthRow(
            key,
            lane,
            "sessions",
            {day: DayRuns(count, 0, 0, "") for day, count in sessions[key].items()},
        )
        for key, lane in LANES.items()
        if key != "other"
    ]
    refreshed = connection.execute(
        "SELECT max(github_refreshed_at) FROM dashboard.ingest_run"
    ).fetchone()
    return Month(
        first,
        [first + timedelta(days=n) for n in range((end - first).days)],
        rows,
        refreshed[0] if refreshed else None,
    )


@dataclass(frozen=True)
class LanePage:
    key: str
    lane: Lane
    this_month: MonthRow
    summary: LaneSummary
    last_run: date | None


def lane_page(connection: psycopg.Connection, key: str, now: datetime) -> LanePage:
    today = now.astimezone(UTC).date()
    lane = LANES[key]
    row = next(r for r in month(connection, today.replace(day=1)).rows if r.key == key)
    summary = next(
        item for item in build(connection, "30d", now).lanes if item.key == key
    )
    last = summary.last_active
    if lane.unit == "runs":
        found = connection.execute(
            "SELECT max(created_at) FROM dashboard.workflow_run WHERE workflow = %s",
            (lane.source.rsplit("/", 1)[1],),
        ).fetchone()
        last = found[0].astimezone(UTC).date() if found and found[0] else None
    return LanePage(key, lane, row, summary, last)
