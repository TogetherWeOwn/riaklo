CREATE TABLE support_cases (
    id TEXT PRIMARY KEY NOT NULL,
    reply_address TEXT NOT NULL COLLATE NOCASE,
    request_id TEXT NOT NULL,
    incident_time TEXT NOT NULL,
    description TEXT NOT NULL,
    closed_at TEXT,
    purge_at TEXT,
    notified_at TEXT,
    CHECK ((closed_at IS NULL) = (purge_at IS NULL))
);

CREATE INDEX support_cases_address ON support_cases (reply_address, id);
CREATE INDEX support_cases_request ON support_cases (request_id, id);
CREATE INDEX support_cases_expiry ON support_cases (purge_at) WHERE purge_at IS NOT NULL;
CREATE INDEX support_cases_pending ON support_cases (id) WHERE notified_at IS NULL;

CREATE TABLE support_access_log (
    occurred_at TEXT NOT NULL DEFAULT (datetime('now')),
    actor TEXT NOT NULL,
    operation TEXT NOT NULL,
    case_id TEXT,
    result_count INTEGER NOT NULL
);

CREATE INDEX support_access_expiry ON support_access_log (occurred_at);
