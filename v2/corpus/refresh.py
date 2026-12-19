"""Make the development corpus match sources.json, the URLs it tracks.

Each URL maps to the catalog fields known when it was listed, usually none. A
listed URL the corpus lacks is fetched and written with those fields. One whose
PDF bytes or visible HTML text changed gets a new version that keeps its catalog
except the summary. Silver quarantines both, and the quarantine agent completes
them from the document. A document no longer listed is retired, unless the one that
supersedes it is broken. Listing it again with a status restores it.

A URL that fails to fetch, or now serves something that does not look like an edit
of the same document, is broken: it is tried again after a pause, and the stored
copy stays as it was. --outcome writes what is still broken for the dispatcher to
heal.

--moved checks a proposed list of changes instead, and writes nothing: it says
whether every change only moves a tracked document to a new address that serves the
same content as the stored copy.
"""

import argparse
import hashlib
import html
import http.client
import json
import os
import re
import sys
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

import boto3
from botocore.exceptions import ClientError

from corpus.writer import (
    HERE,
    S3,
    Pacer,
    Refused,
    Result,
    current_catalog,
    desired_catalog,
    existing_objects,
    fetch,
    load_publishers,
    publisher_of,
    put_catalog,
    put_document,
    run,
    stem,
)

RETRY_SECONDS = 1200
HIDDEN = re.compile(
    r"<!--.*?-->|<(script|style|noscript|template|svg|nav|footer)\b.*?</\1\s*>",
    re.I | re.S,
)
TAG = re.compile(r"</?[a-zA-Z!][^>]*>")


@dataclass
class Report:
    tracked: int
    added: list[str] = field(default_factory=list[str])
    changed: list[str] = field(default_factory=list[str])
    retired: list[str] = field(default_factory=list[str])
    broken: dict[str, str] = field(default_factory=dict[str, str])


def visible_text(body: bytes, ignore: list[str]) -> str:
    shown = HIDDEN.sub(" ", body.decode("utf-8", "replace"))
    lines = (" ".join(html.unescape(part).split()) for part in TAG.split(shown))
    text = "\n".join(line for line in lines if line)
    for pattern in ignore:
        text = re.sub(pattern, "", text, flags=re.MULTILINE)
    return " ".join(text.split())


def contents(
    s3: S3, bucket: str, key: str, body: bytes, ext: str, ignore: list[str]
) -> tuple[str, str]:
    digest = hashlib.sha256(body).hexdigest()
    stored = s3.head_object(Bucket=bucket, Key=key)["Metadata"].get("sha256", "")
    if not key.endswith(f".{ext}"):
        raise Refused(f"type changed from {key} to {ext}")
    if stored == digest or ext == "pdf":
        return stored, digest
    page = s3.get_object(Bucket=bucket, Key=key)["Body"].read()
    return visible_text(page, ignore), visible_text(body, ignore)


def edited(
    s3: S3,
    bucket: str,
    url: str,
    key: str,
    fetched: tuple[bytes, str, str],
    publishers: dict[str, dict[str, Any]],
) -> bool:
    body, ext, final = fetched
    ignore = publishers[publisher_of(url, publishers)[0]].get("ignore", [])
    before, after = contents(s3, bucket, key, body, ext, ignore)
    if before == after:
        return False
    if len(after) * 2 < len(before):
        raise Refused(
            f"text shrank from {len(before)} to {len(after)} characters, "
            "which may be an error page"
        )
    if final != url:
        raise Refused(f"redirects to different content at {final}")
    return True


def moved(
    s3: S3,
    bucket: str,
    changes: list[dict[str, Any]],
    publishers: dict[str, dict[str, Any]],
) -> bool:
    known = existing_objects(s3, bucket)
    pacer = Pacer()
    for change in changes:
        replaced = change.get("replaces", [])
        if "add" not in change or len(replaced) != 1 or stem(replaced[0]) not in known:
            return False
        url = str(change["add"])
        old = known[stem(replaced[0])]["key"]
        if any(
            (current_catalog(s3, bucket, found["key"]) or {}).get("status")
            == "superseded"
            for found in (known[stem(replaced[0])], known.get(stem(url)))
            if found
        ):
            return False
        try:
            name, delay = publisher_of(url, publishers)
            if name != publisher_of(replaced[0], publishers)[0]:
                return False
            pacer.wait(urlsplit(url).hostname or "", delay)
            body, ext, final = fetch(url, publishers)
            before, after = contents(
                s3,
                bucket,
                old,
                body,
                ext,
                publishers[name].get("ignore", []),
            )
        except (Refused, OSError, http.client.HTTPException) as error:
            print(f"{url}: {type(error).__name__}: {error}")
            return False
        if final != url or not after or before != after:
            return False
    return bool(changes)


