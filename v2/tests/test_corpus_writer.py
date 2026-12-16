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

from corpus import silver, writer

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

    def head_object(self, Bucket: str, Key: str) -> dict[str, Any]:
        return {"Metadata": self.objects[Key]["metadata"]}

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


def test_refuses_proposals_outside_the_allowlist_or_schema() -> None:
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
    unmarked = catalog()
    del unmarked["commuter"]
    with pytest.raises(Exception, match="'commuter' is a required property"):
        writer.check_proposals(
            [{"action": "add", "url": "https://localhost/x", "catalog": unmarked}],
            PUBLISHERS,
        )


def test_seed_proposals_are_valid() -> None:
    seed = json.loads((Path(writer.HERE) / "seed.json").read_text())
    writer.check_proposals(seed, writer.load_publishers())
    urls = {proposal["url"] for proposal in seed}
    assert all(
        set(proposal["catalog"].get("supersedes", [])) <= urls for proposal in seed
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


def test_silver_holds_the_catalog_of_every_current_document(
    base: str, tmp_path: Path, foundation_development_plan: dict[str, Any]
) -> None:
    table = foundation_development_plan["aws_s3tables_table.silver_documents"]
    fields = table["metadata"][0]["iceberg"][0]["schema"][0]["field"]
    lake = SqlCatalog(
        "lake", uri=f"sqlite:///{tmp_path}/catalog.db", warehouse=f"file://{tmp_path}"
    )
    lake.create_namespace(table["namespace"])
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
    s3 = FakeS3()
    order, faq = f"{base}/order.pdf", f"{base}/faq"
    writer.run(
        [
            {
                "action": "add",
                "url": order,
                "catalog": catalog(effective_from="2026-01-01"),
            },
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
    s3.put_object(
        Bucket="bucket",
        Key="documents/localhost/0000000000000000.html",
        Body=b"<p>unwritten</p>",
        ContentType="text/html",
        ChecksumAlgorithm="SHA256",
        Metadata={},
    )

    silver.publish(s3, "bucket", lake)
    report = silver.publish(s3, "bucket", lake)

    scanned = lake.load_table(silver.TABLE).scan().to_arrow().to_pylist()
    rows = {r["key"]: r for r in scanned}
    assert len(scanned) == 2
    assert set(rows) == {key(order), key(faq)}
    assert rows[key(order)] == {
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
    assert rows[key(faq)]["commuter"] is False
    assert json.loads(rows[key(faq)]["supersedes"]) == [key(order)]
    assert "Wrote 2 documents" in report
    assert "No catalog yet: documents/localhost/0000000000000000.html" in report
