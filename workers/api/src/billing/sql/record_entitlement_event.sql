INSERT INTO billing_entitlement_events (id, checkout_id, revision)
SELECT ?1, id, entitlement_revision FROM billing_checkouts
WHERE id = ?2 AND entitlement_revision = ?3 AND stripe_subscription IS NOT NULL
ON CONFLICT(id) DO NOTHING
