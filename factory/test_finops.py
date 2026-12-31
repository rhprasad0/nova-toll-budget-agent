from datetime import date
from typing import Any

import pytest

from factory import finops

type Json = Any

NOVEMBER = date(2026, 11, 1)
RDS = "Amazon Relational Database Service"


def group(service: str, usage: str, amount: str) -> dict[str, Any]:
    return {
        "Keys": [service, usage],
        "Metrics": {"UnblendedCost": {"Amount": amount, "Unit": "USD"}},
    }


def bucket(
    month: str, *groups: dict[str, Any], estimated: bool = False
) -> dict[str, Any]:
    return {
        "TimePeriod": {"Start": f"{month}-01"},
        "Estimated": estimated,
        "Groups": list(groups),
    }


class FakeCostExplorer:
    def __init__(self, *pages: list[Any]) -> None:
        self.pages = pages
        self.queries: list[dict[str, Any]] = []

    def get_cost_and_usage(self, **query: Json) -> dict[str, Any]:
        self.queries.append(query)
        page = len(self.queries) - 1
        more = page + 1 < len(self.pages)
        return {
            "ResultsByTime": self.pages[page],
            **({"NextPageToken": f"page-{page + 1}"} if more else {}),
        }


def development() -> finops.Account:
    client = FakeCostExplorer(
        [
            bucket("2026-09"),
            bucket("2026-10", group(RDS, "USE1-Storage", "10.004")),
            bucket("2026-11", group(RDS, "USE1-Storage", "12.504")),
        ],
        [
            bucket(
                "2026-11",
                group(RDS, "USE1-Backup", "0.504"),
                group("Private Vendor Product", "secret-usage", "2"),
                group("AWS Lambda", "bad|type\n", "-0.001"),
                estimated=True,
            )
        ],
    )
    account = finops.collect(client, "development", NOVEMBER)
    first, second = client.queries
    assert first["TimePeriod"] == {"Start": "2026-09-01", "End": "2026-12-01"}
    assert first["Filter"]["Dimensions"]["Values"] == ["903859731897"]
    assert second["NextPageToken"] == "page-1"
    return account


def production() -> finops.Account:
    client = FakeCostExplorer(
        [
            bucket("2026-10", group("AWS WAF", "WebACL", "5")),
            bucket("2026-11", group("AWS WAF", "WebACL", "4")),
        ]
    )
    return finops.collect(client, "production", NOVEMBER)


def test_a_report_totals_both_accounts_across_pages() -> None:
    figures, tables = finops.report([development(), production()])
    assert figures["months"] == ["2026-09", "2026-10", "2026-11"]
    assert figures["accounts"]["development"]["total"] == ["0.00", "10.00", "15.01"]
    assert figures["accounts"]["production"]["total"] == ["0.00", "5.00", "4.00"]
    assert figures["total"] == ["0.00", "15.00", "19.01"]
    assert figures["accounts"]["development"]["services"] == {
        RDS: ["0.00", "10.00", "13.01"],
        "Other AWS services": ["0.00", "0.00", "2.00"],
    }
    assert "| Both | $0.00 | $15.00 | $19.01 | +$4.00 |" in tables
    assert "| Production | $0.00 | $5.00 | $4.00 | -$1.00 |" in tables
    assert "marks 2026-11 as estimated" in tables
    assert "USE1-Backup" not in tables


def test_a_report_names_no_unlisted_service_or_account() -> None:
    figures, tables = finops.report([development(), production()])
    for text in (str(figures), tables):
        for private in ("Private Vendor", "secret-usage", "bad|type", "903859731897"):
            assert private not in text


def test_a_month_without_spend_fails() -> None:
    client = FakeCostExplorer([bucket("2026-11")])
    with pytest.raises(SystemExit, match="no production spend for 2026-11"):
        finops.collect(client, "production", NOVEMBER)


def test_only_a_closed_month_is_reported() -> None:
    assert finops.closed_month("", date(2027, 1, 5)) == date(2026, 12, 1)
    assert finops.closed_month("2026-11", date(2026, 12, 31)) == NOVEMBER
    for month in ("2026-12", "2027-01", "2026-1", "$(id)"):
        with pytest.raises(SystemExit):
            finops.closed_month(month, date(2026, 12, 31))
