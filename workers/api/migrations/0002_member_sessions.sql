CREATE TABLE session_details (
    session_hash TEXT PRIMARY KEY NOT NULL REFERENCES auth_sessions(token_hash) ON DELETE CASCADE,
    id TEXT NOT NULL UNIQUE,
    device TEXT NOT NULL DEFAULT 'Unknown browser',
    last_seen_at INTEGER NOT NULL
) STRICT;

INSERT INTO session_details (session_hash, id, last_seen_at)
SELECT token_hash, lower(hex(randomblob(16))), auth_time FROM auth_sessions;

CREATE TRIGGER initialize_session_details AFTER INSERT ON auth_sessions
BEGIN
    INSERT INTO session_details (session_hash, id, last_seen_at)
    VALUES (NEW.token_hash, lower(hex(randomblob(16))), NEW.auth_time);
END;

CREATE TABLE refresh_tokens (
    token_hash TEXT PRIMARY KEY NOT NULL,
    session_hash TEXT NOT NULL REFERENCES auth_sessions(token_hash) ON DELETE CASCADE,
    client_id TEXT NOT NULL,
    family TEXT NOT NULL,
    rotated_to TEXT
) STRICT;

CREATE INDEX refresh_tokens_session ON refresh_tokens(session_hash);
CREATE INDEX refresh_tokens_family ON refresh_tokens(family);

CREATE TABLE account_closures (
    id TEXT PRIMARY KEY NOT NULL,
    sub TEXT NOT NULL UNIQUE,
    closed_at INTEGER NOT NULL
) STRICT;

CREATE TABLE account_closure_deliveries (
    closure_id TEXT NOT NULL REFERENCES account_closures(id) ON DELETE CASCADE,
    client_id TEXT NOT NULL,
    PRIMARY KEY (client_id, closure_id)
) STRICT;

CREATE TRIGGER reject_closed_account_session BEFORE INSERT ON auth_sessions
WHEN EXISTS (SELECT 1 FROM account_closures WHERE sub = NEW.sub)
BEGIN
    SELECT RAISE(IGNORE);
END;
