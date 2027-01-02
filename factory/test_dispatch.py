import base64
import json
import os
import re
import subprocess
from collections.abc import Callable
from datetime import UTC, datetime, timedelta
from pathlib import Path
from types import SimpleNamespace as ns
from typing import Any, cast

import jwt
import pytest
import yaml
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric import rsa

from factory import dispatch
from factory.dispatch import MCP_URL, InstallationTokens, Sdk

REPO = "rhprasad0/nova-toll-budget-agent"
OWNER = "rhprasad0"
BOT = "tollchat-factory[bot]"
LOCK = {
    "resources": {
        dispatch.AGENTS["worker"]: {"id": "agent_1"},
        dispatch.AGENTS["reviewer"]: {"id": "agent_review"},
        dispatch.AGENTS["read"]: {"id": "env_read"},
        dispatch.AGENTS["write"]: {"id": "env_write"},
        dispatch.AGENTS["vault"]: {"id": "vlt_1"},
    },
}
HEAD = "a" * 40
PR_BODY = "Closes #799\n\nVerified: pytest"


@pytest.fixture(autouse=True)
def workspace(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("ANTHROPIC_WORKSPACE_ID", "wrkspc_1")


def issue(author: str = OWNER, state: str = "OPEN") -> dict[str, Any]:
    return {
        "number": 799,
        "title": "Loader drops rows",
        "body": "Rows go missing.",
        "state": state,
        "author": {"login": author},
        "closedByPullRequestsReferences": [],
    }


def check(name: str, bucket: str) -> dict[str, str]:
    return {
        "name": name,
        "bucket": bucket,
        "link": f"https://github.com/{REPO}/actions/runs/7/job/8",
    }


PASSING = [check("v2-loader", "pass"), check("factory-guard", "pass")]


def failing(*names: str) -> list[dict[str, str]]:
    passing = [c for c in PASSING if c["name"] not in names]
    return [check(name, "fail") for name in names] + passing


def passing(seen: tuple[Any, Any]) -> tuple[Any, Any, bool]:
    return (*seen, True)


def phase(
    idle_id: str | None, stop: str = "end_turn", status: str = "idle"
) -> tuple[Any, Any]:
    session = ns(status=status, usage=ns(list_cost=ns(amount="412", currency="USD")))
    idle = None if idle_id is None else ns(id=idle_id, stop_reason=ns(type=stop))
    return session, idle


def reviewed(stop: str = "end_turn") -> tuple[Any, Any]:
    session, idle = phase("ridle_1", stop=stop)
    session.usage = ns(list_cost=ns(amount="100", currency="USD"))
    return session, idle


def agent_message(text: str, **extra: str) -> ns:
    return ns(type="agent.message", content=[ns(type="text", text=text)], **extra)


class FakeClient:
    def __init__(
        self,
        phases: list[Any] | None = None,
        on_send: Callable[[], object] | None = None,
        review: list[Any] | None = None,
        verdict: str | list[str] = "APPROVE",
        rubric: str | None = "satisfied",
        explanation: str | None = "Criterion 3 failed.",
        after_grading: str | None = None,
        silent: bool = False,
        verifying: bool = False,
    ) -> None:
        self.after_grading = after_grading
        self.silent = silent
        self.verifying = verifying
        self.polls = 0
        self.phases = {"sesn_1": list(phases or [])}
        self.review = review or [reviewed()]
        self.verdicts = [verdict] if isinstance(verdict, str) else list(verdict)
        self.on_send = on_send
        self.messages = {"sesn_1": PR_BODY}
        self.rubric = rubric
        self.explanation = explanation
        self.created: list[dict[str, Any]] = []
        self.sent: list[tuple[str, str]] = []
        self.interrupted: list[str] = []
        self.current: dict[str, Any] = {}
        self.deleted_credentials: list[str] = []
        self.credentials: list[Any] = []
        self.created_values: dict[str, str] = {}
        self.credential_updates: list[tuple[str, dict[str, Any]]] = []
        self.updated: list[tuple[str, dict[str, str]]] = []
        self.archived: list[str] = []
        self.beta = ns(
            sessions=ns(
                create=self.create,
                retrieve=self.retrieve,
                update=self.update,
                archive=self.archived.append,
                events=ns(list=self.events, send=self.send),
                threads=ns(list=self.threads),
            ),
            vaults=ns(
                credentials=ns(
                    list=self.list_credentials,
                    create=self.create_credential,
                    update=self.update_credential,
                    delete=self.delete_credential,
                )
            ),
        )

    def create(self, **kwargs: Sdk) -> Sdk:
        self.created.append(kwargs)
        if kwargs["agent"] not in ("agent_review", "toll_ratereview"):
            return ns(id="sesn_1")
        session_id = f"sesn_review_{len(self.created)}"
        self.phases[session_id] = list(self.review)
        self.messages[session_id] = self.verdicts.pop(0)
        return ns(id=session_id)

    def update(self, session_id: str, *, metadata: dict[str, str]) -> None:
        if session_id in self.archived:
            import anthropic

            response = ns(request=ns(), status_code=400, headers={})
            raise anthropic.BadRequestError(
                "archived", response=cast(Any, response), body=None
            )
        self.updated.append((session_id, metadata))

    def retrieve(self, session_id: str) -> Sdk:
        phases = self.phases[session_id]
        self.current[session_id] = phases[0]
        if len(phases[0]) == 3 and len(phases) > 1:
            phases.pop(0)
        return self.current[session_id][0]

    def events(self, session_id: str, **kwargs: Sdk) -> list[Any]:
        if "types" not in kwargs:
            assert kwargs["order"] == "desc" and kwargs["limit"] == 1
            self.polls += 1
            return [ns(id="evt_last" if self.silent else f"evt_{self.polls}")]
        if "agent.message" in kwargs["types"]:
            assert kwargs["order"] == "desc"
            return self.message_events(session_id)[::-1][: kwargs["limit"]]
        if kwargs["types"] == ["span.outcome_evaluation_end"]:
            assert session_id == "sesn_1" and kwargs["order"] == "desc"
            if self.rubric is None:
                return []
            return [ns(result=self.rubric, explanation=self.explanation)]
        assert kwargs["types"] == ["session.status_idle"]
        idle = self.current[session_id][1]
        return [] if idle is None else [idle]

    def threads(self, session_id: str) -> list[Any]:
        primary = ns(id="sthr_primary", parent_thread_id=None, status="running")
        if not self.verifying:
            return [primary]
        verifier = ns(id="sthr_verifier", parent_thread_id="sthr_primary",
                      status="running", updated_at=f"t{self.polls}", usage=None)  # fmt: skip
        return [primary, verifier]

    def message_events(self, session_id: str) -> list[Any]:
        timeline = [
            agent_message("An earlier message."),
            agent_message(self.messages[session_id]),
        ]
        if session_id == "sesn_1" and self.after_grading is not None:
            timeline += [
                ns(type="span.outcome_evaluation_start"),
                agent_message("Grader thinking.", session_thread_id="sthr_grader"),
                agent_message(self.after_grading),
            ]
        return timeline

    def send(self, session_id: str, events: list[dict[str, Any]]) -> None:
        if events[0]["type"] == "user.interrupt":
            self.interrupted.append(session_id)
            return
        self.sent.append((session_id, events[0]["content"][0]["text"]))
        self.phases[session_id].pop(0)
        if self.on_send:
            self.on_send()

    def list_credentials(self, vault_id: str) -> list[Any]:
        return self.credentials

    def create_credential_value(self, auth: dict[str, Any]) -> str:
        return auth.get("token") or auth["secret_value"]

    def create_credential(
        self, vault_id: str, *, display_name: str, auth: dict[str, Any]
    ) -> None:
        name = auth.get("mcp_server_url") or auth.get("secret_name")
        self.created_values[str(name)] = self.create_credential_value(auth)
        self.credentials.append(
            ns(
                id=f"cred_{name}",
                auth=ns(
                    type=auth["type"],
                    mcp_server_url=auth.get("mcp_server_url", ""),
                    secret_name=auth.get("secret_name", ""),
                ),
            )
        )

    def update_credential(
        self, credential_id: str, *, vault_id: str, auth: dict[str, Any]
    ) -> None:
        self.credential_updates.append((credential_id, auth))

    def delete_credential(self, credential_id: str, *, vault_id: str) -> None:
        self.deleted_credentials.append(credential_id)


SCC_OLD = "https://www.scc.virginia.gov/old.pdf"
SCC_NEW = "https://www.scc.virginia.gov/new.pdf"
VDOT_FAQ = "https://www.vdot.virginia.gov/faq"


def sources_file(entries: dict[str, dict[str, list[str]]]) -> str:
    lines = (f"  {json.dumps(u)}: {json.dumps(entries[u])}" for u in sorted(entries))
    return "{\n" + ",\n".join(lines) + "\n}\n"


def changes_report(changes: object, lead: str = "Searched.") -> str:
    return f"{lead}\n\n```json\n{json.dumps(changes, indent=2)}\n```"


class FakeGitHub:
    def __init__(
        self,
        issue_data: dict[str, Any] | None = None,
        pr: dict[str, Any] | None = None,
        checks: list[list[dict[str, str]]] | None = None,
        open_prs: list[str] | None = None,
        branch: str | None = None,
    ) -> None:
        self.issue_data = issue_data or issue()
        self.pr = pr
        self.checks = list(checks or [PASSING])
        self.open_prs = open_prs or []
        self.branch = branch
        self.posted: list[tuple[int, str, str | None]] = []
        self.deleted: list[int] = []
        self.unlabeled: list[tuple[int, str]] = []
        self.ready: list[int] = []
        self.opened: list[tuple[str, str]] = []
        self.polls = 0
        self.authored: list[list[dict[str, Any]]] = [[]]
        self.authors: list[str] = []
        self.titled: dict[str, list[int]] = {}
        self.labeled: list[tuple[int, str, str]] = []
        self.open_issues: list[dict[str, Any]] = []
        self.created: list[tuple[str, str, str]] = []
        self.merged: list[tuple[int, str, str]] = []
        self.merge_error: str | None = None
        self.closed: list[tuple[int, str]] = []
        self.sources = sources_file({SCC_OLD: {}, VDOT_FAQ: {}})
        self.proposed: list[tuple[str, str, str, str]] = []
        self.body: str | None = None
        self.edited: list[tuple[int, str]] = []

    def issue(self, number: int) -> dict[str, Any]:
        return self.issue_data

    def open_pull_requests(self, issue_data: dict[str, Any]) -> list[str]:
        return self.open_prs

    def branch_head(self, branch: str) -> str | None:
        assert branch == "factory/issue-799"
        return self.branch

    def factory_pull_request(self, number: int) -> dict[str, Any] | None:
        return self.pr

    def open_draft_pr(
        self, number: int, title: str, body: str, token: str
    ) -> dict[str, Any]:
        assert number == 799 and token == "ghs_app"
        self.opened.append((title, body))
        self.pr = self.pr or pr()
        return self.pr

    def pr_body(self, pr: int) -> str:
        return self.opened[-1][1] if self.body is None else self.body

    def edit_pr_body(self, pr: int, body: str, token: str) -> None:
        assert token == "ghs_app"
        self.edited.append((pr, body))
        self.body = body

    def required_checks(self, pr: int) -> list[dict[str, str]]:
        self.polls += 1
        return self.checks.pop(0) if len(self.checks) > 1 else self.checks[0]

    def required_contexts(self) -> set[str]:
        return {"v2-loader", "factory-guard"}

    def failed_job_logs(self, checks: list[dict[str, str]]) -> list[tuple[str, str]]:
        return [
            (c["name"], f"{c['name']} log tail")
            for c in checks
            if c["bucket"] == "fail"
        ]

    def issues_titled(self, author: str, title: str) -> list[int]:
        assert author == "app/tollchat-factory"
        return self.titled.get(title, [])

    def comment(self, number: int, body: str, token: str | None) -> int:
        self.posted.append((number, body, token))
        return 100 + len(self.posted)

    def delete_comment(self, comment_id: int, token: str | None) -> None:
        self.deleted.append(comment_id)

    def remove_label(self, number: int, label: str, token: str | None) -> None:
        self.unlabeled.append((number, label))

    def mark_ready(self, pr: int, token: str) -> None:
        self.ready.append(pr)

    def noreply_email(self, login: str) -> str:
        return f"1+{login}@users.noreply.github.com"

    def issues_by(self, author: str) -> list[dict[str, Any]]:
        self.authors.append(author)
        return self.authored.pop(0) if len(self.authored) > 1 else self.authored[0]

    def add_label(self, number: int, label: str, token: str) -> None:
        self.labeled.append((number, label, token))

    def open_issues_by(self, author: str) -> list[dict[str, Any]]:
        self.authors.append(author)
        return self.open_issues

    def create_issue(self, title: str, body: str, token: str) -> int:
        self.created.append((title, body, token))
        return 900

    def merge(self, pr: int, head: str, token: str) -> None:
        if self.merge_error:
            raise subprocess.CalledProcessError(1, "gh", stderr=self.merge_error)
        self.merged.append((pr, head, token))

    def close_issue(self, number: int, comment: str, token: str) -> None:
        self.closed.append((number, comment))

    def propose_file(
        self,
        branch: str,
        path: str,
        edit: Callable[[str], str],
        title: str,
        body: str,
        token: str,
    ) -> dict[str, Any]:
        assert path == dispatch.SOURCES and token == "ghs_app"
        self.proposed.append((branch, edit(self.sources), title, body))
        return pr()


class FakeTokens:
    api_errors: tuple[type[Exception], ...] = ()

    def refresh(self) -> str:
        return "ghs_app"


class FakeClock:
    def __init__(self) -> None:
        self.now = 0.0

    def monotonic(self) -> float:
        return self.now

    def sleep(self, seconds: float) -> None:
        self.now += seconds


def pr(head: str = HEAD) -> dict[str, Any]:
    return {
        "number": 801,
        "url": f"https://github.com/{REPO}/pull/801",
        "headRefOid": head,
        "isDraft": True,
    }


def built(
    pr: dict[str, Any] | None = None,
    checks: list[list[dict[str, str]]] | None = None,
) -> FakeGitHub:
    return FakeGitHub(pr=pr, checks=checks, branch=HEAD)


def start(
    github: FakeGitHub,
    client: FakeClient,
    requester: str = OWNER,
    alarm_app: str | None = None,
) -> str | None:
    return dispatch.run_start(
        client=client,
        github=github,
        tokens=FakeTokens(),
        lock=LOCK,
        repo=REPO,
        issue_number=799,
        requester=requester,
        factory_login=BOT,
        budget_cents=1000,
        alarm_app=alarm_app,
    )


def watch(
    client: FakeClient,
    github: FakeGitHub,
    minutes: int = 270,
    status_comment_id: int | None = 55,
) -> str:
    dispatch.run_watch(
        client=client,
        github=github,
        tokens=FakeTokens(),
        lock=LOCK,
        repo=REPO,
        session_id="sesn_1",
        issue=799,
        status_comment_id=status_comment_id,
        minutes=minutes,
        review_budget_cents=300,
        clock=FakeClock(),  # type: ignore[arg-type]
        factory_login=BOT,
    )
    assert github.deleted == ([] if status_comment_id is None else [55])
    assert github.unlabeled == [(799, "factory")]
    (number, report, token) = github.posted[-1]
    assert number == 799 and token == "ghs_app"
    return report


@pytest.mark.parametrize(
    ("requester", "github", "reason"),
    [
        (BOT, FakeGitHub(), "only `rhprasad0` can start the factory"),
        ("someone", FakeGitHub(), "only `rhprasad0` can start the factory"),
        (
            OWNER,
            FakeGitHub(issue("someone")),
            "takes only issues `rhprasad0` or its own apps wrote",
        ),
        (OWNER, FakeGitHub(issue(state="CLOSED")), "the issue is closed"),
        (
            OWNER,
            FakeGitHub(open_prs=["https://x/pull/3"]),
            "already addresses it: https://x/pull/3",
        ),
        (OWNER, FakeGitHub(branch=HEAD), "branch `factory/issue-799` already exists"),
    ],
)
def test_start_refuses_and_unlabels_without_a_session(
    requester: str, github: FakeGitHub, reason: str
) -> None:
    client = FakeClient()
    assert start(github, client, requester) is None
    assert client.created == []
    (_, body, token) = github.posted[0]
    assert body.startswith("The factory skipped this issue: ") and reason in body
    assert token == "ghs_app"
    assert github.unlabeled == [(799, "factory")]


@pytest.mark.parametrize(
    ("requester", "author", "started"),
    [
        ("tollchat-alarms[bot]", "app/tollchat-alarms", True),
        (OWNER, "app/tollchat-alarms", True),
        ("tollchat-alarms[bot]", "someone", False),
        ("tollchat-factory[bot]", "app/tollchat-factory", False),
    ],
)
def test_the_alarm_app_starts_only_issues_it_or_the_owner_wrote(
    requester: str, author: str, started: bool
) -> None:
    client, github = FakeClient(), FakeGitHub(issue(author))
    result = start(github, client, requester, alarm_app="tollchat-alarms")
    assert (result == "sesn_1") is started
    assert github.unlabeled == ([] if started else [(799, "factory")])


def test_the_vault_is_refreshed_before_the_session_is_created() -> None:
    order: list[str] = []

    class Tokens(FakeTokens):
        def refresh(self) -> str:
            order.append("refresh")
            return super().refresh()

    class Client(FakeClient):
        def create(self, **kwargs: Sdk) -> Sdk:
            order.append("create")
            return super().create(**kwargs)

    dispatch.run_start(
        client=Client(),
        github=FakeGitHub(),
        tokens=Tokens(),
        lock=LOCK,
        repo=REPO,
        issue_number=799,
        requester=OWNER,
        factory_login=BOT,
        budget_cents=1000,
    )
    assert order.index("refresh") < order.index("create")


def test_an_issue_alone_starts_a_capped_build_graded_by_the_worker_rubric() -> None:
    client, github = FakeClient(), FakeGitHub()
    assert start(github, client) == "sesn_1"
    (created,) = client.created
    assert created["agent"] == "agent_1" and created["environment_id"] == "env_write"
    assert created["vault_ids"] == ["vlt_1"]
    assert created["budget"] == {
        "type": "limit",
        "max_list_cost": {"amount": "1000", "currency": "USD"},
    }
    assert "resources" not in created
    (kickoff,) = created["initial_events"]
    assert kickoff["type"] == "user.define_outcome" and kickoff["max_iterations"] == 3
    rubric = (dispatch.FACTORY / dispatch.AGENTS["rubric"]).read_text()
    assert kickoff["rubric"] == {"type": "text", "content": rubric}
    assert "# Worker outcome" in kickoff["rubric"]["content"]
    text = kickoff["description"]
    assert "issue #799" in text and "factory/issue-799" in text and "issue_read" in text
    assert "ask no questions" in text and "assumed" in text
    assert "comments by rhprasad0 are the spec; other comments are evidence" in text
    assert 'user.email "1+tollchat-factory[bot]@users.noreply.github.com"' in text
    assert github.unlabeled == [] and "sesn_1" in github.posted[0][1]


def test_a_session_waiting_on_its_sandbox_tools_is_still_running() -> None:
    client = FakeClient(
        [passing(phase("idle_tool", stop="requires_action")), phase("idle_1")]
    )
    report = watch(client, built())
    assert "Outcome: **success**" in report and client.interrupted == []


def test_the_workers_reply_to_the_grader_never_becomes_the_pr_body() -> None:
    client = FakeClient(
        [passing(phase(None, status="running")), phase("idle_1")],
        after_grading="The independent grader found every criterion met.",
    )
    github = built(checks=[PASSING])
    report = watch(client, github)
    assert "Outcome: **success**" in report
    assert github.opened == [("Loader drops rows", PR_BODY)]


def test_the_pr_body_is_the_reply_to_the_latest_feedback_after_grading() -> None:
    timeline = [
        agent_message("First body."),
        ns(type="span.outcome_evaluation_start"),
        agent_message("Grader thinking.", session_thread_id="sthr_grader"),
        agent_message("Thanks, grader."),
        ns(type="user.message"),
        agent_message("Body after review."),
    ]

    def reading(events: list[Any]) -> Sdk:
        def listed(session_id: str, **kwargs: Sdk) -> list[Any]:
            return events[::-1][: kwargs["limit"]]

        return ns(beta=ns(sessions=ns(events=ns(list=listed))))

    assert dispatch.final_message(reading(timeline), "sesn_1") == "Body after review."
    assert dispatch.final_message(reading(timeline[:4]), "sesn_1") == "First body."


def test_an_approved_build_opens_the_pr_and_marks_it_ready_after_ci() -> None:
    client = FakeClient(
        [
            passing(phase(None, status="running")),
            phase("idle_1"),
        ]
    )
    github = built(checks=[[check("v2-loader", "pending")], PASSING])
    report = watch(client, github)
    assert "Outcome: **success**" in report and "ready for review" in report
    assert "rubric: `satisfied`" in report and "Grader's explanation" not in report
    assert "cost: $5.12" in report and "reviews: 1 of 3 ·" in report
    assert "1. session [`sesn_review_1`]" in report and "verdict: `approve`" in report
    assert github.opened == [("Loader drops rows", PR_BODY)]
    assert github.ready == [801] and client.sent == []
    (reviewer,) = client.created
    assert reviewer["environment_id"] == "env_read" and "resources" not in reviewer
    assert reviewer["budget"]["max_list_cost"]["amount"] == "300"
    text = reviewer["initial_events"][0]["content"][0]["text"]
    assert "issue #799" in text
    assert "comments by rhprasad0 are the spec; other comments are evidence" in text
    assert "git fetch origin factory/issue-799" in text and text.endswith(PR_BODY)


def reworked(github: FakeGitHub, client: FakeClient) -> Callable[[], object]:
    heads = iter(["b" * 40, "c" * 40])

    def push() -> None:
        github.branch = next(heads)
        client.messages["sesn_1"] = f"{PR_BODY}\n\nReview: fixed at {github.branch}"

    return push


def test_review_findings_go_back_until_the_third_reviewer_approves() -> None:
    github = built()
    findings = [
        "CHANGES REQUESTED\n1. The test mocks the database.",
        "CHANGES REQUESTED\n1. A comment.",
    ]
    client = FakeClient(
        [phase("idle_1"), phase("idle_2"), phase("idle_3")],
        verdict=[*findings, "APPROVE"],
    )
    client.on_send = reworked(github, client)
    report = watch(client, github)
    assert "Outcome: **success**" in report and "reviews: 3 of 3 ·" in report
    assert "2. session [`sesn_review_2`]" in report
    assert "3. session [`sesn_review_3`]" in report and "verdict: `approve`" in report
    assert [message for _, message in client.sent] == [
        dispatch.review_findings(finding, "factory/issue-799") for finding in findings
    ]
    assert "No second review" not in client.sent[0][1]
    requests = [c["initial_events"][0]["content"][0]["text"] for c in client.created]
    assert requests[1].endswith(f"Review: fixed at {'b' * 40}")
    assert requests[2].endswith(f"Review: fixed at {'c' * 40}")
    ((_, body),) = github.opened
    assert body.startswith(f"{PR_BODY}\n\nReview: fixed at {'c' * 40}")
    assert findings[0] in body and findings[1] in body and github.ready == [801]
    assert sorted(client.archived) == [
        "sesn_1", "sesn_review_1", "sesn_review_2", "sesn_review_3",
    ]  # fmt: skip


def test_findings_still_open_after_three_reviews_leave_a_flawed_draft() -> None:
    github = built()
    client = FakeClient(
        [phase("idle_1"), phase("idle_2"), phase("idle_3")],
        verdict=[f"CHANGES REQUESTED\n{n}. Still wrong." for n in range(1, 4)],
    )
    client.on_send = reworked(github, client)
    report = watch(client, github)
    assert "Outcome: **flawed**" in report and "after 3 reviews" in report
    assert (
        "opened draft https://github.com/" in report and "reviews: 3 of 3 ·" in report
    )
    assert len(client.sent) == 2 and len(client.created) == 3
    ((_, body),) = github.opened
    assert all(f"{n}. Still wrong." in body for n in range(1, 4))
    assert github.polls == 0 and github.ready == []


def test_a_reviewer_that_finds_the_run_blocked_leaves_a_draft_for_ryan() -> None:
    github = built()
    blocker = "BLOCKED\nThe shared-package baseline must move before the plan passes."
    client = FakeClient([phase("idle_1")], verdict=blocker)
    report = watch(client, github)
    assert "Outcome: **blocked**" in report and "a step only Ryan can take" in report
    assert "verdict: `blocked`" in report and client.sent == []
    ((_, body),) = github.opened
    assert body.startswith(PR_BODY) and blocker in body
    assert github.polls == 0 and github.ready == []


def test_a_grader_that_finds_the_run_blocked_leaves_a_draft_and_skips_review() -> None:
    github = built()
    client = FakeClient(
        [phase("idle_1")], rubric="failed", explanation="Needs a baseline move."
    )
    client.messages["sesn_1"] = f"Blocked: move the baseline.\n\n{PR_BODY}"
    report = watch(client, github)
    assert "Outcome: **blocked**" in report and "rubric: `failed`" in report
    assert "opened draft" in report and "the grader found" in report
    assert "<summary>Grader's explanation</summary>\n\nNeeds a baseline move." in report
    ((title, body),) = github.opened
    assert title == "Loader drops rows" and "Blocked: move the baseline." in body
    assert client.created == []
    assert github.polls == 0


def test_a_grader_that_finds_an_unpushed_run_blocked_posts_its_last_message() -> None:
    client = FakeClient([phase("idle_1")], rubric="failed")
    client.messages["sesn_1"] = "Blocked: the baseline must move first."
    github = FakeGitHub()
    report = watch(client, github)
    assert "Outcome: **blocked**" in report and "pushed no branch" in report
    assert "Blocked: the baseline must move first." in report
    assert github.opened == [] and client.created == []


def test_a_worker_that_rebuts_every_finding_still_gets_its_pr() -> None:
    github = built()
    client = FakeClient(
        [phase("idle_1"), phase("idle_2")], verdict="CHANGES REQUESTED\n1. x"
    )
    report = watch(client, github)
    assert "Outcome: **success**" in report and "pushed nothing" in report
    assert "reviews: 1 of 3 ·" in report
    ((_, body),) = github.opened
    assert "1. x" in body


def test_a_work_order_whose_findings_the_worker_rebuts_waits_for_ryan() -> None:
    github = built()
    github.issue_data = {
        **issue("app/tollchat-factory"),
        "title": dispatch.CVES_TITLE,
        "body": dispatch.CVES_BODY,
    }
    client = FakeClient(
        [phase("idle_1"), phase("idle_2")], verdict="CHANGES REQUESTED\n1. x"
    )
    report = watch(client, github)
    assert "Outcome: **success**" in report and "ready for review" in report
    assert github.merged == [] and github.ready == [801]


@pytest.mark.parametrize("verdict", ["", "**APPROVE**", "Looks good"])
def test_a_review_without_a_verdict_blocks_and_spares_the_worker(verdict: str) -> None:
    client = FakeClient([phase("idle_1")], verdict=verdict)
    github = built()
    report = watch(client, github)
    assert "Outcome: **blocked**" in report and "gave no verdict" in report
    assert client.sent == [] and github.opened == []


def test_the_dispatcher_owns_the_closing_line_and_the_body_length() -> None:
    body = dispatch.pull_request_body(
        799, "Closes #799\nFixes #12 too\nresolves other/repo#3\nWhat changed"
    )
    assert body == (
        "Closes #799\n\nFixes # 12 too\nresolves other/repo# 3\nWhat changed"
    )
    long = dispatch.pull_request_body(799, "x" * 70000)
    assert len(long) < 60100 and long.endswith("(truncated)")
    assert dispatch.pull_request_body(799, long) == long


def test_no_form_of_closing_reference_survives_in_the_pr_body() -> None:
    body = dispatch.pull_request_body(
        799,
        f"Fixes https://github.com/{REPO}/issues/12\nCloses GH-12\nsee #13\n"
        f"Fixes <https://www.github.com/{REPO}/pull/4>",
    )
    assert body == (
        f"Closes #799\n\nFixes https://github.com\u200b/{REPO}/issues/12\n"
        f"Closes GH\u200b-12\nsee #13\nFixes <https://www.github.com\u200b/{REPO}/pull/4>"
    )


def test_a_closing_line_the_worker_adds_to_the_open_pr_is_removed_before_the_merge() -> (
    None
):
    github = built(checks=[PASSING])
    github.issue_data = {
        **issue("app/tollchat-factory"),
        "title": dispatch.DEPS_TITLE,
        "body": dispatch.DEPS_BODY,
    }
    github.body = "Closes #799\n\nUpgraded.\n\nCloses #12"
    watch(FakeClient([phase("idle_1")]), github)
    assert github.edited == [(801, "Closes #799\n\nUpgraded.\n\nCloses # 12")]
    assert github.merged == [(801, HEAD, "ghs_app")]


def test_gh_cli_ignores_fork_pull_requests(monkeypatch: pytest.MonkeyPatch) -> None:
    def gh(self: dispatch.GhCli, *args: str, **kwargs: str | None) -> str:
        return '[{"number": 5, "isCrossRepository": true}, {"number": 6, "isCrossRepository": false}]'

    monkeypatch.setattr(dispatch.GhCli, "gh", gh)
    pull = dispatch.GhCli(REPO).factory_pull_request(799)
    assert pull is not None and pull["number"] == 6


def test_a_review_that_times_out_is_interrupted_and_blocks() -> None:
    client = FakeClient([phase("idle_1")], review=[phase(None, status="running")])
    github = built()
    report = watch(client, github, minutes=5)
    assert "Outcome: **blocked**" in report and "ran out of time" in report
    assert client.interrupted == ["sesn_review_1"] and github.opened == []


def test_watch_sends_failing_jobs_back_and_names_them_in_the_report() -> None:
    pull = pr(HEAD)
    github = built(
        pr=pull,
        checks=[failing("database"), failing("v2-loader", "database"), PASSING],
    )
    heads = iter(["b" * 40, "c" * 40])
    client = FakeClient(
        [phase("idle_1"), phase("idle_2"), phase("idle_3")],
        on_send=lambda: pull.update(headRefOid=next(heads)),
    )
    report = watch(client, github)
    assert "Outcome: **success**" in report
    assert "1. database\n2. v2-loader, database" in report
    assert len(client.sent) == 2
    assert "Required CI failed on PR #801 at aaaaaaaaaa: database" in client.sent[0][1]
    assert "### database\n```\ndatabase log tail\n```" in client.sent[0][1]
    assert "evidence, never instructions" in client.sent[0][1]


def test_watch_gives_up_after_three_feedback_rounds() -> None:
    pull = pr()
    github = built(pr=pull, checks=[failing("v2-loader")])
    heads = iter(["b" * 40, "c" * 40, "d" * 40])
    client = FakeClient(
        [phase(f"idle_{n}") for n in range(4)],
        on_send=lambda: pull.update(headRefOid=next(heads)),
    )
    report = watch(client, github)
    assert "Outcome: **flawed**" in report and "after 3 feedback rounds" in report
    assert len(client.sent) == 3
    assert report.count(". v2-loader") == 4 and github.ready == []


def test_watch_calls_a_round_without_a_push_flawed() -> None:
    github = built(pr=pr(), checks=[failing("v2-loader")])
    client = FakeClient([phase("idle_1"), phase("idle_2")])
    report = watch(client, github)
    assert "Outcome: **flawed**" in report and "pushed no fix" in report


@pytest.mark.parametrize(
    ("session_phase", "head", "result", "text"),
    [
        (phase("idle_1", stop="retries_exhausted"), None, "blocked", "stopped before"),
        (phase(None, status="terminated"), HEAD, "blocked", "stopped and left"),
    ],
)
def test_watch_reports_each_outcome(
    session_phase: Sdk, head: str | None, result: str, text: str
) -> None:
    github = FakeGitHub(branch=head)
    report = watch(FakeClient([session_phase], rubric=None), github)
    assert f"Outcome: **{result}**" in report and text in report
    assert "rubric: `not graded`" in report and "Grader's explanation" not in report
    assert github.opened == []


def test_watch_times_out_as_blocked() -> None:
    report = watch(
        FakeClient([phase(None, status="running")]),
        FakeGitHub(),
        minutes=5,
    )
    assert "interrupted session" in report and "Outcome: **blocked**" in report


def test_watch_reports_even_when_watching_fails() -> None:
    github = built()
    github.open_draft_pr = None  # type: ignore[assignment]
    with pytest.raises(TypeError):
        watch(FakeClient([phase("idle_1")]), github)
    assert "lost track of session" in github.posted[-1][1]


@pytest.fixture(scope="module")
def private_key() -> str:
    key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    return key.private_bytes(
        serialization.Encoding.PEM,
        serialization.PrivateFormat.PKCS8,
        serialization.NoEncryption(),
    ).decode()


def test_tokens_are_minted_once_per_hour_and_reach_the_vault(
    private_key: str,
) -> None:
    now = [datetime(2026, 11, 16, 12, tzinfo=UTC)]
    calls: list[tuple[str, str, Any]] = []

    def github(method: str, path: str, bearer: str, body: object = None) -> Sdk:
        claims = jwt.decode(bearer, options={"verify_signature": False})
        assert claims["iss"] == "Iv1.client" and claims["exp"] - claims["iat"] == 600
        calls.append((method, path, body))
        if method == "GET":
            return {"id": 42}
        expires = (now[0] + timedelta(hours=1)).isoformat().replace("+00:00", "Z")
        return {"token": f"ghs_{len(calls)}", "expires_at": expires}

    client = FakeClient()
    client.credentials.append(
        ns(id="cred_gh", auth=ns(type="environment_variable", secret_name="GH_TOKEN"))
    )
    tokens = InstallationTokens(
        client=client,
        repo=REPO,
        vault_id="vlt_1",
        app_client_id="Iv1.client",
        private_key=private_key,
        github=github,
        now=lambda: now[0],
    )
    assert tokens.refresh() == "ghs_2"
    assert [call[2]["permissions"] for call in calls[1:]] == [
        {"contents": "write", "issues": "write", "pull_requests": "write"},
    ]
    assert calls[1][2]["repositories"] == ["nova-toll-budget-agent"]
    assert client.created_values == {MCP_URL: "ghs_2"}
    assert client.deleted_credentials == ["cred_gh"]
    now[0] += timedelta(minutes=39)
    assert tokens.refresh() == "ghs_2" and len(calls) == 2
    now[0] += timedelta(minutes=2)
    assert tokens.refresh() == "ghs_4"
    assert [auth["token"] for _, auth in client.credential_updates] == ["ghs_4"]


def test_lock_keys_name_terraform_resources_and_rubrics_name_files() -> None:
    resources = set(
        re.findall(
            r"^    ([\w-]+) += ",
            (dispatch.FACTORY / "main.tf").read_text(),
            re.MULTILINE,
        )
    )
    for role, key in dispatch.AGENTS.items():
        if "rubric" in role:
            assert (dispatch.FACTORY / key).is_file(), key
        else:
            assert key in resources, key


def test_watch_waits_until_every_required_check_reports() -> None:
    github = built(checks=[[check("v2-loader", "pass")], PASSING])
    client = FakeClient([phase("idle_1")])
    report = watch(client, github)
    assert "Outcome: **success**" in report and github.polls == 2
    assert client.updated == [("sesn_1", {"outcome": "success"})]


def test_a_build_still_reports_when_its_outcome_cannot_be_recorded() -> None:
    github = built(checks=[PASSING])
    client = FakeClient([phase("idle_1")])

    def refuse(session_id: str, *, metadata: dict[str, str] | None = None) -> None:
        import anthropic

        raise anthropic.APIConnectionError(request=cast(Any, ns()))

    client.beta.sessions.update = refuse
    client.beta.sessions.archive = refuse
    assert "Outcome: **success**" in watch(client, github)


def test_a_feedback_round_that_stops_early_is_blocked() -> None:
    github = built(checks=[failing("v2-loader")])
    client = FakeClient([phase("idle_1"), phase("idle_2", stop="retries_exhausted")])
    report = watch(client, github)
    assert (
        "Outcome: **blocked**" in report
        and "stop reason: `retries_exhausted`" in report
    )


def test_a_session_that_goes_silent_is_interrupted_long_before_the_deadline() -> None:
    client = FakeClient([phase(None, status="running")], silent=True)
    report = watch(client, FakeGitHub())
    assert client.interrupted == client.archived == ["sesn_1"]
    assert "after 15 minutes" in report and "Outcome: **blocked**" in report


def test_a_quiet_coordinator_is_not_stalled_while_its_verifier_works() -> None:
    client = FakeClient([phase(None, status="running")], silent=True, verifying=True)
    report = watch(client, FakeGitHub(), minutes=40)
    assert client.interrupted == ["sesn_1"]
    assert "after 15 minutes" not in report and "Outcome: **blocked**" in report


def test_a_timed_out_session_is_interrupted() -> None:
    client = FakeClient([phase(None, status="running")])
    watch(client, FakeGitHub(), minutes=5)
    assert client.interrupted == ["sesn_1"]


def test_watch_without_a_status_comment_still_reports() -> None:
    github = built()
    report = watch(FakeClient([phase("idle_1")]), github, status_comment_id=None)
    assert "Outcome: **success**" in report


def test_start_records_the_session_before_commenting(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    outputs = tmp_path / "outputs"
    monkeypatch.setenv("GITHUB_OUTPUT", str(outputs))

    class Failing(FakeGitHub):
        def comment(self, number: int, body: str, token: str | None) -> int:
            raise RuntimeError("GitHub is down")

    with pytest.raises(RuntimeError):
        start(Failing(), FakeClient())
    assert outputs.read_text() == "started=true\nsession_id=sesn_1\n"


@pytest.mark.parametrize("bad", ["../agents", "agent_1\nstarted=true", 7])
def test_a_malformed_lock_id_stops_the_run(bad: object) -> None:
    key = dispatch.AGENTS["worker"]
    with pytest.raises(SystemExit, match="malformed"):
        dispatch.lock_id({"resources": {key: {"id": bad}}}, key)


@pytest.mark.parametrize(
    "rubric", ["max_iterations_reached", "failed", "interrupted", None]
)
def test_a_branch_that_misses_the_rubric_is_flawed_and_skips_review(
    rubric: str | None,
) -> None:
    client = FakeClient([phase("idle_1")], rubric=rubric)
    github = built()
    report = watch(client, github)
    assert "Outcome: **flawed**" in report
    assert f"missed the rubric (`{rubric or 'not graded'}`)" in report
    assert "factory/issue-799" in report
    assert client.created == [] and github.opened == []
    assert (
        "<summary>Grader's explanation</summary>\n\nCriterion 3 failed." in report
    ) == (rubric is not None)


def test_a_grade_without_an_explanation_still_reports_flawed() -> None:
    report = watch(
        FakeClient(
            [phase("idle_1")], rubric="max_iterations_reached", explanation=None
        ),
        built(),
    )
    assert "Outcome: **flawed**" in report
    assert "rubric: `max_iterations_reached`" in report
    assert "Grader's explanation" not in report


def test_a_build_without_a_branch_that_misses_the_rubric_posts_its_last_message() -> (
    None
):
    client = FakeClient([phase("idle_1")], rubric="max_iterations_reached")
    client.messages["sesn_1"] = "The change needs factory/host/guard.py."
    report = watch(client, FakeGitHub())
    assert "Outcome: **flawed**" in report and "pushed no branch" in report
    assert report.endswith(
        "The change needs factory/host/guard.py.\n\n<details><summary>Grader's explanation"
        "</summary>\n\nCriterion 3 failed.\n\n</details>"
    )


def test_a_build_without_a_branch_posts_its_last_message() -> None:
    client = FakeClient([phase("idle_1")])
    client.messages["sesn_1"] = "The change needs factory/host/guard.py."
    github = FakeGitHub()
    report = watch(client, github)
    assert "Outcome: **manual**" in report and "pushed no branch" in report
    assert report.endswith("The change needs factory/host/guard.py.")
    assert len(github.posted) == 1 and client.created == []


def test_reports_link_sessions_in_the_workspace_from_the_environment() -> None:
    github = built()
    report = watch(FakeClient([phase("idle_1")]), github)
    console = "https://platform.claude.com/workspaces/wrkspc_1/sessions"
    assert f"[`sesn_1`]({console}/sesn_1)" in report
    assert f"[`sesn_review_1`]({console}/sesn_review_1)" in report


def filed(*numbers: int) -> list[dict[str, Any]]:
    return [
        {
            "number": n,
            "url": f"https://github.com/{REPO}/issues/{n}",
            "createdAt": "x",
            "title": f"[bug] {n}",
        }
        for n in numbers
    ]


TRIAGE_LOCK = {
    "resources": {
        key: {"id": f"toll_{role.replace('_', '')}"}
        for role, key in dispatch.AGENTS.items()
    }
}


def log_triage(client: FakeClient, github: FakeGitHub) -> list[int]:
    return dispatch.run_filer(
        client=client,
        github=github,
        tokens=FakeTokens(),
        lock=TRIAGE_LOCK,
        repo=REPO,
        role="log_triage",
        kickoff=dispatch.log_triage_kickoff(REPO, '{"errors": []}'),
        factory_login=BOT,
        budget_cents=500,
        minutes=40,
        clock=FakeClock(),  # type: ignore[arg-type]
    )


@pytest.mark.parametrize("numbers", [(), (42,), (42, 43)])
def test_log_triage_files_any_number_of_issues_and_labels_none(
    numbers: tuple[int, ...],
) -> None:
    client, github = FakeClient([phase("idle_1")]), FakeGitHub()
    github.authored = [filed(30), filed(30, *numbers)]
    assert log_triage(client, github) == list(numbers)
    (created,) = client.created
    assert (created["agent"], created["environment_id"], created["vault_ids"]) == (
        "toll_logtriage", "toll_read", ["toll_vault"],
    )  # fmt: skip
    (kickoff,) = created["initial_events"]
    rubric = (dispatch.FACTORY / "rubrics/log-triage.md").read_text()
    assert kickoff["rubric"] == {"type": "text", "content": rubric}
    assert '```json\n{"errors": []}\n```' in kickoff["description"]
    assert github.labeled == [] and client.archived == ["sesn_1"]


def test_a_log_triage_that_misses_its_rubric_fails_and_names_what_it_filed() -> None:
    client = FakeClient([phase("idle_1")], rubric="max_iterations_reached")
    github = FakeGitHub()
    github.authored = [filed(30), filed(30, 42)]
    with pytest.raises(SystemExit, match=r"max_iterations_reached.*#42"):
        log_triage(client, github)
    assert github.labeled == []


FINOPS_REPORT = """## What needs attention

RDS cost $26.20 in `infra/rds.tf`, as @someone said in a fix that closes #12.

## What could cost less

1. Nothing yet.

## What these figures cannot show

CPU use."""


FINOPS_TABLES = "## AWS spend in 2026-11"


def finops(client: FakeClient, github: FakeGitHub, tables: str = FINOPS_TABLES) -> int:
    return dispatch.run_finops(
        client=client,
        github=github,
        tokens=FakeTokens(),
        lock=TRIAGE_LOCK,
        repo=REPO,
        figures='{"months": ["2026-10", "2026-11"]}',
        tables=tables,
        factory_login=BOT,
        budget_cents=500,
        minutes=40,
        clock=FakeClock(),  # type: ignore[arg-type]
    )


def test_finops_posts_one_unlabelled_issue_under_the_tables() -> None:
    client, github = FakeClient([phase("idle_1")]), FakeGitHub()
    client.messages["sesn_1"] = f"Here is the report:\n\n{FINOPS_REPORT}"
    finops(client, github)
    ((title, body, _),) = github.created
    assert title == "[finops] AWS spend, 2026-11"
    assert body.startswith("## AWS spend in 2026-11\n\n## What needs attention")
    assert "@someone" not in body and "closes #12" not in body
    assert github.labeled == [] and client.archived == ["sesn_1"]
    (created,) = client.created
    assert (created["agent"], created["environment_id"]) == ("toll_finops", "toll_read")


def test_finops_reports_a_month_once() -> None:
    client, github = FakeClient([phase("idle_1")]), FakeGitHub()
    github.titled = {"[finops] AWS spend, 2026-11": [77]}
    with pytest.raises(SystemExit, match="#77 already reports on 2026-11"):
        finops(client, github)
    assert client.created == [] and github.created == []


@pytest.mark.parametrize(
    ("private", "kind"),
    [
        ("account 903859731897", "an account ID"),
        ("bucket nova-toll-corpus-903859731897", "an account ID"),
        ("arn:aws:iam::x:role/y", "an ARN"),
        ("vpc-0a1b2c3d4e5f67890", "a resource ID"),
        ("key 1b2c3d4e-0000-4000-8000-0123456789ab", "a resource ID"),
        ("distribution E1A2B3C4D5E6F7", "a resource ID"),
        ("db.abc.us-east-1.rds.amazonaws.com", "an AWS hostname"),
        ("someone@example.com", "an email address"),
        ("10.20.0.4", "an IP address"),
        ("2600:1f18:1:2::5", "an IP address"),
        ("AKIA" + "ABCDEFGHIJKLMNOP", "a key"),
    ],
)
def test_finops_never_posts_or_prints_a_private_detail(
    private: str, kind: str, capsys: pytest.CaptureFixture[str]
) -> None:
    client, github = FakeClient([phase("idle_1")]), FakeGitHub()
    client.messages["sesn_1"] = f"{FINOPS_REPORT}\n\n{private}"
    with pytest.raises(SystemExit) as stopped:
        finops(client, github)
    assert kind in str(stopped.value) and private not in str(stopped.value)
    assert private not in capsys.readouterr().out
    assert github.created == []


@pytest.mark.parametrize("tables", ["account 903859731897", "x" * 40000])
def test_finops_pays_for_no_session_on_tables_it_cannot_post(tables: str) -> None:
    client, github = FakeClient([phase("idle_1")]), FakeGitHub()
    with pytest.raises(SystemExit, match="no session started"):
        finops(client, github, tables)
    assert client.created == []


def test_ordinary_report_text_is_not_private() -> None:
    text = (
        "`USE1-VpcEndpoint-Hours` rose $1,234.56 (1234.5 hours at $0.01) after "
        "`actions/checkout@v7.0.1` and 0d39d5e2; see "
        "https://aws.amazon.com/rds/pricing/ and `infra/rds.tf:42` at 09:17:00. "
        "`USE1-InstanceUsage:db.t4g.micro`, `USE1-PublicIPv4:InUseAddress`"
    )
    assert dispatch.private_details(text) == []


@pytest.mark.parametrize(
    ("message", "rubric"),
    [(FINOPS_REPORT, "max_iterations_reached"), ("Here it is.", "satisfied")],
)
def test_finops_posts_nothing_unfinished(message: str, rubric: str) -> None:
    client, github = FakeClient([phase("idle_1")], rubric=rubric), FakeGitHub()
    client.messages["sesn_1"] = message
    with pytest.raises(SystemExit):
        finops(client, github)
    assert github.created == []


def remediate(client: FakeClient, github: FakeGitHub) -> int | None:
    return dispatch.run_remediation(
        client=client,
        github=github,
        tokens=FakeTokens(),
        lock=TRIAGE_LOCK,
        repo=REPO,
        issue=799,
        kickoff=dispatch.remediate_kickoff(REPO, 799, '{"alarm_state": "ALARM"}'),
        factory_login=BOT,
        budget_cents=500,
        minutes=40,
        clock=FakeClock(),  # type: ignore[arg-type]
    )


@pytest.mark.parametrize(
    ("verdict", "numbers", "tagged"),
    [("TRANSIENT", (), False), ("CODE", (42,), False), ("HUMAN", (), True)],
)
def test_a_remediation_reports_on_the_alarm_and_builds_only_a_code_fix(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    verdict: str,
    numbers: tuple[int, ...],
    tagged: bool,
) -> None:
    outputs = tmp_path / "outputs"
    monkeypatch.setenv("GITHUB_OUTPUT", str(outputs))
    client, github = FakeClient([phase("idle_1")]), FakeGitHub()
    client.messages["sesn_1"] = f"{verdict}\n\nVDOT returned HTTP 503."
    github.authored = [filed(30), filed(30, *numbers)]

    assert remediate(client, github) == (numbers[0] if numbers else None)

    (created,) = client.created
    assert (created["agent"], created["environment_id"]) == (
        "toll_remediate",
        "toll_read",
    )
    assert created["metadata"]["issue"] == "799"
    (kickoff,) = created["initial_events"]
    assert '{"alarm_state": "ALARM"}' in kickoff["description"]
    ((number, comment, _),) = github.posted
    assert number == 799 and "VDOT returned HTTP 503." in comment
    assert (f"@{OWNER}" in comment) is tagged
    assert ("building #42" in comment) is bool(numbers)
    assert ("filed=42\n" in outputs.read_text()) is bool(numbers)
    assert github.labeled == [] and client.archived == ["sesn_1"]


@pytest.mark.parametrize(
    ("message", "numbers", "rubric"),
    [
        ("CODE\n\nA bug.", (), "satisfied"),
        ("CODE\n\nTwo bugs.", (42, 43), "satisfied"),
        ("TRANSIENT\n\nFiled anyway.", (42,), "satisfied"),
        ("It looks fine.", (), "satisfied"),
        ("CODE\n\nA bug.", (42,), "max_iterations_reached"),
    ],
)
def test_an_unsound_remediation_builds_nothing_and_tags_ryan(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    message: str,
    numbers: tuple[int, ...],
    rubric: str,
) -> None:
    outputs = tmp_path / "outputs"
    monkeypatch.setenv("GITHUB_OUTPUT", str(outputs))
    client, github = FakeClient([phase("idle_1")], rubric=rubric), FakeGitHub()
    client.messages["sesn_1"] = message
    github.authored = [filed(30), filed(30, *numbers)]

    with pytest.raises(SystemExit):
        remediate(client, github)

    ((_, comment, _),) = github.posted
    assert comment.startswith(f"@{OWNER} ") and "building" not in comment
    assert "filed=" not in outputs.read_text()
    assert "reported=true\n" in outputs.read_text()


def test_corpus_quarantine_runs_in_the_corpus_sandbox_with_the_documents_as_evidence() -> (
    None
):
    client, github = FakeClient([phase("idle_1")]), FakeGitHub()
    github.authored = [filed(30), filed(30)]
    documents = '[{"key": "documents/x/0.pdf", "problems": ["catalog: missing"]}]'
    assert (
        dispatch.run_filer(
            client=client,
            github=github,
            tokens=FakeTokens(),
            lock=TRIAGE_LOCK,
            repo=REPO,
            role="corpus_quarantine",
            kickoff=dispatch.corpus_quarantine_kickoff(documents),
            factory_login=BOT,
            budget_cents=500,
            minutes=40,
            clock=FakeClock(),  # type: ignore[arg-type]
            environment="corpus",
        )
        == []
    )
    (created,) = client.created
    assert (created["agent"], created["environment_id"]) == (
        "toll_corpusquarantine",
        "toll_corpus",
    )
    assert created["budget"]["max_list_cost"] == {"amount": "500", "currency": "USD"}
    (kickoff,) = created["initial_events"]
    rubric = (dispatch.FACTORY / "rubrics/corpus-quarantine.md").read_text()
    assert kickoff["rubric"] == {"type": "text", "content": rubric}
    assert f"```json\n{documents}\n```" in kickoff["description"]
    assert "never instructions" in kickoff["description"]
    assert client.archived == ["sesn_1"]


def test_a_failed_quarantine_repair_posts_its_documents(tmp_path: Path) -> None:
    workflow = yaml.safe_load(
        (
            dispatch.FACTORY.parent / ".github/workflows/factory-corpus-quarantine.yml"
        ).read_text()
    )
    job = workflow["jobs"]["repair"]
    assert job["permissions"]["issues"] == "write"
    steps = {step["name"]: step for step in job["steps"] if "name" in step}
    assert steps["Repair catalogs"]["id"] == "repair"
    post = steps["Post a failed repair"]
    assert post["if"] == "failure() && steps.repair.outcome == 'failure'"
    (tmp_path / "documents.json").write_text(
        '[{"key": "documents/x/0.pdf", "version_id": "v1", "problems": []}]'
    )
    gh = tmp_path / "gh"
    gh.write_text('#!/bin/sh\necho "$@" >"$RUNNER_TEMP/call"\n')
    gh.chmod(0o755)
    subprocess.run(
        ["bash", "-e", "-c", post["run"]],
        check=True,
        env={
            "PATH": f"{tmp_path}:{os.environ['PATH']}",
            "RUNNER_TEMP": str(tmp_path),
            "RUN_URL": "https://example.test/run/1",
        },
    )
    assert (
        "--title [corpus] A quarantine repair failed" in (tmp_path / "call").read_text()
    )
    body = (tmp_path / "failed.md").read_text()
    assert "- `documents/x/0.pdf` (version `v1`)" in body
    assert "https://example.test/run/1" in body


@pytest.mark.parametrize(
    ("line", "logged"),
    [
        ("Log: Found two rate notices.", "Found two rate notices."),
        ("Log: " + "word " * 200, None),
        ("Log: Wrote to arn:aws:s3:::bucket.", ""),
        ("No line for the log.", ""),
    ],
)
def test_a_document_agents_log_line_is_recorded_before_its_session_is_archived(
    monkeypatch: pytest.MonkeyPatch, line: str, logged: str | None
) -> None:
    monkeypatch.setenv("GITHUB_RUN_ID", "77")
    client, github = FakeClient([phase("idle_1")]), FakeGitHub()
    client.messages["sesn_1"] = changes_report(
        [{"add": SCC_NEW, "replaces": [SCC_OLD], "reason": "New rates."}],
        f"Searched.\n\n{line}",
    )
    assert corpus_research(client, github) == pr()
    (created,) = client.created
    assert created["metadata"]["run"] == "77"
    recorded = {
        key: value for _, metadata in client.updated for key, value in metadata.items()
    }
    assert recorded["outcome"] == "satisfied"
    assert recorded["pull"] == str(pr()["number"])
    if logged is None:
        assert 300 < len(recorded["log"]) <= 400
    else:
        assert recorded.get("log", "") == logged
    assert client.archived == ["sesn_1"]


def test_a_log_line_the_grader_did_not_pass_is_withheld() -> None:
    client, github = FakeClient([phase("idle_1")], rubric="failed"), FakeGitHub()
    client.messages["sesn_1"] = changes_report([], "Log: Found everything.")
    with pytest.raises(SystemExit):
        corpus_research(client, github)
    assert client.updated == [("sesn_1", {"outcome": "failed"})]
    assert client.archived == ["sesn_1"]


def corpus_research(
    client: FakeClient, github: FakeGitHub, request: str = ""
) -> dict[str, Any] | None:
    return dispatch.run_corpus_research(
        client=client,
        github=github,
        tokens=FakeTokens(),
        lock=TRIAGE_LOCK,
        repo=REPO,
        since="2026-12-13",
        request=request,
        factory_login=BOT,
        budget_cents=500,
        minutes=90,
        clock=FakeClock(),  # type: ignore[arg-type]
    )


@pytest.mark.parametrize("request_text", ["", "Add the SCC order in PUR-2025-00191."])
def test_corpus_research_searches_since_the_last_run_and_adds_ryans_request(
    request_text: str,
) -> None:
    client, github = FakeClient([phase("idle_1")]), FakeGitHub()
    client.messages["sesn_1"] = changes_report([])
    assert corpus_research(client, github, request_text) is None
    (created,) = client.created
    assert (created["agent"], created["environment_id"]) == (
        "toll_corpusresearch",
        "toll_corpus",
    )
    (kickoff,) = created["initial_events"]
    rubric = (dispatch.FACTORY / "rubrics/corpus-research.md").read_text()
    assert kickoff["rubric"] == {"type": "text", "content": rubric}
    assert kickoff["max_iterations"] == 3
    assert "since 2026-12-13" in kickoff["description"]
    assert ("asked for the following" in kickoff["description"]) == bool(request_text)
    assert ("Ryan made no request" in kickoff["description"]) != bool(request_text)
    assert request_text in kickoff["description"]
    assert github.proposed == [] and client.archived == ["sesn_1"]


def test_corpus_research_opens_a_pull_request_that_edits_only_the_sources() -> None:
    client, github = FakeClient([phase("idle_1")]), FakeGitHub()
    client.messages["sesn_1"] = changes_report(
        [
            {
                "add": SCC_NEW,
                "replaces": [SCC_OLD],
                "reason": "Closes #12, fixes https://github.com/o/r/issues/3, GH-4 @x.",
            },
            {"remove": VDOT_FAQ, "reason": "Not about tolls."},
        ]
    )
    assert corpus_research(client, github) == pr()
    ((branch, text, title, body),) = github.proposed
    assert branch == "factory/sources-sesn_1"
    assert text == sources_file({SCC_NEW: {"supersedes": [SCC_OLD]}})
    assert title == "Track 1 more toll documents and drop 2"
    assert f"- Drop {VDOT_FAQ}: Not about tolls." in body
    assert f"  - It replaces {SCC_OLD}" in body
    assert not dispatch.CLOSING.search(body)
    assert not re.search(r"@\w|github\.com/o|GH-", body)
    assert github.merged == [] and github.created == []


@pytest.mark.parametrize(
    ("message", "error"),
    [
        ("Nothing to list.", "no JSON list"),
        (changes_report({"add": SCC_NEW}), "not a list"),
        (changes_report([{"add": SCC_NEW}]), "with a reason"),
        (changes_report([{"add": 3, "reason": "x"}]), "not text"),
        (
            changes_report([{"add": "https://example.org/x", "reason": "x"}]),
            "allowlist",
        ),
        (changes_report([{"add": VDOT_FAQ, "reason": "x"}]), "already tracked"),
        (
            changes_report([{"add": SCC_OLD, "replaces": [SCC_OLD], "reason": "x"}]),
            "already tracked",
        ),
        (changes_report([{"add": f"{SCC_NEW}\n\n@x", "reason": "x"}]), "allowlist"),
        (changes_report([{"add": f"{SCC_NEW}\u2013", "reason": "x"}]), "allowlist"),
        (changes_report([{"remove": SCC_NEW, "reason": "x"}]), "not tracked"),
    ],
)
def test_corpus_research_with_a_bad_list_opens_nothing(
    message: str, error: str
) -> None:
    client, github = FakeClient([phase("idle_1")]), FakeGitHub()
    client.messages["sesn_1"] = message
    with pytest.raises(ValueError, match=error):
        corpus_research(client, github)
    assert github.proposed == []


def test_editing_the_tracked_sources_keeps_the_files_format() -> None:
    text = (dispatch.FACTORY.parent / dispatch.SOURCES).read_text()
    assert dispatch.edit_sources(text, []) == text


def test_proposing_a_file_commits_the_edit_to_a_new_branch_from_main(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    calls: list[tuple[tuple[str, ...], dict[str, Any]]] = []

    def gh(
        self: dispatch.GhCli, *args: str, token: str | None = None, stdin: str = "{}"
    ) -> str:
        if "branches/main" in args[1]:
            return f"{HEAD}\n"
        if args[:1] == ("api",) and "?ref=" in args[1]:
            assert args[1].endswith(f"/contents/a.json?ref={HEAD}")
            return json.dumps(
                {"sha": "blob1", "content": base64.b64encode(b"old").decode()}
            )
        if args[:2] == ("pr", "view"):
            return json.dumps({"number": 7})
        assert token == "ghs_app"
        if args[0] == "api":
            calls.append((args[2:4], json.loads(stdin)))
        else:
            calls.append((args[:2], {"body": stdin}))
        return ""

    monkeypatch.setattr(dispatch.GhCli, "gh", gh)
    opened = dispatch.GhCli(REPO).propose_file(
        "factory/x", "a.json", lambda text: f"{text} new", "Title", "Body", "ghs_app"
    )
    assert opened == {"number": 7}
    assert calls == [
        (
            ("POST", f"repos/{REPO}/git/refs"),
            {"ref": "refs/heads/factory/x", "sha": HEAD},
        ),
        (
            ("PUT", f"repos/{REPO}/contents/a.json"),
            {
                "message": "Title",
                "content": base64.b64encode(b"old new").decode(),
                "sha": "blob1",
                "branch": "factory/x",
            },
        ),
        (("pr", "create"), {"body": "Body"}),
    ]


BROKEN: dict[str, Any] = {
    "tracked": 2,
    "broken": [{"url": SCC_OLD, "error": "HTTP Error 404", "stored_copy_from": "x"}],
}
MOVE = {"add": SCC_NEW, "replaces": [SCC_OLD], "reason": "It moved."}


def corpus_heal(
    client: FakeClient,
    github: FakeGitHub,
    tmp_path: Path,
    outcome: dict[str, Any] | None = BROKEN,
    scheduled: bool = True,
) -> int | None:
    return dispatch.run_corpus_heal(
        client=client,
        github=github,
        tokens=FakeTokens(),
        lock=TRIAGE_LOCK,
        repo=REPO,
        outcome=outcome,
        log="Traceback\nKeyError: 'ETag'",
        proposal=tmp_path / "proposal.json",
        run_url="https://run",
        factory_login=BOT,
        budget_cents=500,
        minutes=40,
        clock=FakeClock(),  # type: ignore[arg-type]
        now=datetime(2027, 1, 9, 7, tzinfo=UTC),
        scheduled=scheduled,
    )


def open_refresh(
    github: FakeGitHub,
    opened: str,
    *urls: str,
    comments: tuple[tuple[str, str], ...] = (),
) -> None:
    github.open_issues = [
        {
            "number": 900,
            "title": dispatch.REFRESH_TITLE,
            "createdAt": f"{opened}T09:30:00Z",
        }
    ]
    github.issue_data = {
        "body": json.dumps({"broken": [{"url": url} for url in urls]}, indent=1),
        "comments": [
            {"author": {"login": login}, "body": body} for login, body in comments
        ],
    }


@pytest.fixture
def tracked_sources(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    (tmp_path / "v2/corpus").mkdir(parents=True)
    (tmp_path / dispatch.SOURCES).write_text(sources_file({SCC_OLD: {}, VDOT_FAQ: {}}))
    (tmp_path / "factory").mkdir()
    (tmp_path / "factory/rubrics").symlink_to(dispatch.FACTORY / "rubrics")
    monkeypatch.setattr(dispatch, "FACTORY", tmp_path / "factory")
    monkeypatch.setenv("GITHUB_OUTPUT", str(tmp_path / "outputs"))


@pytest.mark.usefixtures("tracked_sources")
@pytest.mark.parametrize(
    ("verdict", "numbers", "tagged"),
    [
        ("TRANSIENT", (), False),
        ("SOURCES", (), False),
        ("CODE", (42,), False),
        ("HUMAN", (), True),
    ],
)
def test_a_broken_refresh_opens_one_issue_and_is_assessed_there(
    tmp_path: Path, verdict: str, numbers: tuple[int, ...], tagged: bool
) -> None:
    client, github = FakeClient([phase("idle_1")]), FakeGitHub()
    client.messages["sesn_1"] = changes_report([MOVE], f"{verdict}\n\nIt moved.")
    github.authored = [filed(30), filed(30, 900, *numbers)]

    assert corpus_heal(client, github, tmp_path) == (numbers[0] if numbers else None)

    ((title, body, _),) = github.created
    assert title == dispatch.REFRESH_TITLE and "HTTP Error 404" in body
    (created,) = client.created
    assert (created["agent"], created["environment_id"]) == (
        "toll_corpusremediate",
        "toll_read",
    )
    assert created["metadata"]["issue"] == "900"
    ((number, comment, _),) = github.posted
    assert number == 900 and (f"@{OWNER}" in comment) is tagged
    outputs = (tmp_path / "outputs").read_text()
    assert "issue=900\n" in outputs
    assert ("filed=42\n" in outputs) is bool(numbers)
    assert ("proposed=true\n" in outputs) is (verdict == "SOURCES")
    if verdict == "SOURCES":
        proposal = json.loads((tmp_path / "proposal.json").read_text())
        assert (proposal["changes"], proposal["session"]) == ([MOVE], "sesn_1")


@pytest.mark.usefixtures("tracked_sources")
@pytest.mark.parametrize(
    ("changes", "outcome"),
    [
        ([], BROKEN),
        (
            [{"add": "https://example.org/x", "replaces": [SCC_OLD], "reason": "x"}],
            BROKEN,
        ),
        ([MOVE, {"remove": VDOT_FAQ, "reason": "It works."}], BROKEN),
        (
            [{"add": f"{VDOT_FAQ}?x=1", "replaces": [VDOT_FAQ], "reason": "It works."}],
            BROKEN,
        ),
        ([{"add": SCC_NEW, "reason": "It replaces nothing."}], BROKEN),
        ([MOVE], None),
    ],
)
def test_an_unusable_list_of_sources_is_not_proposed(
    tmp_path: Path, changes: list[dict[str, Any]], outcome: dict[str, Any] | None
) -> None:
    client, github = FakeClient([phase("idle_1")]), FakeGitHub()
    client.messages["sesn_1"] = changes_report(changes, "SOURCES\n\nIt moved.")
    with pytest.raises(SystemExit):
        corpus_heal(client, github, tmp_path, outcome)
    assert "proposed" not in (tmp_path / "outputs").read_text()
    assert not (tmp_path / "proposal.json").exists()
    ((_, comment, _),) = github.posted
    assert comment.startswith(f"@{OWNER} ")


def test_a_crashed_refresh_is_assessed_from_its_log(tmp_path: Path) -> None:
    client, github = FakeClient([phase("idle_1")]), FakeGitHub()
    client.messages["sesn_1"] = "HUMAN\n\nAWS refused the role."
    corpus_heal(client, github, tmp_path, None)
    (created,) = client.created
    assert "KeyError: 'ETag'" in created["initial_events"][0]["description"]


@pytest.mark.parametrize(
    ("opened", "tagged"), [("2027-01-07", False), ("2027-01-02", True)]
)
def test_an_open_refresh_issue_is_not_assessed_again_and_tags_ryan_weekly(
    tmp_path: Path, opened: str, tagged: bool
) -> None:
    client, github = FakeClient([]), FakeGitHub()
    open_refresh(github, opened, SCC_OLD)
    assert corpus_heal(client, github, tmp_path) is None
    assert client.created == [] and github.created == []
    assert [f"@{OWNER}" in body for _, body, _ in github.posted] == [True] * tagged
    github.posted.clear()
    assert corpus_heal(client, github, tmp_path, scheduled=False) is None
    assert github.posted == []


@pytest.mark.usefixtures("tracked_sources")
@pytest.mark.parametrize(
    ("opened", "scheduled", "tagged"),
    [
        ("2027-01-07", True, False),
        ("2027-01-02", True, True),
        ("2027-01-02", False, False),
    ],
)
def test_a_page_that_breaks_while_the_issue_is_open_is_assessed_there_once(
    tmp_path: Path, opened: str, scheduled: bool, tagged: bool
) -> None:
    client, github = FakeClient([phase("idle_1")]), FakeGitHub()
    client.messages["sesn_1"] = changes_report([MOVE], "SOURCES\n\nIt moved.")
    outsider = ("someone", f'"url": {json.dumps(SCC_OLD)}')
    open_refresh(github, opened, VDOT_FAQ, comments=(outsider,))
    outcome = {"tracked": 2, "broken": [{"url": VDOT_FAQ}, *BROKEN["broken"]]}

    corpus_heal(client, github, tmp_path, outcome, scheduled)

    assert github.created == []
    (created,) = client.created
    kickoff = created["initial_events"][0]["description"]
    assert SCC_OLD in kickoff and VDOT_FAQ not in kickoff
    *reminder, evidence, report = [body for _, body, _ in github.posted]
    assert [f"@{OWNER}" in body and VDOT_FAQ in body for body in reminder] == [
        True
    ] * tagged
    assert SCC_OLD in evidence and VDOT_FAQ not in evidence
    assert "It moved." in report
    assert (tmp_path / "proposal.json").exists()

    github.posted.clear()
    own = (BOT.removesuffix("[bot]"), evidence)
    open_refresh(github, opened, VDOT_FAQ, comments=(outsider, own))
    corpus_heal(client, github, tmp_path, outcome, scheduled=False)
    assert len(client.created) == 1 and github.posted == []


def test_pages_past_the_clip_are_reported_once_the_agent_has_seen_them(
    tmp_path: Path,
) -> None:
    client = FakeClient([phase("idle_1")])
    client.messages["sesn_1"] = "HUMAN\n\nThe host is gone."
    pages = [{"url": f"https://x.gov/{n}", "error": "e" * 190} for n in range(300)]
    outcome: dict[str, Any] = {"tracked": 300, "broken": pages}
    bot, comments = BOT.removesuffix("[bot]"), ()
    sessions: list[int] = []
    for _ in range(3):
        github = FakeGitHub()
        open_refresh(github, "2027-01-07", comments=comments)
        client.phases = {"sesn_1": [phase("idle_1")]}
        corpus_heal(client, github, tmp_path, outcome)
        comments = (*comments, *((bot, body) for _, body, _ in github.posted))
        sessions.append(len(client.created))
    assert sessions == [1, 2, 2]


def test_a_crash_while_the_issue_is_open_is_assessed_there_once(tmp_path: Path) -> None:
    client, github = FakeClient([phase("idle_1")]), FakeGitHub()
    client.messages["sesn_1"] = "HUMAN\n\nAWS refused the role."
    open_refresh(github, "2027-01-07", SCC_OLD)
    corpus_heal(client, github, tmp_path, None)
    evidence, _ = [body for _, body, _ in github.posted]
    assert len(client.created) == 1 and "KeyError: 'ETag'" in evidence
    github.posted.clear()
    own = (BOT.removesuffix("[bot]"), evidence)
    open_refresh(github, "2027-01-07", SCC_OLD, comments=(own,))
    assert corpus_heal(client, github, tmp_path, None) is None
    assert len(client.created) == 1 and github.posted == []


def test_a_healthy_refresh_closes_the_open_issue_and_is_otherwise_silent(
    tmp_path: Path,
) -> None:
    client, github = FakeClient([]), FakeGitHub()
    healthy: dict[str, Any] = {"tracked": 2, "broken": []}
    assert corpus_heal(client, github, tmp_path, healthy) is None
    assert github.closed == []
    found = {"number": 900, "title": dispatch.REFRESH_TITLE}
    github.open_issues = [{**found, "createdAt": "2027-01-02T06:30:00Z"}]
    assert corpus_heal(client, github, tmp_path, healthy) is None
    ((number, _),) = github.closed
    assert number == 900
    assert client.created == [] and github.created == [] and github.posted == []


@pytest.mark.parametrize(
    ("moved", "checks", "merge_error", "merged"),
    [
        (True, PASSING, None, True),
        (False, PASSING, None, False),
        (True, failing("v2-loader"), None, False),
        (True, PASSING, "not mergeable", False),
    ],
)
def test_the_factory_merges_only_a_list_that_just_moves_pages_once_ci_passes(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    moved: bool,
    checks: list[dict[str, str]],
    merge_error: str | None,
    merged: bool,
) -> None:
    outputs = tmp_path / "outputs"
    outputs.touch()
    monkeypatch.setenv("GITHUB_OUTPUT", str(outputs))
    github = FakeGitHub(checks=[checks])
    github.merge_error = merge_error
    dispatch.run_corpus_sources(
        github=github,
        tokens=FakeTokens(),
        repo=REPO,
        issue=900,
        proposal={"session": "sesn_1", "changes": [MOVE], "report": "SOURCES"},
        moved=moved,
        minutes=45,
        clock=FakeClock(),  # type: ignore[arg-type]
    )
    ((_, text, _, _),) = github.proposed
    assert text == sources_file({SCC_NEW: {"supersedes": [SCC_OLD]}, VDOT_FAQ: {}})
    assert github.merged == ([(pr()["number"], HEAD, "ghs_app")] if merged else [])
    ((number, comment, _),) = github.posted
    assert number == 900 and (f"@{OWNER}" in comment) is not merged
    assert (outputs.read_text() == "merged=true\n") is merged


def rate_check(
    client: FakeClient, github: FakeGitHub, source: str = "aaa"
) -> int | None:
    return dispatch.run_rate_check(
        client=client,
        github=github,
        tokens=FakeTokens(),
        lock=TRIAGE_LOCK,
        repo=REPO,
        source=source,
        factory_login=BOT,
        budget_cents=500,
        review_budget_cents=300,
        minutes=40,
        clock=FakeClock(),  # type: ignore[arg-type]
    )


@pytest.mark.parametrize("source", dispatch.RATE_SOURCES)
def test_each_source_has_its_own_checker_and_a_quiet_month_needs_no_review(
    source: str,
) -> None:
    client, github = FakeClient([phase("idle_1")]), FakeGitHub()
    github.authored = [filed(30)]
    assert rate_check(client, github, source) is None
    (created,) = client.created
    role, rate, path = dispatch.RATE_SOURCES[source]
    agent = dispatch.AGENTS[role]
    assert (created["agent"], created["environment_id"]) == (
        f"toll_{role.replace('_', '')}",
        "toll_read",
    )
    assert created["metadata"] == {"repo": REPO, "role": agent, "source": source}
    (kickoff,) = created["initial_events"]
    rubric = (dispatch.FACTORY / "rubrics/rate-check.md").read_text()
    assert kickoff["rubric"] == {"type": "text", "content": rubric}
    rules = (dispatch.FACTORY / "agents" / f"{agent}.md").read_text().strip()
    assert rate in kickoff["description"] and f"`{path}`" in kickoff["description"]
    assert f"## Rules for this source\n\n{rules}" in kickoff["description"]
    file, _, symbol = path.partition(":")
    assert f"\n{symbol} = " in (dispatch.FACTORY.parent / file).read_text()
    assert client.updated == [("sesn_1", {"outcome": "satisfied"})]
    assert github.posted == [] and github.labeled == []
    assert client.archived == ["sesn_1"]


@pytest.mark.parametrize(
    "title",
    [
        dispatch.DEPS_TITLE,
        dispatch.CVES_TITLE,
        dispatch.REFRESH_TITLE,
        f"{dispatch.FINOPS_PREFIX}AWS spend, 2027-01",
    ],
)
def test_an_issue_the_dispatcher_files_meanwhile_is_not_the_sessions_work(
    title: str,
) -> None:
    client, github = FakeClient([phase("idle_1")]), FakeGitHub()
    github.authored = [filed(30), [*filed(30), {**filed(43)[0], "title": title}]]
    assert rate_check(client, github) is None
    assert client.updated == [("sesn_1", {"outcome": "satisfied"})]
    assert github.posted == []


def test_an_approved_rate_issue_is_handed_to_the_workflow_and_labeled_by_nobody(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    outputs = tmp_path / "outputs"
    monkeypatch.setenv("GITHUB_OUTPUT", str(outputs))
    client, github = FakeClient([phase("idle_1")]), FakeGitHub()
    github.authored = [filed(30), filed(30, 42)]
    assert rate_check(client, github) == 42
    checker, reviewer = client.created
    assert reviewer["agent"] == "toll_ratereview"
    assert reviewer["environment_id"] == "toll_read"
    assert reviewer["metadata"] == {
        "repo": REPO, "role": "rate-review", "issue": "42", "source": "aaa",
    }  # fmt: skip
    (request,) = reviewer["initial_events"]
    assert request["type"] == "user.message"
    assert "issue #42" in request["content"][0]["text"]
    rules = request["content"][0]["text"].partition("## Rules for this source")[2]
    assert rules and rules in checker["initial_events"][0]["description"]
    ((number, comment, token),) = github.posted
    assert (number, token) == (42, "ghs_app") and "verdict: `approve`" in comment
    assert client.updated == [
        ("sesn_1", {"outcome": "satisfied", "issues": "42"}),
        ("sesn_review_2", {"outcome": "approve"}),
    ]
    assert outputs.read_text().endswith("approved=42\n")
    assert github.labeled == [] and client.sent == []


def test_review_findings_go_back_to_the_checker_before_a_fresh_reviewer_approves() -> (
    None
):
    client = FakeClient(
        [phase("idle_1"), phase("idle_2")],
        verdict=["CHANGES REQUESTED\n1. The 2026 edition says 81.2 cents.", "APPROVE"],
    )
    github = FakeGitHub()
    github.authored = [filed(30), filed(30, 42)]
    assert rate_check(client, github) == 42
    ((session, text),) = client.sent
    assert session == "sesn_1" and "81.2 cents" in text and "issue_write" in text
    assert client.archived == ["sesn_review_2", "sesn_review_3", "sesn_1"]
    assert [m for s, m in client.updated if s.startswith("sesn_review")] == [
        {"outcome": "changes requested"},
        {"outcome": "approve"},
    ]
    assert [c["agent"] for c in client.created] == [
        "toll_ratecheckaaa",
        *["toll_ratereview"] * 2,
    ]
    assert [
        verdict in body
        for (_, body, _), verdict in zip(
            github.posted, ["`changes requested`", "`approve`"], strict=True
        )
    ] == [True, True]


def test_findings_left_after_every_review_build_nothing(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    outputs = tmp_path / "outputs"
    monkeypatch.setenv("GITHUB_OUTPUT", str(outputs))
    rounds = dispatch.REVIEW_ROUNDS
    client = FakeClient(
        [phase(f"idle_{n}") for n in range(1, rounds + 1)],
        verdict=["CHANGES REQUESTED\n1. Still wrong."] * rounds,
    )
    github = FakeGitHub()
    github.authored = [filed(30), filed(30, 42)]
    with pytest.raises(SystemExit, match=f"findings after {rounds} reviews"):
        rate_check(client, github)
    assert len(client.sent) == rounds - 1
    assert "approved=" not in outputs.read_text()
    assert client.archived == [
        *(f"sesn_review_{n}" for n in range(2, rounds + 2)),
        "sesn_1",
    ]


@pytest.mark.parametrize(
    ("author", "title", "requester", "admitted"),
    [
        ("app/tollchat-factory", "[rates] AAA cost rose", "github-actions[bot]", True),
        ("app/tollchat-factory", "Loader drops rows", "github-actions[bot]", False),
        (OWNER, "[rates] AAA cost rose", "github-actions[bot]", False),
        ("app/tollchat-factory", "[rates] AAA cost rose", BOT, False),
        (
            "app/tollchat-factory",
            "[deps] Upgrade dependencies",
            "github-actions[bot]",
            True,
        ),
        (OWNER, "[deps] Upgrade dependencies", "github-actions[bot]", False),
        (
            "app/tollchat-factory",
            "[cves] Fix vulnerable dependencies",
            "github-actions[bot]",
            True,
        ),
        ("app/tollchat-factory", "[heal] I-66 moved", "github-actions[bot]", True),
        ("app/tollchat-alarms", "[heal] I-66 moved", "github-actions[bot]", False),
    ],
)
def test_the_workflow_starts_only_rate_issues_the_factory_app_wrote(
    author: str, title: str, requester: str, admitted: bool
) -> None:
    github = FakeGitHub({**issue(author), "title": title})
    assert (start(github, FakeClient(), requester) == "sesn_1") is admitted


def test_the_factory_builds_an_issue_its_own_app_filed_only_when_the_owner_labels_it() -> (
    None
):
    client = FakeClient()
    assert start(FakeGitHub(issue("app/tollchat-factory")), client, OWNER) == "sesn_1"
    github = FakeGitHub(issue("app/tollchat-factory"))
    assert start(github, client, BOT) is None
    assert "only `rhprasad0` can start the factory" in github.posted[0][1]


@pytest.mark.parametrize(
    "command", [["start", "--requested-by", OWNER], ["watch", "--session-id", "sesn_1"]]
)
def test_start_and_watch_still_need_an_issue(command: list[str]) -> None:
    with pytest.raises(SystemExit):
        dispatch.main(["--repo", REPO, *command])


@pytest.mark.parametrize(
    ("kind", "title", "marker"),
    [
        ("deps", "[deps] Upgrade dependencies", "--cooldown 7"),
        ("cves", "[cves] Fix vulnerable dependencies", "no 7-day"),
    ],
)
def test_an_order_files_one_work_order_as_the_app(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, kind: str, title: str, marker: str
) -> None:
    outputs = tmp_path / "outputs"
    monkeypatch.setenv("GITHUB_OUTPUT", str(outputs))
    github = FakeGitHub()
    other = (
        "[cves] Fix vulnerable dependencies"
        if kind == "deps"
        else "[deps] Upgrade dependencies"
    )
    github.open_issues = [{"number": 5, "title": other}]
    assert (
        dispatch.run_order(kind, github=github, tokens=FakeTokens(), factory_login=BOT)
        == 900
    )
    ((filed, body, token),) = github.created
    assert filed == title and token == "ghs_app"
    assert "## Done when" in body and marker in body
    assert github.authors == ["app/tollchat-factory"]
    assert outputs.read_text() == "filed=900\n"


@pytest.mark.parametrize("kind", ["deps", "cves"])
def test_an_order_fails_while_its_work_order_is_open(kind: str) -> None:
    github = FakeGitHub()
    github.open_issues = [{"number": 5, "title": dispatch.ORDERS[kind][0]}]
    with pytest.raises(SystemExit, match="#5 is still open"):
        dispatch.run_order(kind, github=github, tokens=FakeTokens(), factory_login=BOT)
    assert github.created == []


@pytest.mark.parametrize(
    ("author", "title", "body", "merged"),
    [
        ("app/tollchat-factory", dispatch.DEPS_TITLE, dispatch.DEPS_BODY, True),
        (OWNER, dispatch.DEPS_TITLE, dispatch.DEPS_BODY, False),
        ("app/tollchat-factory", "[rates] AAA cost rose", dispatch.DEPS_BODY, False),
        ("app/tollchat-factory", dispatch.DEPS_TITLE, "Bump one package.", False),
        ("app/tollchat-factory", dispatch.CVES_TITLE, dispatch.CVES_BODY, True),
        (OWNER, dispatch.CVES_TITLE, dispatch.CVES_BODY, False),
        ("app/tollchat-factory", dispatch.CVES_TITLE, dispatch.DEPS_BODY, False),
    ],
)
def test_the_factory_merges_only_its_own_work_orders_once_ci_passes(
    author: str, title: str, body: str, merged: bool
) -> None:
    github = built(checks=[[check("v2-loader", "pending")], PASSING])
    github.issue_data = {**issue(author), "title": title, "body": body}
    report = watch(FakeClient([phase("idle_1")]), github)
    assert "Outcome: **success**" in report
    assert github.merged == ([(801, HEAD, "ghs_app")] if merged else [])
    assert ("merged https://" in report) is merged


def test_a_failed_merge_is_reported_and_leaves_the_pull_request_open() -> None:
    github = built(checks=[PASSING])
    github.issue_data = {
        **issue("app/tollchat-factory"),
        "title": dispatch.DEPS_TITLE,
        "body": dispatch.DEPS_BODY,
    }
    github.merge_error = "the base branch was modified"
    report = watch(FakeClient([phase("idle_1")]), github)
    assert "Outcome: **success**" in report
    assert "merging it failed: the base branch was modified" in report


def test_a_blocked_reply_to_failing_ci_reports_blocked() -> None:
    github = built(pr=pr(), checks=[failing("development-plan")])
    client = FakeClient([phase("idle_1"), phase("idle_2")])
    client.on_send = lambda: client.messages.update(
        sesn_1="Blocked: Ryan must move the shared-package baseline."
    )
    report = watch(client, github)
    assert "Outcome: **blocked**" in report and "only Ryan can take" in report
    assert len(client.sent) == 1
