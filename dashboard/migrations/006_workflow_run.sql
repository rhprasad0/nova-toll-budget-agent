CREATE TABLE dashboard.workflow_run (
    run_id bigint PRIMARY KEY,
    workflow text NOT NULL,
    event text NOT NULL,
    conclusion text,
    created_at timestamptz NOT NULL,
    url text NOT NULL,
    ingested_at timestamptz NOT NULL DEFAULT now()
);

CREATE INDEX workflow_run_created_idx ON dashboard.workflow_run (created_at);

DO $$
BEGIN
    IF to_regrole('factory_sandbox_reader') IS NOT NULL THEN
        GRANT SELECT ON dashboard.workflow_run TO factory_sandbox_reader;
    END IF;
END
$$;
