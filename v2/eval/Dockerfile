ARG UV_VERSION=0.12.5

FROM ghcr.io/astral-sh/uv:${UV_VERSION} AS uv

FROM postgres:17.12

ENV PGDATA=/var/lib/postgresql/frozen \
    PGHOST=/var/run/postgresql \
    PGUSER=postgres \
    PGDATABASE=postgres \
    TOLLCHAT_EVAL_AT=2026-12-05T20:00:00Z \
    UV_PYTHON_INSTALL_DIR=/opt/python \
    UV_PROJECT_ENVIRONMENT=/opt/venv \
    PATH=/opt/venv/bin:$PATH

RUN apt-get update -qq \
 && apt-get install -y --no-install-recommends faketime postgresql-17-postgis-3 \
 && rm -rf /var/lib/apt/lists/*

COPY v2/eval/restore_snapshot.sh v2/eval/entrypoint.sh /usr/local/bin/
RUN --mount=type=bind,from=snapshot,target=/snapshot \
    mkdir -p "$PGDATA" && chown postgres "$PGDATA" \
 && gosu postgres restore_snapshot.sh /snapshot/tollchat-eval-2026-12-05.dump

COPY --from=uv /uv /usr/local/bin/
WORKDIR /app
COPY v2/pyproject.toml v2/uv.lock ./
RUN uv sync --frozen --no-dev --no-install-project --python 3.13
COPY v2/agent ./agent
COPY v2/agent_tools ./agent_tools
COPY v2/agent-sops ./agent-sops
COPY v2/eval ./eval

USER postgres
ENTRYPOINT ["entrypoint.sh"]
CMD ["python", "-m", "eval.frozen"]
