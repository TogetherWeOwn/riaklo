UPDATE billing_checkouts SET state = 'closed'
WHERE id = ? AND stripe_session IS ? AND stripe_subscription IS ?
