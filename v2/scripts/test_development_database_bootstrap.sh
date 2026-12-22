#!/usr/bin/env bash
set -euo pipefail

if [[ -v NOVA_TOLL_ADMIN_URL ]]; then
  echo 'disposable bootstrap tests refuse NOVA_TOLL_ADMIN_URL' >&2
  exit 2
fi

production_db="nova_toll"
development_db="nova_toll_development"
development_roles=(
  pricing_loader_writer_development pricing_reader_development oracle_owner_development
  tollchat_agent_development pricing_caller_development
  pricing_owner_development schema_migrator_development
)
login_roles=(
  pricing_loader_writer pricing_reader tollchat_agent pricing_caller
  pricing_loader_writer_development pricing_reader_development tollchat_agent_development
  pricing_caller_development schema_migrator_development
)

sentinel='VERIFIER_SENTINEL_SECRET'
sentinel_output="$(mktemp)"
mismatch_container=''
cleanup() {
  [[ -z "$mismatch_container" ]] || docker rm --force "$mismatch_container" >/dev/null
  rm -f -- "$sentinel_output"
}
trap cleanup EXIT
if PGHOST=127.0.0.1 PGPORT=1 PGUSER=ambient PGPASSWORD=ambient \
  NOVA_TOLL_ADMIN_URL="postgresql://review_user:${sentinel}@127.0.0.1:1/postgres" \
  python3 v2/scripts/bootstrap_development_database.py >"$sentinel_output" 2>&1; then
  echo 'bootstrap accepted an unreachable sentinel connection' >&2
  exit 1
fi
python3 v2/scripts/assert_test_output.py "$sentinel" "$sentinel_output"

NOVA_TOLL_EXPECTED_RDS_ENDPOINT=127.0.0.1 \
NOVA_TOLL_ADMIN_URL="postgresql://review_user:${sentinel}@127.0.0.1:1/postgres?sslmode=verify-full&sslrootcert=%2Ftmp%2Fca%20bundle.pem" \
  PGSSLMODE=disable PGSSLROOTCERT=ambient python3 - <<'PY'
import importlib.util
import os
from pathlib import Path

path = Path("v2/scripts/bootstrap_development_database.py")
spec = importlib.util.spec_from_file_location("bootstrap", path)
bootstrap = importlib.util.module_from_spec(spec)
spec.loader.exec_module(bootstrap)
captured = {}
bootstrap.run = lambda *args, **kwargs: captured.update(args=args, env=kwargs["env"])
bootstrap.psql("postgres", sql="SELECT 1")
assert captured["args"] == ("psql", "-X", "--set", "ON_ERROR_STOP=1")
assert "VERIFIER_SENTINEL_SECRET" not in repr(captured["args"])
assert captured["env"]["PGSSLMODE"] == "verify-full"
assert captured["env"]["PGSSLROOTCERT"] == "/tmp/ca bundle.pem"
PY

NOVA_TOLL_EXPECTED_RDS_ENDPOINT=nova-toll-db.example \
NOVA_TOLL_RDS_LOCAL_PORT=15432 \
NOVA_TOLL_ADMIN_URL="postgresql://review_user:${sentinel}@nova-toll-db.example/postgres?sslmode=verify-full&sslrootcert=system" \
  PGHOSTADDR=ambient PGPORT=ambient PGSSLMODE=disable PGSSLROOTCERT=ambient python3 - <<'PY'
import importlib.util
import os
from pathlib import Path

path = Path("v2/scripts/bootstrap_development_database.py")
spec = importlib.util.spec_from_file_location("bootstrap", path)
bootstrap = importlib.util.module_from_spec(spec)
spec.loader.exec_module(bootstrap)

def invoke(**values):
    previous = os.environ.copy()
    try:
        os.environ.clear()
        os.environ.update(values)
        captured = {}
        bootstrap.run = lambda *args, **kwargs: captured.update(env=kwargs["env"])
        bootstrap.psql("postgres", sql="SELECT 1")
        return captured["env"]
    finally:
        os.environ.clear()
        os.environ.update(previous)

