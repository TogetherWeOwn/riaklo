CREATE TABLE suite_export_limits (
    sub TEXT PRIMARY KEY REFERENCES accounts(sub) ON DELETE CASCADE,
    retry_after INTEGER NOT NULL
);
