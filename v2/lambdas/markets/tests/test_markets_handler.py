"""The scheduled publisher, with only AWS faked."""

import json
import logging
from datetime import UTC, datetime, timedelta
from typing import Any
from unittest.mock import Mock

import psycopg
import pytest

from lambdas.markets import handler
from markets.contract import validate

DATABASE = "nova_toll_v2_bootstrap_test"
ENVIRONMENT = {
    "DB_HOST": "db.example",
    "DB_PORT": "5432",
    "DB_NAME": "nova_toll_development",
    "DB_USER": "pricing_reader_development",
    "MARKETS_BUCKET": "site-bucket",
    "MARKETS_KEY": "releases/live/markets.json",
}


@pytest.fixture
def aws(monkeypatch: pytest.MonkeyPatch) -> dict[str, Mock]:
    for name, value in ENVIRONMENT.items():
        monkeypatch.setenv(name, value)
    clients = {"rds": Mock(), "s3": Mock()}
    clients["rds"].generate_db_auth_token.return_value = "short-lived-token"
    monkeypatch.setattr(handler.boto3, "client", clients.__getitem__)
    return clients


@pytest.mark.live
def test_a_run_publishes_a_valid_snapshot_from_the_database(
    aws: dict[str, Mock], monkeypatch: pytest.MonkeyPatch
) -> None:
    connect = psycopg.connect
    requested: dict[str, Any] = {}

    def disposable(**arguments: str | int) -> psycopg.Connection[Any]:
        requested.update(arguments)
        return connect(dbname=DATABASE, options=str(arguments["options"]))

    monkeypatch.setattr(psycopg, "connect", disposable)
    started = datetime.now(UTC)
    result = handler.handler({}, None)

    assert requested["password"] == "short-lived-token"
    assert requested["sslmode"] == "verify-full"
    assert requested["sslrootcert"].endswith("rds-ca-bundle.pem")
    assert "default_transaction_read_only=on" in requested["options"]
    assert {requested[key] for key in ("host", "port", "dbname", "user")} == {
        "db.example",
        5432,
        "nova_toll_development",
        "pricing_reader_development",
    }

    aws["s3"].put_object.assert_called_once()
    stored = aws["s3"].put_object.call_args.kwargs
    assert (stored["Bucket"], stored["Key"]) == (
        "site-bucket",
        "releases/live/markets.json",
    )
    assert stored["ContentType"] == "application/json; charset=utf-8"
    assert stored["CacheControl"] == "public, max-age=60"
    document = validate(json.loads(stored["Body"]))
    generated = datetime.fromisoformat(str(document["generated_at"]))
    assert document["simulated"] is False
    assert timedelta(seconds=-1) <= generated - started < timedelta(minutes=1)
    assert result["bytes"] == len(stored["Body"])


def test_a_failed_run_keeps_the_last_snapshot_and_hides_the_detail(
    aws: dict[str, Mock],
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    monkeypatch.setattr(
        psycopg, "connect", Mock(side_effect=psycopg.OperationalError("secret-host"))
    )
    with (
        caplog.at_level(logging.INFO),
        pytest.raises(psycopg.OperationalError),
    ):
        handler.handler({}, None)
    aws["s3"].put_object.assert_not_called()
    assert [record.getMessage() for record in caplog.records] == [
        "MARKETS_REFRESH_FAILED type=OperationalError"
    ]
