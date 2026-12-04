INSERT INTO billing_recon_events (id, checkout_id, object_id, kind, stripe_created, last_received, out_of_order)
SELECT ?1, c.id, ?4, ?5, ?6, ?7, EXISTS (
    SELECT 1 FROM billing_recon_events AS prior
    WHERE prior.checkout_id = c.id AND prior.object_id = ?4 AND prior.stripe_created > ?6
)
FROM billing_checkouts AS c WHERE c.issuer = ?2 AND c.stripe_subscription = ?3
ON CONFLICT(id) DO UPDATE SET
    deliveries = deliveries + 1,
    last_received = MAX(last_received, excluded.last_received)
WHERE checkout_id = excluded.checkout_id AND object_id = excluded.object_id
  AND kind = excluded.kind AND stripe_created = excluded.stripe_created
