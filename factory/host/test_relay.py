import subprocess
import time
import uuid
from collections.abc import Iterator
from pathlib import Path

import pytest

FACTORY = Path(__file__).resolve().parents[1]

POSTGRES = "postgis/postgis:17-3.5"
RDS_HOST = "db.example.us-east-1.rds.amazonaws.com"
UPSTREAM = f"""
printf 'local all all trust\\nhostssl all all all trust\\n' > /tmp/hba
openssl req -x509 -newkey rsa:2048 -nodes -days 1 -subj /CN={RDS_HOST} \\
  -addext subjectAltName=DNS:{RDS_HOST} -keyout /tmp/key -out /tmp/cert 2>/dev/null
chown postgres /tmp/hba /tmp/key /tmp/cert && chmod 600 /tmp/key
exec docker-entrypoint.sh postgres -c ssl=on -c ssl_cert_file=/tmp/cert \\
  -c ssl_key_file=/tmp/key -c hba_file=/tmp/hba
"""
ROLES = [
    "CREATE ROLE factory_sandbox LOGIN",
    "CREATE DATABASE factory_sandbox OWNER factory_sandbox",
    "CREATE ROLE phoenix_factory LOGIN",
    "CREATE DATABASE phoenix OWNER phoenix_factory",
    "CREATE ROLE factory_sandbox_reader LOGIN",
    "CREATE ROLE pricing_caller_development LOGIN",
    "CREATE ROLE tollchat_agent_development LOGIN",
    "CREATE DATABASE nova_toll_development",
    "CREATE ROLE rds_iam",
    "CREATE ROLE rds_admin LOGIN CREATEROLE CREATEDB",
    "GRANT rds_iam TO rds_admin WITH ADMIN OPTION, INHERIT FALSE, SET FALSE",
]
RELAYS = {
    "relay": ("factory_sandbox", "6432", "15"),
    "relay-read": ("factory_sandbox_reader", "6433", "5"),
    "relay-chaos-lab": ("chaos_lab", "6434", "8"),
    "relay-pricing": ("pricing_caller_development", "6435", "4"),
    "relay-tollchat": ("tollchat_agent_development", "6436", "4"),
}
DATABASES = {
    "relay": "factory_sandbox",
    "relay-read": "factory_sandbox",
    "relay-chaos-lab": "chaos_lab",
    "relay-pricing": "nova_toll_development",
    "relay-tollchat": "nova_toll_development",
}


def docker(*args: str, check: bool = True) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        ["docker", *args], capture_output=True, text=True, check=check
    )


def until(probe: list[str], container: str) -> None:
    for _ in range(60):
        if docker(*probe, check=False).returncode == 0:
            return
        state = docker("inspect", "--format", "{{.State.Running}}", container)
        assert state.stdout.strip() == "true", docker("logs", container).stderr
        time.sleep(1)
    raise AssertionError(f"never ready: {probe}")


@pytest.fixture
def relay(tmp_path: Path) -> Iterator[str]:
    name = f"relay-{uuid.uuid4().hex[:8]}"
    try:
        docker("network", "create", name)
        docker("run", "--detach", "--name", f"{name}-rds", "--network", name,
               "--network-alias", RDS_HOST, "--env", "POSTGRES_HOST_AUTH_METHOD=trust",
               "--entrypoint", "sh", POSTGRES, "-c", UPSTREAM)  # fmt: skip
        until(
            [
                "exec",
                f"{name}-rds",
                "psql",
                "-h",
                "localhost",
                "-U",
                "postgres",
                "-c",
                "select 1",
            ],
            f"{name}-rds",
        )
        docker("exec", f"{name}-rds", "psql", "-U", "postgres", "-v", "ON_ERROR_STOP=1",
               *(arg for sql in ROLES for arg in ("-c", sql)))  # fmt: skip
        docker(
            "cp", str(FACTORY / "relay/chaos-lab.sql"), f"{name}-rds:/tmp/chaos-lab.sql"
        )
        docker("exec", f"{name}-rds", "psql", "-U", "rds_admin", "-d", "postgres",
               "-v", "ON_ERROR_STOP=1", "-f", "/tmp/chaos-lab.sql")  # fmt: skip
        (tmp_path / "rds").mkdir()
        docker("cp", f"{name}-rds:/tmp/cert", str(tmp_path / "rds/rds-ca.pem"))
        (tmp_path / "rds/rds-ca.pem").chmod(0o644)
        docker(
            "build",
            "--quiet",
            "--tag",
            "factory-relay:test",
            str(FACTORY / "relay"),
        )
        for alias, (user, port, connections) in RELAYS.items():
            container = f"{name}-{alias}"
            docker("create", "--name", container, "--network", name, "--network-alias", alias,
                   "--env", f"FACTORY_RDS_HOST={RDS_HOST}", "--env", f"RELAY_USER={user}",
                   "--env", f"RELAY_PORT={port}", "--env", f"RELAY_CONNECTIONS={connections}",
                   "--env", f"RELAY_DATABASE={DATABASES[alias]}",
                   "--env", "AWS_ACCESS_KEY_ID=AKIAEXAMPLEEXAMPLE", "--env", "AWS_SECRET_ACCESS_KEY=example",
                   "factory-relay:test")  # fmt: skip
            docker("cp", str(tmp_path / "rds"), f"{container}:/rds")
            docker("start", container)
            until(client(name, user, DATABASES[alias], "select 1", alias), container)
        yield name
    finally:
        docker(
            "rm",
            "--force",
            *(f"{name}-{alias}" for alias in RELAYS),
            f"{name}-rds",
            check=False,
        )
        docker("network", "rm", name, check=False)


