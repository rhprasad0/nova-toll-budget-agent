"""End-to-end checks of the egress proxy: the real image, run as compose runs it,
against an echo server that answers for every allowlisted name on an internal
network. Needs Docker; CI's factory job has it, so there a missing Docker fails.
"""

import base64
import json
import os
import re
import shutil
import subprocess
import uuid
from collections.abc import Iterator
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from typing import Any

import pytest

FACTORY = Path(__file__).resolve().parents[1]

MITMPROXY = "mitmproxy/mitmproxy:12.2.3"
TOKEN = "test-token-not-a-credential"
CLOUDFLARE = "/cloudflare/terraform-provider-cloudflare/releases/download/"
RDS = "/global/global-bundle.pem"
REPOSITORY = "/rhprasad0/nova-toll-budget-agent"
GITHUB_TOKEN = "github-test-token-not-a-credential"
API_TOKEN = "github-read-token-not-a-credential"
PHOENIX_KEY = "phoenix-test-key-not-a-credential"
OPENAI_KEY = "openai-test-key-not-a-credential"
ANTHROPIC_KEY = "anthropic-test-key-not-a-credential"
EXA_KEY = "exa-test-key-not-a-credential"
BUCKET_HOST = "nova-toll-corpus-903859731897.s3.us-east-1.amazonaws.com"
GLOBAL_BUCKET_HOST = "nova-toll-corpus-903859731897.s3.amazonaws.com"

ECHO = r"""
import datetime, http.server, json, ssl, threading
from cryptography import x509
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import ec
from cryptography.x509.oid import NameOID

key = ec.generate_private_key(ec.SECP256R1())
name = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, "echo")])
now = datetime.datetime.now(datetime.timezone.utc)
cert = (x509.CertificateBuilder().subject_name(name).issuer_name(name)
        .public_key(key.public_key()).serial_number(1).not_valid_before(now)
        .not_valid_after(now + datetime.timedelta(days=1)).sign(key, hashes.SHA256()))
with open("/tmp/echo.pem", "wb") as f:
    f.write(cert.public_bytes(serialization.Encoding.PEM))
    f.write(key.private_bytes(serialization.Encoding.PEM,
            serialization.PrivateFormat.PKCS8, serialization.NoEncryption()))

class Echo(http.server.BaseHTTPRequestHandler):
    def do_POST(self):
        self.rfile.read(int(self.headers.get("content-length", 0)))
        self.do_GET()

    def do_GET(self):
        body = json.dumps({"path": self.path, "headers": dict(self.headers)}).encode()
        self.send_response(200)
        self.send_header("content-length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

def serve(port, tls):
    server = http.server.ThreadingHTTPServer(("0.0.0.0", port), Echo)
    if tls:
        context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
        context.load_cert_chain("/tmp/echo.pem")
        server.socket = context.wrap_socket(server.socket, server_side=True)
    server.serve_forever()

for port, tls in ((80, False), (2222, False)):
    threading.Thread(target=serve, args=(port, tls), daemon=True).start()
serve(443, True)
"""

CLIENT = r"""
import json, socket, ssl, sys, time

def head(s):
    data = b""
    while b"\r\n\r\n" not in data:
        chunk = s.recv(4096)
        if not chunk:
            break
        data += chunk
    return data

def rest(s):
    data = b""
    try:
        while chunk := s.recv(65536):
            data += chunk
    except OSError:
        pass
    return data

def status(data):
    parts = data.split(b" ", 2)
    return int(parts[1]) if len(parts) > 1 and parts[1].isdigit() else 0

def parse(data):
    code = status(data)
    body = data.split(b"\r\n\r\n", 1)[1] if b"\r\n\r\n" in data else b""
    try:
        return {"status": code, "echo": json.loads(body)}
    except ValueError:
        return {"status": code}

def proxy():
    for _ in range(60):
        try:
            return socket.create_connection((sys.argv[2], 8080), timeout=10)
        except OSError:
            time.sleep(1)
    sys.exit("proxy never listened")

def connect(host, port):
    s = proxy()
    s.sendall(f"CONNECT {host}:{port} HTTP/1.1\r\nHost: {host}:{port}\r\n\r\n".encode())
    return s, status(head(s))

def https(host, path, host_header=None, body=b""):
    s, code = connect(host, 443)
    if code != 200:
        return {"status": code}
    context = ssl.create_default_context()
    context.check_hostname = False
    context.verify_mode = ssl.CERT_NONE
    t = context.wrap_socket(s, server_hostname=host)
    method = "POST" if body else "GET"
    t.sendall((f"{method} {path} HTTP/1.1\r\nHost: {host_header or host}\r\n"
               f"Content-Length: {len(body)}\r\n"
               "Authorization: Bearer from-the-sandbox\r\nConnection: close\r\n\r\n").encode()
              + body)
    return parse(rest(t))

def plain(url, host_header):
    s = proxy()
    s.sendall(f"GET {url} HTTP/1.1\r\nHost: {host_header}\r\nConnection: close\r\n\r\n".encode())
    return parse(rest(s))

cases = json.loads(sys.argv[1])
results = {}
for name, (kind, *args) in cases.items():
    if kind == "connect":
        results[name] = {"status": connect(*args)[1]}
    elif kind == "https":
        results[name] = https(*args)
    elif kind == "post":
        results[name] = https(args[0], args[1], None, b"x" * 4096)
    else:
        results[name] = plain(*args)
print(json.dumps(results))
"""

