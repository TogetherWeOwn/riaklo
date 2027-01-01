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
  Last-seen writes are coalesced to one per five minutes. Existing sessions start with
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
  transaction. It returns HTTP 202 and the same
  `{id, sub, closed_at, account_closed_at}` event on retry while the event
  exists. Once Core erasure and all deliveries are
  complete, a repeat publish returns HTTP 204 and creates no delivery.
- If the service already gave the member a download window, it must also send
  `account_closed_at`, the Unix second when that window started. Without it,
  Core records the time of the call, which is correct only for an immediate
  closure. A date that is malformed, in the future or before the account was
  created returns HTTP 400 `invalid_account_closed_at`. The first stored date
  stands on a retry.
- Check `account_closed_at` in every 202 response. If it is missing, or differs
  from the date you sent, sending it again does not help. Stop publishing, keep
  your record, and [add](../operations/d1-restore.md#add-a-missing-closure-date)
  or [correct](../operations/d1-restore.md#correct-a-wrong-closure-date) the date.
- App Workers poll `GET /api/account-closures` with their consumer key.
  The response contains up to 100 pending `closures` for that app.
- The app uses `(issuer, sub)` to scope its purge and the event `id` to
  make it retryable. After committing the purge, it sends URL-encoded `id`
  to `POST /api/account-closures/ack`. HTTP 204 is safe to retry. Keep each
  consumer registered until its pending events are processed. Register consumers
  before publishing so they receive future closures.

The calling lifecycle service owns closure approval and the applicable
download window for publisher-initiated closures. Each consumer owns deletion
of its own data. Core keeps only the opaque subject in its permanent
tombstone. It keeps delivery metadata until the last consumer acknowledges.
Before the erasure release, count any existing closures that still have an
account row. The scheduled job will erase those accounts on its next runs.
Keep publishing and live member data behind
the production release gate and [release evidence](../privacy/suite-golive-pack.md#evidence-needed-before-live-enablement).

### Dates from the lifecycle service

Core never sees a download window that the lifecycle service ran, so it cannot
check when that window started. The service is the only authority for the date.
It must take the date from its own record of the closure and keep that record
until every app has confirmed the purge. Core rejects only impossible dates.

A date that is too late keeps Drive's repeat-infringer records too long. **A
date that is too early makes Drive delete them too early**, and nothing in Core
or Drive detects that. Neither replaces a date it has stored. To fix one, see
[Correct a wrong closure date](../operations/d1-restore.md#correct-a-wrong-closure-date).

### Before you roll back the Worker

A Worker from before migration `0014` ignores `account_closed_at` and stores no
date for any closure it creates. It still returns 202, without the field. Drive
then holds the purge if it has records for that account.

1. Stop the lifecycle service from publishing.
2. Deploy the older Worker with `ACCOUNT_CLOSURE_REQUESTS_ENABLED=false`. Nothing
   else records when a member opened a window, so a window opened on the older
   Worker may never get a date.
3. Start both again only after the newer Worker is back.

Windows that already have a date keep it. If the older Worker did accept
closures, [add the missing dates](../operations/d1-restore.md#add-a-missing-closure-date)
from the lifecycle service's records.

## Drive sign-in and member-requested closure

Register the app as an OIDC public client with its exact HTTPS callback and
`allow_refresh: true`. Use the authorization code flow with PKCE S256.
`GET /api/v1/account-session` is the versioned equivalent of UserInfo for
Drive. Send the access token as a bearer token. It returns `sub`, the shared
billing `account_id`, and `delete_after` in Unix seconds or `null`.
Use it on each protected request, and clear the app session on HTTP 401.

With `ACCOUNT_CLOSURE_REQUESTS_ENABLED=true` and the closure keys configured,
a member can confirm permanent closure at `/account/close` on the issuer
within ten minutes of signing in.
Core keeps sign-in available for export for 30 days. Drive freezes changes
when it learns the deadline. After the deadline, the issuer stops accepting
the member's sign-in. The scheduled job revokes sessions, queues app purge
deliveries and deletes the Core account within seven days. Account deletion
also clears pending sign-in links, passkeys, grants and Terms acceptance
records. Keep the cron and consumer keys in place while any closure is
pending. The lifecycle publisher receives `409 download_window_active` while
the member's export window is open.

`GET /api/v1/account-closures` returns up to 100 deliveries scoped to the
consumer key. Each has `id`, `account_id`, `delete_after`, and `phase`.
For `window`, store the deadline that makes the app export-only. For `purge`,
verify the account's data was deleted. After either step is durable, send
`id` and `phase` as form fields to `POST /api/v1/account-closures/ack`.
The original consumer API continues to deliver only purge-ready events.

Each delivery also has `account_closed_at`, the Unix second when the account
closed. Use it for retention that runs from closure.

| Closure | `account_closed_at` | `delete_after` |
| --- | --- | --- |
| Member request, both phases | time of the request | request plus 30 days |
| Publisher, no date sent | time of the call | the same time |
| Publisher, date sent | the date sent | time of the call |

The date is the same in every phase, retry and consumer, and is never later
than `delete_after`. A database trigger copies it from a window to its purge,
so the date survives a rollback of the Worker. Core leaves the field out when
it does not know the date. Do not derive a missing date from `delete_after` or
`closed_at`. An app that needs the date keeps its record and does not
acknowledge the purge. Each response lists windows first, then purges.
Core sorts purges by `last_sent_at` (oldest first), then by `delete_after`
and closure ID. Only a full page updates the send time of its purges.
Send times have one-second precision, so polls in the same second can
repeat the same page. A page full of windows leaves no room for purges.
To add a date from evidence, follow the
[restore runbook](../operations/d1-restore.md#add-a-missing-closure-date).

API errors include a request reference in the `X-Request-ID` header and
response body.

## Sign-in failures

Every failure on the issuer's pages names its step, says what to do next and
quotes the request ID. Sign-in link redemption answers `link_expired`,
`link_used`, `wrong_browser` (another browser or device requested it, or its
sign-in page expired), `signin_expired` or `invalid_link`; the page offers a new
link. Offline, rate-limited and unavailable responses keep the page and offer
Try again. Requests that cannot load settings or the database return the same
step, retry and request ID. `npm run test:signin-matrix` in `workers/api` runs
ten scenarios on three browser profiles (thirty runs) and requires that at
least 99% end signed in with compliant failures. The mobile Safari profile
emulates its user agent and viewport in Chromium.