environment = invoke(
    NOVA_TOLL_EXPECTED_RDS_ENDPOINT="nova-toll-db.example",
    NOVA_TOLL_RDS_LOCAL_PORT="15432",
    NOVA_TOLL_ADMIN_URL=(
        "postgresql://review_user:sentinel@nova-toll-db.example/postgres?"
        "sslmode=verify-full&sslrootcert=system"
    ),
    PGHOSTADDR="ambient",
    PGPORT="ambient",
    PGSSLMODE="disable",
    PGSSLROOTCERT="ambient",
)
assert environment["PGHOST"] == "nova-toll-db.example"
assert environment["PGHOSTADDR"] == "127.0.0.1"
assert environment["PGPORT"] == "15432"
assert environment["PGSSLMODE"] == "verify-full"
assert environment["PGSSLROOTCERT"] == "system"

invalid = {
    "NOVA_TOLL_RDS_LOCAL_PORT": "15432",
    "NOVA_TOLL_ADMIN_URL": (
        "postgresql://review_user:sentinel@nova-toll-db.example/postgres?"
        "sslmode=verify-full&sslrootcert=system"
    ),
    "PGSSLMODE": "disable",
    "PGSSLROOTCERT": "ambient",
}
for name, values in (
    ("absent endpoint", invalid),
    ("mismatched endpoint", {**invalid, "NOVA_TOLL_EXPECTED_RDS_ENDPOINT": "other.example"}),
    ("missing admin URL", {"NOVA_TOLL_EXPECTED_RDS_ENDPOINT": "nova-toll-db.example", "NOVA_TOLL_RDS_LOCAL_PORT": "15432", "PGSSLMODE": "verify-full", "PGSSLROOTCERT": "/ambient/ca.pem"}),
    ("queryless URL", {**invalid, "NOVA_TOLL_EXPECTED_RDS_ENDPOINT": "nova-toll-db.example", "NOVA_TOLL_ADMIN_URL": "postgresql://review_user:sentinel@nova-toll-db.example/postgres", "PGSSLROOTCERT": "/ambient/ca.pem"}),
    ("missing sslmode", {**invalid, "NOVA_TOLL_EXPECTED_RDS_ENDPOINT": "nova-toll-db.example", "NOVA_TOLL_ADMIN_URL": "postgresql://review_user:sentinel@nova-toll-db.example/postgres?sslrootcert=system"}),
    ("wrong sslmode", {**invalid, "NOVA_TOLL_EXPECTED_RDS_ENDPOINT": "nova-toll-db.example", "NOVA_TOLL_ADMIN_URL": "postgresql://review_user:sentinel@nova-toll-db.example/postgres?sslmode=disable&sslrootcert=system"}),
    ("missing sslrootcert", {**invalid, "NOVA_TOLL_EXPECTED_RDS_ENDPOINT": "nova-toll-db.example", "NOVA_TOLL_ADMIN_URL": "postgresql://review_user:sentinel@nova-toll-db.example/postgres?sslmode=verify-full", "PGSSLROOTCERT": "/ambient/ca.pem"}),
    ("blank sslrootcert", {**invalid, "NOVA_TOLL_EXPECTED_RDS_ENDPOINT": "nova-toll-db.example", "NOVA_TOLL_ADMIN_URL": "postgresql://review_user:sentinel@nova-toll-db.example/postgres?sslmode=verify-full&sslrootcert=%20"}),
):
    try:
        invoke(**values)
    except RuntimeError:
        continue
    raise AssertionError(f"accepted invalid local trust input: {name}")
PY

for invalid_port in 0 65536 15432x; do
  if NOVA_TOLL_RDS_LOCAL_PORT="$invalid_port" \
    NOVA_TOLL_EXPECTED_RDS_ENDPOINT=127.0.0.1 \
    NOVA_TOLL_ADMIN_URL="postgresql://review_user:${sentinel}@127.0.0.1:1/postgres?sslmode=verify-full" \
    python3 - <<'PY' >"$sentinel_output" 2>&1
import importlib.util
from pathlib import Path

path = Path("v2/scripts/bootstrap_development_database.py")
spec = importlib.util.spec_from_file_location("bootstrap", path)
bootstrap = importlib.util.module_from_spec(spec)
spec.loader.exec_module(bootstrap)
bootstrap.psql("postgres", sql="SELECT 1")
PY
  then
    echo 'bootstrap accepted an invalid local forwarding port' >&2
    exit 1
  fi
  python3 v2/scripts/assert_test_output.py "$sentinel" "$sentinel_output"
done

NOVA_TOLL_EXPECTED_RDS_ENDPOINT=127.0.0.1 \
NOVA_TOLL_ADMIN_URL="postgresql://review_user:${sentinel}@127.0.0.1:1/postgres?sslmode=verify-full&sslrootcert=system" \
  python3 - <<'PY'
import importlib.util
from pathlib import Path

