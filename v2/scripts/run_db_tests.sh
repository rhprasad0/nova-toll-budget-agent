#!/usr/bin/env bash
set -euo pipefail

bootstrap_db="nova_toll_v2_bootstrap_test"
production_db="nova_toll"
development_db="nova_toll_development"
retirement_db="nova_toll_v2_retirement_test"
retirement_divergent_db="nova_toll_v2_retirement_divergent_test"
retirement_dependent_db="nova_toll_v2_retirement_dependent_test"
retirement_role_db="nova_toll_v2_retirement_role_test"
migration_db="nova_toll_v2_migration_test"
if [[ "$#" -ne 1 && "$#" -ne 3 ]]; then
  echo "usage: $0 BASE_GIT_REF [--profile fast|full]" >&2
  exit 2
fi
base_ref="$1"
profile=full
if [[ "$#" -eq 3 ]]; then
  if [[ "$2" != --profile || ( "$3" != fast && "$3" != full ) ]]; then
    echo 'expected --profile fast|full' >&2
    exit 2
  fi
  profile="$3"
fi
cleanup_allowed=false
if [[ -z "$base_ref" ]]; then
  echo "usage: $0 BASE_GIT_REF" >&2
  exit 2
fi
require_disposable_cluster() {
  if [[ -z "${POSTGRES_CONTAINER_ID:-}" ]]; then
    echo "POSTGRES_CONTAINER_ID is required for destructive database tests" >&2
    exit 1
  fi
  if [[ "$(docker inspect --format '{{.Config.Image}}' "$POSTGRES_CONTAINER_ID")" != "postgis/postgis:17-3.5" ]]; then
    echo "POSTGRES_CONTAINER_ID is not the expected disposable PostgreSQL service" >&2
    exit 1
  fi
  local container_identifier target_identifier
  target_identifier="$(psql --dbname postgres --tuples-only --no-align --command \
    'SELECT system_identifier FROM pg_control_system()')"
  container_identifier="$(docker exec "$POSTGRES_CONTAINER_ID" \
    psql -X --username postgres --dbname postgres --tuples-only --no-align --command \
    'SELECT system_identifier FROM pg_control_system()')"
  if [[ -z "$target_identifier" || "$target_identifier" != "$container_identifier" ]]; then
    echo "database target does not match POSTGRES_CONTAINER_ID" >&2
    exit 1
  fi
  local databases
  databases="$(psql --dbname postgres --tuples-only --no-align --command \
    'SELECT datname FROM pg_database ORDER BY datname')"
  if [[ "$databases" != $'postgres\ntemplate0\ntemplate1\ntemplate_postgis' ]]; then
    echo "database target is not an empty disposable cluster" >&2
    exit 1
  fi
}

require_disposable_cluster
# Compiling repeated small route queries costs more than executing them.
export PGOPTIONS="${PGOPTIONS:-} -c jit=off"
export NOVA_TOLL_EXPECTED_RDS_ENDPOINT="${PGHOST:-localhost}"
if [[ "$base_ref" == "0000000000000000000000000000000000000000" ]]; then
  # Keep replaying upgrades from migration 026's declared 1.2.0 source.
  base_ref="$(git log --diff-filter=A --format='%H^' -1 -- \
    v2/db/migrations/026_upgrade_pricing_1_2_0_to_1_3_0.sql)"
fi
retirement_source_ref="$(git log --diff-filter=A --format='%H^' -1 -- \
  v2/db/migrations/026_upgrade_pricing_1_2_0_to_1_3_0.sql)"
migration_source_dir="$(mktemp -d)"
retirement_source_dir="$migration_source_dir/retirement"
mkdir "$retirement_source_dir"
git archive "$retirement_source_ref" v2/db | \
  tar -x --directory "$retirement_source_dir"
oracle_rollback_db="nova_toll_v2_oracle_rollback_test"
missing_pricing_db="nova_toll_v2_oracle_missing_pricing_test"
incompatible_pricing_db="nova_toll_v2_oracle_incompatible_pricing_test"
unsafe_agent_db="nova_toll_v2_oracle_unsafe_agent_test"

cleanup_databases() {
  [[ "$cleanup_allowed" == true ]] || return
  for database in "$bootstrap_db" "$production_db" "$development_db" "$retirement_db" "$migration_db" \
    "$retirement_divergent_db" "$retirement_dependent_db" \
    "$retirement_role_db" \
    "$oracle_rollback_db" "$missing_pricing_db" "$incompatible_pricing_db" \
    "$unsafe_agent_db"; do
    dropdb --if-exists "$database"
  done
  psql --dbname postgres --set ON_ERROR_STOP=1 --command \
    "DROP ROLE IF EXISTS pricing_loader_writer_development, pricing_reader_development, oracle_owner_development, tollchat_agent_development, pricing_caller_development, pricing_owner_development, schema_migrator_development, loader_writer, eval_writer, report_publisher"
}

cleanup() {
  cleanup_databases
  rm -rf -- "$migration_source_dir"
}

dump_schema() {
  if [[ -n "${POSTGRES_CONTAINER_ID:-}" ]]; then
    docker exec "$POSTGRES_CONTAINER_ID" \
      pg_dump --username "${PGUSER:-postgres}" "$@"
  else
    pg_dump "$@"
  fi
}

normalize_schema_dump() {
  # Grant order records installation history, not a schema difference.
  python3 -c 'import re, sys
text = re.sub(r"^\\(?:un)?restrict .*\n", "", sys.stdin.read(), flags=re.M)
print(re.sub(r"(?:^GRANT [^\n]+;\n)+", lambda m: "".join(sorted(m[0].splitlines(keepends=True))), text, flags=re.M), end="")'
}

cleanup_allowed=true
trap cleanup EXIT
cleanup_databases

psql --dbname postgres --set ON_ERROR_STOP=1 <<'SQL'
DO $$
BEGIN
  CREATE ROLE rds_iam;
EXCEPTION
  WHEN duplicate_object THEN NULL;
END $$;
SQL

createdb --template template0 "$development_db"
psql --dbname "$development_db" --set ON_ERROR_STOP=1 \
  --command 'CREATE SCHEMA fresh_preflight_sentinel'
if python3 v2/scripts/bootstrap_development_database.py --fresh-development; then
  echo "fresh bootstrap accepted a non-empty initial database" >&2
  exit 1
fi
dropdb "$development_db"

createdb --template template0 "$development_db"
psql --dbname postgres --set ON_ERROR_STOP=1 \
  --command 'CREATE ROLE pricing_reader_development'
if python3 v2/scripts/bootstrap_development_database.py --fresh-development; then
  echo "fresh bootstrap accepted a pre-existing development role" >&2
  exit 1
fi
dropdb "$development_db"
psql --dbname postgres --set ON_ERROR_STOP=1 \
  --command 'DROP ROLE pricing_reader_development'

createdb --template template0 "$development_db"
createdb --template template0 "$production_db"
if python3 v2/scripts/bootstrap_development_database.py --fresh-development; then
  echo "fresh bootstrap accepted an existing split-environment cluster" >&2
  exit 1
fi
if psql --dbname "$development_db" --tuples-only --no-align --command \
  "SELECT count(*) FROM pg_namespace WHERE nspname IN ('pricing', 'oracle')" | grep -qx 0; then
  :
