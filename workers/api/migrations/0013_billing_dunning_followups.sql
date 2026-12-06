-- Failed-renewal cycles follow the invoice created last, and a cycle opened from the
-- subscription's status alone remembers the clock of the closed cycle it replaced.
ALTER TABLE billing_dunning ADD COLUMN invoice_created_at INTEGER NOT NULL DEFAULT 0;
ALTER TABLE billing_dunning ADD COLUMN floor_at INTEGER NOT NULL DEFAULT 0;
