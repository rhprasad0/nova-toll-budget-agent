"""Audit every current corpus document into silver, then promote gold.

Each run writes both tables on an audit branch, checks what it wrote, and only
then points main at it, so silver never shows a half-written or unaudited run.
A document passes when its catalog meets the full schema and its provenance
agrees with the object; otherwise it is quarantined with its problems.
gold.documents is then rebuilt from the published silver.documents rows that a
commuter would ask about, recording the silver snapshot it came from.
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
)

TABLE = "silver.documents"
QUARANTINE = "silver.quarantine"
GOLD = "gold.documents"
BRANCH = "audit"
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
    schema = table.schema().as_arrow()
    if table.current_snapshot() is None:
        table.append(schema.empty_table())
    table.overwrite(pa.Table.from_pylist(rows, schema=schema), branch=BRANCH)


def staged_keys(table: Table) -> list[tuple[str, str]]:
    table.refresh()
    snapshot = table.snapshot_by_name(BRANCH)
    assert snapshot is not None
    scanned = table.scan(
        snapshot_id=snapshot.snapshot_id, selected_fields=("key", "version_id")
    ).to_arrow()
    return [
        (str(key), str(version))
        for key, version in zip(
            scanned["key"].to_pylist(), scanned["version_id"].to_pylist(), strict=True
        )
    ]


def promote(catalog: Catalog, silver: Table, passed: list[dict[str, Any]]) -> str:
    published = silver.current_snapshot()
    assert published is not None
    gold = catalog.load_table(GOLD)
    rows = [
        {**row, "silver_snapshot_id": published.snapshot_id}
        for row in passed
        if row.get("commuter") is True
    ]
    gold.overwrite(pa.Table.from_pylist(rows, schema=gold.schema().as_arrow()))
    snapshot = gold.current_snapshot()
    return (
        f"Promoted {len(rows)} commuter documents to {GOLD}, snapshot "
        f"{snapshot and snapshot.snapshot_id}, from silver snapshot "
        f"{published.snapshot_id}."
    )


def publish(s3: S3, bucket: str, catalog: Catalog, publishers: dict[str, Any]) -> str:
    passed, quarantined = documents(s3, bucket, publishers)
    tables = {TABLE: passed, QUARANTINE: quarantined}
    loaded = {name: catalog.load_table(name) for name in tables}
    for name, rows in tables.items():
        stage(loaded[name], rows)
    written = [pair for table in loaded.values() for pair in staged_keys(table)]
    expected = [
        (row["key"], row["version_id"]) for rows in tables.values() for row in rows
    ]
    keys = [key for key, _ in written]
    if sorted(written) != sorted(expected) or len(keys) != len(set(keys)):
        raise SystemExit(
            f"Audit failed: the {BRANCH} branch holds {len(written)} documents, "
            f"{len(set(keys))} distinct, but bronze has {len(expected)} current "
            "versions. Nothing was published."
        )
    for table in loaded.values():
        table.manage_snapshots().set_current_snapshot(ref_name=BRANCH).remove_branch(
            BRANCH
        ).commit()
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
    return "\n".join(lines) + "\n"


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--bucket", required=True)
    parser.add_argument("--table-bucket-arn", required=True)
    parser.add_argument("--summary", type=Path)
    args = parser.parse_args(argv)
    catalog = load_catalog(
        "s3tables",
        type="rest",
        uri=f"https://s3tables.{REGION}.amazonaws.com/iceberg",
        warehouse=args.table_bucket_arn,
        **{
            "rest.sigv4-enabled": "true",
            "rest.signing-name": "s3tables",
            "rest.signing-region": REGION,
        },
    )
    s3 = boto3.client("s3", region_name=REGION)  # pyright: ignore[reportUnknownMemberType]
    report = publish(s3, args.bucket, catalog, load_publishers())
    if args.summary:
        with args.summary.open("a") as handle:
            handle.write(report)
    print(report)
    return 0


if __name__ == "__main__":
    sys.exit(main())
