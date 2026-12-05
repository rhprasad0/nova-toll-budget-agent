#!/bin/sh
set -eu
frozen=$(date -u -d "$TOLLCHAT_EVAL_AT" '+%Y-%m-%d %H:%M:%S')
gosu postgres env TZ=UTC FAKETIME_DONT_FAKE_MONOTONIC=1 faketime -f "$frozen" \
  postgres -D "$PGDATA" -c listen_addresses='' > /tmp/postgres.log 2>&1 &
until pg_isready -q; do sleep 0.1; done
exec "$@"
