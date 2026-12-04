INSERT INTO billing_storage_snapshots (sub, period_start, id, captured_at, sequence, total_bytes)
SELECT ?1, ?2, ?3, ?4, ?5, ?6 WHERE EXISTS (SELECT 1 FROM accounts WHERE sub = ?1)
  AND ?4 >= COALESCE((
      SELECT captured_at FROM billing_storage_snapshots
      WHERE sub = ?1 AND period_start = ?2 AND sequence < ?5 ORDER BY sequence DESC LIMIT 1
  ), ?2)
  AND ?4 <= COALESCE((
      SELECT captured_at FROM billing_storage_snapshots
      WHERE sub = ?1 AND period_start = ?2 AND sequence > ?5 ORDER BY sequence LIMIT 1
  ), ?4)
ON CONFLICT (sub, id) DO UPDATE SET id = excluded.id
    WHERE period_start = excluded.period_start AND captured_at = excluded.captured_at
      AND sequence = excluded.sequence AND total_bytes = excluded.total_bytes
ON CONFLICT DO NOTHING
RETURNING id
