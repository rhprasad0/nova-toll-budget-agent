"""Audit every current corpus document into silver, then promote gold.

Each run writes both tables into audit copies, checks what it wrote, and only
then publishes exactly that data, so silver never shows a half-written or
unaudited run. The audit copies stand in for an Iceberg branch, which S3 Tables
replication does not support.
A document passes when its catalog meets the full schema and its provenance
agrees with the object; otherwise it is quarantined with its problems.
gold.documents is then rebuilt from the published silver.documents rows that
in_gold accepts, recording the silver snapshot it came from.

--outcome writes the documents quarantined since the last acknowledged hand-off
(--acknowledge records it once the workflow has handed them off): those
whose problems are all in the catalog go to the quarantine agent, and the rest
to a person. --repaired names the documents the agent was given; that run
publishes nothing if any other document changed or a repaired one got a new
version, and sends repaired documents still quarantined to a person.
"""

import argparse
import base64
import binascii
import json
import sys
from pathlib import Path
from typing import Any

import boto3
import jsonschema
import pyarrow as pa
from pyiceberg.catalog import Catalog, load_catalog
from pyiceberg.table import Table

from corpus.writer import (
    PREFIX,
    S3,
    SCHEMA,
    Refused,
    current_catalog,
    load_publishers,
    publisher_of,
    stem,
)

TABLE = "silver.documents"
QUARANTINE = "silver.quarantine"
GOLD = "gold.documents"
AUDIT = {TABLE: "silver.documents_audit", QUARANTINE: "silver.quarantine_audit"}
HANDED_OFF = "tollchat.handed-off-snapshot"
DISPATCH_LIMIT = 60_000
REGION = "us-east-1"
JSON_COLUMNS = ("facilities", "supersedes")
PROVENANCE = ("source-url", "retrieved-at", "sha256")
VALIDATOR = jsonschema.Draft202012Validator(SCHEMA)


def audit(
    s3: S3, bucket: str, key: str, version_id: str, publishers: dict[str, Any]
) -> tuple[dict[str, Any] | None, list[str]]:
    head = s3.head_object(
        Bucket=bucket, Key=key, VersionId=version_id, ChecksumMode="ENABLED"
    )
    metadata = head.get("Metadata", {})
    problems = [
        f"metadata: {name} is missing" for name in PROVENANCE if name not in metadata
    ]
    try:
        checksum = base64.b64decode(head.get("ChecksumSHA256", ""), validate=True).hex()
    except binascii.Error:
        checksum = ""
    if "sha256" in metadata and checksum != metadata["sha256"]:
        problems.append("metadata: sha256 does not match the object's checksum")
    if "source-url" in metadata and key.rsplit(".", 1)[0] != stem(
        metadata["source-url"]
    ):
        problems.append("metadata: key is not the source-url's key")
    catalog = current_catalog(s3, bucket, key, VersionId=version_id)
    if catalog is None:
        return None, [*problems, "catalog: missing"]
    errors: list[jsonschema.ValidationError] = list(VALIDATOR.iter_errors(catalog))  # pyright: ignore[reportUnknownMemberType]
    problems += sorted(f"catalog: {error.message}" for error in errors)
    try:
        publisher, _ = publisher_of(metadata.get("source-url", ""), publishers)
    except Refused as error:
        problems.append(f"metadata: {error}")
    else:
        if catalog.get("publisher") != publisher:
            problems.append(f"catalog: publisher is not {publisher}")
    return catalog, problems


def documents(
    s3: S3, bucket: str, publishers: dict[str, Any]
) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    passed: list[dict[str, Any]] = []
    quarantined: list[dict[str, Any]] = []
    for page in s3.get_paginator("list_object_versions").paginate(
        Bucket=bucket, Prefix=PREFIX
    ):
        for version in page.get("Versions", []):
            if not version["IsLatest"]:
                continue
            key, version_id = version["Key"], version["VersionId"]
            catalog, problems = audit(s3, bucket, key, version_id, publishers)
            if problems or catalog is None:
                quarantined.append(
                    {
                        "key": key,
                        "version_id": version_id,
                        "problems": json.dumps(problems),
                    }
                )
                continue
            for column in JSON_COLUMNS:
                if column in catalog:
                    catalog[column] = json.dumps(catalog[column])
            passed.append({"key": key, "version_id": version_id, **catalog})
    return passed, quarantined


