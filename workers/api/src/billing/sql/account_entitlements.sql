SELECT id, plan, monthly_cents, expires_at, stripe_session, stripe_subscription,
       entitlement_revision, active_plan, export_apps
FROM billing_checkouts
WHERE issuer = ? AND sub = ? AND (state != 'closed' OR stripe_subscription IS NOT NULL)
