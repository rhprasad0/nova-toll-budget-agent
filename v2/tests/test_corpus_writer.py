import base64
import hashlib
import io
import json
import ssl
import threading
from collections.abc import Iterator
from datetime import UTC, datetime, timedelta
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any, cast
from urllib.parse import urlsplit

import pytest
from botocore.exceptions import ClientError
from cryptography import x509
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import ec
from cryptography.x509.oid import NameOID
from pyiceberg.catalog.sql import SqlCatalog
from pyiceberg.schema import Schema
from pyiceberg.types import IcebergType, NestedField

from corpus import refresh, silver, writer

PDF = b"%PDF-1.7 rate order"
HTML = b"\xef\xbb\xbf\r\n<!doctype html><title>FAQ</title>"
PAGES: dict[str, tuple[int, str, bytes]] = {
    "/order.pdf": (200, "application/pdf", PDF),
    "/faq": (200, "text/html; charset=utf-8", HTML),
    "/moved": (302, "/order.pdf", b""),
    "/away": (302, "https://example.org/x.pdf", b""),
    "/big.pdf": (200, "application/pdf", b"%PDF-" + b"0" * 64),
    "/image.png": (200, "image/png", b"\x89PNG"),
}


class Handler(BaseHTTPRequestHandler):
    def do_GET(self) -> None:
        status, kind, body = PAGES[self.path]
        self.send_response(status)
        self.send_header("Location" if status == 302 else "Content-Type", kind)
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, format: str, *args: object) -> None:
        pass


@pytest.fixture(scope="module")
def origin(tmp_path_factory: pytest.TempPathFactory) -> Iterator[tuple[str, Path]]:
    folder = tmp_path_factory.mktemp("tls")
    cert, key = folder / "cert.pem", folder / "key.pem"
    private = ec.generate_private_key(ec.SECP256R1())
    name = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, "localhost")])
    now = datetime.now(UTC)
    certificate = (
        x509.CertificateBuilder()
        .subject_name(name)
        .issuer_name(name)
        .public_key(private.public_key())
        .serial_number(x509.random_serial_number())
        .not_valid_before(now - timedelta(minutes=5))
        .not_valid_after(now + timedelta(days=1))
        .add_extension(
            x509.SubjectAlternativeName([x509.DNSName("localhost")]), critical=False
        )
        .add_extension(x509.BasicConstraints(ca=True, path_length=None), critical=True)
        .sign(private, hashes.SHA256())
    )
    cert.write_bytes(certificate.public_bytes(serialization.Encoding.PEM))
    key.write_bytes(
        private.private_bytes(
            serialization.Encoding.PEM,
            serialization.PrivateFormat.PKCS8,
            serialization.NoEncryption(),
        )
    )
    server = ThreadingHTTPServer(("localhost", 0), Handler)
    context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    context.minimum_version = ssl.TLSVersion.TLSv1_2
    context.load_cert_chain(cert, key)
    server.socket = context.wrap_socket(server.socket, server_side=True)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    yield f"https://localhost:{server.server_address[1]}", cert
    server.shutdown()


@pytest.fixture
def base(origin: tuple[str, Path], monkeypatch: pytest.MonkeyPatch) -> str:
    url, cert = origin
    monkeypatch.setenv("SSL_CERT_FILE", str(cert))
    monkeypatch.setattr(writer, "MAX_BYTES", 40)
    monkeypatch.setattr(writer, "DELAY", 0)
    return url


PUBLISHERS = {"scc": {"name": "SCC", "hosts": ["localhost"]}}