def stage(table: Table, rows: list[dict[str, Any]]) -> None:
    table.overwrite(pa.Table.from_pylist(rows, schema=table.schema().as_arrow()))


def staged_keys(table: Table) -> list[tuple[str, str]]:
    table.refresh()
    scanned = table.scan(selected_fields=("key", "version_id")).to_arrow()
    return [
        (str(key), str(version))
        for key, version in zip(
            scanned["key"].to_pylist(), scanned["version_id"].to_pylist(), strict=True
        )
    ]


def in_gold(row: dict[str, Any]) -> bool:
    return row.get("commuter") is True and row.get("status") != "superseded"


def promote(catalog: Catalog, silver: Table, passed: list[dict[str, Any]]) -> str:
    published = silver.current_snapshot()
    assert published is not None
    gold = catalog.load_table(GOLD)
    rows = [
        {**row, "silver_snapshot_id": published.snapshot_id}
        for row in passed
        if in_gold(row)
    ]
    gold.overwrite(pa.Table.from_pylist(rows, schema=gold.schema().as_arrow()))
    snapshot = gold.current_snapshot()
    return (
        f"Promoted {len(rows)} current commuter documents to {GOLD}, snapshot "
        f"{snapshot and snapshot.snapshot_id}, from silver snapshot "
        f"{published.snapshot_id}."
    )


def states(
    tables: dict[str, list[dict[str, Any]]],
) -> dict[str, tuple[str, dict[str, Any]]]:
    return {
        row["key"]: (name, {k: v for k, v in row.items() if v is not None})
        for name, rows in tables.items()
        for row in rows
    }


def published(table: Table, snapshot_id: int | None = None) -> list[dict[str, Any]]:
    if table.current_snapshot() is None:
        return []
    return table.scan(snapshot_id=snapshot_id).to_arrow().to_pylist()


def handed_off(table: Table) -> list[dict[str, Any]]:
    snapshot = table.properties.get(HANDED_OFF)
    return published(table, int(snapshot)) if snapshot else []


def acknowledge(catalog: Catalog, snapshot_id: int) -> None:
    table = catalog.load_table(QUARANTINE)
    with table.transaction() as transaction:
        transaction.set_properties({HANDED_OFF: str(snapshot_id)})


def changes(
    before: dict[str, tuple[str, dict[str, Any]]],
    after: dict[str, tuple[str, dict[str, Any]]],
    repaired: dict[str, str],
) -> list[str]:
    found: list[str] = []
    for key in sorted(set(before) | set(after) | set(repaired)):
        if key in repaired:
            version = after.get(key, ("", {}))[1].get("version_id")
            if version != repaired[key]:
                found.append(f"{key}: version {repaired[key]} is now {version}")
        elif before.get(key) != after.get(key):
            found.append(
                f"{key}: changed, but it was not given to the quarantine agent"
            )
    return found


def handoff(row: dict[str, Any]) -> dict[str, Any]:
    return {**row, "problems": json.loads(row["problems"])}


