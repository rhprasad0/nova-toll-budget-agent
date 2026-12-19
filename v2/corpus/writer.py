"""Write proposed documents and their catalog annotations to the corpus bucket.

It fetches every document itself, except for retire and repair, which rewrite
only the catalog of a document already in the corpus. A catalog may be partial here: field types
and values are checked, but silver.py enforces the required fields and
quarantines what is missing. Objects go first and catalogs second: indexers
start from the catalog, and a rerun finishes whatever an earlier run left.
"""

import argparse
import hashlib
import http.client
import json
import sys
import time
import urllib.request
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path
from typing import IO, Any
from urllib.parse import urlsplit

import boto3
import jsonschema
from botocore.exceptions import ClientError

HERE = Path(__file__).resolve().parent
PREFIX = "documents/"
ANNOTATION = "catalog"
ACTIONS = ("add", "update", "retire", "repair")
MAX_BYTES = 64 * 1024 * 1024
DELAY = 2.0
TIMEOUT = 120
SCHEMA: dict[str, Any] = json.loads((HERE / "catalog.schema.json").read_text())
PARTIAL: dict[str, Any] = {**SCHEMA, "required": []}
AGENT = "Mozilla/5.0 (compatible; tollchat-corpus-writer/1.0; portfolio project; +https://github.com/rhprasad0/nova-toll-budget-agent)"

type S3 = Any


class Refused(Exception):
    pass


@dataclass
class Result:
    url: str
    action: str
    key: str = ""
    object: str = "skipped"
    catalog: str = "skipped"
    error: str = ""
    detail: dict[str, Any] = field(default_factory=dict[str, Any])


def load_publishers(path: Path = HERE / "publishers.json") -> dict[str, dict[str, Any]]:
    publishers = json.loads(path.read_text())
    hosts = [host for entry in publishers.values() for host in entry["hosts"]]
    if len(hosts) != len(set(hosts)):
        raise ValueError("a host belongs to more than one publisher")
    return publishers


def publisher_of(url: str, publishers: dict[str, dict[str, Any]]) -> tuple[str, float]:
    parts = urlsplit(url)
    for name, entry in publishers.items():
        if parts.scheme == "https" and parts.hostname in entry["hosts"]:
            return name, float(entry.get("delay", DELAY))
    raise Refused(f"not an allowlisted https host: {url}")


def stem(url: str) -> str:
    return f"{PREFIX}{urlsplit(url).hostname}/{hashlib.sha256(url.encode()).hexdigest()[:16]}"


def check_proposals(
    proposals: list[dict[str, Any]], publishers: dict[str, dict[str, Any]]
) -> None:
    urls = [proposal["url"] for proposal in proposals]
    if len(urls) != len(set(urls)):
        raise ValueError("a URL is proposed more than once")
    for proposal in proposals:
        if proposal.get("action") not in ACTIONS:
            raise ValueError(f"unknown action for {proposal.get('url')}")
        publisher_of(proposal["url"], publishers)
        if proposal["action"] != "retire":
            catalog = {**proposal["catalog"], "publisher": "x"}
            catalog["supersedes"] = [
                stem(url) + ".pdf" for url in catalog.get("supersedes", [])
            ]
            jsonschema.validate(catalog, PARTIAL)


class Pacer:
    def __init__(self) -> None:
        self.last: dict[str, float] = {}

    def wait(self, host: str, delay: float) -> None:
        pause = self.last.get(host, -delay) + delay - time.monotonic()
        if pause > 0:
            time.sleep(pause)
        self.last[host] = time.monotonic()


class Redirects(urllib.request.HTTPRedirectHandler):
    def __init__(self, publishers: dict[str, dict[str, Any]]) -> None:
        self.publishers = publishers

    def redirect_request(
        self,
        req: urllib.request.Request,
        fp: IO[bytes],
        code: int,
        msg: str,
        headers: http.client.HTTPMessage,
        newurl: str,
    ) -> urllib.request.Request | None:
        if (
            publisher_of(newurl, self.publishers)[0]
            != publisher_of(req.full_url, self.publishers)[0]
        ):
            raise Refused(f"redirect leaves the publisher: {newurl}")
        return super().redirect_request(req, fp, code, msg, headers, newurl)


