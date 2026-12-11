CREATE TABLE dashboard.agent (
    agent_id text PRIMARY KEY,
    name text NOT NULL,
    description text NOT NULL DEFAULT '',
    archived_at timestamptz,
    ingested_at timestamptz NOT NULL DEFAULT now()
);

CREATE TABLE dashboard.session (
    session_id text PRIMARY KEY,
    agent_id text NOT NULL,
    title text NOT NULL DEFAULT '',
    status text NOT NULL,
    created_at timestamptz NOT NULL,
    duration_seconds double precision,
    list_cost_cents numeric(24, 6),
    metadata jsonb NOT NULL DEFAULT '{}',
    outcome text NOT NULL DEFAULT '',
    ingested_at timestamptz NOT NULL DEFAULT now()
);

CREATE INDEX session_created_idx ON dashboard.session (created_at);

DO $$
BEGIN
    IF to_regrole('factory_sandbox_reader') IS NOT NULL THEN
        GRANT SELECT ON dashboard.agent, dashboard.session TO factory_sandbox_reader;
    END IF;
END
$$;
