INSERT INTO weekly_counters (week, metric, dimension, count)
SELECT ?1, 'account_created', '', n
FROM (SELECT count(*) AS n FROM accounts WHERE created_at >= ?2 AND created_at < ?3)
WHERE NOT EXISTS (SELECT 1 FROM weekly_readouts WHERE week = ?1)
ON CONFLICT (week, metric, dimension) DO UPDATE SET count = excluded.count
