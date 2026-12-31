import urllib.error
from collections import defaultdict
from collections.abc import Sequence
from copy import deepcopy
from datetime import datetime, timedelta
from email.message import Message
from typing import Any
from urllib.parse import parse_qs, urlsplit

from dashboard.analytics import AnalyticsError, CursorExpired


def _shift(row: dict[str, Any], days: int) -> dict[str, Any]:
    copy = deepcopy(row)
    for key in ("starting_at", "ending_at"):
        moved = datetime.fromisoformat(copy[key]) + timedelta(days=days)
        copy[key] = moved.strftime("%Y-%m-%dT%H:%M:%SZ")
    return copy


ISSUE_PAGING_LIMIT = 1000


class FakeAnalytics:
    def __init__(
        self,
        usage: Sequence[dict[str, Any]],
        cost: Sequence[dict[str, Any]],
        *,
        usage_refreshed_at: str = "2026-01-01T00:00:00Z",
        cost_refreshed_at: str = "2026-01-01T00:00:00Z",
        page_size: int = 1000,
        shift_days: int = 0,
        expire_cursor_once: bool = False,
    ) -> None:
        self._rows = {
            "usage": [_shift(row, shift_days) for row in usage],
            "cost": [_shift(row, shift_days) for row in cost],
        }
        self._refreshed = {"usage": usage_refreshed_at, "cost": cost_refreshed_at}
        self._page_size = page_size
        self._expire_cursor = expire_cursor_once
        self.cursor_expirations = 0
        self.requests: list[tuple[str, dict[str, list[str]]]] = []

    def get(self, path: str, params: Sequence[tuple[str, str]]) -> dict[str, Any]:
        query: dict[str, list[str]] = defaultdict(list)
        for key, value in params:
            query[key].append(value)
        self.requests.append((path, dict(query)))
        kind = path.rsplit("/", 1)[-1]
        if kind not in self._rows:
            raise AnalyticsError(f"fake has no endpoint {path}")
        start = datetime.fromisoformat(query["starting_at"][0])
        end = datetime.fromisoformat(query["ending_at"][0])
        matching = [
            row
            for row in self._rows[kind]
            if start <= datetime.fromisoformat(row["starting_at"]) < end
        ]
        offset = 0
        if query.get("page"):
            if self._expire_cursor:
                self._expire_cursor = False
                self.cursor_expirations += 1
                raise CursorExpired(path)
            offset = int(query["page"][0].removeprefix("offset-"))
        size = min(
            int(query["limit"][0]) if query.get("limit") else self._page_size,
            self._page_size,
        )
        more = offset + size < len(matching)
        return {
            "data": matching[offset : offset + size],
            "data_refreshed_at": self._refreshed[kind],
            "has_more": more,
            "next_page": f"offset-{offset + size}" if more else None,
        }


class FakeManagedAgents:
    def __init__(
        self,
        agents: Sequence[dict[str, Any]],
        sessions: Sequence[dict[str, Any]],
        *,
        page_size: int = 100,
        shift_days: int = 0,
    ) -> None:
        self._agents = [deepcopy(agent) for agent in agents]
        self._sessions: list[dict[str, Any]] = []
        for session in sessions:
            moved = deepcopy(session)
            created = datetime.fromisoformat(moved["created_at"]) + timedelta(
                days=shift_days
            )
            moved["created_at"] = created.strftime("%Y-%m-%dT%H:%M:%SZ")
            self._sessions.append(moved)
        self._page_size = page_size
        self.requests: list[tuple[str, dict[str, list[str]]]] = []

    def get(self, path: str, params: Sequence[tuple[str, str]]) -> dict[str, Any]:
        query: dict[str, list[str]] = defaultdict(list)
        for key, value in params:
            query[key].append(value)
        self.requests.append((path, dict(query)))
        assert query["include_archived"] == ["true"]
        if path == "/v1/agents":
            rows = self._agents
        elif path == "/v1/sessions":
            assert query["order"] == ["desc"]
            since = datetime.fromisoformat(query["created_at_gte"][0])
            rows = sorted(
                (
                    session
                    for session in self._sessions
                    if datetime.fromisoformat(session["created_at"]) >= since
                ),
                key=lambda session: session["created_at"],
                reverse=True,
            )
        else:
            raise AnalyticsError(f"fake has no endpoint {path}")
        offset = int(query["page"][0]) if query.get("page") else 0
        size = min(int(query["limit"][0]), self._page_size)
        more = offset + size < len(rows)
        return {
            "data": rows[offset : offset + size],
            "next_page": str(offset + size) if more else None,
        }


