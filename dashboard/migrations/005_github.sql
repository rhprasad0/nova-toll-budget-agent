CREATE TABLE dashboard.github_issue (
    number integer PRIMARY KEY,
    title text NOT NULL,
    author text NOT NULL,
    bot boolean NOT NULL,
    created_at timestamptz NOT NULL,
    closed_at timestamptz,
    ingested_at timestamptz NOT NULL DEFAULT now()
);

CREATE TABLE dashboard.github_pull (
    number integer PRIMARY KEY,
    issue integer NOT NULL,
    created_at timestamptz NOT NULL,
    merged_at timestamptz,
    closed_at timestamptz,
    merged_by text,
    merged_by_bot boolean,
    ingested_at timestamptz NOT NULL DEFAULT now()
);

CREATE INDEX github_pull_issue_idx ON dashboard.github_pull (issue);

ALTER TABLE dashboard.ingest_run ADD COLUMN github_refreshed_at timestamptz;

DO $$
BEGIN
    IF to_regrole('factory_sandbox_reader') IS NOT NULL THEN
        GRANT SELECT ON dashboard.github_issue, dashboard.github_pull
            TO factory_sandbox_reader;
    END IF;
END
$$;
