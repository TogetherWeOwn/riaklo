SELECT metric, dimension, count FROM weekly_counters WHERE week = ?1 ORDER BY metric, dimension