path = Path("v2/scripts/bootstrap_development_database.py")
spec = importlib.util.spec_from_file_location("bootstrap", path)
bootstrap = importlib.util.module_from_spec(spec)
spec.loader.exec_module(bootstrap)
captured = {}
bootstrap.run = lambda *args, **kwargs: captured.update(env=kwargs["env"])
bootstrap.psql("postgres", sql="SELECT 1")
assert captured["env"]["PGSSLROOTCERT"] == "system"
PY

for invalid_url in \
  "postgresql://review_user:${sentinel}@127.0.0.1/postgres?application_name=bootstrap" \
  "postgresql://review_user:${sentinel}@127.0.0.1/postgres?sslmode=verify-full&sslmode=verify-full" \
  "postgresql://review_user:${sentinel}@127.0.0.1/postgres?sslmode=disable" \
  "postgresql://review_user:${sentinel}@127.0.0.1/postgres?sslmode=" \
  "postgresql://review_user:${sentinel}@127.0.0.1/postgres?sslmode=verify-full&sslrootcert=" \
  "postgresql://review_user:${sentinel}@127.0.0.1/postgres?sslrootcert=system" \
  "postgresql://review_user:${sentinel}@example／com/postgres" \
  "postgresql://review_user:${sentinel}@127.0.0.1/postgres?" \
  "postgresql://review_user:${sentinel}@127.0.0.1/postgres#" \
  "postgresql://review_user:${sentinel}@127.0.0.1/postgres?sslmode=verify-full#fragment"; do
  if NOVA_TOLL_EXPECTED_RDS_ENDPOINT=127.0.0.1 \
    NOVA_TOLL_RDS_LOCAL_PORT=15432 NOVA_TOLL_ADMIN_URL="$invalid_url" \
    PGSSLMODE=disable PGSSLROOTCERT=ambient \
    python3 - <<'PY' >"$sentinel_output" 2>&1
import importlib.util
from pathlib import Path

path = Path("v2/scripts/bootstrap_development_database.py")
spec = importlib.util.spec_from_file_location("bootstrap", path)
bootstrap = importlib.util.module_from_spec(spec)
spec.loader.exec_module(bootstrap)
bootstrap.psql("postgres", sql="SELECT 1")
PY
  then
    echo 'bootstrap accepted an invalid administrator TLS URL' >&2
    exit 1
  fi
  python3 v2/scripts/assert_test_output.py "$sentinel" "$sentinel_output"
done

if [[ -n "${POSTGRES_CONTAINER_ID:-}" ]]; then
  # The factory sandbox cannot reach the Docker host's loopback, so it names a
  # network namespace it shares; the fixture listens there on a free port.
  if [[ -n "${DISPOSABLE_DOCKER_NETWORK:-}" ]]; then
    server_port="$(python3 -c 'import socket; s = socket.socket(); s.bind(("127.0.0.1", 0)); print(s.getsockname()[1])')"
    placement=(--network "$DISPOSABLE_DOCKER_NETWORK")
    server=(-c "port=$server_port")
  else
    server_port=5432
    placement=(-p 127.0.0.1::5432)
    server=()
  fi
  mismatch_container="$(docker run -d --rm -e POSTGRES_HOST_AUTH_METHOD=trust \
    "${placement[@]}" postgis/postgis:17-3.5 "${server[@]}")"
  for _attempt in {1..30}; do
    if docker exec "$mismatch_container" pg_isready --username postgres --port "$server_port" >/dev/null; then
      break
    fi
    sleep 1
  done
  if [[ -n "${DISPOSABLE_DOCKER_NETWORK:-}" ]]; then
    mismatch_port="$server_port"
  else
    mismatch_port="$(docker inspect --format '{{(index (index .NetworkSettings.Ports "5432/tcp") 0).HostPort}}' "$mismatch_container")"
  fi
  interceptors="$(mktemp -d)"
  real_psql="$(command -v psql)"
  trap 'rm -rf -- "$interceptors"; cleanup' EXIT
  printf '%s\n' '#!/usr/bin/env bash' 'echo destructive command reached >&2' 'exit 91' >"$interceptors/dropdb"
  printf '%s\n' '#!/usr/bin/env bash' 'echo destructive command reached >&2' 'exit 91' >"$interceptors/createdb"
  printf '%s\n' '#!/usr/bin/env bash' \
    'case "$*" in *"DROP ROLE"*|*"CREATE ROLE"*|*"CREATE DATABASE"*) echo destructive command reached >&2; exit 91;; esac' \
    "exec $(printf '%q' "$real_psql") \"\$@\"" >"$interceptors/psql"
  chmod +x "$interceptors/dropdb" "$interceptors/createdb" "$interceptors/psql"
  if PATH="$interceptors:$PATH" PGHOST=127.0.0.1 PGPORT="$mismatch_port" PGUSER=postgres \
    v2/scripts/run_db_tests.sh "$(git rev-parse HEAD^)" >"$sentinel_output" 2>&1; then
    echo 'mismatched disposable container was accepted' >&2
    exit 1
  fi
  python3 v2/scripts/assert_test_output.py 'destructive command reached' "$sentinel_output"
  docker rm --force "$mismatch_container" >/dev/null
  mismatch_container=''
  rm -rf -- "$interceptors"
  trap cleanup EXIT
