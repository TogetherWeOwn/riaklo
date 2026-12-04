ALTER TABLE billing_checkouts ADD COLUMN entitlement_revision INTEGER NOT NULL DEFAULT 0;
ALTER TABLE billing_checkouts ADD COLUMN active_plan TEXT
    CHECK (active_plan IN ('drive', 'docs', 'sheets', 'mail', 'bundle'));
ALTER TABLE billing_checkouts ADD COLUMN export_apps INTEGER NOT NULL DEFAULT 0
    CHECK (export_apps BETWEEN 0 AND 15);

CREATE TABLE billing_entitlement_events (
    id TEXT PRIMARY KEY NOT NULL,
    checkout_id TEXT NOT NULL REFERENCES billing_checkouts(id) ON DELETE CASCADE,
    revision INTEGER NOT NULL
) STRICT;

CREATE INDEX billing_entitlement_events_checkout ON billing_entitlement_events(checkout_id);