else
  echo "fresh ambiguity preflight ran DDL" >&2
  exit 1
fi
dropdb "$development_db"
dropdb "$production_db"

createdb --template template0 "$development_db"
if BOOTSTRAP_FAILURE_MODE=fresh python3 - <<'PY'
import importlib.util
import os
from pathlib import Path

path = Path("v2/scripts/bootstrap_development_database.py")
spec = importlib.util.spec_from_file_location("bootstrap", path)
assert spec and spec.loader
bootstrap = importlib.util.module_from_spec(spec)
spec.loader.exec_module(bootstrap)
real_psql = bootstrap.psql

def fail_after_finalization(database, *, sql=None, file=None, variables=None):
    if os.environ["BOOTSTRAP_FAILURE_MODE"] == "fresh" and sql and "COMMENT ON DATABASE nova_toll_development" in sql and "COMMIT;" in sql:
        sql = sql.replace("COMMIT;", "DO $$ BEGIN RAISE EXCEPTION 'injected fresh failure'; END $$;\nCOMMIT;", 1)
    return real_psql(database, sql=sql, file=file, variables=variables)

bootstrap.psql = fail_after_finalization
try:
    bootstrap.main()
except (RuntimeError, bootstrap.subprocess.CalledProcessError):
    raise SystemExit(0)
raise SystemExit("fresh bootstrap accepted injected failure")
PY
then
  if psql --dbname postgres --tuples-only --no-align --command \
    "SELECT count(*) FROM pg_roles WHERE rolname LIKE '%\\_development' ESCAPE '\\'" | grep -qx 0 &&
    psql --dbname "$development_db" --tuples-only --no-align --command \
    "SELECT count(*) FROM pg_namespace WHERE nspname IN ('pricing', 'oracle')" | grep -qx 0; then
    :
  else
    echo "fresh bootstrap cleanup left development artifacts" >&2
    exit 1
  fi
else
  echo "fresh bootstrap did not fail during injected finalization failure" >&2
  exit 1
fi
dropdb "$development_db"

createdb --template template0 "$development_db"
python3 v2/scripts/bootstrap_development_database.py --fresh-development
pricing_sha256="$(sha256sum v2/db/schema.sql | awk '{print $1}')"
oracle_sha256="$(sha256sum v2/db/oracle/schema.sql | awk '{print $1}')"
psql --dbname "$development_db" --variable fresh_development=1 \
  --variable pricing_sha256="$pricing_sha256" \
  --variable oracle_sha256="$oracle_sha256" \
  --file v2/tests/development_bootstrap_contract.sql
if psql --dbname postgres --tuples-only --no-align --command \
  "SELECT count(*) FROM pg_database WHERE datname = '$production_db'" | grep -qx 0 &&
  psql --dbname postgres --tuples-only --no-align --command \
  "SELECT count(*) FROM pg_roles WHERE rolname IN ('pricing_loader_writer', 'pricing_reader', 'oracle_owner', 'tollchat_agent', 'pricing_caller')" | grep -qx 0; then
  :
else
  echo "fresh bootstrap touched production state" >&2
  exit 1
fi
dropdb "$development_db"
psql --dbname postgres --set ON_ERROR_STOP=1 --command \
  'DROP ROLE pricing_loader_writer_development, pricing_reader_development, oracle_owner_development, tollchat_agent_development, pricing_caller_development, pricing_owner_development, schema_migrator_development'

createdb --template template0 "$production_db"
psql --dbname "$production_db" --file v2/db/schema.sql
psql --dbname "$production_db" --file v2/db/roles.sql
psql --dbname "$production_db" --file v2/db/oracle/schema.sql
url_target="$(python3 - <<'PY'
import os
from urllib.parse import quote

host = os.environ.get("PGHOST", "localhost")
host = f"[{host.strip('[]')}]" if ":" in host else host
port = os.environ.get("PGPORT")
user = quote(os.environ.get("PGUSER", "postgres"), safe="")
password = os.environ.get("PGPASSWORD")
credentials = user if password is None else f"{user}:{quote(password, safe='')}"
print(f"postgresql://{credentials}@{host}{f':{port}' if port else ''}/postgres")
PY
)"
if ! PGHOST=127.0.0.1 PGPORT=1 PGUSER=ambient PGPASSWORD=ambient \
  NOVA_TOLL_ADMIN_URL="$url_target" \
  python3 v2/scripts/bootstrap_development_database.py; then
  echo "bootstrap URL did not override ambient PostgreSQL settings" >&2
  exit 1
fi
psql --dbname postgres --set ON_ERROR_STOP=1 <<'SQL'
DO $$
BEGIN
  IF NOT EXISTS (SELECT 1 FROM pg_database WHERE datname = 'nova_toll_development') THEN
    RAISE EXCEPTION 'bootstrap URL did not create the local development database';
  END IF;
END $$;
SQL
dropdb "$development_db"
psql --dbname postgres --set ON_ERROR_STOP=1 --command \
  "DROP ROLE pricing_loader_writer_development, pricing_reader_development, oracle_owner_development, tollchat_agent_development, pricing_caller_development, pricing_owner_development, schema_migrator_development"
if NOVA_TOLL_ADMIN_URL='postgresql://must-not-be-used@127.0.0.1:1/postgres' \
  v2/scripts/test_development_database_bootstrap.sh; then
  echo "disposable bootstrap test accepted NOVA_TOLL_ADMIN_URL" >&2
  exit 1
fi
v2/scripts/test_development_database_bootstrap.sh
python3 - "$migration_source_dir" <<'PY'
from pathlib import Path
import sys
from v2.scripts.bootstrap_development_database import render

directory = Path(sys.argv[1]) / "catalog-grants"
(directory / "tests").mkdir(parents=True)
(directory / "db/migrations").mkdir(parents=True)
render(Path("v2/tests/oracle_catalog_reader_contract.sql"), directory / "tests/contract.sql")
for name in (
    "035_upgrade_oracle_1_15_1_to_1_15_2.sql",
    "036_upgrade_oracle_1_15_2_to_1_16_0.sql",
    "038_upgrade_oracle_1_16_0_to_1_16_1.sql",
):
    render(Path("v2/db/migrations") / name, directory / "db/migrations" / name)
PY
psql --dbname "$development_db" --file "$migration_source_dir/catalog-grants/tests/contract.sql"
development_verify_output="$(python3 v2/scripts/run_development_migrations.py --verify-only)"
jq -e '.status == "ok" and .before == .after and .applied == []' \
  <<<"$development_verify_output" >/dev/null
development_migration_output="$(python3 v2/scripts/run_development_migrations.py)"
DEVELOPMENT_MIGRATION_OUTPUT="$development_migration_output" python3 - <<'PY'
import json
import os
import re

result = json.loads(os.environ["DEVELOPMENT_MIGRATION_OUTPUT"])
assert set(result) == {
    "database", "user", "before", "after", "applied", "commit", "run_id", "status"
}
assert result["database"] == "nova_toll_development"
assert result["user"] == "schema_migrator_development"
assert result["before"] == result["after"] == {"pricing": "1.7.0", "oracle": "1.16.1"}
assert result["applied"] == []
assert re.fullmatch(r"[0-9a-f]{40}", result["commit"])
assert re.fullmatch(
    r"[0-9a-f]{8}-[0-9a-f]{4}-4[0-9a-f]{3}-[89ab][0-9a-f]{3}-[0-9a-f]{12}",
    result["run_id"],
)
assert result["status"] == "ok"
assert not any(
    secret in json.dumps(result).lower()
    for secret in ("password", "token", "endpoint", "host", "port", "url")
)
PY
cat >"$migration_source_dir/run_actual_runner_atomicity.py" <<'PY'
import hashlib
import importlib.util
import os
import sys
from pathlib import Path