class FakeS3:
    def __init__(self) -> None:
        self.objects: dict[str, dict[str, Any]] = {}
        self.calls: list[str] = []
        self.listing = ""

    def get_paginator(self, name: str) -> "FakeS3":
        assert name in ("list_objects_v2", "list_object_versions")
        self.listing = name
        return self

    def paginate(self, Bucket: str, Prefix: str) -> list[dict[str, Any]]:
        found = [(k, o) for k, o in self.objects.items() if k.startswith(Prefix)]
        if self.listing == "list_object_versions":
            return [
                {
                    "Versions": [
                        {"Key": k, "VersionId": o["version"], "IsLatest": True}
                        for k, o in found
                    ]
                }
            ]
        return [{"Contents": [{"Key": k, "ETag": o["etag"]} for k, o in found]}]

    def head_object(
        self, Bucket: str, Key: str, VersionId: str = "", ChecksumMode: str = ""
    ) -> dict[str, Any]:
        found = self.objects[Key]
        assert VersionId in ("", found["version"])
        digest = hashlib.sha256(found["body"]).digest()
        return {
            "Metadata": found["metadata"],
            "ChecksumSHA256": base64.b64encode(digest).decode(),
        }

    def put_object(
        self,
        Bucket: str,
        Key: str,
        Body: bytes,
        ContentType: str,
        ChecksumAlgorithm: str,
        Metadata: dict[str, str],
    ) -> dict[str, str]:
        self.calls.append(f"put_object {Key}")
        etag = f'"{hashlib.md5(Body).hexdigest()}"'
        self.objects[Key] = {
            "body": Body,
            "type": ContentType,
            "metadata": Metadata,
            "etag": etag,
            "version": f"v{len(self.calls)}",
            "catalog": None,
        }
        return {"ETag": etag}

    def get_object(self, Bucket: str, Key: str) -> dict[str, Any]:
        return {"Body": io.BytesIO(self.objects[Key]["body"])}

    def get_object_annotation(
        self, Bucket: str, Key: str, AnnotationName: str, VersionId: str = ""
    ) -> dict[str, Any]:
        assert VersionId in ("", self.objects[Key]["version"])
        payload = self.objects[Key]["catalog"]
        if payload is None:
            raise ClientError(
                cast(
                    Any,
                    {
                        "Error": {"Code": "NoSuchAnnotation"},
                        "ResponseMetadata": {"HTTPStatusCode": 404},
                    },
                ),
                "GetObjectAnnotation",
            )
        return {"AnnotationPayload": io.BytesIO(payload)}

    def put_object_annotation(
        self,
        Bucket: str,
        Key: str,
        AnnotationName: str,
        AnnotationPayload: bytes,
        ObjectIfMatch: str,
    ) -> None:
        self.calls.append(f"put_object_annotation {Key}")
        assert AnnotationName == "catalog"
        if ObjectIfMatch != self.objects[Key]["etag"]:
            raise ClientError(
                cast(
                    Any,
                    {
                        "Error": {"Code": "PreconditionFailed"},
                        "ResponseMetadata": {"HTTPStatusCode": 412},
                    },
                ),
                "PutObjectAnnotation",
            )
        self.objects[Key]["catalog"] = AnnotationPayload

    def catalog(self, url: str) -> dict[str, Any]:
        return json.loads(self.objects[key(url)]["catalog"])


def key(url: str) -> str:
    ext = "pdf" if urlsplit(url).path in ("/order.pdf", "/moved") else "html"
    return f"documents/localhost/{hashlib.sha256(url.encode()).hexdigest()[:16]}.{ext}"


def catalog(**extra: object) -> dict[str, object]:
    return {
        "title": "Order",
        "facilities": ["greenway"],
        "status": "in-force",
        "summary": "An order.",
        "commuter": True,
        **extra,
    }


def test_writes_documents_then_writes_nothing_again(base: str) -> None:
    s3 = FakeS3()
    proposals = [
        {
            "action": "add",
            "url": f"{base}/faq",
            "catalog": catalog(supersedes=[f"{base}/moved"]),
        },
        {
            "action": "add",
            "url": f"{base}/moved",
            "catalog": catalog(effective_from="2026-01-01"),
        },
        {"action": "add", "url": f"{base}/away", "catalog": catalog()},
        {"action": "add", "url": f"{base}/big.pdf", "catalog": catalog()},
        {"action": "add", "url": f"{base}/image.png", "catalog": catalog()},
    ]

    results = writer.run(proposals, s3, "bucket", PUBLISHERS)

    assert set(s3.objects) == {key(f"{base}/faq"), key(f"{base}/moved")}
    pdf = s3.objects[key(f"{base}/moved")]
    assert (pdf["body"], pdf["type"]) == (PDF, "application/pdf")
    assert pdf["metadata"]["source-url"] == f"{base}/moved"
    assert pdf["metadata"]["sha256"] == hashlib.sha256(PDF).hexdigest()
    assert s3.catalog(f"{base}/faq") == {
        **catalog(),
        "publisher": "scc",
        "supersedes": [key(f"{base}/moved")],
    }
    assert s3.catalog(f"{base}/moved")["effective_from"] == "2026-01-01"
    errors = {r.url.rsplit("/", 1)[1]: r.error for r in results if r.error}
    assert set(errors) == {"away", "big.pdf", "image.png"}
    assert "leaves the publisher" in errors["away"] or "allowlisted" in errors["away"]
    assert "larger than" in errors["big.pdf"]
    assert "neither a PDF" in errors["image.png"]

    s3.calls.clear()
    again = writer.run(proposals[:2], s3, "bucket", PUBLISHERS)
    assert s3.calls == []
    assert [(r.object, r.catalog) for r in again] == [("skipped", "skipped")] * 2