def client(
    name: str, user: str, database: str, sql: str, alias: str = "relay"
) -> list[str]:
    return ["run", "--rm", "--network", name, "--env", "PGCONNECT_TIMEOUT=5", POSTGRES,
            "psql", "-X", "-At", "-h", alias, "-p", RELAYS[alias][1], "-U", user,
            "-d", database, "-c", sql]  # fmt: skip


def test_relay_pins_the_sandbox_login_over_verified_tls(relay: str) -> None:
    pinned = docker(*client(relay, "factory_sandbox", "factory_sandbox",
        "select current_user, current_database(), ssl from pg_stat_ssl where pid = pg_backend_pid()"))  # fmt: skip
    assert pinned.stdout.strip() == "factory_sandbox|factory_sandbox|t"
    phoenix_user = docker(
        *client(relay, "phoenix_factory", "phoenix", "select 1"), check=False
    )
    assert (
        phoenix_user.returncode != 0 and "authentication failed" in phoenix_user.stderr
    )
    for database in ("phoenix", "postgres"):
        other = docker(
            *client(relay, "factory_sandbox", database, "select 1"), check=False
        )
        assert other.returncode != 0 and "no such database" in other.stderr
    assert "X-Amz-Signature" not in docker("logs", f"{relay}-relay").stderr


def test_relay_queues_clients_beyond_its_upstream_cap(relay: str) -> None:
    script = (
        "for i in $(seq 20); do psql -X -h relay -p 6432 -U factory_sandbox -d factory_sandbox"
        " -Atc 'select pg_sleep(3)' >/dev/null & done; wait; echo done"
    )
    burst = subprocess.Popen(
        ["docker", "run", "--rm", "--network", relay, "--entrypoint", "bash", POSTGRES, "-c", script],
        stdout=subprocess.PIPE, text=True,
    )  # fmt: skip
    time.sleep(2)
    upstream = docker("exec", f"{relay}-rds", "psql", "-U", "postgres", "-At", "-c",
        "select count(*) from pg_stat_activity where usename = 'factory_sandbox'")  # fmt: skip
    assert 0 < int(upstream.stdout) <= 15
    assert burst.communicate(timeout=60)[0].strip() == "done"


def test_read_relay_serves_only_the_reader(relay: str) -> None:
    reader = docker(
        *client(
            relay,
            "factory_sandbox_reader",
            "factory_sandbox",
            "select current_user",
            "relay-read",
        )
    )
    assert reader.stdout.strip() == "factory_sandbox_reader"
    writer = docker(
        *client(relay, "factory_sandbox", "factory_sandbox", "select 1", "relay-read"),
        check=False,
    )
    assert writer.returncode != 0 and "authentication failed" in writer.stderr


@pytest.mark.parametrize(
    ("alias", "login", "other_login"),
    [
        ("relay-pricing", "pricing_caller_development", "tollchat_agent_development"),
        ("relay-tollchat", "tollchat_agent_development", "pricing_caller_development"),
    ],
)
def test_tollchat_relays_serve_only_their_development_login(
    relay: str, alias: str, login: str, other_login: str
) -> None:
    pinned = docker(*client(relay, login, "nova_toll_development",
        "select current_user, current_database()", alias))  # fmt: skip
    assert pinned.stdout.strip() == f"{login}|nova_toll_development"
    for user, database in (
        (other_login, "nova_toll_development"),
        (login, "factory_sandbox"),
    ):
        other = docker(*client(relay, user, database, "select 1", alias), check=False)
        assert other.returncode != 0


def test_chaos_lab_relay_owns_only_its_database(relay: str) -> None:
    owner = docker(*client(relay, "chaos_lab", "chaos_lab",
        "create table t (n int); insert into t values (1);"
        " select current_user, current_database(), current_setting('statement_timeout')",
        "relay-chaos-lab"))  # fmt: skip
    assert owner.stdout.strip().splitlines()[-1] == "chaos_lab|chaos_lab|15min"
    for user, database in (
        ("factory_sandbox", "chaos_lab"),
        ("chaos_lab", "factory_sandbox"),
    ):
        other = docker(
            *client(relay, user, database, "select 1", "relay-chaos-lab"), check=False
        )
        assert other.returncode != 0


def test_chaos_lab_setup_leaves_the_admin_out_and_public_off(relay: str) -> None:
    state = docker("exec", f"{relay}-rds", "psql", "-U", "postgres", "-At", "-c",
        "select (select count(*) from pg_auth_members m join pg_roles r on r.oid = m.roleid"
        "  join pg_roles u on u.oid = m.member"
        "  where r.rolname = 'chaos_lab' and u.rolname = 'rds_admin' and m.set_option),"
        " has_database_privilege('public', 'chaos_lab', 'connect'),"
        " pg_has_role('chaos_lab', 'rds_iam', 'member')")  # fmt: skip
    assert state.stdout.strip() == "0|f|t"
