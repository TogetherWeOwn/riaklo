-- Closed synthetic billing windows. The plan and price are pinned from the
-- entitlement at the time of billing. A NULL meter settlement means missing.
CREATE TABLE billing_recon_periods (
    checkout_id TEXT NOT NULL REFERENCES billing_checkouts(id) ON DELETE CASCADE,
    period_start INTEGER NOT NULL CHECK (period_start > 0),
    period_end INTEGER NOT NULL CHECK (period_end - period_start BETWEEN 1 AND 2678400),
    plan TEXT NOT NULL CHECK (plan IN ('drive', 'docs', 'sheets', 'mail', 'bundle')),
    price_id TEXT NOT NULL,
    plan_cents INTEGER NOT NULL CHECK (plan_cents BETWEEN 1 AND 99999999),
    metered_cents INTEGER CHECK (metered_cents BETWEEN 0 AND 99999999),
    checked_at INTEGER,
    findings TEXT,
    PRIMARY KEY (checkout_id, period_start)
) STRICT;

CREATE INDEX billing_recon_periods_end ON billing_recon_periods(period_end);

CREATE TABLE billing_recon_events (
    id TEXT PRIMARY KEY NOT NULL,
    checkout_id TEXT NOT NULL REFERENCES billing_checkouts(id) ON DELETE CASCADE,
    object_id TEXT NOT NULL,
    kind TEXT NOT NULL,
    stripe_created INTEGER NOT NULL CHECK (stripe_created > 0),
    last_received INTEGER NOT NULL,
    deliveries INTEGER NOT NULL DEFAULT 1,
    out_of_order INTEGER NOT NULL CHECK (out_of_order IN (0, 1))
) STRICT;

CREATE INDEX billing_recon_events_object ON billing_recon_events(checkout_id, object_id, stripe_created);
CREATE INDEX billing_recon_events_received ON billing_recon_events(last_received);
