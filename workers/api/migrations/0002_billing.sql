CREATE TABLE billing_checkouts (
    id TEXT PRIMARY KEY NOT NULL,
    issuer TEXT NOT NULL,
    sub TEXT NOT NULL REFERENCES accounts(sub) ON DELETE CASCADE,
    plan TEXT NOT NULL CHECK (plan IN ('drive', 'docs', 'sheets', 'mail', 'bundle')),
    monthly_cents INTEGER NOT NULL CHECK (monthly_cents BETWEEN 1 AND 99999999),
    expires_at INTEGER NOT NULL,
    state TEXT NOT NULL DEFAULT 'pending' CHECK (state IN ('pending', 'paid', 'closed')),
    stripe_session TEXT UNIQUE,
    stripe_subscription TEXT UNIQUE,
    CHECK (stripe_subscription IS NULL OR stripe_session IS NOT NULL),
    CHECK (state != 'paid' OR stripe_subscription IS NOT NULL)
) STRICT;

CREATE INDEX billing_checkouts_account ON billing_checkouts(sub, issuer, state);
CREATE UNIQUE INDEX billing_one_pending_checkout ON billing_checkouts(issuer, sub) WHERE state = 'pending';
