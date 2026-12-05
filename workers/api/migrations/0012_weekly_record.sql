-- Aggregate weekly counters. Rows hold a week, a metric from a closed list, a
-- short dimension and a count. No member, session, file or request identifier.
CREATE TABLE weekly_counters (
    week TEXT NOT NULL CHECK (week GLOB '[0-9][0-9][0-9][0-9]-[0-9][0-9]-[0-9][0-9]'),
    metric TEXT NOT NULL CHECK (metric IN (
        'account_created', 'first_upload', 'signin_succeeded', 'signin_failed',
        'transfer_succeeded', 'transfer_failed', 'error_client', 'error_server',
        'upgrade_started', 'upgrade_completed', 'support_received', 'support_resolved'
    )),
    dimension TEXT NOT NULL DEFAULT '' CHECK (length(dimension) <= 48),
    count INTEGER NOT NULL CHECK (count >= 0),
    PRIMARY KEY (week, metric, dimension)
) STRICT, WITHOUT ROWID;

-- Retry guard for counters that must increase once per event. The key is a
-- SHA-256 digest, so the row cannot be traced to an account. The scheduled
-- readout deletes keys after 14 days.
CREATE TABLE weekly_once (
    key TEXT PRIMARY KEY NOT NULL CHECK (length(key) = 64),
    week TEXT NOT NULL,
    metric TEXT NOT NULL,
    dimension TEXT NOT NULL DEFAULT ''
) STRICT, WITHOUT ROWID;

CREATE INDEX weekly_once_week ON weekly_once (week);

-- A duplicate key is ignored by the insert, so it fires no trigger.
CREATE TRIGGER weekly_once_count AFTER INSERT ON weekly_once
BEGIN
    INSERT INTO weekly_counters (week, metric, dimension, count)
    VALUES (NEW.week, NEW.metric, NEW.dimension, 1)
    ON CONFLICT (week, metric, dimension) DO UPDATE SET count = count + 1;
END;

-- The finished weekly text. One immutable row per week.
CREATE TABLE weekly_readouts (
    week TEXT PRIMARY KEY NOT NULL,
    body TEXT NOT NULL,
    generated_at INTEGER NOT NULL
) STRICT, WITHOUT ROWID;