def fetch(url: str, publishers: dict[str, dict[str, Any]]) -> tuple[bytes, str, str]:
    opener = urllib.request.build_opener(Redirects(publishers))
    request = urllib.request.Request(url, headers={"User-Agent": AGENT})
    with opener.open(request, timeout=TIMEOUT) as response:
        final = response.geturl()
        content_type = response.headers.get_content_type()
        body = response.read(MAX_BYTES + 1)
    if len(body) > MAX_BYTES:
        raise Refused(f"larger than {MAX_BYTES} bytes")
    if body.startswith(b"%PDF-"):
        return body, "pdf", final
    if (
        content_type == "text/html"
        and body.removeprefix(b"\xef\xbb\xbf").lstrip()[:1] == b"<"
    ):
        return body, "html", final
    raise Refused(f"neither a PDF nor an HTML page ({content_type})")


def existing_objects(s3: S3, bucket: str) -> dict[str, dict[str, str]]:
    found: dict[str, dict[str, str]] = {}
    for page in s3.get_paginator("list_objects_v2").paginate(
        Bucket=bucket, Prefix=PREFIX
    ):
        for item in page.get("Contents", []):
            found[item["Key"].rsplit(".", 1)[0]] = {
                "key": item["Key"],
                "etag": item["ETag"],
            }
    return found


def current_catalog(
    s3: S3, bucket: str, key: str, **version: str
) -> dict[str, Any] | None:
    try:
        got = s3.get_object_annotation(
            Bucket=bucket, Key=key, AnnotationName=ANNOTATION, **version
        )
    except ClientError as error:
        if error.response.get("Error", {}).get("Code") == "NoSuchAnnotation":
            return None
        raise
    return json.loads(got["AnnotationPayload"].read())


def put_document(
    s3: S3,
    bucket: str,
    result: Result,
    body: bytes,
    ext: str,
    known: dict[str, dict[str, str]],
) -> None:
    key = f"{stem(result.url)}.{ext}"
    put = s3.put_object(
        Bucket=bucket,
        Key=key,
        Body=body,
        ContentType="application/pdf" if ext == "pdf" else "text/html",
        ChecksumAlgorithm="SHA256",
        Metadata={
            "source-url": result.url,
            "retrieved-at": datetime.now(UTC).strftime("%Y-%m-%dT%H:%M:%SZ"),
            "sha256": hashlib.sha256(body).hexdigest(),
        },
    )
    known[stem(result.url)] = {"key": key, "etag": put["ETag"]}
    result.key = key
    result.object = "written"


def put_catalog(
    s3: S3, bucket: str, target: dict[str, str], catalog: dict[str, Any]
) -> None:
    s3.put_object_annotation(
        Bucket=bucket,
        Key=target["key"],
        AnnotationName=ANNOTATION,
        AnnotationPayload=json.dumps(
            catalog, ensure_ascii=False, sort_keys=True
        ).encode(),
        ObjectIfMatch=target["etag"],
    )


def write_objects(
    s3: S3 | None,
    bucket: str,
    proposals: list[dict[str, Any]],
    publishers: dict[str, dict[str, Any]],
    known: dict[str, dict[str, str]],
) -> list[Result]:
    pacer = Pacer()
    results: list[Result] = []
    for proposal in proposals:
        result = Result(proposal["url"], proposal["action"])
        results.append(result)
        current = known.get(stem(result.url))
        result.key = current["key"] if current else ""
        if proposal["action"] in ("retire", "repair") or (
            s3 and proposal["action"] == "add" and current
        ):
            continue
        try:
            _, delay = publisher_of(result.url, publishers)
            pacer.wait(urlsplit(result.url).hostname or "", delay)
            body, ext, final = fetch(result.url, publishers)
        except (Refused, OSError, http.client.HTTPException) as error:
            result.object = "failed"
            result.error = f"{type(error).__name__}: {error}"
            continue
        digest = hashlib.sha256(body).hexdigest()
        result.detail = {"bytes": len(body), "type": ext, "final": final}
        if s3 is None:
            result.object = "fetched"
            continue
        try:
            if current:
                head = s3.head_object(Bucket=bucket, Key=current["key"])
                if head["Metadata"].get("sha256") == digest:
                    result.object = "unchanged"
                    continue
                if not current["key"].endswith(f".{ext}"):
                    raise Refused(f"type changed from {current['key']} to {ext}")
            put_document(s3, bucket, result, body, ext, known)
        except (Refused, ClientError) as error:
            result.object = "failed"
            result.error = f"{type(error).__name__}: {error}"
    return results


