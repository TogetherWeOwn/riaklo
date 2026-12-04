CREATE TABLE accounts (
    sub TEXT PRIMARY KEY NOT NULL,
    email TEXT NOT NULL UNIQUE,
    created_at INTEGER NOT NULL
) STRICT;

CREATE TABLE auth_sessions (
    token_hash TEXT PRIMARY KEY NOT NULL,
    sub TEXT NOT NULL REFERENCES accounts(sub) ON DELETE CASCADE,
    auth_time INTEGER NOT NULL,
    expires_at INTEGER NOT NULL
) STRICT;

CREATE TABLE signin_flows (
    token_hash TEXT PRIMARY KEY NOT NULL,
    authorization TEXT CHECK (authorization IS NULL OR json_valid(authorization)),
    ready_session_hash TEXT REFERENCES auth_sessions(token_hash) ON DELETE CASCADE,
    expires_at INTEGER NOT NULL
) STRICT;

CREATE TABLE magic_links (
    token_hash TEXT PRIMARY KEY NOT NULL,
    flow_hash TEXT NOT NULL REFERENCES signin_flows(token_hash) ON DELETE CASCADE,
    email TEXT NOT NULL,
    expires_at INTEGER NOT NULL
) STRICT;

CREATE TABLE email_limits (
    window INTEGER PRIMARY KEY,
    attempts INTEGER NOT NULL
) STRICT;

CREATE TABLE passkeys (
    id TEXT PRIMARY KEY NOT NULL,
    sub TEXT NOT NULL REFERENCES accounts(sub) ON DELETE CASCADE,
    public_key TEXT NOT NULL,
    counter INTEGER NOT NULL,
    created_at INTEGER NOT NULL
) STRICT;

CREATE TABLE passkey_challenges (
    challenge TEXT PRIMARY KEY NOT NULL,
    flow_hash TEXT REFERENCES signin_flows(token_hash) ON DELETE CASCADE,
    session_hash TEXT REFERENCES auth_sessions(token_hash) ON DELETE CASCADE,
    expires_at INTEGER NOT NULL,
    CHECK ((flow_hash IS NULL) != (session_hash IS NULL))
) STRICT;

CREATE TABLE authorization_codes (
    token_hash TEXT PRIMARY KEY NOT NULL,
    session_hash TEXT NOT NULL REFERENCES auth_sessions(token_hash) ON DELETE CASCADE,
    authorization TEXT NOT NULL CHECK (json_valid(authorization)),
    expires_at INTEGER NOT NULL
) STRICT;

CREATE TABLE access_tokens (
    token_hash TEXT PRIMARY KEY NOT NULL,
    session_hash TEXT NOT NULL REFERENCES auth_sessions(token_hash) ON DELETE CASCADE,
    expires_at INTEGER NOT NULL
) STRICT;

CREATE INDEX auth_sessions_sub ON auth_sessions(sub);
CREATE INDEX auth_sessions_expiry ON auth_sessions(expires_at);
CREATE INDEX signin_flows_expiry ON signin_flows(expires_at);
CREATE INDEX signin_flows_session ON signin_flows(ready_session_hash);
CREATE INDEX magic_links_flow ON magic_links(flow_hash);
CREATE INDEX magic_links_expiry ON magic_links(expires_at);
CREATE INDEX passkeys_sub ON passkeys(sub);
CREATE INDEX passkey_challenges_flow ON passkey_challenges(flow_hash);
CREATE INDEX passkey_challenges_session ON passkey_challenges(session_hash);
CREATE INDEX passkey_challenges_expiry ON passkey_challenges(expires_at);
CREATE INDEX authorization_codes_session ON authorization_codes(session_hash);
CREATE INDEX authorization_codes_expiry ON authorization_codes(expires_at);
CREATE INDEX access_tokens_session ON access_tokens(session_hash);
CREATE INDEX access_tokens_expiry ON access_tokens(expires_at);