path = Path("v2/scripts/run_development_migrations.py")
spec = importlib.util.spec_from_file_location("development_runner", path)
assert spec and spec.loader
runner = importlib.util.module_from_spec(spec)
sys.modules[spec.name] = runner
spec.loader.exec_module(runner)

migration_path = "v2/db/migrations/002_upgrade_pricing_1_0_0_to_1_0_1.sql"
migration = runner.Migration(
    path=migration_path,
    schema="pricing",
    previous="1.0.0",
    target="1.0.1",
    migration_id="002_upgrade_pricing_1_0_0_to_1_0_1.sql",
    number=2,
    source_sha256=hashlib.sha256(Path(migration_path).read_bytes()).hexdigest(),
)

runner._registry = lambda: ((), {"pricing": "1.0.1", "oracle": "1.16.1"})
runner._migration_candidates = lambda _schemas: (migration,)
runner._history_preflight_sql = lambda *_args, **_kwargs: ""


def final_sql(_migrations, _versions, run_id):
    return f"""
SET ROLE pricing_owner_development;
SELECT version AS pricing_after FROM pricing.schema_version WHERE singleton\\gset
RESET ROLE;
SET ROLE oracle_owner_development;
SELECT version AS oracle_after FROM oracle.schema_version WHERE singleton\\gset
RESET ROLE;
\\echo TOLLCHAT_RESULT_{run_id} :pricing_before :oracle_before :pricing_after :oracle_after
SELECT pg_advisory_unlock(hashtext('tollchat-development-schema-migrations'));
"""


runner._final_sql = final_sql

if os.environ.get("SHAPE_FAILURE") == "1":
    shape = os.environ.get("SHAPE_CASE", "outside")
    malformed_sql = {
        "outside": "SELECT 1;\nBEGIN;\nSELECT 2;\nCOMMIT;\n",
        "end_form_feed": "BEGIN;\nSELECT 1; END\f;\nCOMMIT;\n",
        "end_vertical_tab": "BEGIN;\nSELECT 1; END\v;\nCOMMIT;\n",
        "dollar_identifier": "BEGIN;\nSELECT 1 AS foo$tag$;\nCOMMIT;\nSELECT 1 AS bar$tag$;\nCOMMIT;\n",
    }[shape]

    def malformed_render(_source_path, destination):
        destination.write_text(malformed_sql, encoding="utf-8")

    runner.bootstrap.render = malformed_render

try:
    result = runner.run(verify_only=os.environ.get("VERIFY_ONLY") == "1")
except runner.MigrationError:
    raise SystemExit(0 if os.environ.get("EXPECT_FAILURE") == "1" else 1)
if os.environ.get("EXPECT_FAILURE") == "1":
    raise SystemExit("injected migration failure unexpectedly committed")
print(result)
PY

for shape_case in outside end_form_feed end_vertical_tab dollar_identifier; do
  if EXPECT_FAILURE=1 SHAPE_FAILURE=1 SHAPE_CASE="$shape_case" \
    python3 "$migration_source_dir/run_actual_runner_atomicity.py"; then
    :
  else
    echo "actual runner transaction-shape failure did not fail closed: $shape_case" >&2
    exit 1
  fi
done

cat >"$migration_source_dir/run_actual_runner_partial_history.py" <<'PY'
import importlib.util
import os
import sys
from pathlib import Path

path = Path("v2/scripts/run_development_migrations.py")
spec = importlib.util.spec_from_file_location("development_runner", path)
assert spec and spec.loader
runner = importlib.util.module_from_spec(spec)
sys.modules[spec.name] = runner
spec.loader.exec_module(runner)

try:
    result = runner.run()
except runner.MigrationError:
    raise SystemExit(0 if os.environ.get("EXPECT_FAILURE") == "1" else 1)
if os.environ.get("EXPECT_FAILURE") == "1":
    raise SystemExit("partial history unexpectedly passed the real preflight")
print(result)
PY

reset_pricing_for_runner_test() {
  psql --dbname "$development_db" --set ON_ERROR_STOP=1 --command \
    "SET ROLE pricing_owner_development; UPDATE pricing.schema_version SET version = '1.0.0' WHERE singleton; RESET ROLE; DELETE FROM tollchat_migration.schema_history WHERE migration_id = '002_upgrade_pricing_1_0_0_to_1_0_1.sql';"
}

reset_pricing_for_runner_test
# A pending upgrade is a verification failure, never permission to migrate.
EXPECT_FAILURE=1 VERIFY_ONLY=1 python3 "$migration_source_dir/run_actual_runner_atomicity.py"
test "$(psql --dbname "$development_db" --tuples-only --no-align --command \
  'SELECT version FROM pricing.schema_version WHERE singleton')" = "1.0.0"
test "$(psql --dbname "$development_db" --tuples-only --no-align --command \
  "SELECT count(*) FROM tollchat_migration.schema_history WHERE migration_id = '002_upgrade_pricing_1_0_0_to_1_0_1.sql'")" = "0"
psql --dbname "$development_db" --set ON_ERROR_STOP=1 <<'SQL'
CREATE OR REPLACE FUNCTION public.fail_development_migration_history()
RETURNS trigger
LANGUAGE plpgsql
AS $$
BEGIN
  IF NEW.migration_id = '002_upgrade_pricing_1_0_0_to_1_0_1.sql' THEN
    RAISE EXCEPTION 'injected migration history failure';
  END IF;
  RETURN NEW;
END;
$$;
CREATE TRIGGER fail_development_migration_history
BEFORE INSERT ON tollchat_migration.schema_history
FOR EACH ROW EXECUTE FUNCTION public.fail_development_migration_history();
SQL
if EXPECT_FAILURE=1 python3 "$migration_source_dir/run_actual_runner_atomicity.py"; then
  :
else
  echo "actual runner history failure did not fail closed" >&2
  exit 1
fi
psql --dbname "$development_db" --set ON_ERROR_STOP=1 --command \
  'DROP TRIGGER fail_development_migration_history ON tollchat_migration.schema_history; DROP FUNCTION public.fail_development_migration_history()'
test "$(psql --dbname "$development_db" --tuples-only --no-align --command \
  'SELECT version FROM pricing.schema_version WHERE singleton')" = "1.0.0"
test "$(psql --dbname "$development_db" --tuples-only --no-align --command \
  "SELECT count(*) FROM tollchat_migration.schema_history WHERE migration_id = '002_upgrade_pricing_1_0_0_to_1_0_1.sql'")" = "0"

