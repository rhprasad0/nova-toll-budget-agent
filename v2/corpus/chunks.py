"""Chunk and embed gold.documents, then load the chunks into pgvector.

The chunks table is derived from gold and can be rebuilt at any time, so each
run replaces all of it in one transaction: a failed run leaves the previous
chunks in place, and documents dropped from gold disappear. Documents with no
text layer are listed in the summary and skipped.

--question loads nothing; it prints the stored chunks nearest to the question.
chunks_setup.sql creates the database and role this connects as. libpq's PG*
variables choose the server, and the password is an RDS IAM token.
"""

import argparse
import io
import json
import os
import sys
from bisect import bisect_right
from collections.abc import Callable, Iterator
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from typing import Any, NamedTuple

import boto3
import psycopg
from botocore.config import Config
from psycopg.rows import class_row
from pyiceberg.catalog import Catalog
from pypdf import PdfReader

from corpus.refresh import visible_text
from corpus.silver import GOLD, REGION, lakehouse
from corpus.writer import S3

MODEL = "amazon.titan-embed-text-v2:0"
DIMENSIONS = 1024
CHARACTERS_PER_TOKEN = 4
WINDOW = 500 * CHARACTERS_PER_TOKEN
OVERLAP = 50 * CHARACTERS_PER_TOKEN
WORKERS = 8
NEAREST = 5
TABLE = """
CREATE TABLE IF NOT EXISTS corpus.chunks (
  key text NOT NULL,
  version_id text NOT NULL,
  chunk integer NOT NULL,
  page integer,
  text text NOT NULL,
  embedding vector(1024) NOT NULL,
  title text,
  publisher text,
  source_url text NOT NULL,
  PRIMARY KEY (key, chunk)
)
"""
COPY = """
COPY corpus.chunks
  (key, version_id, chunk, page, text, embedding, title, publisher, source_url)
FROM STDIN
"""
SEARCH = """
SELECT title, page, source_url, text, key, version_id,
  1 - (embedding <=> %(question)s::vector) AS similarity
FROM corpus.chunks
ORDER BY embedding <=> %(question)s::vector, key, chunk
LIMIT %(limit)s
"""


class Found(NamedTuple):
    title: str
    page: int | None
    source_url: str
    text: str
    key: str
    version_id: str
    similarity: float


type Connect = Callable[[], psycopg.Connection[Any]]
type Embed = Callable[[str], list[float]]


def pages(key: str, body: bytes) -> list[str]:
    if key.endswith(".pdf"):
        found = [page.extract_text() for page in PdfReader(io.BytesIO(body)).pages]
    else:
        found = [visible_text(body, [])]
    return [
        " ".join(text.replace("\0", " ").encode("utf-8", "ignore").decode().split())
        for text in found
    ]


def windows(text: str) -> Iterator[tuple[int, str]]:
    start = 0
    while start < len(text):
        end = start + WINDOW
        if end >= len(text):
            yield start, text[start:]
            return
        space = text.rfind(" ", start + OVERLAP + 1, end + 1)
        end = end if space < 0 else space
        yield start, text[start:end]
        start = text.find(" ", end - OVERLAP, end) + 1 or end - OVERLAP


def chunks(key: str, body: bytes) -> list[tuple[int | None, str]]:
    starts: list[int] = []
    numbers: list[int] = []
    text = ""
    for number, page in enumerate(pages(key, body), 1):
        if page:
            text += " " if text else ""
            starts.append(len(text))
            numbers.append(number)
            text += page
    return [
        (
            numbers[bisect_right(starts, start) - 1] if key.endswith(".pdf") else None,
            window,
        )
        for start, window in windows(text)
    ]