CASES: dict[str, list[Any]] = {
    "anthropic": ["https", "api.anthropic.com", "/v1/messages"],
    "pypi": ["https", "pypi.org", "/simple/"],
    "cloudflare_release": ["https", "github.com", CLOUDFLARE + "v5/sums"],
    "rds_bundle": ["https", "truststore.pki.rds.amazonaws.com", RDS],
    "unlisted_host": ["connect", "evil", 443],
    "unlisted_https": ["https", "evil", "/search?q=x"],
    "anthropic_upper": ["https", "API.ANTHROPIC.COM", "/v1/messages"],
    "anthropic_trailing_dot": ["https", "api.anthropic.com.", "/v1/messages"],
    "other_port": ["connect", "api.anthropic.com", 2222],
    "listed_host_other_port": ["connect", "github.com", 22],
    "host_header_mismatch": ["https", "pypi.org", "/", "api.anthropic.com"],
    "plain_http": ["plain", "http://api.anthropic.com/", "api.anthropic.com"],
    "absolute_form_faked_host": ["plain", "http://evil/x", "api.anthropic.com"],
    "github_other_path": ["https", "github.com", "/someone/repo"],
    "github_dot_dot": ["https", "github.com", CLOUDFLARE + "../../../../x/y"],
    "github_encoded_dot_dot": ["https", "github.com", CLOUDFLARE + "%2e%2e/%2e%2e/x"],
    "github_double_slash": ["https", "github.com", CLOUDFLARE + "v5//x"],
    "rds_suffix": ["https", "truststore.pki.rds.amazonaws.com", RDS + "X"],
    "repository": ["https", "github.com", REPOSITORY + ".git/info/refs"],
    "repository_page": ["https", "github.com", REPOSITORY + "/issues/1"],
    "repository_api": ["https", "api.github.com", "/repos" + REPOSITORY + "/issues"],
    "other_repository_api": ["https", "api.github.com", "/repos/someone/repo"],
    "repository_push": ["post", "github.com", REPOSITORY + "/git-receive-pack"],
    "other_repository_push": ["post", "github.com", "/someone/repo/git-receive-pack"],
    "repository_encoded": [
        "https",
        "github.com",
        REPOSITORY + "%2f..%2fother/info/refs",
    ],
    "worker_poll": ["https", "api.anthropic.com", "/v1/environments/env_1/work/poll"],
    "pypi_upload": ["post", "pypi.org", "/legacy/"],
    "phoenix": ["post", "phoenix", "/mcp"],
    "anthropic_batches": ["post", "api.anthropic.com", "/v1/messages/batches"],
    "openai": ["post", "api.openai.com", "/v1/responses"],
    "openai_chat": ["post", "api.openai.com", "/v1/chat/completions"],
    "openai_files": ["https", "api.openai.com", "/v1/files"],
    "exa_search": ["post", "api.exa.ai", "/search"],
    "exa_contents": ["post", "api.exa.ai", "/contents"],
    "exa_other": ["post", "api.exa.ai", "/websets/v0/websets"],
    "corpus_bucket": ["post", BUCKET_HOST, "/documents/www.scc.virginia.gov/x.pdf"],
    "corpus_bucket_global": ["post", GLOBAL_BUCKET_HOST, "/documents/x.pdf"],
    "other_bucket": ["post", "s3.us-east-1.amazonaws.com", "/attacker/x"],
    "publisher_get": ["https", "www.scc.virginia.gov", "/docketsearch/DOCS/x.PDF"],
    "publisher_post": ["post", "www.scc.virginia.gov", "/x"],
    "registry_pull": [
        "https",
        "registry-1.docker.io",
        "/v2/postgis/postgis/manifests/17",
    ],
    "registry_push": ["post", "registry-1.docker.io", "/v2/someone/x/blobs/uploads/"],
    "registry_blob": [
        "https",
        "production.cloudfront.docker.com",
        "/registry-v2/docker/x",
    ],
}
SANDBOX = {
    "pypi", "cloudflare_release", "rds_bundle", "repository", "repository_page",
    "repository_api", "repository_push", "worker_poll", "registry_pull",
    "unlisted_host", "unlisted_https", "pypi_upload", "registry_push", "rds_suffix",
    "phoenix", "anthropic", "openai", "openai_chat", "exa_search", "exa_contents",
    "exa_other", "corpus_bucket", "other_bucket", "publisher_get", "publisher_post", "registry_blob", "corpus_bucket_global",
}  # fmt: skip
CORPUS = {
    "repository", "repository_page", "repository_push", "worker_poll", "registry_pull",
    "pypi", "exa_search", "exa_contents", "corpus_bucket", "publisher_get", "registry_blob", "corpus_bucket_global",
}  # fmt: skip
ALLOWED = {
    "subscription": {"anthropic", "pypi", "cloudflare_release", "rds_bundle", "worker_poll",
                     "pypi_upload", "anthropic_batches"},
    "sandbox-read": SANDBOX,
    "sandbox-write": SANDBOX,
    "sandbox-corpus": CORPUS,
}  # fmt: skip