reset_pricing_for_runner_test
psql --dbname "$development_db" --set ON_ERROR_STOP=1 <<'SQL'
CREATE OR REPLACE FUNCTION public.conflict_development_migration_history()
RETURNS trigger
LANGUAGE plpgsql
AS $$
BEGIN
  IF NEW.migration_id = '002_upgrade_pricing_1_0_0_to_1_0_1.sql'
     AND pg_trigger_depth() = 1 THEN
    INSERT INTO tollchat_migration.schema_history (
      schema_name, schema_version, migration_id, source_path, source_sha256,
      evidence, is_baseline
    ) VALUES (
      NEW.schema_name, NEW.schema_version, NEW.migration_id, NEW.source_path,
      NEW.source_sha256, NEW.evidence, NEW.is_baseline
    );
  END IF;
  RETURN NEW;
END;
$$;
CREATE TRIGGER conflict_development_migration_history
BEFORE INSERT ON tollchat_migration.schema_history
FOR EACH ROW EXECUTE FUNCTION public.conflict_development_migration_history();
SQL
if EXPECT_FAILURE=1 python3 "$migration_source_dir/run_actual_runner_atomicity.py"; then
  :
else
  echo "actual runner history conflict did not fail closed" >&2
  exit 1
fi
psql --dbname "$development_db" --set ON_ERROR_STOP=1 --command \
  'DROP TRIGGER conflict_development_migration_history ON tollchat_migration.schema_history; DROP FUNCTION public.conflict_development_migration_history()'
test "$(psql --dbname "$development_db" --tuples-only --no-align --command \
  'SELECT version FROM pricing.schema_version WHERE singleton')" = "1.0.0"
test "$(psql --dbname "$development_db" --tuples-only --no-align --command \
  "SELECT count(*) FROM tollchat_migration.schema_history WHERE migration_id = '002_upgrade_pricing_1_0_0_to_1_0_1.sql'")" = "0"

reset_pricing_for_runner_test
python3 "$migration_source_dir/run_actual_runner_atomicity.py" >/dev/null
test "$(psql --dbname "$development_db" --tuples-only --no-align --command \
  'SELECT version FROM pricing.schema_version WHERE singleton')" = "1.0.1"
test "$(psql --dbname "$development_db" --tuples-only --no-align --command \
  "SELECT count(*) FROM tollchat_migration.schema_history WHERE migration_id = '002_upgrade_pricing_1_0_1.sql'")" = "0"
test "$(psql --dbname "$development_db" --tuples-only --no-align --command \
  "SELECT count(*) FROM tollchat_migration.schema_history WHERE migration_id = '002_upgrade_pricing_1_0_0_to_1_0_1.sql'")" = "1"
python3 "$migration_source_dir/run_actual_runner_atomicity.py" >/dev/null

reset_pricing_for_runner_test
psql --dbname "$development_db" --set ON_ERROR_STOP=1 <<'SQL'
CREATE OR REPLACE FUNCTION public.disconnect_development_migration_history()
RETURNS trigger
LANGUAGE plpgsql
AS $$
BEGIN
  IF NEW.migration_id = '002_upgrade_pricing_1_0_0_to_1_0_1.sql' THEN
    PERFORM pg_terminate_backend(pg_backend_pid());
  END IF;
  RETURN NEW;
END;
$$;
CREATE TRIGGER disconnect_development_migration_history
BEFORE INSERT ON tollchat_migration.schema_history
FOR EACH ROW EXECUTE FUNCTION public.disconnect_development_migration_history();
SQL
if EXPECT_FAILURE=1 python3 "$migration_source_dir/run_actual_runner_atomicity.py"; then
  :
else
  echo "actual runner disconnect did not fail closed" >&2
  exit 1
fi
psql --dbname "$development_db" --set ON_ERROR_STOP=1 --command \
  'DROP TRIGGER disconnect_development_migration_history ON tollchat_migration.schema_history; DROP FUNCTION public.disconnect_development_migration_history()'
test "$(psql --dbname "$development_db" --tuples-only --no-align --command \
  'SELECT version FROM pricing.schema_version WHERE singleton')" = "1.0.0"
test "$(psql --dbname "$development_db" --tuples-only --no-align --command \
  "SELECT count(*) FROM tollchat_migration.schema_history WHERE migration_id = '002_upgrade_pricing_1_0_0_to_1_0_1.sql'")" = "0"

psql --dbname "$development_db" --set ON_ERROR_STOP=1 --command \
  "SET ROLE pricing_owner_development; UPDATE pricing.schema_version SET version = '1.0.1' WHERE singleton; RESET ROLE; DELETE FROM tollchat_migration.schema_history WHERE NOT is_baseline;"
partial_pricing_before="$(psql --dbname "$development_db" --tuples-only --no-align --command \
  'SELECT version FROM pricing.schema_version WHERE singleton')"
partial_history_before="$(psql --dbname "$development_db" --tuples-only --no-align --command \
  'SELECT count(*) FROM tollchat_migration.schema_history WHERE NOT is_baseline')"
if EXPECT_FAILURE=1 python3 "$migration_source_dir/run_actual_runner_partial_history.py"; then
  :
else
  echo "real runner preflight did not reject partial history" >&2
  exit 1
fi
test "$(psql --dbname "$development_db" --tuples-only --no-align --command \
  'SELECT version FROM pricing.schema_version WHERE singleton')" = "$partial_pricing_before"
test "$(psql --dbname "$development_db" --tuples-only --no-align --command \
  'SELECT count(*) FROM tollchat_migration.schema_history WHERE NOT is_baseline')" = "$partial_history_before"

dropdb "$development_db"
psql --dbname postgres --set ON_ERROR_STOP=1 --command \
  "DROP ROLE pricing_loader_writer_development, pricing_reader_development, oracle_owner_development, tollchat_agent_development, pricing_caller_development, pricing_owner_development, schema_migrator_development"

createdb --template template0 "$bootstrap_db"
psql --dbname "$bootstrap_db" \
  --file v2/db/migrations/001_create_pricing_schema.sql
psql --dbname "$bootstrap_db" \
  --file v2/db/migrations/003_create_oracle_schema.sql
psql --dbname "$bootstrap_db" --file v2/tests/restore_contract.sql