def read(
    s3: S3, bucket: str, catalog: Catalog
) -> tuple[list[dict[str, Any]], list[str]]:
    rows: list[dict[str, Any]] = []
    textless: list[str] = []
    for document in catalog.load_table(GOLD).scan().to_arrow().to_pylist():
        key, version_id = document["key"], document["version_id"]
        stored = s3.get_object(Bucket=bucket, Key=key, VersionId=version_id)
        found = chunks(key, stored["Body"].read())
        if not found:
            textless.append(f"{key}: {document['title']}")
        rows += [
            {
                "key": key,
                "version_id": version_id,
                "chunk": number,
                "page": page,
                "text": text,
                "title": document["title"],
                "publisher": document["publisher"],
                "source_url": stored["Metadata"]["source-url"],
            }
            for number, (page, text) in enumerate(found)
        ]
    return rows, textless


def load(s3: S3, bucket: str, catalog: Catalog, embed: Embed, connect: Connect) -> str:
    rows, textless = read(s3, bucket, catalog)
    if not rows:
        raise SystemExit(f"{GOLD} has no text to embed. Nothing was loaded.")
    with connect() as connection:
        connection.execute(TABLE)
    with ThreadPoolExecutor(WORKERS) as pool:
        vectors = list(pool.map(embed, [row["text"] for row in rows]))
    with connect() as connection, connection.cursor() as cursor:
        cursor.execute("DELETE FROM corpus.chunks")
        with cursor.copy(COPY) as copy:
            for row, vector in zip(rows, vectors, strict=True):
                copy.write_row(
                    (
                        row["key"],
                        row["version_id"],
                        row["chunk"],
                        row["page"],
                        row["text"],
                        json.dumps(vector),
                        row["title"],
                        row["publisher"],
                        row["source_url"],
                    )
                )
    lines = [
        f"Loaded {len(rows)} chunks from {len({row['key'] for row in rows})} documents."
    ]
    if textless:
        lines.append(f"Skipped {len(textless)} documents with no text:")
        lines += [f"- {line}" for line in textless]
    return "\n".join(lines) + "\n"


def nearest(
    question: str, embed: Embed, connect: Connect, limit: int = NEAREST
) -> list[Found]:
    with connect() as connection, connection.cursor(row_factory=class_row(Found)) as c:
        return c.execute(
            SEARCH, {"question": json.dumps(embed(question)), "limit": limit}
        ).fetchall()


def answer(found: list[Found]) -> str:
    return "".join(
        f"{number}. {chunk.title}{f', page {chunk.page}' if chunk.page else ''} "
        f"({chunk.similarity:.3f}) {chunk.source_url}\n\n   {chunk.text}\n\n"
        for number, chunk in enumerate(found, 1)
    )


def titan() -> Embed:
    client = boto3.client(  # pyright: ignore[reportUnknownMemberType]
        "bedrock-runtime",
        region_name=REGION,
        config=Config(
            max_pool_connections=WORKERS,
            retries={"mode": "adaptive", "max_attempts": 10},
        ),
    )

    def embed(text: str) -> list[float]:
        response = client.invoke_model(
            modelId=MODEL,
            body=json.dumps(
                {"inputText": text, "dimensions": DIMENSIONS, "normalize": True}
            ),
        )
        return json.loads(response["body"].read())["embedding"]

    return embed


def rds() -> psycopg.Connection[Any]:
    client = boto3.client("rds", region_name=REGION)  # pyright: ignore[reportUnknownMemberType]
    return psycopg.connect(
        password=client.generate_db_auth_token(
            DBHostname=os.environ["PGHOST"],
            Port=int(os.environ["PGPORT"]),
            DBUsername=os.environ["PGUSER"],
        ),
        connect_timeout=10,
    )


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--bucket", required=True)
    parser.add_argument("--table-bucket-arn", required=True)
    parser.add_argument("--question")
    parser.add_argument("--summary", type=Path)
    args = parser.parse_args(argv)
    if args.question:
        report = answer(nearest(args.question, titan(), rds))
    else:
        s3 = boto3.client("s3", region_name=REGION)  # pyright: ignore[reportUnknownMemberType]
        report = load(s3, args.bucket, lakehouse(args.table_bucket_arn), titan(), rds)
    if args.summary:
        with args.summary.open("a") as handle:
            handle.write(report)
    print(report)
    return 0


if __name__ == "__main__":
    sys.exit(main())