def docker(*args: str, check: bool = True) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        ["docker", *args], check=check, text=True, capture_output=True, timeout=300
    )


@pytest.fixture(scope="module")
def results() -> Iterator[dict[str, Any]]:
    if not shutil.which("docker"):
        if os.environ.get("CI"):
            pytest.fail("the factory job needs Docker for the proxy checks")
        pytest.skip("needs Docker")
    tag = f"factory-proxy-test-{uuid.uuid4().hex[:8]}"
    docker("build", "--quiet", "--tag", f"{tag}:test", str(FACTORY / "proxy"))
    docker("network", "create", "--internal", tag)
    aliases = ["api.anthropic.com", "pypi.org", "github.com", "api.github.com", "evil"]
    aliases += ["truststore.pki.rds.amazonaws.com", "registry-1.docker.io", "phoenix"]
    aliases += [
        "api.openai.com",
        "api.exa.ai",
        BUCKET_HOST,
        "s3.us-east-1.amazonaws.com",
    ]
    aliases += [
        "www.scc.virginia.gov",
        "production.cloudfront.docker.com",
        GLOBAL_BUCKET_HOST,
    ]
    try:
        docker("run", "--detach", "--name", f"{tag}-echo", "--network", tag,
               *[a for alias in aliases for a in ("--network-alias", alias)],
               "--entrypoint", "python3", MITMPROXY, "-c", ECHO)  # fmt: skip
        proxies: dict[str, tuple[list[str], list[str]]] = {
            "subscription": (
                ["--env", f"CLAUDE_CODE_OAUTH_TOKEN={TOKEN}"],
                proxy_command(),
            ),
            "sandbox-read": (sandbox_env(), sandbox_proxy_command()),
            "sandbox-write": (
                [*sandbox_env(), "--env", f"GITHUB_TOKEN={GITHUB_TOKEN}"],
                sandbox_proxy_command(),
            ),
            "sandbox-corpus": (corpus_env(), sandbox_proxy_command()),
        }
        for name, (env, command) in proxies.items():
            docker("run", "--detach", "--name", f"{tag}-{name}", "--network", tag,
                   "--network-alias", name, "--tmpfs", "/state/flows:mode=1777",
                   *env, f"{tag}:test", *command, "--set", "ssl_insecure=true")  # fmt: skip
        client = ["run", "--rm", "--network", tag, "--entrypoint", "python3", MITMPROXY]
        with ThreadPoolExecutor() as pool:
            runs = {
                name: pool.submit(
                    docker, *client, "-c", CLIENT, json.dumps(CASES), name
                )
                for name in proxies
            }
        yield {name: json.loads(run.result().stdout) for name, run in runs.items()}
    finally:
        docker("rm", "--force", f"{tag}-echo",
               *[f"{tag}-{name}" for name in ALLOWED],
               check=False)  # fmt: skip
        docker("network", "rm", tag, check=False)
        docker("image", "rm", f"{tag}:test", check=False)


