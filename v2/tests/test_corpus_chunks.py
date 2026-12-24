"""gold.documents into a disposable pgvector; only S3 and the embedding call are fake."""

import hashlib
import io
import os
import shutil
import subprocess
import time
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import psycopg
import pyarrow as pa
import pytest
from pyiceberg.catalog.sql import SqlCatalog
from pypdf import PdfWriter
from pypdf.generic import DecodedStreamObject, DictionaryObject, NameObject

from agent_tools import document_search
from corpus import chunks, silver
from tests.infrastructure_support import REPO_ROOT
from tests.test_corpus_writer import lakehouse

IMAGE = "pgvector/pgvector:0.8.1-pg17"
FEES = "documents/scc/fees.pdf"
FAQ = "documents/vdot/faq.html"
SCAN = "documents/scc/scan.pdf"


@pytest.fixture(scope="module")
def server() -> Iterator[dict[str, Any]]:
    host = os.environ.get("PGVECTOR_HOST")
    if host:
        yield {"host": host, "port": 5432}
        return
    docker = shutil.which("docker")
    if not docker or subprocess.run([docker, "info"], capture_output=True).returncode:
        pytest.skip("Set PGVECTOR_HOST or start Docker")

    def run(*arguments: str) -> str:
        return subprocess.run(
            [docker, *arguments], check=True, capture_output=True, text=True
        ).stdout.strip()

    container = run(
        "run",
        "--detach",
        "--rm",
        "--env=POSTGRES_HOST_AUTH_METHOD=trust",
        "--publish=127.0.0.1::5432",
        IMAGE,
    )
    try:
        port = run("port", container, "5432").rsplit(":", 1)[1]
        yield {"host": "127.0.0.1", "port": int(port)}
    finally:
        run("stop", container)


def when_ready(admin: dict[str, Any]) -> psycopg.Connection[Any]:
    deadline = time.monotonic() + 30
    while True:
        try:
            return psycopg.connect(**admin, dbname="postgres", autocommit=True)
        except psycopg.OperationalError:
            if time.monotonic() > deadline:
                raise
            time.sleep(0.5)


@pytest.fixture(scope="module")
def database(server: dict[str, Any]) -> Iterator[dict[str, Any]]:
    admin: dict[str, Any] = {**server, "user": "postgres"}
    with when_ready(admin) as owner:
        owner.execute("SELECT pg_advisory_lock(965)")
        owner.execute("DROP DATABASE IF EXISTS tollchat_documents WITH (FORCE)")
        for role in (
            "corpus_chunks_writer",
            "corpus_chunks_reader",
            "nova_toll_admin",
            "rds_iam",
        ):
            owner.execute(f"DROP ROLE IF EXISTS {role}")
        owner.execute("CREATE ROLE rds_iam")
        owner.execute("CREATE ROLE nova_toll_admin LOGIN CREATEDB CREATEROLE")
        owner.execute(
            "GRANT rds_iam TO nova_toll_admin WITH ADMIN TRUE, INHERIT FALSE, SET FALSE"
        )
        with psycopg.connect(**admin, dbname="template1") as template:
            template.execute("CREATE EXTENSION IF NOT EXISTS vector")
        for _ in range(2):
            subprocess.run(
                ["psql", "-X", "--file", str(REPO_ROOT / "v2/corpus/chunks_setup.sql")],
                check=True,
                env={
                    **os.environ,
                    "PGHOST": server["host"],
                    "PGPORT": str(server["port"]),
                    "PGUSER": "nova_toll_admin",
                    "PGDATABASE": "postgres",
                },
            )
        yield {
            **server,
            "user": "corpus_chunks_writer",
            "dbname": "tollchat_documents",
        }


def pdf(*pages: str) -> bytes:
    writer = PdfWriter()
    font = DictionaryObject(
        {
            NameObject("/Type"): NameObject("/Font"),
            NameObject("/Subtype"): NameObject("/Type1"),
            NameObject("/BaseFont"): NameObject("/Helvetica"),
        }
    )
    for text in pages:
        page = writer.add_blank_page(612, 792)
        page[NameObject("/Resources")] = DictionaryObject(
            {NameObject("/Font"): DictionaryObject({NameObject("/F1"): font})}
        )
        stream = DecodedStreamObject()
        stream.set_data(f"BT /F1 12 Tf 72 700 Td ({text}) Tj ET".encode())
        page[NameObject("/Contents")] = writer._add_object(stream)  # pyright: ignore[reportPrivateUsage]
    body = io.BytesIO()
    writer.write(body)
    return body.getvalue()