if [[ -n "$base_ref" && "$base_ref" != "0000000000000000000000000000000000000000" ]]; then
  git archive "$base_ref" v2/db | tar -x --directory "$migration_source_dir"
  mapfile -t added_migrations < <(
    git diff --diff-filter=A --name-only "$base_ref" -- \
      'v2/db/migrations/*_upgrade_*_*_to_*.sql' | sort
  )

  for migration in "${added_migrations[@]}"; do
    if [[ ! "$migration" =~ ^v2/db/migrations/[0-9]{3}_upgrade_([a-z][a-z0-9_]*)_([0-9]+_[0-9]+_[0-9]+)_to_([0-9]+_[0-9]+_[0-9]+)\.sql$ ]]; then
      echo "invalid schema upgrade migration name: $migration" >&2
      exit 1
    fi
    schema_name="${BASH_REMATCH[1]}"
    previous_version="${BASH_REMATCH[2]}"
    target_version="${BASH_REMATCH[3]}"
    previous_version="${previous_version//_/.}"
    target_version="${target_version//_/.}"

    dropdb --if-exists "$migration_db"
    createdb "$migration_db"
    case "$schema_name" in
      pricing)
        psql --dbname "$migration_db" \
          --file "$migration_source_dir/v2/db/migrations/001_create_pricing_schema.sql"
        psql --dbname "$migration_db" \
          --file "$migration_source_dir/v2/db/migrations/003_create_oracle_schema.sql"
        ;;
      oracle)
        psql --dbname "$migration_db" \
          --file "$migration_source_dir/v2/db/migrations/001_create_pricing_schema.sql"
        psql --dbname "$migration_db" \
          --file "$migration_source_dir/v2/db/migrations/003_create_oracle_schema.sql"
        ;;
      *)
        echo "database CI cannot prepare $schema_name upgrade source" >&2
        exit 1
        ;;
    esac

    for prerequisite in "${added_migrations[@]}"; do
      if [[ "$prerequisite" == "$migration" ]]; then
        break
      fi
      psql --dbname "$migration_db" --file "$prerequisite"
    done

    installed_version="$(
      psql --dbname "$migration_db" --tuples-only --no-align \
        --command "SELECT version FROM $schema_name.schema_version WHERE singleton"
    )"
    if [[ "$installed_version" != "$previous_version" ]]; then
      echo "$migration starts at $installed_version, expected $previous_version" >&2
      exit 1
    fi

    if [[ "$schema_name:$target_version" == "pricing:1.4.0" ]]; then
      psql --dbname postgres --set ON_ERROR_STOP=1 --command 'CREATE ROLE eval_writer'
    fi

    if [[ "$schema_name:$target_version" == "oracle:1.7.1" ]]; then
      psql --dbname "$migration_db" --set ON_ERROR_STOP=1 \
        --command "UPDATE pricing.schema_version SET version = '1.2.1' WHERE singleton"
    fi

    if [[ "$schema_name:$target_version" == "oracle:1.1.1" ]]; then
      psql --dbname "$migration_db" --set ON_ERROR_STOP=1 <<'SQL'
UPDATE oracle.toll_connection
SET source_metadata = jsonb_set(
  source_metadata,
  '{source_pair,charges,1,price_peak_usd}',
  '"2.01"'::jsonb
)
WHERE connection_id = 'source:greenway:EB:1:28';
SQL
      if psql --dbname "$migration_db" --file "$migration"; then
        echo "oracle 1.1.1 upgrade accepted malformed Greenway charges" >&2
        exit 1
      fi
      psql --dbname "$migration_db" --set ON_ERROR_STOP=1 <<'SQL'
DO $$
BEGIN
  IF (SELECT version FROM oracle.schema_version WHERE singleton) <> '1.1.0' THEN
    RAISE EXCEPTION 'failed Greenway migration changed the installed version';
  END IF;
END $$;
UPDATE oracle.toll_connection
SET source_metadata = jsonb_set(
  source_metadata,
  '{source_pair,charges,1,price_peak_usd}',
  '"2.00"'::jsonb
)
WHERE connection_id = 'source:greenway:EB:1:28';
SQL
    fi

    if [[ "$schema_name:$target_version" == "oracle:1.1.2" ]]; then
      psql --dbname "$migration_db" --set ON_ERROR_STOP=1 <<'SQL'
UPDATE oracle.toll_connection
SET source_metadata = jsonb_set(
  source_metadata,
  '{source_pair,charges,0,price_peak_usd}',
  '"7.81"'::jsonb
)
WHERE connection_id = 'source:greenway:EB:1:28';
SQL
      if psql --dbname "$migration_db" --file "$migration"; then
        echo "oracle 1.1.2 upgrade accepted malformed Greenway charges" >&2
        exit 1
      fi
      psql --dbname "$migration_db" --set ON_ERROR_STOP=1 <<'SQL'
DO $$
BEGIN
  IF (SELECT version FROM oracle.schema_version WHERE singleton) <> '1.1.1' THEN
    RAISE EXCEPTION 'failed conditional DTR migration changed the installed version';
  END IF;
END $$;
UPDATE oracle.toll_connection
SET source_metadata = jsonb_set(
  source_metadata,
  '{source_pair,charges,0,price_peak_usd}',
  '"7.80"'::jsonb
)
WHERE connection_id = 'source:greenway:EB:1:28';
SQL
    fi

    if [[ "$schema_name:$target_version" == "oracle:1.8.0" ]]; then
      for runtime_role in tollchat_agent pricing_caller; do
        psql --dbname "$migration_db" --set ON_ERROR_STOP=1 \
          --command "GRANT CREATE ON SCHEMA oracle TO $runtime_role"
        if psql --dbname "$migration_db" --file "$migration"; then
          echo "oracle 1.8.0 upgrade accepted unsafe $runtime_role grants" >&2
          exit 1
        fi
        psql --dbname "$migration_db" --set ON_ERROR_STOP=1 \
          --variable runtime_role="$runtime_role" <<'SQL'
DO $$
BEGIN
  IF (SELECT version FROM oracle.schema_version WHERE singleton) <> '1.7.1' THEN
    RAISE EXCEPTION 'failed role validation changed the oracle version';
  END IF;
END $$;
REVOKE CREATE ON SCHEMA oracle FROM :runtime_role;
SQL
      done
    fi

    if [[ "$schema_name:$target_version" == "oracle:1.15.1" ]]; then
      psql --dbname "$migration_db" --set ON_ERROR_STOP=1 \
        --command "UPDATE oracle.schema_version SET version = '1.14.1' WHERE singleton"
      if psql --dbname "$migration_db" --file "$migration"; then
        echo "oracle 1.15.1 accepted an incompatible version" >&2
        exit 1
      fi
      psql --dbname "$migration_db" --set ON_ERROR_STOP=1 \
        --command "UPDATE oracle.schema_version SET version = '1.15.0' WHERE singleton; UPDATE oracle.toll_route_point SET label = 'unexpected label' WHERE point_id = 'i495:185ND'"
      if psql --dbname "$migration_db" --file "$migration"; then
        echo "oracle 1.15.1 accepted incompatible source labels" >&2
        exit 1
      fi
      test "$(psql --dbname "$migration_db" --tuples-only --no-align \
        --command 'SELECT version FROM oracle.schema_version WHERE singleton')" = "1.15.0"
      psql --dbname "$migration_db" --set ON_ERROR_STOP=1 \
        --command "UPDATE oracle.toll_route_point SET label = 'Westpark Drive' WHERE point_id = 'i495:185ND'"
    fi

    if [[ "$schema_name:$target_version" == "oracle:1.14.0" ]]; then
      psql --dbname "$migration_db" --set ON_ERROR_STOP=1 \
        --command "UPDATE oracle.schema_version SET version = '1.13.0' WHERE singleton"
      if psql --dbname "$migration_db" --file "$migration"; then
        echo "oracle 1.14.0 upgrade accepted a wrong source version" >&2
        exit 1
      fi
      psql --dbname "$migration_db" --set ON_ERROR_STOP=1 <<'SQL'
DO $$
BEGIN
  IF (SELECT version FROM oracle.schema_version WHERE singleton) <> '1.13.0' THEN
    RAISE EXCEPTION 'failed oracle 1.14.0 version guard changed the installed version';
  END IF;
END $$;
UPDATE oracle.schema_version SET version = '1.13.1' WHERE singleton;
SQL
    fi

    if [[ "$schema_name:$target_version" == "oracle:1.14.1" ]]; then
      psql --dbname "$migration_db" --set ON_ERROR_STOP=1 \
        --command "UPDATE oracle.schema_version SET version = '1.13.0' WHERE singleton"
      if psql --dbname "$migration_db" --file "$migration"; then
        echo "oracle 1.14.1 upgrade accepted a wrong source version" >&2
        exit 1
      fi
      psql --dbname "$migration_db" --set ON_ERROR_STOP=1 <<'SQL'
