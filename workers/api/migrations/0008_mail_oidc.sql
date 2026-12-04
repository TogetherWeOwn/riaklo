CREATE TABLE account_profile_versions (
    sub TEXT PRIMARY KEY NOT NULL REFERENCES accounts(sub) ON DELETE CASCADE,
    email_version INTEGER NOT NULL DEFAULT 1,
    credential_epoch INTEGER NOT NULL DEFAULT 1
) STRICT;

CREATE TRIGGER version_account_email AFTER UPDATE OF email ON accounts
WHEN OLD.email <> NEW.email
BEGIN
    INSERT INTO account_profile_versions (sub, email_version) VALUES (NEW.sub, 2)
    ON CONFLICT(sub) DO UPDATE SET email_version = email_version + 1;
END;

CREATE TABLE mail_sessions (
    session_hash TEXT PRIMARY KEY NOT NULL REFERENCES auth_sessions(token_hash) ON DELETE CASCADE
) STRICT;

CREATE TABLE mail_access_tokens (
    token_hash TEXT PRIMARY KEY NOT NULL REFERENCES access_tokens(token_hash) ON DELETE CASCADE
) STRICT;

CREATE VIEW mail_session_profiles AS
SELECT d.id AS sid, s.token_hash AS session_hash, s.sub, s.auth_time, s.expires_at, a.email,
       COALESCE(v.email_version, 1) AS email_version,
       COALESCE(v.credential_epoch, 1) AS credential_epoch
FROM mail_sessions m JOIN auth_sessions s ON m.session_hash = s.token_hash
JOIN session_details d ON d.session_hash = s.token_hash JOIN accounts a ON a.sub = s.sub
LEFT JOIN account_profile_versions v ON v.sub = s.sub;

CREATE TABLE mail_logout_events (
    sid TEXT PRIMARY KEY NOT NULL,
    sub TEXT NOT NULL,
    attempts INTEGER NOT NULL DEFAULT 0,
    next_attempt_at INTEGER NOT NULL,
    discard_at INTEGER NOT NULL
) STRICT;

CREATE INDEX mail_logout_due ON mail_logout_events(next_attempt_at);

CREATE TRIGGER enqueue_mail_logout BEFORE DELETE ON auth_sessions
WHEN OLD.expires_at > unixepoch()
BEGIN
    INSERT INTO mail_logout_events (sid, sub, next_attempt_at, discard_at)
    SELECT d.id, OLD.sub, unixepoch(), unixepoch() + 86400
    FROM mail_sessions m JOIN session_details d USING (session_hash)
    WHERE m.session_hash = OLD.token_hash
    ON CONFLICT(sid) DO NOTHING;
END;
