import os
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, cast

import boto3
import psycopg

from dashboard import ingest, migrate, web
from dashboard.alarm_issues import http_api
from dashboard.analytics import (
    DEFAULT_WORKSPACE_ID,
    HttpAnalyticsClient,
    managed_agents_client,
)

CA_BUNDLE = Path(__file__).resolve().parent.parent / "rds-ca-bundle.pem"


def connect(user: str) -> psycopg.Connection:
    host = os.environ["DB_HOST"]
    rds = cast(Any, boto3.client("rds"))  # pyright: ignore[reportUnknownMemberType]
    return psycopg.connect(
        host=host,
        port=5432,
        dbname=os.environ["DB_NAME"],
        user=user,
        password=rds.generate_db_auth_token(
            DBHostname=host, Port=5432, DBUsername=user
        ),
        sslmode="verify-full",
        sslrootcert=str(CA_BUNDLE),
        connect_timeout=5,
    )


def ingest_handler(event: object, context: object) -> dict[str, int | None]:
    ssm = cast(Any, boto3.client("ssm"))  # pyright: ignore[reportUnknownMemberType]
    key, api_key = (
        ssm.get_parameter(Name=os.environ[name], WithDecryption=True)["Parameter"][
            "Value"
        ]
        for name in ("ADMIN_KEY_PARAMETER", "API_KEY_PARAMETER")
    )
    with connect(os.environ["DB_WRITER"]) as connection:
        migrate.apply(connection)
        result = ingest.run(
            HttpAnalyticsClient(key),
            connection,
            agents_client=managed_agents_client(api_key),
            github=http_api(""),
            now=datetime.now(UTC),
            workspace_id=os.environ.get("FACTORY_WORKSPACE_ID") or DEFAULT_WORKSPACE_ID,
        )
    counts = {
        "usage_rows": result.usage_rows,
        "cost_rows": result.cost_rows,
        "agents": result.agents,
        "sessions": result.sessions,
        "issues": result.issues,
        "pulls": result.pulls,
    }
    print(f"ingested {counts}")
    if result.issues is None:
        raise RuntimeError("skipped GitHub; everything else was saved")
    return counts


def web_handler(event: dict[str, Any], context: object) -> dict[str, Any]:
    status, body, content_type = web.respond(
        lambda: connect(os.environ["DB_READER"]),
        event.get("rawPath") or "/",
        event.get("rawQueryString") or "",
        datetime.now(UTC),
    )
    return {
        "statusCode": status,
        "headers": {
            "content-type": f"{content_type}; charset=utf-8",
            "cache-control": "max-age=300" if status == 200 else "no-store",
        },
        "body": body,
    }