DO $$
BEGIN
  IF (SELECT version FROM oracle.schema_version WHERE singleton) <> '1.13.0' THEN
    RAISE EXCEPTION 'failed oracle 1.14.1 version guard changed the installed version';
  END IF;
END $$;
UPDATE oracle.schema_version SET version = '1.14.0' WHERE singleton;
UPDATE pricing.schema_version SET version = '1.2.3' WHERE singleton;
SQL
      if psql --dbname "$migration_db" --file "$migration"; then
        echo "oracle 1.14.1 upgrade accepted a wrong pricing version" >&2
        exit 1
      fi
      psql --dbname "$migration_db" --set ON_ERROR_STOP=1 <<'SQL'
DO $$
BEGIN
  IF (SELECT version FROM oracle.schema_version WHERE singleton) <> '1.14.0'
     OR (SELECT version FROM pricing.schema_version WHERE singleton) <> '1.2.3' THEN
    RAISE EXCEPTION 'failed oracle 1.14.1 pricing guard changed state';
  END IF;
END $$;
UPDATE pricing.schema_version SET version = '1.3.0' WHERE singleton;
SQL
    fi

    psql --dbname "$migration_db" --file "$migration"

    installed_version="$(
      psql --dbname "$migration_db" --tuples-only --no-align \
        --command "SELECT version FROM $schema_name.schema_version WHERE singleton"
    )"
    if [[ "$installed_version" != "$target_version" ]]; then
      echo "$migration installed $installed_version, expected $target_version" >&2
      exit 1
    fi

    bootstrap_version="$(
      psql --dbname "$bootstrap_db" --tuples-only --no-align \
        --command "SELECT version FROM $schema_name.schema_version WHERE singleton"
    )"
    if [[ "$target_version" == "$bootstrap_version" ]]; then
      dump_schema --schema-only --schema "$schema_name" --no-owner "$bootstrap_db" | \
        normalize_schema_dump >"$migration_source_dir/bootstrap.sql"
      dump_schema --schema-only --schema "$schema_name" --no-owner "$migration_db" | \
        normalize_schema_dump >"$migration_source_dir/migrated.sql"
      diff -u "$migration_source_dir/bootstrap.sql" "$migration_source_dir/migrated.sql"
    fi

    if [[ "$schema_name:$target_version" == "pricing:1.2.0" ]]; then
      psql --dbname "$migration_db" --set ON_ERROR_STOP=1 \
        --command "REVOKE SELECT ON pricing.i66_ballpark_samples FROM oracle_owner"
      if psql --dbname "$migration_db" --file "$migration"; then
        echo "pricing 1.2.0 rerun accepted a missing oracle_owner grant" >&2
        exit 1
      fi
      psql --dbname "$migration_db" --set ON_ERROR_STOP=1 \
        --command "GRANT SELECT ON pricing.i66_ballpark_samples TO oracle_owner"
    fi

    if [[ "$schema_name:$target_version" == "oracle:1.14.0" ]]; then
      psql --dbname "$migration_db" --set ON_ERROR_STOP=1 \
        --command "DELETE FROM oracle.toll_connection WHERE connection_id = 'i495_1829_to_dulles_toll_road'"
      if psql --dbname "$migration_db" --file "$migration"; then
        echo "oracle 1.14.0 rerun repaired a missing handoff" >&2
        exit 1
      fi
      psql --dbname "$migration_db" --set ON_ERROR_STOP=1 <<'SQL'
INSERT INTO oracle.toll_connection (
  connection_id, from_point_id, to_point_id, connection_type,
  required_i95_direction, source_route_key, source_metadata
) VALUES (
  'i495_1829_to_dulles_toll_road', 'i495:1829ND', 'dtr:1819:entry:WB',
  'toll_handoff', NULL, NULL,
  '{"basis":"v2/db/oracle/CONTRACT.md","curated":true}'::jsonb
);
UPDATE oracle.toll_connection
SET source_metadata = '{"curated":true}'::jsonb
WHERE connection_id = 'i495_1829_to_dulles_toll_road';
SQL
      if psql --dbname "$migration_db" --file "$migration"; then
        echo "oracle 1.14.0 rerun accepted a corrupt handoff" >&2
        exit 1
      fi
      psql --dbname "$migration_db" --set ON_ERROR_STOP=1 \
        --command "UPDATE oracle.toll_connection SET source_metadata = '{\"basis\":\"v2/db/oracle/CONTRACT.md\",\"curated\":true}'::jsonb WHERE connection_id = 'i495_1829_to_dulles_toll_road'"
    fi

    if [[ "$schema_name:$target_version" == "oracle:1.14.1" ]]; then
      psql --dbname "$migration_db" --set ON_ERROR_STOP=1 <<'SQL'
UPDATE oracle.toll_connection
SET source_metadata = jsonb_set(
  source_metadata, '{general_purpose_fallback,i95_direction}', '"SB"'::jsonb
)
WHERE connection_id = 'source:i95_shared:Southbound:180SO:22329ND';
SQL
      if psql --dbname "$migration_db" --file "$migration"; then
        echo "oracle 1.14.1 rerun repaired northern fallback metadata" >&2
        exit 1
      fi
      psql --dbname "$migration_db" --set ON_ERROR_STOP=1 \
        --command "UPDATE oracle.toll_connection SET source_metadata = jsonb_set(source_metadata, '{general_purpose_fallback,i95_direction}', '\"NB\"'::jsonb) WHERE connection_id = 'source:i95_shared:Southbound:180SO:22329ND'"
    fi

    psql --dbname "$migration_db" --file "$migration"
    installed_version="$(
      psql --dbname "$migration_db" --tuples-only --no-align \
        --command "SELECT version FROM $schema_name.schema_version WHERE singleton"
    )"
    if [[ "$installed_version" != "$target_version" ]]; then
      echo "$migration rerun changed version to $installed_version" >&2
      exit 1
    fi

    if [[ "$schema_name" == "oracle" \
      && "$target_version" == "$bootstrap_version" ]]; then
      for database in "$bootstrap_db" "$migration_db"; do
        psql --dbname "$database" --tuples-only --no-align --command "
          SELECT jsonb_agg(
              jsonb_build_object(
                  'point_id', point_id,
                  'network_id', network_id,
                  'source_node_id', source_node_id,
                  'point_type', point_type,
                  'direction', direction,
                  'label', label,
                  'place_name', place_name,
                  'region', region,
                  'country_code', country_code,
                  'aliases', aliases,
                  'location', oracle.ST_AsGeoJSON(location)::jsonb,
                  'source_metadata', source_metadata
              ) ORDER BY point_id
          )
          FROM oracle.toll_route_point
        " >"$migration_source_dir/$database-points.json"
      done
      diff -u "$migration_source_dir/$bootstrap_db-points.json" \
        "$migration_source_dir/$migration_db-points.json"

      for database in "$bootstrap_db" "$migration_db"; do
        psql --dbname "$database" --tuples-only --no-align --command "
          SELECT jsonb_agg(
              jsonb_build_object(
                  'connection_id', connection_id,
                  'from_point_id', from_point_id,
                  'to_point_id', to_point_id,
                  'connection_type', connection_type,
                  'required_i95_direction', required_i95_direction,
                  'source_route_key', source_route_key,
                  'source_metadata', source_metadata
              ) ORDER BY connection_id
          )
          FROM oracle.toll_connection
        " >"$migration_source_dir/$database-connections.json"
      done
      diff -u "$migration_source_dir/$bootstrap_db-connections.json" \
        "$migration_source_dir/$migration_db-connections.json"
    fi
  done
  dropdb --if-exists "$migration_db"
  psql --dbname postgres --set ON_ERROR_STOP=1 --command 'DROP ROLE IF EXISTS eval_writer, report_publisher'
