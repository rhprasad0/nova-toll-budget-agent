# /// script
# requires-python = ">=3.13"
# dependencies = ["boto3==1.43.72"]
# ///
"""Turn one closed month of AWS spend into the figures and tables of a public report.

`collect` reads one account's Cost Explorer with that account's credentials. `report`
joins the accounts, so every published total comes from here and none from the agent.
Only months, amounts, usage types and the service names the public cost dashboard
already shows leave this script.
"""

import argparse
import json
import re
import runpy
from collections import defaultdict
from datetime import UTC, date, datetime, timedelta
from decimal import Decimal
from pathlib import Path
from typing import Any

type CostExplorer = Any
type Account = dict[str, Any]

COSTS = runpy.run_path(
    str(Path(__file__).resolve().parents[1] / "v2/lambdas/publisher/costs.py")
)
ACCOUNTS: dict[str, str] = COSTS["ACCOUNTS"]
SERVICES: frozenset[str] = COSTS["SERVICES"]
OTHER_SERVICE = "Other AWS services"
OTHER_USAGE = "Other"
USAGE_TYPE = re.compile(r"[A-Za-z0-9][A-Za-z0-9:._/ -]{0,79}")
MONTHS = 3
CENT = Decimal("0.01")
SHOWN = Decimal(1)


def month_before(first: date) -> date:
    return (first - timedelta(days=1)).replace(day=1)


def closed_month(text: str, today: date) -> date:
    if not text:
        return month_before(today.replace(day=1))
    if not re.fullmatch(r"\d{4}-\d{2}", text):
        raise SystemExit("Give the month as YYYY-MM.")
    first = date.fromisoformat(f"{text}-01")
    if first >= today.replace(day=1):
        raise SystemExit(f"{text} is not over yet; report on a closed month.")
    return first


def collect(client: CostExplorer, environment: str, month: date) -> Account:
    firsts = [month]
    while len(firsts) < MONTHS:
        firsts.insert(0, month_before(firsts[0]))
    months = [f"{first:%Y-%m}" for first in firsts]
    spend: dict[tuple[str, str], list[Decimal]] = defaultdict(
        lambda: [Decimal(0)] * MONTHS
    )
    estimated: set[str] = set()
    seen: set[str] = set()
    query: dict[str, Any] = {
        "TimePeriod": {
            "Start": firsts[0].isoformat(),
            "End": (month + timedelta(days=32)).replace(day=1).isoformat(),
        },
        "Granularity": "MONTHLY",
        "Metrics": ["UnblendedCost"],
        "Filter": {
            "Dimensions": {"Key": "LINKED_ACCOUNT", "Values": [ACCOUNTS[environment]]}
        },
        "GroupBy": [
            {"Type": "DIMENSION", "Key": "SERVICE"},
            {"Type": "DIMENSION", "Key": "USAGE_TYPE"},
        ],
    }
    while True:
        reply = client.get_cost_and_usage(**query)
        for bucket in reply["ResultsByTime"]:
            name = bucket["TimePeriod"]["Start"][:7]
            position = months.index(name)
            if bucket["Estimated"]:
                estimated.add(name)
            for group in bucket["Groups"]:
                service, usage = group["Keys"]
                metric = group["Metrics"]["UnblendedCost"]
                if metric["Unit"] != "USD":
                    raise SystemExit("Cost Explorer returned a currency besides USD.")
                if service not in SERVICES:
                    service, usage = OTHER_SERVICE, OTHER_USAGE
                elif not USAGE_TYPE.fullmatch(usage):
                    usage = OTHER_USAGE
                spend[service, usage][position] += Decimal(metric["Amount"])
                seen.add(name)
        token = reply.get("NextPageToken")
        if not token:
            break
        query["NextPageToken"] = token
    if months[-1] not in seen:
        raise SystemExit(f"Cost Explorer has no {environment} spend for {months[-1]}.")
    return {
        "environment": environment,
        "months": months,
        "estimated": sorted(estimated),
        "spend": [
            {"service": service, "usage_type": usage, "usd": [str(a) for a in amounts]}
            for (service, usage), amounts in sorted(spend.items())
        ],
    }


def added(rows: list[list[Decimal]]) -> list[Decimal]:
    return [sum(column, Decimal(0)) for column in zip(*rows, strict=True)]


def rounded(amount: Decimal) -> Decimal:
    return amount.quantize(CENT) + 0


def cents(amounts: list[Decimal]) -> list[str]:
    return [str(rounded(amount)) for amount in amounts]


def dollars(amount: Decimal) -> str:
    shown = rounded(amount)
    return f"-${-shown:,}" if shown < 0 else f"${shown:,}"


