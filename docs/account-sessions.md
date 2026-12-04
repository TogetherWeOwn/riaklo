# Account sessions and closure events

The account issuer serves `/account/sessions` on the same origin as sign-in.
Bind `ACCOUNT_SHELL` to the core web Worker with the named entry point
`SessionPage`. The binding receives display data only. Browser requests and
form submissions stay on the issuer, where the host-only cookie is validated.

The production Wrangler environment binds the production web Worker. Deploy
the web build before the issuer build. On isolated test sites, point the same
binding at that site's web Worker.

## Session API

- `GET /api/sessions` returns the signed-in member's active `sessions` and
  their current session's `csrf_token`. Each session has an opaque `id`,
  `device`, Unix-second `created_at` and `last_seen_at`, and `current`.
  Last-seen writes are coalesced to one per minute. Existing sessions start with
  their sign-in time and an unknown-browser label. The core stores a coarse
  device/browser label derived at sign-in.
- `POST /api/sessions/revoke` accepts URL-encoded `session_id` and `csrf_token`.
  `POST /api/sessions/revoke-all` accepts `csrf_token` and signs out the caller
  as well as all other sessions. Both require the issuer's `Origin` and
  session cookie and return HTTP 204 on success.
- A revoked session's browser cookie, pending authorization codes, access
  tokens and refresh grants stop working on the next issuer request. Apps
  must check `/userinfo` on each protected request and discard their app
  session on HTTP 401. ID tokens establish identity during the callback.

An OIDC client opts in to rotation with `"allow_refresh": true` in
`OIDC_CLIENTS`. Exchange the current refresh token at `POST /token` with
`grant_type=refresh_token`, `client_id` and `refresh_token`. Save the replacement
atomically and serialize refreshes for each grant. Reuse invalidates that
grant's refresh family. Refresh expires with its browser session and never
extends it.

## Account-closure hook

Configure `ACCOUNT_CLOSURE_KEYS` as a Worker secret with a `publisher` key
and a `consumers` object keyed by registered OIDC client ID. Use a distinct
random 32-byte base64url key for each. Send the relevant key in the
`Authorization: Bearer` header. The endpoints are dormant without this secret.

- The authorized account lifecycle service sends URL-encoded `sub` to
  `POST /api/account-closures` once an approved closure is ready for purge
  and the applicable download period has ended. The core revokes all issuer
  sessions, blocks new sessions for that subject, and queues delivery in one
  transaction. It returns HTTP 202 and the same `{id, sub, closed_at}` event
  on retry.
- App Workers poll `GET /api/account-closures` with their consumer key.
  The response contains up to 100 pending `closures` for that app.
- The app uses `(issuer, sub)` to scope its purge and the event `id` to
  make it retryable. After committing the purge, it sends URL-encoded `id`
  to `POST /api/account-closures/ack`. HTTP 204 is safe to retry. Keep each
  consumer registered until its pending events are processed. Register consumers
  before publishing so they receive future closures.

The hook delivers purge-ready events over the core HTTP API. The calling
lifecycle service owns closure approval, the download window, and erasure of
the core account record. Each consumer owns deletion of its own data. The core
keeps the closure marker to block new sessions and make publishing idempotent.
Keep publishing and live member data behind
the production release gate and the Privacy & Legal Officer's check.

API errors include a request reference in the `X-Request-ID` header and
response body.