fi

createdb --template template0 "$development_db"
if python3 v2/scripts/bootstrap_development_database.py; then
  echo "bootstrap accepted a pre-existing development database" >&2
  exit 1
fi
dropdb "$development_db"

psql --dbname postgres --set ON_ERROR_STOP=1 \
  --command 'CREATE ROLE pricing_loader_writer_development'
if python3 v2/scripts/bootstrap_development_database.py; then
  echo "bootstrap accepted a pre-existing development role" >&2
  exit 1
fi
psql --dbname postgres --set ON_ERROR_STOP=1 <<'SQL'
DO $$
BEGIN
  IF EXISTS (SELECT 1 FROM pg_database WHERE datname = 'nova_toll_development') THEN
    RAISE EXCEPTION 'failed preflight created the development database';
  END IF;
END $$;
DROP ROLE pricing_loader_writer_development;
SQL

psql --dbname postgres --set ON_ERROR_STOP=1 <<'SQL'
CREATE ROLE bootstrap_unexpected_connect LOGIN;
GRANT CONNECT ON DATABASE nova_toll TO bootstrap_unexpected_connect;
SQL
if python3 v2/scripts/bootstrap_development_database.py; then
  echo "bootstrap accepted an unexpected production CONNECT grantee" >&2
  exit 1
fi
psql --dbname postgres --set ON_ERROR_STOP=1 <<'SQL'
REVOKE CONNECT ON DATABASE nova_toll FROM bootstrap_unexpected_connect;
DROP ROLE bootstrap_unexpected_connect;
CREATE ROLE bootstrap_unexpected_membership NOLOGIN;
GRANT bootstrap_unexpected_membership TO pricing_reader;
SQL
if python3 v2/scripts/bootstrap_development_database.py; then
  echo "bootstrap accepted an unexpected production membership" >&2
  exit 1
fi
psql --dbname postgres --set ON_ERROR_STOP=1 <<'SQL'
REVOKE bootstrap_unexpected_membership FROM pricing_reader;
DROP ROLE bootstrap_unexpected_membership;
ALTER ROLE pricing_reader CREATEDB;
SQL
if python3 v2/scripts/bootstrap_development_database.py; then
  echo "bootstrap accepted unsafe production role attributes" >&2
  exit 1
fi
psql --dbname postgres --set ON_ERROR_STOP=1 \
  --command 'ALTER ROLE pricing_reader NOCREATEDB'

psql --dbname postgres --set ON_ERROR_STOP=1 \
  --command 'REVOKE rds_iam FROM pricing_reader'
if python3 v2/scripts/bootstrap_development_database.py; then
  echo "bootstrap accepted a missing production rds_iam membership" >&2
  exit 1
fi
psql --dbname postgres --set ON_ERROR_STOP=1 \
  --command 'GRANT rds_iam TO pricing_reader'

bootstrap_state="$(psql --dbname postgres --tuples-only --no-align --command "
SELECT datname || '|' || coalesce(shobj_description(oid, 'pg_database'), '') || '|' || coalesce(array_to_string(datacl, ','), '')
FROM pg_database WHERE datname = '$production_db'
")"
assert_failed_bootstrap_is_clean() {
  local current_state
  current_state="$(psql --dbname postgres --tuples-only --no-align --command "
SELECT datname || '|' || coalesce(shobj_description(oid, 'pg_database'), '') || '|' || coalesce(array_to_string(datacl, ','), '')
FROM pg_database WHERE datname = '$production_db'
")"
  [[ "$current_state" == "$bootstrap_state" ]]
  psql --dbname postgres --set ON_ERROR_STOP=1 --command "
DO \$\$
BEGIN
  IF EXISTS (SELECT 1 FROM pg_database WHERE datname = '$development_db')
     OR EXISTS (SELECT 1 FROM pg_roles WHERE rolname = ANY (ARRAY['${development_roles[0]}', '${development_roles[1]}', '${development_roles[2]}', '${development_roles[3]}', '${development_roles[4]}', '${development_roles[5]}', '${development_roles[6]}'])) THEN
    RAISE EXCEPTION 'failed bootstrap left development artifacts';
  END IF;
END \$\$;"
}

