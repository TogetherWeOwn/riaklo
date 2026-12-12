INSERT INTO billing_checkouts (id, issuer, sub, plan, monthly_cents, expires_at)
SELECT ?, ?, ?, ?, ?, ?
WHERE NOT EXISTS (
    SELECT 1 FROM billing_checkouts WHERE issuer = ? AND sub = ?
      AND (state = 'pending' OR (state = 'paid'
        AND instr(?, '|' || COALESCE(active_plan, plan) || '|') > 0))
) RETURNING id, plan, monthly_cents, expires_at, stripe_session, stripe_subscription