def change(amounts: list[Decimal]) -> str:
    moved = rounded(amounts[-1]) - rounded(amounts[-2])
    return dollars(moved) if moved <= 0 else f"+{dollars(moved)}"


def table(
    heading: str, months: list[str], rows: list[tuple[str, list[Decimal]]]
) -> str:
    lines = [
        f"| {heading} | {' | '.join(months)} | Change |",
        f"| --- |{' ---: |' * (MONTHS + 1)}",
    ]
    lines += [
        f"| {name} | {' | '.join(map(dollars, amounts))} | {change(amounts)} |"
        for name, amounts in rows
    ]
    return "\n".join(lines)


def report(accounts: list[Account]) -> tuple[dict[str, Any], str]:
    """The figures the agent reads, in cents, and the tables the issue opens with."""
    if [account["environment"] for account in accounts] != list(ACCOUNTS):
        raise SystemExit(f"Give one file each for {', '.join(ACCOUNTS)}, in order.")
    months: list[str] = accounts[0]["months"]
    if any(account["months"] != months for account in accounts):
        raise SystemExit("The accounts cover different months.")
    estimated = sorted(
        {month for account in accounts for month in account["estimated"]}
    )
    figures: dict[str, Any] = {
        "months": months,
        "currency": "USD",
        "estimated_months": estimated,
        "accounts": {},
    }
    totals: list[tuple[str, list[Decimal]]] = []
    sections: list[str] = []
    for account in accounts:
        environment = account["environment"]
        usage = [
            (row["service"], row["usage_type"], [Decimal(a) for a in row["usd"]])
            for row in account["spend"]
        ]
        services = sorted(
            (
                (name, added([amounts for s, _, amounts in usage if s == name]))
                for name in {service for service, _, _ in usage}
            ),
            key=lambda row: (-row[1][-1], row[0]),
        )
        usage.sort(key=lambda row: (-row[2][-1], row[0], row[1]))
        total = added([amounts for _, amounts in services])
        totals.append((environment.capitalize(), total))
        figures["accounts"][environment] = {
            "total": cents(total),
            "services": {
                name: cents(amounts)
                for name, amounts in services
                if any(abs(amount) >= CENT for amount in amounts)
            },
            "usage_types": [
                {"service": service, "usage_type": kind, "usd": cents(amounts)}
                for service, kind, amounts in usage
                if any(abs(amount) >= CENT for amount in amounts)
            ],
        }
        large = [
            (f"{service}: `{kind}`", amounts)
            for service, kind, amounts in usage
            if any(abs(amount) >= SHOWN for amount in amounts)
        ]
        shown = [
            row for row in services if any(abs(amount) >= CENT for amount in row[1])
        ]
        sections.append(
            f"<details><summary>{environment.capitalize()} by service and usage type"
            f"</summary>\n\n{table('Service', months, shown)}\n\n"
            f"Usage types that reached {dollars(SHOWN)} in a month:\n\n"
            f"{table('Usage type', months, large)}\n\n</details>"
        )
    both = added([amounts for _, amounts in totals])
    figures["total"] = cents(both)
    settled = (
        f"AWS still marks {', '.join(estimated)} as estimated, so those figures can move."
        if estimated
        else "AWS marks these months as final."
    )
    tables = "\n\n".join(
        [
            f"## AWS spend in {months[-1]}",
            table("Account", months, [*totals, ("Both", both)]),
            f"Unblended cost from Cost Explorer, after credits. {settled}",
            *sections,
        ]
    )
    return figures, tables


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(dest="command", required=True)
    collecting = commands.add_parser("collect")
    collecting.add_argument("--environment", choices=ACCOUNTS, required=True)
    collecting.add_argument("--month", default="", help="YYYY-MM; last month if empty")
    collecting.add_argument("--output", type=Path, required=True)
    reporting = commands.add_parser("report")
    reporting.add_argument("accounts", type=Path, nargs="+")
    reporting.add_argument("--figures", type=Path, required=True)
    reporting.add_argument("--tables", type=Path, required=True)
    args = parser.parse_args()
    if args.command == "collect":
        import boto3

        month = closed_month(args.month, datetime.now(UTC).date())
        client: CostExplorer = boto3.client("ce", region_name="us-east-1")  # pyright: ignore[reportUnknownMemberType]
        args.output.write_text(json.dumps(collect(client, args.environment, month)))
        return
    figures, tables = report([json.loads(path.read_text()) for path in args.accounts])
    args.figures.write_text(json.dumps(figures))
    args.tables.write_text(tables)


if __name__ == "__main__":
    main()
