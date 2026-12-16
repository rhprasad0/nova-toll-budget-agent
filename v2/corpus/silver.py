"""Rebuild silver.documents from the catalog of every current corpus document.

Each run replaces the whole table in one snapshot, so silver always matches
bronze. A document with no catalog yet is left out and listed.
"""

import argparse
import json
import sys
from pathlib import Path
from typing import Any

import boto3
import pyarrow as pa
from pyiceberg.catalog import Catalog, load_catalog

from corpus.writer import PREFIX, S3, current_catalog

TABLE = "silver.documents"
REGION = "us-east-1"
JSON_COLUMNS = ("facilities", "supersedes")


def documents(s3: S3, bucket: str) -> tuple[list[dict[str, Any]], list[str]]:
    rows: list[dict[str, Any]] = []
    uncataloged: list[str] = []
    for page in s3.get_paginator("list_object_versions").paginate(
        Bucket=bucket, Prefix=PREFIX
    ):
        for version in page.get("Versions", []):
            if not version["IsLatest"]:
                continue
            key, version_id = version["Key"], version["VersionId"]
            catalog = current_catalog(s3, bucket, key, VersionId=version_id)
            if catalog is None:
                uncataloged.append(key)
                continue
            for column in JSON_COLUMNS:
                if column in catalog:
                    catalog[column] = json.dumps(catalog[column])
            rows.append({"key": key, "version_id": version_id, **catalog})
    return rows, uncataloged


def publish(s3: S3, bucket: str, catalog: Catalog) -> str:
    rows, uncataloged = documents(s3, bucket)
    table = catalog.load_table(TABLE)
    table.overwrite(pa.Table.from_pylist(rows, schema=table.schema().as_arrow()))
    snapshot = table.current_snapshot()
    lines = [
        f"Wrote {len(rows)} documents to {TABLE}, snapshot {snapshot and snapshot.snapshot_id}.",
        *(f"- No catalog yet: {key}" for key in uncataloged),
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
    report = publish(s3, args.bucket, catalog)
    if args.summary:
        with args.summary.open("a") as handle:
            handle.write(report)
    print(report)
    return 0


if __name__ == "__main__":
    sys.exit(main())