fi

psql --dbname "$bootstrap_db" --set ON_ERROR_STOP=1 <<'SQL'
UPDATE pricing.schema_version SET version = '1.0.0' WHERE singleton;
SQL
psql --dbname "$bootstrap_db" \
  --file v2/db/migrations/002_upgrade_pricing_1_0_0_to_1_0_1.sql
psql --dbname "$bootstrap_db" --set ON_ERROR_STOP=1 <<'SQL'
DO $$
BEGIN
  IF (SELECT version FROM pricing.schema_version WHERE singleton) <> '1.0.1' THEN
    RAISE EXCEPTION 'pricing schema upgrade did not install 1.0.1';
  END IF;
END $$;
SQL
psql --dbname "$bootstrap_db" \
  --file v2/db/migrations/002_upgrade_pricing_1_0_0_to_1_0_1.sql
psql --dbname "$bootstrap_db" --set ON_ERROR_STOP=1 <<'SQL'
UPDATE pricing.schema_version SET version = '0.9.0' WHERE singleton;
SQL
if psql --dbname "$bootstrap_db" \
  --file v2/db/migrations/002_upgrade_pricing_1_0_0_to_1_0_1.sql; then
  echo "schema upgrade unexpectedly accepted version 0.9.0" >&2
  exit 1
fi
psql --dbname "$bootstrap_db" --set ON_ERROR_STOP=1 <<'SQL'
DO $$
BEGIN
  IF (SELECT version FROM pricing.schema_version WHERE singleton) <> '0.9.0' THEN
    RAISE EXCEPTION 'failed schema upgrade changed the installed version';
  END IF;
END $$;
UPDATE pricing.schema_version SET version = '1.3.0' WHERE singleton;
SQL
# Refresh statistics for the populated fixtures before planning contract queries.
psql --dbname "$bootstrap_db" --set ON_ERROR_STOP=1 --command ANALYZE
# Run the reviewed serving baseline and candidate contracts against the same
# upgraded disposable schema. Fixtures roll back data; never downgrade schemas.
retained_contract_ref="$(python3 -c 'import json; print(json.load(open("v2/scripts/shared-package-compatibility.json"))["baseline"])')"
retained_contracts="$migration_source_dir/retained-contracts"
mkdir "$retained_contracts"
git archive "$retained_contract_ref" v2/tests | tar -x --directory "$retained_contracts"
python3 - "$retained_contracts/v2/tests" "$profile" <<'PYTHON'
import subprocess
import sys
from pathlib import Path

from v2.scripts.database_contracts import run_contracts

try:
    run_contracts(Path(sys.argv[1]), sys.argv[2])
except subprocess.CalledProcessError as error:
    raise SystemExit(error.returncode)
PYTHON

psql --dbname "$bootstrap_db" --set ON_ERROR_STOP=1 <<'SQL'
UPDATE oracle.schema_version SET version = '0.9.0' WHERE singleton;
SQL
if psql --dbname "$bootstrap_db" \
  --file v2/db/migrations/007_upgrade_oracle_1_0_2_to_1_1_0.sql; then
  echo "oracle schema upgrade unexpectedly accepted version 0.9.0" >&2
  exit 1
fi
if psql --dbname "$bootstrap_db" \
  --file v2/db/migrations/008_upgrade_oracle_1_1_0_to_1_1_1.sql; then
  echo "oracle 1.1.1 upgrade unexpectedly accepted version 0.9.0" >&2
  exit 1
fi
if psql --dbname "$bootstrap_db" \
  --file v2/db/migrations/009_upgrade_oracle_1_1_1_to_1_1_2.sql; then
  echo "oracle 1.1.2 upgrade unexpectedly accepted version 0.9.0" >&2
  exit 1
fi
if psql --dbname "$bootstrap_db" \
  --file v2/db/migrations/010_upgrade_oracle_1_1_2_to_1_2_0.sql; then
  echo "oracle 1.2.0 upgrade unexpectedly accepted version 0.9.0" >&2
  exit 1
fi
if psql --dbname "$bootstrap_db" \
  --file v2/db/migrations/011_upgrade_oracle_1_2_0_to_1_3_0.sql; then
  echo "oracle 1.3.0 upgrade unexpectedly accepted version 0.9.0" >&2
  exit 1
fi
if psql --dbname "$bootstrap_db" \
  --file v2/db/migrations/012_upgrade_oracle_1_3_0_to_1_4_0.sql; then
  echo "oracle 1.4.0 upgrade unexpectedly accepted version 0.9.0" >&2
  exit 1
fi
if psql --dbname "$bootstrap_db" \
  --file v2/db/migrations/013_upgrade_oracle_1_4_0_to_1_5_0.sql; then
  echo "oracle 1.5.0 upgrade unexpectedly accepted version 0.9.0" >&2
  exit 1
fi
if psql --dbname "$bootstrap_db" \
  --file v2/db/migrations/016_upgrade_oracle_1_5_0_to_1_6_0.sql; then
  echo "oracle 1.6.0 upgrade unexpectedly accepted version 0.9.0" >&2
  exit 1
fi
psql --dbname "$bootstrap_db" --set ON_ERROR_STOP=1 <<'SQL'
DO $$
BEGIN
  IF (SELECT version FROM oracle.schema_version WHERE singleton) <> '0.9.0' THEN
    RAISE EXCEPTION 'failed oracle schema upgrade changed the installed version';
  END IF;
END $$;
UPDATE oracle.schema_version SET version = '1.6.0' WHERE singleton;
SQL

if psql --dbname "$bootstrap_db" \
  --file v2/db/migrations/001_create_pricing_schema.sql; then
  echo "bootstrap unexpectedly overwrote an existing pricing schema" >&2
  exit 1
fi

if psql --dbname "$bootstrap_db" \
  --file v2/db/migrations/003_create_oracle_schema.sql; then
  echo "bootstrap unexpectedly overwrote an existing oracle schema" >&2
  exit 1
fi

prepare_retirement_database() {
  local database="$1"
  createdb --template template0 "$database"
  psql --dbname "$database" --file "$retirement_source_dir/v2/db/schema.sql"
  psql --dbname "$database" --file "$retirement_source_dir/v2/db/roles.sql"
  psql --dbname "$database" --file v2/tests/legacy_public_fixture.sql
}

prepare_retirement_database "$retirement_db"
psql --dbname "$retirement_db" \
  --file v2/db/migrations/026_upgrade_pricing_1_2_0_to_1_3_0.sql
psql --dbname "$retirement_db" --file v2/tests/legacy_retirement_contract.sql
psql --dbname "$retirement_db" \
  --file v2/db/migrations/026_upgrade_pricing_1_2_0_to_1_3_0.sql

