INSERT INTO billing_dunning_events (id, checkout_id, kind, stripe_created, received_at, request_id)
SELECT ?1, ?2, ?3, ?4, ?5, ?6
WHERE (?7 = 0 AND (SELECT COALESCE(MAX(version), 0) FROM billing_dunning WHERE checkout_id = ?2) = ?8)
    OR EXISTS (SELECT 1 FROM billing_dunning WHERE checkout_id = ?2 AND last_event_id = ?1)
ON CONFLICT(id) DO NOTHING