def proxy_command() -> list[str]:
    """The proxy's command exactly as compose.yaml runs it."""
    text = (FACTORY / "compose.yaml").read_text()
    block = re.search(r"    command:\n((?:      - .+\n)+)", text)
    assert block
    return [line.strip()[2:] for line in block.group(1).splitlines()]


def sandbox_env() -> list[str]:
    return [
        "--env",
        "ALLOWLIST=sandbox-allowlist.txt",
        "--env",
        f"GITHUB_API_TOKEN={API_TOKEN}",
        "--env",
        "PHOENIX_ENDPOINT=https://phoenix",
        "--env",
        f"PHOENIX_API_KEY={PHOENIX_KEY}",
        "--env",
        f"OPENAI_API_KEY={OPENAI_KEY}",
        "--env",
        f"ANTHROPIC_API_KEY={ANTHROPIC_KEY}",
    ]


def corpus_env() -> list[str]:
    return [
        "--env",
        "ALLOWLIST=corpus-allowlist.txt",
        "--env",
        f"GITHUB_API_TOKEN={API_TOKEN}",
        "--env",
        "PHOENIX_ENDPOINT=https://phoenix",
        "--env",
        f"PHOENIX_API_KEY={PHOENIX_KEY}",
        "--env",
        f"EXA_API_KEY={EXA_KEY}",
    ]


def sandbox_proxy_command() -> list[str]:
    """The sandbox proxies' command exactly as sandbox/compose.yaml runs it."""
    text = (FACTORY / "sandbox/compose.yaml").read_text()
    block = re.search(r"  command:\n((?:    - .+\n)+)", text)
    assert block
    return [line.strip()[2:] for line in block.group(1).splitlines()]


def test_compose_drops_traffic_that_is_not_http() -> None:
    for command in (proxy_command(), sandbox_proxy_command()):
        assert command[command.index("--set") + 1] == "rawtcp=false"
    assert "stream_large_bodies=1" in sandbox_proxy_command()


def header(result: dict[str, Any], name: str) -> str | None:
    headers: dict[str, str] = result["echo"]["headers"]
    return next((v for k, v in headers.items() if k.lower() == name), None)


def authorization(result: dict[str, Any]) -> str | None:
    return header(result, "authorization")


def test_token_reaches_only_https_to_anthropic(results: dict[str, Any]) -> None:
    subscription = results["subscription"]
    assert subscription["anthropic"]["status"] == 200
    assert authorization(subscription["anthropic"]) == f"Bearer {TOKEN}"
    for name in ("pypi", "rds_bundle"):
        assert subscription[name]["status"] == 200, name
        assert authorization(subscription[name]) == "Bearer from-the-sandbox", name
    assert subscription["cloudflare_release"]["status"] == 200
    assert authorization(subscription["cloudflare_release"]) is None


def test_sandbox_proxies_pass_the_worker_key_and_hold_the_github_and_phoenix_keys(
    results: dict[str, Any],
) -> None:
    basic = base64.b64encode(f"x-access-token:{GITHUB_TOKEN}".encode()).decode()
    for proxy, git in (("sandbox-read", None), ("sandbox-write", f"Basic {basic}")):
        found = results[proxy]
        assert authorization(found["worker_poll"]) == "Bearer from-the-sandbox", proxy
        assert authorization(found["repository"]) == git, proxy
        assert authorization(found["repository_push"]) == git, proxy
        assert authorization(found["repository_page"]) is None, proxy
        assert authorization(found["repository_api"]) == f"Bearer {API_TOKEN}", proxy
        assert authorization(found["cloudflare_release"]) is None, proxy
        assert authorization(found["phoenix"]) == f"Bearer {PHOENIX_KEY}", proxy
        assert authorization(found["pypi"]) == "Bearer from-the-sandbox", proxy


def test_read_and_write_proxies_add_the_model_keys_and_only_corpus_adds_exa(
    results: dict[str, Any],
) -> None:
    services = (FACTORY / "sandbox/compose.yaml").read_text().split("\n  proxy-")[1:]
    names = [service.split(":", 1)[0] for service in services]
    assert names == ["read", "write", "corpus"]
    for name, service in zip(names, services, strict=True):
        models = "OPENAI_API_KEY: ${OPENAI_API_KEY:?}" in service
        exa = "EXA_API_KEY: ${EXA_API_KEY:?}" in service
        assert (models, exa) == (name != "corpus", name == "corpus"), name
    corpus = results["sandbox-corpus"]
    for name in ("exa_search", "exa_contents"):
        assert header(corpus[name], "x-api-key") == EXA_KEY, name
        assert authorization(corpus[name]) is None, name
        for proxy in ("sandbox-read", "sandbox-write"):
            assert header(results[proxy][name], "x-api-key") is None, (proxy, name)
    for proxy in ("sandbox-read", "sandbox-write"):
        found = results[proxy]
        for name in ("openai", "openai_chat"):
            assert authorization(found[name]) == f"Bearer {OPENAI_KEY}", (proxy, name)
        assert header(found["anthropic"], "x-api-key") == ANTHROPIC_KEY, proxy
        assert authorization(found["anthropic"]) is None, proxy
        assert header(found["worker_poll"], "x-api-key") is None, proxy