def desired_catalog(
    proposal: dict[str, Any],
    current: dict[str, Any] | None,
    publishers: dict[str, dict[str, Any]],
    known: dict[str, dict[str, str]],
) -> dict[str, Any]:
    if proposal["action"] == "retire":
        if current is None:
            raise Refused("retire needs an existing catalog")
        return {**current, "status": "superseded"}
    catalog = dict(proposal["catalog"])
    catalog["publisher"], _ = publisher_of(proposal["url"], publishers)
    supersedes: list[str] = []
    for url in catalog.pop("supersedes", []):
        target = known.get(stem(url))
        if target is None:
            raise Refused(f"supersedes a document not in the corpus: {url}")
        supersedes.append(target["key"])
    if supersedes:
        catalog["supersedes"] = supersedes
    jsonschema.validate(catalog, PARTIAL)
    return catalog


def write_catalogs(
    s3: S3,
    bucket: str,
    proposals: list[dict[str, Any]],
    results: list[Result],
    publishers: dict[str, dict[str, Any]],
    known: dict[str, dict[str, str]],
) -> None:
    for proposal, result in zip(proposals, results, strict=True):
        if result.object == "failed":
            continue
        target = known.get(stem(result.url))
        if target is None:
            result.catalog = "failed"
            result.error = "no document at this URL's key"
            continue
        result.key = target["key"]
        try:
            current = (
                None
                if result.object == "written"
                else current_catalog(s3, bucket, target["key"])
            )
            catalog = desired_catalog(proposal, current, publishers, known)
            if catalog == current:
                continue
            put_catalog(s3, bucket, target, catalog)
            result.catalog = "written"
        except (Refused, jsonschema.ValidationError, ClientError) as error:
            result.catalog = "failed"
            result.error = f"{type(error).__name__}: {error}".splitlines()[0]


def run(
    proposals: list[dict[str, Any]],
    s3: S3 | None,
    bucket: str,
    publishers: dict[str, dict[str, Any]],
) -> list[Result]:
    check_proposals(proposals, publishers)
    known = existing_objects(s3, bucket) if s3 else {}
    results = write_objects(s3, bucket, proposals, publishers, known)
    if s3:
        write_catalogs(s3, bucket, proposals, results, publishers, known)
    return results


def summary(results: list[Result], dry_run: bool) -> str:
    lines = [f"## Corpus writer{' (dry run)' if dry_run else ''}", ""]
    counts: dict[str, int] = {}
    for result in results:
        for name in ("object", "catalog"):
            label = f"{name} {getattr(result, name)}"
            counts[label] = counts.get(label, 0) + 1
    lines += [f"- {label}: {count}" for label, count in sorted(counts.items())]
    failed = [r for r in results if r.error]
    if failed:
        lines += ["", "### Failed", "", "| URL | Error |", "| --- | --- |"]
        lines += [f"| {r.url} | {r.error.replace('|', '/')} |" for r in failed]
    written = [r for r in results if "written" in (r.object, r.catalog)]
    if written:
        lines += [
            "",
            "### Written",
            "",
            "| Key | Object | Catalog | URL |",
            "| --- | --- | --- | --- |",
        ]
        lines += [f"| {r.key} | {r.object} | {r.catalog} | {r.url} |" for r in written]
    if dry_run:
        moved = [r for r in results if r.detail.get("final") not in (None, r.url)]
        if moved:
            lines += ["", "### Redirected", "", "| URL | Final URL |", "| --- | --- |"]
            lines += [f"| {r.url} | {r.detail['final']} |" for r in moved]
    return "\n".join(lines) + "\n"


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("proposals", type=Path)
    parser.add_argument("--bucket", required=True)
    parser.add_argument(
        "--dry-run",
        action="store_true",
        help="fetch and check every document; write nothing",
    )
    parser.add_argument("--summary", type=Path)
    args = parser.parse_args(argv)
    s3 = None if args.dry_run else boto3.client("s3", region_name="us-east-1")  # pyright: ignore[reportUnknownMemberType]
    results = run(
        json.loads(args.proposals.read_text()), s3, args.bucket, load_publishers()
    )
    report = summary(results, args.dry_run)
    if args.summary:
        with args.summary.open("a") as handle:
            handle.write(report)
    print(report)
    return 1 if any(r.error for r in results) else 0


if __name__ == "__main__":
    sys.exit(main())