def publish(
    s3: S3,
    bucket: str,
    catalog: Catalog,
    publishers: dict[str, Any],
    repaired: dict[str, str] | None = None,
) -> tuple[str, dict[str, Any]]:
    passed, quarantined = documents(s3, bucket, publishers)
    tables = {TABLE: passed, QUARANTINE: quarantined}
    loaded = {name: catalog.load_table(name) for name in tables}
    previous = {name: published(table) for name, table in loaded.items()}
    seen = {(row["key"], row["version_id"]) for row in handed_off(loaded[QUARANTINE])}
    if repaired is not None:
        changed = changes(states(previous), states(tables), repaired)
        if changed:
            raise SystemExit(
                "Audit failed: the repair run changed documents it should not have. "
                "Nothing was published.\n" + "\n".join(f"- {line}" for line in changed)
            )
    staging = {name: catalog.load_table(AUDIT[name]) for name in tables}
    for name, rows in tables.items():
        stage(staging[name], rows)
    written = [pair for table in staging.values() for pair in staged_keys(table)]
    expected = [
        (row["key"], row["version_id"]) for rows in tables.values() for row in rows
    ]
    keys = [key for key, _ in written]
    if sorted(written) != sorted(expected) or len(keys) != len(set(keys)):
        raise SystemExit(
            f"Audit failed: the audit tables hold {len(written)} documents, "
            f"{len(set(keys))} distinct, but bronze has {len(expected)} current "
            "versions. Nothing was published."
        )
    for name, table in loaded.items():
        table.overwrite(staging[name].scan().to_arrow())
    lines: list[str] = []
    for (name, table), noun in zip(
        loaded.items(), ("Wrote", "Quarantined"), strict=True
    ):
        snapshot = table.current_snapshot()
        lines.append(
            f"{noun} {len(tables[name])} documents in {name}, snapshot "
            f"{snapshot and snapshot.snapshot_id}."
        )
    lines.append(promote(catalog, loaded[TABLE], passed))
    lines += [
        f"- {row['key']}: {'; '.join(json.loads(row['problems']))}"
        for row in quarantined
    ]
    new = [
        handoff(row)
        for row in quarantined
        if (row["key"], row["version_id"]) not in seen
    ]
    outcome: dict[str, Any] = {
        "repair": [
            row
            for row in new
            if all(p.startswith("catalog: ") for p in row["problems"])
        ],
        "person": [
            row
            for row in new
            if not all(p.startswith("catalog: ") for p in row["problems"])
        ],
    }
    outcome["person"] += [
        handoff(row) for row in quarantined if row["key"] in (repaired or {})
    ]
    if len(json.dumps(outcome["repair"])) > DISPATCH_LIMIT:
        outcome["person"] += outcome["repair"]
        outcome["repair"] = []
    snapshot = loaded[QUARANTINE].current_snapshot()
    outcome["snapshot"] = snapshot and snapshot.snapshot_id
    return "\n".join(lines) + "\n", outcome


def lakehouse(table_bucket_arn: str) -> Catalog:
    return load_catalog(
        "s3tables",
        type="rest",
        uri=f"https://s3tables.{REGION}.amazonaws.com/iceberg",
        warehouse=table_bucket_arn,
        **{
            "rest.sigv4-enabled": "true",
            "rest.signing-name": "s3tables",
            "rest.signing-region": REGION,
        },
    )


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--bucket", required=True)
    parser.add_argument("--table-bucket-arn", required=True)
    parser.add_argument("--summary", type=Path)
    parser.add_argument("--repaired", type=Path)
    parser.add_argument("--outcome", type=Path)
    parser.add_argument("--acknowledge", type=int)
    args = parser.parse_args(argv)
    catalog = lakehouse(args.table_bucket_arn)
    if args.acknowledge is not None:
        acknowledge(catalog, args.acknowledge)
        return 0
    s3 = boto3.client("s3", region_name=REGION)  # pyright: ignore[reportUnknownMemberType]
    repaired = (
        {row["key"]: row["version_id"] for row in json.loads(args.repaired.read_text())}
        if args.repaired
        else None
    )
    report, outcome = publish(s3, args.bucket, catalog, load_publishers(), repaired)
    if args.outcome:
        args.outcome.write_text(json.dumps(outcome, indent=2) + "\n")
    if args.summary:
        with args.summary.open("a") as handle:
            handle.write(report)
    print(report)
    return 0


if __name__ == "__main__":
    sys.exit(main())