def test_finishes_a_catalog_an_interrupted_run_left_unwritten(base: str) -> None:
    s3 = FakeS3()
    url = f"{base}/order.pdf"
    s3.put_object(
        Bucket="bucket",
        Key=key(url),
        Body=PDF,
        ContentType="application/pdf",
        ChecksumAlgorithm="SHA256",
        Metadata={},
    )
    s3.calls.clear()

    writer.run(
        [{"action": "add", "url": url, "catalog": catalog()}], s3, "bucket", PUBLISHERS
    )

    assert s3.calls == [f"put_object_annotation {key(url)}"]
    assert s3.catalog(url)["publisher"] == "scc"


def test_updates_only_changed_bytes_and_retires(base: str) -> None:
    s3 = FakeS3()
    url = f"{base}/order.pdf"
    writer.run(
        [{"action": "add", "url": url, "catalog": catalog()}], s3, "bucket", PUBLISHERS
    )
    s3.calls.clear()

    writer.run(
        [{"action": "update", "url": url, "catalog": catalog()}],
        s3,
        "bucket",
        PUBLISHERS,
    )
    assert s3.calls == []

    s3.objects[key(url)]["metadata"]["sha256"] = "stale"
    writer.run(
        [{"action": "update", "url": url, "catalog": catalog(title="Order, amended")}],
        s3,
        "bucket",
        PUBLISHERS,
    )
    assert s3.calls == [f"put_object {key(url)}", f"put_object_annotation {key(url)}"]
    assert s3.catalog(url)["title"] == "Order, amended"

    writer.run([{"action": "retire", "url": url}], s3, "bucket", PUBLISHERS)
    assert s3.catalog(url) == {
        **catalog(title="Order, amended"),
        "publisher": "scc",
        "status": "superseded",
    }


def test_dry_run_fetches_without_writing(base: str) -> None:
    results = writer.run(
        [{"action": "add", "url": f"{base}/moved", "catalog": catalog()}],
        None,
        "bucket",
        PUBLISHERS,
    )

    assert [(r.object, r.detail["final"]) for r in results] == [
        ("fetched", f"{base}/order.pdf")
    ]
    assert "Redirected" in writer.summary(results, dry_run=True)


def test_refuses_proposals_outside_the_allowlist_or_schema_but_allows_partial_catalogs() -> (
    None
):
    with pytest.raises(writer.Refused):
        writer.check_proposals(
            [{"action": "add", "url": "http://localhost/x", "catalog": catalog()}],
            PUBLISHERS,
        )
    with pytest.raises(Exception, match="i66-outside"):
        writer.check_proposals(
            [
                {
                    "action": "add",
                    "url": "https://localhost/x",
                    "catalog": catalog(facilities=["i66-outside"]),
                }
            ],
            PUBLISHERS,
        )
    with pytest.raises(Exception, match="is not of type 'boolean'"):
        writer.check_proposals(
            [
                {
                    "action": "add",
                    "url": "https://localhost/x",
                    "catalog": catalog(commuter="yes"),
                }
            ],
            PUBLISHERS,
        )
    writer.check_proposals(
        [
            {
                "action": "add",
                "url": "https://localhost/x",
                "catalog": {"title": "Order"},
            }
        ],
        PUBLISHERS,
    )


def test_one_failed_catalog_does_not_stop_the_run(base: str) -> None:
    s3 = FakeS3()
    stale, fresh = f"{base}/order.pdf", f"{base}/faq"
    s3.put_object(
        Bucket="bucket",
        Key=key(stale),
        Body=PDF,
        ContentType="application/pdf",
        ChecksumAlgorithm="SHA256",
        Metadata={},
    )
    real = s3.paginate

    def changed_after_listing(Bucket: str, Prefix: str) -> list[dict[str, Any]]:
        pages = real(Bucket, Prefix)
        pages[0]["Contents"][0]["ETag"] = '"changed"'
        return pages

    s3.paginate = changed_after_listing
    proposals = [
        {"action": "add", "url": stale, "catalog": catalog()},
        {"action": "add", "url": fresh, "catalog": catalog()},
    ]

    results = writer.run(proposals, s3, "bucket", PUBLISHERS)

    assert [r.catalog for r in results] == ["failed", "written"]
    assert "PreconditionFailed" in results[0].error