class Lake:
    def __init__(self, catalog: SqlCatalog) -> None:
        self.catalog = catalog
        self.bodies: dict[tuple[str, str], bytes] = {}

    def get_object(self, Bucket: str, Key: str, VersionId: str) -> dict[str, Any]:
        return {
            "Body": io.BytesIO(self.bodies[Key, VersionId]),
            "Metadata": {"source-url": f"https://example.gov/{Key}"},
        }

    def gold(self, documents: dict[str, bytes]) -> None:
        rows: list[dict[str, Any]] = []
        for key, body in documents.items():
            version = hashlib.sha256(body).hexdigest()[:8]
            self.bodies[key, version] = body
            rows.append(
                {
                    "key": key,
                    "version_id": version,
                    "title": f"Title of {key}",
                    "publisher": "SCC",
                    "effective_from": "2026-01-01",
                    "silver_snapshot_id": 1,
                }
            )
        table = self.catalog.load_table(silver.GOLD)
        table.overwrite(pa.Table.from_pylist(rows, schema=table.schema().as_arrow()))


@pytest.fixture
def lake(tmp_path: Path, foundation_development_plan: dict[str, Any]) -> Lake:
    return Lake(lakehouse(tmp_path, foundation_development_plan))


def embed(text: str) -> list[float]:
    vector = [0.001] * document_search.DIMENSIONS
    for word in text.lower().split():
        digest = hashlib.sha256(word.strip("?.,").encode()).digest()
        vector[int.from_bytes(digest[:4]) % document_search.DIMENSIONS] += 1
    return vector


def test_each_run_replaces_the_chunks_and_a_failed_run_keeps_them(
    lake: Lake, database: dict[str, Any]
) -> None:
    def connect() -> psycopg.Connection[Any]:
        return psycopg.connect(**database)

    def load(embedding: document_search.Embed = embed) -> str:
        return chunks.load(lake, "bucket", lake.catalog, embedding, connect)

    def stored() -> list[tuple[Any, ...]]:
        with connect() as connection:
            return connection.execute(
                "SELECT key, version_id, chunk, page, text, title, publisher,"
                " source_url, effective_from FROM corpus.chunks ORDER BY key, chunk"
            ).fetchall()

    filler = " ".join(f"clause{number}" for number in range(400))
    documents = {
        FEES: pdf("", f"Administrative fee schedule {filler}", f"Violation {filler}"),
        FAQ: b"<nav>Menu</nav><p>Motorcycles travel toll &amp; fee free</p>",
        SCAN: pdf(""),
    }
    lake.gold(documents)
    report = load()

    first = stored()
    fees = [row for row in first if row[0] == FEES]
    assert "Loaded 6 chunks from 2 documents." in report
    assert f"- {SCAN}: Title of {SCAN}" in report
    assert [(row[2], row[3]) for row in fees] == [
        (0, 2),
        (1, 2),
        (2, 2),
        (3, 3),
        (4, 3),
    ]
    assert fees[0][4].startswith("Administrative fee schedule clause0 ")
    assert fees[1][4].split()[0] in fees[0][4].split()
    assert "clause399 Violation clause0 " in fees[2][4]
    assert all(len(row[4]) <= chunks.WINDOW for row in first)
    (faq,) = (row for row in first if row[0] == FAQ)
    assert faq[2:] == (
        0,
        None,
        "Motorcycles travel toll & fee free",
        f"Title of {FAQ}",
        "SCC",
        f"https://example.gov/{FAQ}",
        "2026-01-01",
    )
    found = document_search.nearest("Do motorcycles travel free?", embed, connect, 2)
    assert (found[0].title, found[0].key) == (f"Title of {FAQ}", FAQ)
    assert found[0].similarity > found[1].similarity
    assert "Motorcycles travel toll & fee free" in chunks.answer(found)

    lake.gold({FEES: pdf("Changed fee")})

    def unavailable(text: str) -> list[float]:
        raise ConnectionError("Titan is unavailable")

    with pytest.raises(ConnectionError):
        load(unavailable)
    assert stored() == first
    with pytest.raises(psycopg.DataError):
        load(lambda text: [1.0])
    assert stored() == first

    load()
    ((key, version, chunk, page, text, *_),) = stored()
    assert (key, chunk, page, text) == (FEES, 0, 1, "Changed fee")
    assert version != fees[0][1]

    lake.gold({SCAN: documents[SCAN]})
    with pytest.raises(SystemExit, match="no text to embed"):
        load()
    assert [row[4] for row in stored()] == ["Changed fee"]


def test_windows_cover_the_text_with_overlap_and_cut_an_unbroken_run() -> None:
    text = "x" * (2 * chunks.WINDOW)
    cut = list(chunks.windows(text))
    assert [start for start, _ in cut] == [
        0,
        chunks.WINDOW - chunks.OVERLAP,
        2 * (chunks.WINDOW - chunks.OVERLAP),
    ]
    assert cut[-1][0] + len(cut[-1][1]) == len(text)
