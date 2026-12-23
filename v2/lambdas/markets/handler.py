"""Scheduled publisher: build markets.json from the pricing views and put it on the site."""

from __future__ import annotations

import logging
import os
from datetime import UTC, datetime
from typing import TYPE_CHECKING, Any, cast

import boto3

from markets import snapshot

if TYPE_CHECKING:
    from psycopg import Connection

logger = logging.getLogger()
logger.setLevel(logging.INFO)

CA_BUNDLE_PATH = os.path.join(os.path.dirname(__file__), "rds-ca-bundle.pem")
STATEMENT_TIMEOUT_MS = 240_000


def _connect(*, host: str, port: int, dbname: str, user: str) -> Connection[Any]:
    import psycopg

    rds = cast(Any, boto3.client("rds"))  # pyright: ignore[reportUnknownMemberType]
    token = cast(
        str,
        rds.generate_db_auth_token(DBHostname=host, Port=port, DBUsername=user),
    )
    return psycopg.connect(
        host=host,
        port=port,
        dbname=dbname,
        user=user,
        password=token,
        sslmode="verify-full",
        sslrootcert=CA_BUNDLE_PATH,
        options=f"-c statement_timeout={STATEMENT_TIMEOUT_MS} -c default_transaction_read_only=on",
    )


def handler(_event: dict[str, Any], _context: object) -> dict[str, object]:
    now = datetime.now(UTC)
    try:
        with _connect(
            host=os.environ["DB_HOST"],
            port=int(os.environ["DB_PORT"]),
            dbname=os.environ["DB_NAME"],
            user=os.environ["DB_USER"],
        ) as connection:
            document = snapshot.build_snapshot(connection, now)
        body = snapshot.dumps(document).encode("utf-8")
        s3 = cast(Any, boto3.client("s3"))  # pyright: ignore[reportUnknownMemberType]
        s3.put_object(
            Bucket=os.environ["MARKETS_BUCKET"],
            Key=os.environ["MARKETS_KEY"],
            Body=body,
            ContentType="application/json; charset=utf-8",
            CacheControl="public, max-age=60",
        )
    except Exception as error:
        logger.error("MARKETS_REFRESH_FAILED type=%s", type(error).__name__)
        raise
    seconds = (datetime.now(UTC) - now).total_seconds()
    logger.info("MARKETS_REFRESH_SUCCEEDED bytes=%d seconds=%.1f", len(body), seconds)
    return {"bytes": len(body), "seconds": round(seconds, 1)}