def lakehouse(tmp_path: Path, plan: dict[str, Any]) -> SqlCatalog:
    lake = SqlCatalog(
        "lake", uri=f"sqlite:///{tmp_path}/catalog.db", warehouse=f"file://{tmp_path}"
    )
    lake.create_namespace("silver")
    lake.create_namespace("gold")
    for address in (
        "aws_s3tables_table.silver_documents[0]",
        "aws_s3tables_table.silver_quarantine[0]",
        'aws_s3tables_table.silver_audit["documents_audit"]',
        'aws_s3tables_table.silver_audit["quarantine_audit"]',
        "aws_s3tables_table.gold_documents[0]",
    ):
        table = plan[address]
        fields = table["metadata"][0]["iceberg"][0]["schema"][0]["field"]
        lake.create_table(
            f"{table['namespace']}.{table['name']}",
            Schema(
                *(
                    NestedField(
                        i,
                        f["name"],
                        IcebergType.model_validate(f["type"]),
                        required=f["required"],
                    )
                    for i, f in enumerate(fields, 1)
                )
            ),
        )
    return lake


def rows(lake: SqlCatalog, name: str) -> dict[str, dict[str, Any]]:
    return {r["key"]: r for r in lake.load_table(name).scan().to_arrow().to_pylist()}


def test_silver_audits_each_document_into_documents_or_quarantine(
    base: str, tmp_path: Path, foundation_development_plan: dict[str, Any]
) -> None:
    lake = lakehouse(tmp_path, foundation_development_plan)
    s3 = FakeS3()
    order, faq = f"{base}/order.pdf", f"{base}/faq"
    partial = catalog(effective_from="2026-01-01")
    del partial["commuter"]
    writer.run(
        [
            {"action": "add", "url": order, "catalog": partial},
            {
                "action": "add",
                "url": faq,
                "catalog": catalog(commuter=False, supersedes=[order]),
            },
        ],
        s3,
        "bucket",
        PUBLISHERS,
    )
    uncataloged = "documents/localhost/0000000000000000.html"
    s3.put_object(
        Bucket="bucket",
        Key=uncataloged,
        Body=b"<p>unwritten</p>",
        ContentType="text/html",
        ChecksumAlgorithm="SHA256",
        Metadata={"source-url": f"{base}/x", "retrieved-at": "now", "sha256": "0" * 64},
    )

    report, outcome = silver.publish(s3, "bucket", lake, PUBLISHERS)

    assert set(rows(lake, silver.TABLE)) == {key(faq)}
    assert json.loads(rows(lake, silver.TABLE)[key(faq)]["supersedes"]) == [key(order)]
    quarantined = {
        k: json.loads(r["problems"]) for k, r in rows(lake, silver.QUARANTINE).items()
    }
    assert quarantined == {
        key(order): ["catalog: 'commuter' is a required property"],
        uncataloged: [
            "metadata: sha256 does not match the object's checksum",
            "metadata: key is not the source-url's key",
            "catalog: missing",
        ],
    }
    assert rows(lake, silver.GOLD) == {}
    assert "Wrote 1 documents in silver.documents" in report
    assert "Quarantined 2 documents in silver.quarantine" in report
    assert f"- {key(order)}: catalog: 'commuter' is a required property" in report
    version = s3.objects[key(order)]["version"]
    handed = {
        "repair": [
            {
                "key": key(order),
                "version_id": version,
                "problems": ["catalog: 'commuter' is a required property"],
            }
        ],
        "person": [
            {
                "key": uncataloged,
                "version_id": s3.objects[uncataloged]["version"],
                "problems": quarantined[uncataloged],
            }
        ],
    }
    assert {k: outcome[k] for k in handed} == handed
    _, again = silver.publish(s3, "bucket", lake, PUBLISHERS)
    assert {k: again[k] for k in handed} == handed
    silver.acknowledge(lake, again["snapshot"])
    _, acknowledged = silver.publish(s3, "bucket", lake, PUBLISHERS)
    assert (acknowledged["repair"], acknowledged["person"]) == ([], [])

    results = writer.run(
        [
            {
                "action": "repair",
                "url": order,
                "catalog": catalog(effective_from="2026-01-01"),
            }
        ],
        s3,
        "bucket",
        PUBLISHERS,
    )
    assert [(r.object, r.catalog) for r in results] == [("skipped", "written")]
    _, outcome = silver.publish(s3, "bucket", lake, PUBLISHERS, {key(order): version})
    assert (outcome["repair"], outcome["person"]) == ([], [])

    assert rows(lake, silver.TABLE)[key(order)] == {
        "key": key(order),
        "version_id": s3.objects[key(order)]["version"],
        "title": "Order",
        "publisher": "scc",
        "facilities": '["greenway"]',
        "status": "in-force",
        "summary": "An order.",
        "commuter": True,
        "effective_from": "2026-01-01",
        "effective_to": None,
        "supersedes": None,
        "citation": None,
    }
    assert set(rows(lake, silver.QUARANTINE)) == {uncataloged}
    published = lake.load_table(silver.TABLE).current_snapshot()
    assert published is not None
    assert rows(lake, silver.GOLD) == {
        key(order): {
            **rows(lake, silver.TABLE)[key(order)],
            "silver_snapshot_id": published.snapshot_id,
        }
    }
    for name in (silver.TABLE, silver.QUARANTINE):
        assert list(lake.load_table(name).metadata.refs) == ["main"]
        assert rows(lake, silver.AUDIT[name]) == rows(lake, name)