prepare_retirement_database "$retirement_divergent_db"
psql --dbname "$retirement_divergent_db" --set ON_ERROR_STOP=1 \
  --command "UPDATE public.trip_pricing_i95 SET zone_toll_rate_usd = 99"
if psql --dbname "$retirement_divergent_db" \
  --file v2/db/migrations/026_upgrade_pricing_1_2_0_to_1_3_0.sql; then
  echo "retirement accepted divergent public pricing" >&2
  exit 1
fi
dropdb "$retirement_divergent_db"
psql --dbname postgres --set ON_ERROR_STOP=1 \
  --command "DROP ROLE loader_writer"

prepare_retirement_database "$retirement_dependent_db"
psql --dbname "$retirement_dependent_db" --set ON_ERROR_STOP=1 <<'SQL'
CREATE SCHEMA hostile;
CREATE VIEW hostile.legacy_prices AS SELECT * FROM public.trip_pricing_i95;
SQL
if psql --dbname "$retirement_dependent_db" \
  --file v2/db/migrations/026_upgrade_pricing_1_2_0_to_1_3_0.sql; then
  echo "retirement accepted surviving legacy dependencies" >&2
  exit 1
fi
dropdb "$retirement_dependent_db"
psql --dbname postgres --set ON_ERROR_STOP=1 \
  --command "DROP ROLE loader_writer"

prepare_retirement_database "$retirement_role_db"
psql --dbname "$retirement_role_db" --set ON_ERROR_STOP=1 <<'SQL'
CREATE SCHEMA hostile;
CREATE TABLE hostile.keep (id integer PRIMARY KEY);
GRANT SELECT ON hostile.keep TO loader_writer;
SQL
if psql --dbname "$retirement_role_db" \
  --file v2/db/migrations/026_upgrade_pricing_1_2_0_to_1_3_0.sql; then
  echo "retirement accepted a surviving loader_writer grant" >&2
  exit 1
fi

createdb --template template0 "$missing_pricing_db"
if psql --dbname "$missing_pricing_db" \
  --file v2/db/migrations/003_create_oracle_schema.sql; then
  echo "oracle unexpectedly installed without its pricing prerequisite" >&2
  exit 1
fi

createdb --template template0 "$incompatible_pricing_db"
psql --dbname "$incompatible_pricing_db" \
  --file v2/db/migrations/001_create_pricing_schema.sql
psql --dbname "$incompatible_pricing_db" --set ON_ERROR_STOP=1 \
  --command "UPDATE pricing.schema_version SET version = '2.0.0' WHERE singleton"
if psql --dbname "$incompatible_pricing_db" \
  --file v2/db/migrations/003_create_oracle_schema.sql; then
  echo "oracle unexpectedly accepted incompatible pricing 2.0.0" >&2
  exit 1
fi

createdb --template template0 "$oracle_rollback_db"
psql --dbname "$oracle_rollback_db" \
  --file v2/db/migrations/001_create_pricing_schema.sql
psql --dbname "$oracle_rollback_db" \
  --file v2/db/migrations/003_create_oracle_schema.sql

if psql --dbname "$oracle_rollback_db" \
  --file v2/db/migrations/003_create_oracle_schema.rollback.sql; then
  echo "oracle rollback unexpectedly accepted a missing confirmation" >&2
  exit 1
fi

psql --dbname "$oracle_rollback_db" --set drop_oracle_confirmed=yes \
  --file v2/db/migrations/003_create_oracle_schema.rollback.sql
psql --dbname "$oracle_rollback_db" \
  --file v2/tests/oracle_rollback_contract.sql

createdb --template template0 "$unsafe_agent_db"
psql --dbname "$unsafe_agent_db" \
  --file v2/db/migrations/001_create_pricing_schema.sql
psql --dbname postgres --set ON_ERROR_STOP=1 \
  --command "GRANT pg_read_all_data TO tollchat_agent"
if psql --dbname "$unsafe_agent_db" \
  --file v2/db/migrations/003_create_oracle_schema.sql; then
  psql --dbname postgres --set ON_ERROR_STOP=1 \
    --command "REVOKE pg_read_all_data FROM tollchat_agent"
  echo "oracle unexpectedly accepted an agent with inherited privileges" >&2
  exit 1
fi
psql --dbname postgres --set ON_ERROR_STOP=1 \
  --command "REVOKE pg_read_all_data FROM tollchat_agent"

psql --dbname "$unsafe_agent_db" --set ON_ERROR_STOP=1 <<'SQL'
GRANT CREATE ON DATABASE nova_toll_v2_oracle_unsafe_agent_test TO tollchat_agent;
GRANT USAGE ON SCHEMA pricing TO tollchat_agent;
GRANT SELECT ON pricing.current_i95_direction TO tollchat_agent;
SQL
if psql --dbname "$unsafe_agent_db" \
  --file v2/db/migrations/003_create_oracle_schema.sql; then
  echo "oracle unexpectedly accepted an agent with direct privileges" >&2
  exit 1
fi

psql --dbname "$unsafe_agent_db" --set ON_ERROR_STOP=1 <<'SQL'
REVOKE CREATE ON DATABASE nova_toll_v2_oracle_unsafe_agent_test FROM tollchat_agent;
REVOKE USAGE ON SCHEMA pricing FROM tollchat_agent;
REVOKE SELECT ON pricing.current_i95_direction FROM tollchat_agent;
SQL
psql --dbname postgres --set ON_ERROR_STOP=1 \
  --command "GRANT pg_read_all_data TO pricing_caller"
if psql --dbname "$unsafe_agent_db" \
  --file v2/db/migrations/003_create_oracle_schema.sql; then
  psql --dbname postgres --set ON_ERROR_STOP=1 \
    --command "REVOKE pg_read_all_data FROM pricing_caller"
  echo "oracle unexpectedly accepted a pricing caller with inherited privileges" >&2
  exit 1
fi
psql --dbname postgres --set ON_ERROR_STOP=1 \
  --command "REVOKE pg_read_all_data FROM pricing_caller"

psql --dbname "$unsafe_agent_db" --set ON_ERROR_STOP=1 <<'SQL'
GRANT CREATE ON DATABASE nova_toll_v2_oracle_unsafe_agent_test TO pricing_caller;
GRANT USAGE ON SCHEMA pricing TO pricing_caller;
GRANT SELECT ON pricing.current_i95_direction TO pricing_caller;
SQL
if psql --dbname "$unsafe_agent_db" \
  --file v2/db/migrations/003_create_oracle_schema.sql; then
  echo "oracle unexpectedly accepted a pricing caller with direct privileges" >&2
  exit 1
fi

# The adoption test owns a second, empty PostGIS 17-3.5 fixture and exercises the
# production profile after adoption. The end-to-end tests read $bootstrap_db above
# through the real least-privilege roles.
uv run --project v2 pytest \
  v2/tests/test_adopt_production_baseline.py::test_disposable_postgis_adoption_and_rerun_guard \
  v2/tests/test_development_migrations.py::test_psql_include_path_opens_exact_file \
  v2/tests/test_database_e2e.py \
  v2/lambdas/loader/tests/test_loader_database.py \
  v2/tests/test_dashboard.py \
  v2/tests/test_markets_views.py \
  v2/lambdas/markets/tests/test_markets_handler.py \
  -m live -q
