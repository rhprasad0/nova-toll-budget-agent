#!/bin/sh
set -eu
dump="$1"
initdb -D "$PGDATA" --auth=trust --username=postgres
pg_ctl -D "$PGDATA" -w -o "-c listen_addresses=''" start
psql -v ON_ERROR_STOP=1 -c 'CREATE SCHEMA oracle' -c 'CREATE EXTENSION postgis WITH SCHEMA oracle'
pg_restore -l "$dump" | grep -v ' SCHEMA - oracle ' > /tmp/restore.list
pg_restore --exit-on-error --no-owner --no-privileges -L /tmp/restore.list -d postgres "$dump"
rm /tmp/restore.list
psql -v ON_ERROR_STOP=1 -c 'VACUUM ANALYZE'
pg_ctl -D "$PGDATA" -w stop