def test_silver_publishes_nothing_when_the_audit_fails(
    base: str, tmp_path: Path, foundation_development_plan: dict[str, Any]
) -> None:
    lake = lakehouse(tmp_path, foundation_development_plan)
    s3 = FakeS3()
    order = f"{base}/order.pdf"
    writer.run(
        [{"action": "add", "url": order, "catalog": catalog()}],
        s3,
        "bucket",
        PUBLISHERS,
    )
    silver.publish(s3, "bucket", lake, PUBLISHERS)
    published = lake.load_table(silver.TABLE).current_snapshot()
    listing = s3.paginate

    def twice(Bucket: str, Prefix: str) -> list[dict[str, Any]]:
        return listing(Bucket, Prefix) * 2

    s3.paginate = twice

    with pytest.raises(SystemExit, match="Nothing was published"):
        silver.publish(s3, "bucket", lake, PUBLISHERS)

    assert lake.load_table(silver.TABLE).current_snapshot() == published
    assert list(lake.load_table(silver.TABLE).metadata.refs) == ["main"]


def test_a_repair_run_publishes_nothing_when_another_document_changed(
    base: str, tmp_path: Path, foundation_development_plan: dict[str, Any]
) -> None:
    lake = lakehouse(tmp_path, foundation_development_plan)
    s3 = FakeS3()
    order, faq = f"{base}/order.pdf", f"{base}/faq"
    partial = catalog()
    del partial["commuter"]
    writer.run(
        [
            {"action": "add", "url": order, "catalog": partial},
            {"action": "add", "url": faq, "catalog": catalog()},
        ],
        s3,
        "bucket",
        PUBLISHERS,
    )
    silver.publish(s3, "bucket", lake, PUBLISHERS)
    published = lake.load_table(silver.TABLE).current_snapshot()
    repaired = {key(order): s3.objects[key(order)]["version"]}
    writer.run(
        [{"action": "repair", "url": faq, "catalog": catalog(commuter=False)}],
        s3,
        "bucket",
        PUBLISHERS,
    )

    with pytest.raises(SystemExit, match="Nothing was published") as failed:
        silver.publish(s3, "bucket", lake, PUBLISHERS, repaired)

    assert f"- {key(faq)}: changed, but it was not given" in str(failed.value)
    assert lake.load_table(silver.TABLE).current_snapshot() == published

    writer.run(
        [{"action": "repair", "url": faq, "catalog": catalog()}],
        s3,
        "bucket",
        PUBLISHERS,
    )
    _, outcome = silver.publish(s3, "bucket", lake, PUBLISHERS, repaired)

    assert outcome["person"] == [
        {
            "key": key(order),
            "version_id": repaired[key(order)],
            "problems": ["catalog: 'commuter' is a required property"],
        }
    ]


def page(text: str) -> tuple[int, str, bytes]:
    menu = f"<nav><a>News {len(text)}</a></nav><script>1</script>"
    return 200, "text/html", f"<html>{menu}<p>{text}</p></html>".encode()


