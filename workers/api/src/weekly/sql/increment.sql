INSERT INTO weekly_counters (week, metric, dimension, count)
VALUES (?1, ?2, ?3, 1)
ON CONFLICT (week, metric, dimension) DO UPDATE SET count = count + 1
