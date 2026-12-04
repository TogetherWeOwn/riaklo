UPDATE billing_storage_opt_ins
SET accepted_at = COALESCE(accepted_at, ?5)
WHERE sub = ?1 AND period_start = ?2 AND quote_id = ?3
  AND plans = (
      SELECT json_group_array(json_array(id, active_plan)) FROM (
          SELECT id, active_plan FROM billing_checkouts
          WHERE sub = ?1 AND issuer = ?4 AND active_plan IS NOT NULL ORDER BY id
      )
  )
  AND (accepted_at IS NOT NULL OR (
      ?5 >= quoted_at AND quote_expires_at > ?5 AND snapshot_count = (
          SELECT count(*) FROM billing_storage_snapshots WHERE sub = ?1 AND period_start = ?2
      )
  ))
RETURNING accepted_at