FEES = "The toll is $2.00 at peak hours and the fee is $12.50."


@pytest.fixture
def tracked(
    base: str, monkeypatch: pytest.MonkeyPatch
) -> tuple[str, FakeS3, dict[str, dict[str, Any]]]:
    monkeypatch.setattr(writer, "MAX_BYTES", 1000)
    monkeypatch.setattr(refresh, "RETRY_SECONDS", 0)
    monkeypatch.setitem(PAGES, "/fees", page(f"{FEES}</p><p>Updated: May 1"))
    publishers = {"scc": {**PUBLISHERS["scc"], "ignore": ["^Updated: .*$"]}}
    s3 = FakeS3()
    writer.run(
        [
            {"action": "add", "url": f"{base}/order.pdf", "catalog": catalog()},
            {"action": "add", "url": f"{base}/fees", "catalog": catalog()},
        ],
        s3,
        "bucket",
        publishers,
    )
    s3.calls.clear()
    return base, s3, publishers


def test_refresh_writes_nothing_when_only_page_furniture_changed(
    tracked: tuple[str, FakeS3, dict[str, dict[str, Any]]],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    base, s3, publishers = tracked
    sources: dict[str, dict[str, Any]] = {f"{base}/order.pdf": {}, f"{base}/fees": {}}
    monkeypatch.setitem(PAGES, "/fees", page(f"{FEES}</p><p>Updated: June 2"))

    report = refresh.refresh(s3, "bucket", sources, publishers)

    assert report == refresh.Report(2)
    assert s3.calls == []


def test_refresh_makes_the_corpus_match_the_sources_through_quarantine(
    tracked: tuple[str, FakeS3, dict[str, dict[str, Any]]],
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    foundation_development_plan: dict[str, Any],
) -> None:
    base, s3, publishers = tracked
    order, fees, new = f"{base}/order.pdf", f"{base}/fees", f"{base}/faq"
    lake = lakehouse(tmp_path, foundation_development_plan)
    silver.publish(s3, "bucket", lake, publishers)
    assert set(rows(lake, silver.GOLD)) == {key(order), key(fees)}
    monkeypatch.setitem(PAGES, "/fees", page(FEES.replace("12.50", "15.00")))
    sources: dict[str, dict[str, Any]] = {
        fees: {},
        new: {"supersedes": [order, f"{base}/never-stored"]},
    }

    report = refresh.refresh(s3, "bucket", sources, publishers)

    assert report == refresh.Report(2, added=[new], changed=[fees], retired=[order])
    assert b"15.00" in s3.objects[key(fees)]["body"]
    kept = {**catalog(), "publisher": "scc"}
    del kept["summary"]
    assert s3.catalog(fees) == kept
    assert s3.catalog(new) == {"publisher": "scc", "supersedes": [key(order)]}
    assert s3.catalog(order)["status"] == "superseded"
    _, outcome = silver.publish(s3, "bucket", lake, publishers)
    assert {row["key"] for row in outcome["repair"]} == {key(fees), key(new)}
    assert outcome["person"] == []
    assert set(rows(lake, silver.TABLE)) == {key(order)}
    assert rows(lake, silver.GOLD) == {}

    s3.calls.clear()
    assert refresh.refresh(s3, "bucket", sources, publishers) == refresh.Report(2)
    assert s3.calls == []


def test_refresh_keeps_a_document_until_its_replacement_arrives(
    tracked: tuple[str, FakeS3, dict[str, dict[str, Any]]],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    base, s3, publishers = tracked
    order, fees, new = f"{base}/order.pdf", f"{base}/fees", f"{base}/faq"
    sources: dict[str, dict[str, Any]] = {order: {}, new: {"supersedes": [fees]}}
    monkeypatch.setitem(PAGES, "/faq", (404, "text/html", b"gone"))

    report = refresh.refresh(s3, "bucket", sources, publishers)

    assert (list(report.broken), report.retired) == ([new], [])
    assert s3.calls == []
    monkeypatch.setitem(PAGES, "/faq", page(FEES))
    assert refresh.refresh(s3, "bucket", sources, publishers).retired == [fees]


def test_a_retired_document_listed_again_returns_only_with_a_status(
    tracked: tuple[str, FakeS3, dict[str, dict[str, Any]]],
) -> None:
    base, s3, publishers = tracked
    order, fees = f"{base}/order.pdf", f"{base}/fees"
    before = s3.catalog(fees)
    refresh.refresh(s3, "bucket", {order: {}}, publishers)
    assert s3.catalog(fees)["status"] == "superseded"

    sources: dict[str, dict[str, Any]] = {order: {}, fees: {}}
    report = refresh.refresh(s3, "bucket", sources, publishers)
    assert "with a status to restore it" in report.broken[fees]
    assert s3.catalog(fees)["status"] == "superseded"

    sources[fees] = {"status": "in-force"}
    report = refresh.refresh(s3, "bucket", sources, publishers)
    assert report == refresh.Report(2, changed=[fees])
    assert s3.catalog(fees) == before
    assert refresh.refresh(s3, "bucket", sources, publishers) == refresh.Report(2)


def test_one_bad_document_does_not_stop_the_others(
    tracked: tuple[str, FakeS3, dict[str, dict[str, Any]]],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    base, s3, publishers = tracked
    order, fees, accent = f"{base}/order.pdf", f"{base}/fees", f"{base}/f\u00e9"
    monkeypatch.setitem(PAGES, "/fees", page(FEES.replace("12.50", "15.00")))
    for name, metadata in {
        "no-source": {},
        "off-list": {"source-url": "http://localhost/x"},
    }.items():
        s3.put_object(
            Bucket="bucket",
            Key=f"documents/localhost/{name}.html",
            Body=b"<p>x</p>",
            ContentType="text/html",
            ChecksumAlgorithm="SHA256",
            Metadata=metadata,
        )
        s3.objects[f"documents/localhost/{name}.html"]["catalog"] = b"{}"
    write = s3.put_object_annotation

    def refuse(**call: object) -> None:
        raise ClientError(cast(Any, {"Error": {"Code": "SlowDown"}}), "Put")

    monkeypatch.setattr(s3, "put_object_annotation", refuse)
    sources: dict[str, dict[str, Any]] = {accent: {}, fees: {}, order: {}}
    report = refresh.refresh(s3, "bucket", sources, publishers)
    assert "UnicodeEncodeError" in report.broken[accent]
    assert b"15.00" in s3.objects[key(fees)]["body"]
    assert "documents/localhost/no-source.html" in report.broken
    assert "could not be retired" in report.broken["http://localhost/x"]

    monkeypatch.setattr(s3, "put_object_annotation", write)
    s3.objects[key(fees)]["catalog"] = None
    report = refresh.refresh(s3, "bucket", {fees: {}, order: {}}, publishers)
    assert fees in report.changed
    assert s3.catalog(fees) == {"publisher": "scc"}


def test_visible_text_keeps_prices_and_comparisons() -> None:
    vdot = writer.load_publishers()["vdot"]["ignore"]

    def text(body: str) -> str:
        return refresh.visible_text(body.encode(), vdot)

    assert text("<td>26.11.18.1 - 1.200.47</td>") == ""
    assert text("<td>2.00 - 4.50</td>") == "2.00 - 4.50"
    assert text("<p>under < 5 tons or > 3 axles</p>") == "under < 5 tons or > 3 axles"


@pytest.mark.parametrize(
    ("served", "error"),
    [
        ((404, "text/html", b"gone"), "HTTP Error 404"),
        ((302, "/faq", b""), "redirects to different content"),
        ((302, "https://example.org/x", b""), "not an allowlisted https host"),
        ((200, "application/pdf", PDF), "type changed"),
        (page("Sorry, an error occurred."), "text shrank"),
    ],
)
def test_refresh_keeps_the_stored_copy_of_a_broken_url(
    tracked: tuple[str, FakeS3, dict[str, dict[str, Any]]],
    monkeypatch: pytest.MonkeyPatch,
    served: tuple[int, str, bytes],
    error: str,
) -> None:
    base, s3, publishers = tracked
    sources: dict[str, dict[str, Any]] = {f"{base}/order.pdf": {}, f"{base}/fees": {}}
    monkeypatch.setitem(PAGES, "/faq", page(FEES.replace("12.50", "15.00")))
    monkeypatch.setitem(PAGES, "/fees", served)

    report = refresh.refresh(s3, "bucket", sources, publishers)

    assert list(report.broken) == [f"{base}/fees"]
    assert error in report.broken[f"{base}/fees"]
    assert f"| {base}/fees | " in refresh.summary(report)
    (broken,) = refresh.outcome(s3, "bucket", report)["broken"]
    assert broken["url"] == f"{base}/fees" and error in broken["error"]
    assert broken["stored_copy_from"].endswith("Z")
    assert s3.calls == []


def test_refresh_retries_a_broken_url_once_after_a_pause(
    tracked: tuple[str, FakeS3, dict[str, dict[str, Any]]],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    base, s3, publishers = tracked
    sources: dict[str, dict[str, Any]] = {f"{base}/order.pdf": {}, f"{base}/fees": {}}
    monkeypatch.setitem(PAGES, "/fees", (503, "text/html", b"down"))

    def recover(seconds: float) -> None:
        PAGES["/fees"] = page(FEES.replace("12.50", "15.00"))

    monkeypatch.setattr(refresh.time, "sleep", recover)

    report = refresh.refresh(s3, "bucket", sources, publishers)

    assert report == refresh.Report(2, changed=[f"{base}/fees"])


def test_only_a_document_serving_the_same_content_at_a_new_address_has_moved(
    tracked: tuple[str, FakeS3, dict[str, dict[str, Any]]],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    base, s3, publishers = tracked
    monkeypatch.setitem(PAGES, "/same", page(f"{FEES}</p><p>Updated: June 2"))
    monkeypatch.setitem(PAGES, "/other", page(FEES.replace("12.50", "15.00")))
    monkeypatch.setitem(PAGES, "/hop", (302, "/same", b""))

    def moved(*changes: dict[str, Any]) -> bool:
        return refresh.moved(s3, "bucket", list(changes), publishers)

    same: dict[str, Any] = {"add": f"{base}/same", "replaces": [f"{base}/fees"]}
    assert moved(same)
    assert not moved()
    assert not moved(same, {"remove": f"{base}/order.pdf"})
    assert not moved({"add": f"{base}/same"})
    for path in ("/other", "/hop", "/order.pdf", "/image.png"):
        assert not moved({**same, "add": f"{base}{path}"}), path
    assert not moved({**same, "replaces": [f"{base}/never-stored"]})
    assert s3.calls == []
    fees = s3.objects[key(f"{base}/fees")]
    stored = {**s3.catalog(f"{base}/fees"), "status": "superseded"}
    retired = {**fees, "catalog": json.dumps(stored).encode()}
    s3.objects[key(f"{base}/same")] = retired
    assert not moved(same)
    s3.objects[key(f"{base}/same")] = fees
    assert moved(same)
    s3.objects[key(f"{base}/fees")] = retired
    assert not moved(same)


def test_the_workflows_refresh_commands_write_what_the_dispatcher_reads(
    tracked: tuple[str, FakeS3, dict[str, dict[str, Any]]],
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    base, s3, publishers = tracked

    def client(service: str, region_name: str) -> FakeS3:
        return s3

    monkeypatch.setattr(refresh.boto3, "client", client)
    monkeypatch.setattr(refresh, "load_publishers", lambda: publishers)
    monkeypatch.setitem(PAGES, "/same", PAGES["/fees"])
    monkeypatch.setitem(PAGES, "/fees", (404, "text/html", b"gone"))
    sources, outcome = tmp_path / "sources.json", tmp_path / "outcome.json"
    proposal, outputs = tmp_path / "proposal.json", tmp_path / "outputs"
    sources.write_text(json.dumps({f"{base}/order.pdf": {}, f"{base}/fees": {}}))
    move = {"add": f"{base}/same", "replaces": [f"{base}/fees"], "reason": "Moved."}
    proposal.write_text(json.dumps({"changes": [move]}))
    monkeypatch.setenv("GITHUB_OUTPUT", str(outputs))
    run = ["--bucket", "bucket", "--sources", str(sources)]

    assert refresh.main(run) == 1
    assert refresh.main([*run, "--outcome", str(outcome)]) == 0
    assert refresh.main([*run, "--moved", str(proposal)]) == 0

    written = json.loads(outcome.read_text())
    assert written["tracked"] == 2
    assert [broken["url"] for broken in written["broken"]] == [f"{base}/fees"]
    assert outputs.read_text() == "moved=true\n"


def test_every_tracked_source_is_one_the_writer_accepts() -> None:
    sources = json.loads((writer.HERE / "sources.json").read_text())
    writer.check_proposals(
        [{"action": "add", "url": u, "catalog": c} for u, c in sources.items()],
        writer.load_publishers(),
    )
    assert list(sources) == sorted(sources)
