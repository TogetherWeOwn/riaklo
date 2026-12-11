INSERT INTO suite_export_limits (sub, retry_after) VALUES (?1, unixepoch() + ?2)
ON CONFLICT(sub) DO UPDATE SET retry_after = excluded.retry_after
WHERE suite_export_limits.retry_after <= unixepoch()
RETURNING 1 AS granted;