def check(
    s3: S3,
    bucket: str,
    urls: list[str],
    sources: dict[str, dict[str, Any]],
    publishers: dict[str, dict[str, Any]],
    known: dict[str, dict[str, str]],
    report: Report,
) -> None:
    pacer = Pacer()
    for url in urls:
        report.broken.pop(url, None)
        current = known.get(stem(url))
        listed = dict(sources[url])
        listed["supersedes"] = [
            old for old in listed.get("supersedes", []) if stem(old) in known
        ]
        proposal = {"action": "add", "url": url, "catalog": listed}
        try:
            catalog = desired_catalog(proposal, None, publishers, known)
            stored = current and current_catalog(s3, bucket, current["key"])
            retired = bool(stored) and stored.get("status") == "superseded"
            if retired and "status" not in catalog:
                raise Refused(
                    "tracked, but its catalog says superseded: drop it from "
                    "sources.json, or list it there with a status to restore it"
                )
            pacer.wait(urlsplit(url).hostname or "", publisher_of(url, publishers)[1])
            fetched = fetch(url, publishers)
            changed = not current or edited(
                s3, bucket, url, current["key"], fetched, publishers
            )
            if stored:
                catalog = {**catalog, **stored}
                if retired:
                    catalog["status"] = listed["status"]
            if changed:
                if stored:
                    catalog.pop("summary", None)
                put_document(
                    s3, bucket, Result(url, "refresh"), fetched[0], fetched[1], known
                )
            elif stored and not retired:
                continue
            put_catalog(s3, bucket, known[stem(url)], catalog)
        except (
            Refused,
            ClientError,
            OSError,
            ValueError,
            http.client.HTTPException,
        ) as error:
            report.broken[url] = f"{type(error).__name__}: {error}"
            continue
        (report.changed if current else report.added).append(url)


def refresh(
    s3: S3,
    bucket: str,
    sources: dict[str, dict[str, Any]],
    publishers: dict[str, dict[str, Any]],
) -> Report:
    report = Report(len(sources))
    known = existing_objects(s3, bucket)
    tracked = {stem(url) for url in sources}
    check(s3, bucket, list(sources), sources, publishers, known, report)
    if report.broken:
        time.sleep(RETRY_SECONDS)
        check(s3, bucket, list(report.broken), sources, publishers, known, report)
    awaiting = {
        stem(old) for url in report.broken for old in sources[url].get("supersedes", [])
    }
    proposals: list[dict[str, Any]] = []
    for name, found in known.items():
        if name in tracked or name in awaiting:
            continue
        if current_catalog(s3, bucket, found["key"]) is None:
            continue
        metadata = s3.head_object(Bucket=bucket, Key=found["key"])["Metadata"]
        url = metadata.get("source-url", "")
        try:
            publisher_of(url, publishers)
        except Refused as error:
            report.broken[url or found["key"]] = f"could not be retired: {error}"
            continue
        proposals.append({"action": "retire", "url": url})
    for result in run(proposals, s3, bucket, publishers):
        if result.error:
            report.broken[result.url] = f"could not be retired: {result.error}"
        elif result.catalog == "written":
            report.retired.append(result.url)
    return report


def summary(report: Report) -> str:
    lines = ["## Corpus refresh", "", f"Checked {report.tracked} tracked URLs.", ""]
    for name in ("added", "changed", "retired"):
        urls: list[str] = getattr(report, name)
        lines += [f"- {name}: {len(urls)}", *(f"  - {url}" for url in urls)]
    lines.append(f"- broken: {len(report.broken)}")
    if report.broken:
        lines += ["", "| Broken URL | Error |", "| --- | --- |"]
        lines += [
            f"| {url} | {error.replace('|', '/')} |"
            for url, error in report.broken.items()
        ]
    return "\n".join(lines) + "\n"


def outcome(s3: S3, bucket: str, report: Report) -> dict[str, Any]:
    known = existing_objects(s3, bucket)
    broken: list[dict[str, str | None]] = []
    for url, error in report.broken.items():
        found = known.get(stem(url))
        stored = found and s3.head_object(Bucket=bucket, Key=found["key"])["Metadata"]
        broken.append(
            {
                "url": url,
                "error": error,
                "stored_copy_from": stored["retrieved-at"] if stored else None,
            }
        )
    return {"tracked": report.tracked, "broken": broken}


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--bucket", required=True)
    parser.add_argument("--sources", type=Path, default=HERE / "sources.json")
    parser.add_argument("--summary", type=Path)
    parser.add_argument("--outcome", type=Path)
    parser.add_argument("--moved", type=Path)
    args = parser.parse_args(argv)
    s3 = boto3.client("s3", region_name="us-east-1")  # pyright: ignore[reportUnknownMemberType]
    if args.moved:
        changes = json.loads(args.moved.read_text())["changes"]
        same = moved(s3, args.bucket, changes, load_publishers())
        print(f"moved={json.dumps(same)}")
        if path := os.environ.get("GITHUB_OUTPUT"):
            with open(path, "a") as handle:
                handle.write(f"moved={json.dumps(same)}\n")
        return 0
    report = refresh(
        s3, args.bucket, json.loads(args.sources.read_text()), load_publishers()
    )
    text = summary(report)
    if args.summary:
        with args.summary.open("a") as handle:
            handle.write(text)
    print(text)
    if args.outcome:
        args.outcome.write_text(json.dumps(outcome(s3, args.bucket, report)))
        return 0
    return 1 if report.broken else 0


if __name__ == "__main__":
    sys.exit(main())