for failure_mode in load finalization; do
  if BOOTSTRAP_FAILURE_MODE="$failure_mode" python3 - <<'PY'
import importlib.util
import os
from pathlib import Path

path = Path("v2/scripts/bootstrap_development_database.py")
spec = importlib.util.spec_from_file_location("bootstrap", path)
bootstrap = importlib.util.module_from_spec(spec)
spec.loader.exec_module(bootstrap)
real_psql = bootstrap.psql

def fail_after_create(database, *, sql=None, file=None, variables=None):
    if os.environ["BOOTSTRAP_FAILURE_MODE"] == "load" and file is not None:
        raise RuntimeError("injected load failure")
    if os.environ["BOOTSTRAP_FAILURE_MODE"] == "finalization" and sql and "COMMENT ON DATABASE nova_toll" in sql:
        sql = sql.replace("COMMIT;", "DO $$ BEGIN RAISE EXCEPTION 'injected finalization failure'; END $$;\nCOMMIT;", 1)
    return real_psql(database, sql=sql, file=file, variables=variables)

bootstrap.psql = fail_after_create
try:
    bootstrap.main()
except (RuntimeError, bootstrap.subprocess.CalledProcessError):
    raise SystemExit(0)
raise SystemExit("bootstrap accepted injected failure")
PY
  then
    assert_failed_bootstrap_is_clean
  else
    echo "bootstrap did not fail during injected $failure_mode failure" >&2
    exit 1
  fi
done

python3 v2/scripts/bootstrap_development_database.py
pricing_sha256="$(sha256sum v2/db/schema.sql | awk '{print $1}')"
oracle_sha256="$(sha256sum v2/db/oracle/schema.sql | awk '{print $1}')"
psql --dbname "$development_db" \
  --variable pricing_sha256="$pricing_sha256" \
  --variable oracle_sha256="$oracle_sha256" \
  --file v2/tests/development_bootstrap_contract.sql

history_before="$(psql --dbname "$development_db" --tuples-only --no-align \
  --command 'SELECT concat_ws($$|$$, schema_name, schema_version, migration_id, source_sha256, evidence) FROM tollchat_migration.schema_history ORDER BY schema_name')"
python3 - <<'PY'
import importlib.util
from pathlib import Path

path = Path("v2/scripts/bootstrap_development_database.py")
spec = importlib.util.spec_from_file_location("bootstrap", path)
assert spec and spec.loader
bootstrap = importlib.util.module_from_spec(spec)
spec.loader.exec_module(bootstrap)
bootstrap.bootstrap_development_objects("nova_toll_development")
PY
history_after="$(psql --dbname "$development_db" --tuples-only --no-align \
  --command 'SELECT concat_ws($$|$$, schema_name, schema_version, migration_id, source_sha256, evidence) FROM tollchat_migration.schema_history ORDER BY schema_name')"
[[ "$history_before" == "$history_after" ]]

psql --dbname postgres --set ON_ERROR_STOP=1 <<'SQL'
CREATE ROLE bootstrap_non_superuser LOGIN NOSUPERUSER CREATEDB CREATEROLE NOINHERIT;
GRANT CONNECT, CREATE ON DATABASE nova_toll_development TO bootstrap_non_superuser;
GRANT pricing_owner_development TO bootstrap_non_superuser
  WITH INHERIT FALSE, SET TRUE, ADMIN TRUE;
GRANT oracle_owner_development TO bootstrap_non_superuser
  WITH INHERIT FALSE, SET TRUE, ADMIN TRUE;