GITHUB_TIMES = ("created_at", "updated_at", "closed_at", "merged_at")


def _shift_times(row: dict[str, Any], days: int) -> dict[str, Any]:
    copy = deepcopy(row)
    for key in GITHUB_TIMES:
        if copy.get(key):
            moved = datetime.fromisoformat(copy[key]) + timedelta(days=days)
            copy[key] = moved.strftime("%Y-%m-%dT%H:%M:%SZ")
    return copy


class FakeGitHub:
    def __init__(
        self,
        repo: str,
        issues: Sequence[dict[str, Any]],
        pulls: Sequence[dict[str, Any]],
        runs: Sequence[dict[str, Any]] = (),
        *,
        shift_days: int = 0,
        unreachable: bool = False,
    ) -> None:
        self._repo = repo
        self._issues = [_shift_times(row, shift_days) for row in issues]
        self._pulls = [_shift_times(row, shift_days) for row in pulls]
        self._runs = [_shift_times(row, shift_days) for row in runs]
        self._unreachable = unreachable
        self.requests: list[str] = []

    def __call__(self, method: str, path: str, body: object) -> object:
        assert method == "GET" and body is None
        self.requests.append(path)
        if self._unreachable:
            raise urllib.error.URLError("rate limit exceeded")
        parts = urlsplit(path)
        query = {key: values[0] for key, values in parse_qs(parts.query).items()}
        base = f"/repos/{self._repo}"
        if parts.path == f"{base}/issues":
            if int(query["page"]) * int(query["per_page"]) > ISSUE_PAGING_LIMIT:
                raise urllib.error.HTTPError(
                    path, 422, "Unprocessable Entity", Message(), None
                )
            since = datetime.fromisoformat(query["since"])
            rows = sorted(
                (
                    row
                    for row in self._issues
                    if datetime.fromisoformat(row["updated_at"]) >= since
                ),
                key=lambda row: row[f"{query.get('sort', 'created')}_at"],
                reverse=query.get("direction", "desc") == "desc",
            )
        elif parts.path == f"{base}/pulls":
            assert (query["sort"], query["direction"]) == ("updated", "desc")
            rows = [
                {key: value for key, value in row.items() if key != "merged_by"}
                for row in sorted(
                    self._pulls, key=lambda row: row["updated_at"], reverse=True
                )
            ]
        elif parts.path.startswith(f"{base}/actions/workflows/"):
            workflow = parts.path.split("/")[-2]
            since = datetime.fromisoformat(query["created"].removeprefix(">="))
            matching = [
                row
                for row in self._runs
                if row["path"].endswith(f"/{workflow}")
                and datetime.fromisoformat(row["created_at"]).date() >= since.date()
            ]
            size = int(query["per_page"])
            offset = (int(query["page"]) - 1) * size
            return {
                "total_count": len(matching),
                "workflow_runs": matching[offset : offset + size],
            }
        elif parts.path.startswith(f"{base}/pulls/"):
            number = int(parts.path.rsplit("/", 1)[1])
            return next(row for row in self._pulls if row["number"] == number)
        else:
            raise AssertionError(f"fake GitHub has no endpoint {path}")
        size = int(query["per_page"])
        offset = (int(query["page"]) - 1) * size
        return rows[offset : offset + size]
