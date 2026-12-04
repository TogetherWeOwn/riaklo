CREATE TABLE billing_storage_snapshots (
    sub TEXT NOT NULL REFERENCES accounts(sub) ON DELETE CASCADE,
    period_start INTEGER NOT NULL,
    id TEXT NOT NULL,
    captured_at INTEGER NOT NULL CHECK (captured_at >= period_start),
    sequence INTEGER NOT NULL CHECK (sequence BETWEEN 0 AND 4095),
    total_bytes INTEGER NOT NULL CHECK (total_bytes BETWEEN 0 AND 9007199254740991),
    PRIMARY KEY (sub, period_start, sequence),
    UNIQUE (sub, id),
    CHECK (sequence != 0 OR captured_at = period_start)
) STRICT;

CREATE TABLE billing_storage_opt_ins (
    sub TEXT NOT NULL REFERENCES accounts(sub) ON DELETE CASCADE,
    period_start INTEGER NOT NULL,
    quote_id TEXT NOT NULL,
    quoted_at INTEGER NOT NULL CHECK (quoted_at >= period_start),
    quote_expires_at INTEGER NOT NULL CHECK (quote_expires_at > quoted_at),
    plans TEXT NOT NULL,
    snapshot_count INTEGER NOT NULL CHECK (snapshot_count BETWEEN 1 AND 4096),
    included_bytes INTEGER NOT NULL CHECK (included_bytes BETWEEN 0 AND 9007199254740991),
    extra_gb INTEGER NOT NULL CHECK (extra_gb BETWEEN 1 AND 10000),
    rate_microusd INTEGER NOT NULL CHECK (rate_microusd BETWEEN 1 AND 9007199254740991),
    projected_charge_cents INTEGER NOT NULL CHECK (projected_charge_cents >= 0),
    accepted_at INTEGER CHECK (accepted_at >= quoted_at AND accepted_at < quote_expires_at),
    PRIMARY KEY (sub, period_start)
) STRICT;
