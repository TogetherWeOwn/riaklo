INSERT INTO account_profile_versions (sub, credential_epoch)
SELECT sub, 2 FROM auth_sessions WHERE token_hash = ?1 AND expires_at > ?2
ON CONFLICT(sub) DO UPDATE SET credential_epoch = credential_epoch + 1;

WITH member AS MATERIALIZED
(SELECT sub FROM auth_sessions WHERE token_hash = ?1 AND expires_at > ?2)
DELETE FROM auth_sessions WHERE sub = (SELECT sub FROM member);