@pytest.mark.parametrize("proxy", sorted(ALLOWED))
@pytest.mark.parametrize("name", sorted(CASES))
def test_only_allowlisted_requests_reach_upstream(
    results: dict[str, Any], proxy: str, name: str
) -> None:
    found = results[proxy][name]
    if name in ALLOWED[proxy]:
        assert found["status"] == 200, found
    else:
        assert found["status"] in {0, 403}, found
        assert "echo" not in found


METADATA = r"""
import http.server, json

class Metadata(http.server.BaseHTTPRequestHandler):
    def do_PUT(self):
        if self.headers.get("x-forwarded-for"):
            self.send_response(400)
            self.send_header("content-length", "0")
            self.end_headers()
            return
        self.reply({"token": self.headers.get("x-aws-ec2-metadata-token-ttl-seconds")})

    def do_GET(self):
        self.reply({"path": self.path, "token": self.headers.get("x-aws-ec2-metadata-token")})

    def reply(self, value):
        body = json.dumps(value).encode()
        self.send_response(200)
        self.send_header("content-length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

http.server.ThreadingHTTPServer(("127.0.0.1", 9911), Metadata).serve_forever()
"""

FETCH = r"""
import json, sys, time, urllib.request

base = sys.argv[1]
opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
for _ in range(60):
    try:
        put = urllib.request.Request(base + "/latest/api/token", method="PUT",
                                     headers={"x-aws-ec2-metadata-token-ttl-seconds": "21600"})
        token = json.load(opener.open(put, timeout=5))
        break
    except OSError:
        time.sleep(1)
get = urllib.request.Request(base + "/latest/meta-data/iam/security-credentials/",
                             headers={"x-aws-ec2-metadata-token": "t"})
print(json.dumps([token, json.load(opener.open(get, timeout=5))]))
"""


def test_corpus_metadata_forwards_imds_calls_to_the_credential_helper() -> None:
    if not shutil.which("docker"):
        if os.environ.get("CI"):
            pytest.fail("the factory job needs Docker for the proxy checks")
        pytest.skip("needs Docker")
    text = (FACTORY / "sandbox/compose.yaml").read_text()
    service = text.split("\n  corpus-metadata:\n", 1)[1].split("\n\n", 1)[0]
    block = re.search(r"    command:\n((?:      - .+\n)+)", service + "\n")
    assert block
    command = [line.strip()[2:] for line in block.group(1).splitlines()]
    port = re.search(r'ports: \["10\.249\.0\.1:18092:(\d+)"\]', service)
    assert port
    assert (
        "network_mode: service:corpus-metadata"
        in text.split("\n  corpus-credentials:\n", 1)[1]
    )
    tag = f"factory-metadata-test-{uuid.uuid4().hex[:8]}"
    docker("build", "--quiet", "--tag", f"{tag}:test", str(FACTORY / "proxy"))
    docker("network", "create", "--internal", tag)
    try:
        docker("run", "--detach", "--name", f"{tag}-metadata", "--network", tag,
               "--network-alias", "corpus-metadata", f"{tag}:test", *command)  # fmt: skip
        docker("run", "--detach", "--name", f"{tag}-helper",
               "--network", f"container:{tag}-metadata", "--entrypoint", "python3",
               MITMPROXY, "-c", METADATA)  # fmt: skip
        found = docker("run", "--rm", "--network", tag, "--entrypoint", "python3", MITMPROXY,
                       "-c", FETCH, f"http://corpus-metadata:{port.group(1)}")  # fmt: skip
        token, credentials = json.loads(found.stdout)
        assert token == {"token": "21600"}
        assert credentials == {
            "path": "/latest/meta-data/iam/security-credentials/",
            "token": "t",
        }
    finally:
        docker("rm", "--force", f"{tag}-metadata", f"{tag}-helper", check=False)
        docker("network", "rm", tag, check=False)
        docker("image", "rm", f"{tag}:test", check=False)