SQL
psql --dbname "$development_db" --set ON_ERROR_STOP=1 <<'SQL'
ALTER SCHEMA pricing OWNER TO bootstrap_non_superuser;
ALTER TABLE pricing.schema_version OWNER TO bootstrap_non_superuser;
ALTER TABLE pricing.trip_pricing_i95 OWNER TO bootstrap_non_superuser;
ALTER TABLE pricing.trip_pricing_i66 OWNER TO bootstrap_non_superuser;
ALTER VIEW pricing.current_trip_pricing_i95 OWNER TO bootstrap_non_superuser;
ALTER VIEW pricing.current_trip_pricing_i66 OWNER TO bootstrap_non_superuser;
ALTER VIEW pricing.current_i95_direction OWNER TO bootstrap_non_superuser;
ALTER VIEW pricing.i95_modeled_od_proxy OWNER TO bootstrap_non_superuser;
ALTER VIEW pricing.modeled_trip_pricing_i95 OWNER TO bootstrap_non_superuser;
ALTER VIEW pricing.modeled_current_trip_pricing_i95 OWNER TO bootstrap_non_superuser;
ALTER VIEW pricing.i66_pricing_comparisons OWNER TO bootstrap_non_superuser;
ALTER VIEW pricing.i95_i495_pricing_comparisons OWNER TO bootstrap_non_superuser;
ALTER VIEW pricing.i66_ballpark_samples OWNER TO bootstrap_non_superuser;
ALTER VIEW pricing.i95_i495_ballpark_samples OWNER TO bootstrap_non_superuser;
ALTER VIEW pricing.markets_trip_quotes OWNER TO bootstrap_non_superuser;
ALTER VIEW pricing.markets_trip_spans OWNER TO bootstrap_non_superuser;
ALTER VIEW pricing.markets_ticks OWNER TO bootstrap_non_superuser;
ALTER VIEW pricing.markets_usual_ticks OWNER TO bootstrap_non_superuser;
ALTER VIEW pricing.markets_usual_slots OWNER TO bootstrap_non_superuser;
ALTER VIEW pricing.markets_heatmap OWNER TO bootstrap_non_superuser;
ALTER VIEW pricing.markets_candles_30m OWNER TO bootstrap_non_superuser;
ALTER VIEW pricing.markets_candles_1h OWNER TO bootstrap_non_superuser;
ALTER VIEW pricing.markets_candles_1d OWNER TO bootstrap_non_superuser;
ALTER VIEW pricing.markets_top_movers OWNER TO bootstrap_non_superuser;
ALTER VIEW pricing.markets_stretches OWNER TO bootstrap_non_superuser;
ALTER VIEW pricing.markets_pipeline OWNER TO bootstrap_non_superuser;
ALTER FUNCTION pricing.markets_clock() OWNER TO bootstrap_non_superuser;
ALTER SCHEMA tollchat_migration OWNER TO bootstrap_non_superuser;
ALTER TABLE tollchat_migration.schema_history OWNER TO bootstrap_non_superuser;
SQL
PGUSER=bootstrap_non_superuser python3 - <<'PY'
import importlib.util
from pathlib import Path

path = Path("v2/scripts/bootstrap_development_database.py")
spec = importlib.util.spec_from_file_location("bootstrap", path)
assert spec and spec.loader
bootstrap = importlib.util.module_from_spec(spec)
spec.loader.exec_module(bootstrap)
bootstrap.bootstrap_development_objects("nova_toll_development")
PY
psql --dbname postgres --set ON_ERROR_STOP=1 <<'SQL'
REVOKE CONNECT, CREATE ON DATABASE nova_toll_development FROM bootstrap_non_superuser;
DROP ROLE bootstrap_non_superuser;
SQL

if psql --username schema_migrator_development --dbname "$development_db" \
  --set ON_ERROR_STOP=1 --command \
  'SELECT count(*) FROM tollchat_migration.schema_history' >/dev/null 2>&1; then
  echo 'schema migrator has direct history access' >&2
  exit 1
fi
psql --username schema_migrator_development --dbname "$development_db" \
  --set ON_ERROR_STOP=1 --command \
  'SET ROLE pricing_owner_development; SELECT count(*) FROM tollchat_migration.schema_history' >/dev/null

for role in "${login_roles[@]}"; do
  if [[ "$role" == *_development ]]; then
    own_database="$development_db"
    other_database="$production_db"
  else
    own_database="$production_db"
    other_database="$development_db"
  fi
  psql --username "$role" --dbname "$own_database" --set ON_ERROR_STOP=1 \
    --command 'SELECT current_user' >/dev/null
  if psql --username "$role" --dbname "$other_database" --set ON_ERROR_STOP=1 \
    --command 'SELECT current_user' >/dev/null 2>&1; then
    echo "$role connected to the wrong environment database" >&2
    exit 1
  fi
done
