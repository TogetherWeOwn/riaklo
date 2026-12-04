UPDATE billing_checkouts
SET state = CASE WHEN stripe_subscription IS NULL THEN 'paid' ELSE state END,
    stripe_subscription = ?
WHERE id = ? AND stripe_session = ?
  AND (state = 'pending' OR stripe_subscription = ?)
RETURNING id
