CREATE TABLE account_closure_windows (
    id TEXT PRIMARY KEY NOT NULL,
    sub TEXT NOT NULL UNIQUE REFERENCES accounts(sub) ON DELETE CASCADE,
    delete_after INTEGER NOT NULL
) STRICT;
CREATE INDEX account_closure_windows_due ON account_closure_windows(delete_after, id);

CREATE TABLE account_closure_window_deliveries (
    closure_id TEXT NOT NULL REFERENCES account_closure_windows(id) ON DELETE CASCADE,
    client_id TEXT NOT NULL,
    announced INTEGER NOT NULL DEFAULT 0,
    PRIMARY KEY (client_id, closure_id)
) STRICT;

CREATE TRIGGER reject_elapsed_closure_session BEFORE INSERT ON auth_sessions
WHEN EXISTS (SELECT 1 FROM account_closure_windows WHERE sub = NEW.sub AND delete_after <= unixepoch())
BEGIN
    SELECT RAISE(IGNORE);
END;
