# Mail OIDC issuer contract

## Registration and claims

Enable `AUTH_ENABLED` and `MAIL_OIDC_ENABLED` on the isolated issuer. Register the `mail` client in `OIDC_CLIENTS` with the exact callback URI and bind the Mail receiver as `MAIL_LOGOUT`. The client uses authorization code with S256 PKCE, `state`, `nonce`, and the `openid email` scope. It can request `max_age=600` for fresh sign-in. The core exposes discovery and its ES256 public key on the issuer origin.

The ID token carries `iss`, `sub`, `aud`, `auth_time`, `sid`, `credential_epoch`, `email`, `email_verified`, and `email_version` plus the standard token timing claims. Use `(iss, sub)` as the mailbox owner reference. `sid` identifies one account browser session and is an opaque identifier. Mail access tokens are scoped to UserInfo. Mail maintains its own app session and rechecks it through the account binding.

## Recheck and email change

Bind the account Worker's default entrypoint as `ACCOUNT`. Call `ACCOUNT.checkMailSession(sid, sub)` after validating the ID token and before accepting an app session. The method returns a profile with the issuer, subject, session identifier, `auth_time`, `expires_at`, `credential_epoch`, verified email and `email_version`. It returns `null` for unknown, expired, disabled or revoked sessions. Fail closed if the RPC fails. Cache a successful result for up to 60 seconds and no later than its `expires_at`.

After the account lifecycle service verifies ownership of a replacement address, it calls `ACCOUNT.recordVerifiedEmail(key, sub, email, expectedEmailVersion)`. Use 32 random bytes encoded as unpadded base64url (43 characters) for `ACCOUNT_EMAIL_UPDATER_KEY`. Provision it as a Worker secret only for the issuer and the trusted lifecycle service. The write requires the current version and rejects closed accounts and addresses already assigned to another account. A retry of the same accepted change succeeds without increasing the version again. The synthetic lifecycle fixture exercises this RPC. Before live use, the account lifecycle must record an audit event, notify the old address, and apply the reviewed session policy for email changes.

The account service advances `email_version` when the address changes. Mail receives the updated profile on its next recheck and should apply only a newer version to its existing `(iss, sub)` record. UserInfo also returns the latest verified email while the access token is valid. `credential_epoch` advances on account-wide sign-out. Email updates preserve it and the subject.

## Back-channel logout

The account Worker posts a form-encoded `logout_token` to `https://mail-logout.invalid/oidc/backchannel-logout` through the private `MAIL_LOGOUT` binding. The hostname is an internal request URL. The JWT uses ES256, `typ: logout+jwt`, `iss`, `aud: mail`, `sub`, `sid`, `iat`, `exp`, `jti`, and the `http://schemas.openid.net/event/backchannel-logout` event. Verify the signature, claims and event before purging the matching Mail session cache and closing its live-update sockets. Acknowledge successful and duplicate deliveries with a 2xx response. Deduplicate by `(iss, jti)` and make session purge idempotent by `(iss, sid)`.

Core writes the logout event in the same D1 transaction as active session deletion. It schedules an immediate delivery attempt after committing revocation. An unavailable receiver cannot hold up the response. Enable a one-minute scheduled Worker trigger wherever the Mail flag is enabled so the issuer retries pending events. The test runner provisions that trigger. Retries back off and expire after 24 hours. The private recheck sees the committed revocation even when the receiver is unavailable. Keep the 60-second cache bound and use `expires_at` to enforce natural expiry independently of delivery.

A delivery run with a failed attempt or an expired event writes one `Mail logout delivery incomplete` entry to Workers Logs. It carries `requestId`, `failed_attempts` and `expired_events`. A failed attempt that will retry is a warning. An event discarded undelivered after 24 hours is an error. A run in which every delivery succeeds writes no entry. A failure right after sign-out uses the `X-Request-ID` of that response, and each scheduled run creates its own ID. The entry holds no session ID, subject, email address or logout token.

## Synthetic proof

Run `node --test tests/mail-issuer.test.mjs` in `workers/api` after building the Worker. It uses two local Workers and seeds a single flow-bound verification link. The test exercises the normal link confirmation, PKCE exchange, email update and Core revoke paths with synthetic accounts.

From a clean candidate checkout with Worker build tools and API dependencies installed, run `python3 -B .github/scripts/prove_mail_issuer.py coremailissuer` with staging credentials (`CLOUDFLARE_API_TOKEN` and `CLOUDFLARE_ACCOUNT_ID`) and the suite's shared staging Web Analytics token (`CF_RUM_TOKEN`). The runner creates a dedicated issuer, Mail fixture and D1 database, records the tested commit, and deletes the site. Production registration stays gated on the Mail launch and [release evidence](../privacy/suite-golive-pack.md#evidence-needed-before-live-enablement).
