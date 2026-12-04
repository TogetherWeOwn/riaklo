UPDATE billing_checkouts
SET active_plan = CASE WHEN state = 'closed' OR ?4 THEN NULL ELSE ?5 END,
    state = CASE WHEN ?4 THEN 'closed' ELSE state END,
    export_apps = export_apps | ?6,
    entitlement_revision = entitlement_revision + 1
WHERE id = ?2 AND entitlement_revision = ?3 AND stripe_subscription IS NOT NULL
  AND (?1 IS NULL OR EXISTS (
      SELECT 1 FROM billing_entitlement_events
      WHERE id = ?1 AND checkout_id = ?2 AND revision = ?3
  ))
