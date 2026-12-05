-- Failed-renewal cycles (dormant behind BILLING_DUNNING_ENABLED). One row per
-- subscription checkout holds the latest cycle. Webhook deliveries are recorded
-- by Stripe event ID so a replay changes nothing.
CREATE TABLE billing_dunning (
    checkout_id TEXT PRIMARY KEY NOT NULL REFERENCES billing_checkouts(id) ON DELETE CASCADE,
    state TEXT NOT NULL CHECK (state IN ('open', 'recovered')),
    invoice_id TEXT NOT NULL,
    first_failed_at INTEGER NOT NULL CHECK (first_failed_at > 0),
    last_failed_at INTEGER NOT NULL CHECK (last_failed_at >= first_failed_at),
    last_event_at INTEGER NOT NULL CHECK (last_event_at > 0),
    last_event_id TEXT NOT NULL,
    attempts INTEGER NOT NULL CHECK (attempts BETWEEN 0 AND 100),
    recovered_at INTEGER,
    version INTEGER NOT NULL CHECK (version >= 1),
    request_id TEXT NOT NULL,
    CHECK ((state = 'recovered') = (recovered_at IS NOT NULL))
) STRICT;

CREATE TABLE billing_dunning_events (
    id TEXT PRIMARY KEY NOT NULL,
    checkout_id TEXT NOT NULL REFERENCES billing_checkouts(id) ON DELETE CASCADE,
    kind TEXT NOT NULL,
    stripe_created INTEGER NOT NULL CHECK (stripe_created > 0),
    received_at INTEGER NOT NULL,
    request_id TEXT NOT NULL
) STRICT;

CREATE INDEX billing_dunning_events_checkout ON billing_dunning_events(checkout_id);
CREATE INDEX billing_dunning_events_received ON billing_dunning_events(received_at);
