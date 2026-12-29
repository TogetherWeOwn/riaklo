# Service telemetry and Web Analytics evidence

Privacy & Legal Officer go-live item 7 · 2026-12-05 · [Go-live pack](./suite-golive-pack.md) · [Privacy notice, §4 and §9](../../src/lib/server/legal/privacy.md)

## Retention

| Data | Notice window | Cloudflare setting |
| --- | --- | --- |
| Workers Logs | 7 days | Keep logs in the built-in Workers dataset. Cloudflare documents seven-day retention. The Workers observability settings have no duration field. [Logs](https://developers.cloudflare.com/workers/observability/logs/workers-logs/#limits) · [Datasets](https://developers.cloudflare.com/observability/logs/datasets/) |
| Workers Traces | 7 days | Keep traces in Cloudflare's built-in store. Cloudflare documents seven-day retention and lists longer configurable windows as planned. [Traces](https://developers.cloudflare.com/workers/observability/traces/#limits-and-pricing) · [Pricing](https://developers.cloudflare.com/observability/pricing/) |
| Web Analytics (RUM) | 7 days detailed, totals up to six months | Cloudflare documents seven days of unsampled data and six months of query access, with older data aggregated to approximately 10%. Site registration controls the hostname and beacon, with no duration setting. [Web Analytics FAQ](https://developers.cloudflare.com/web-analytics/faq/) · [Site API](https://developers.cloudflare.com/api/resources/rum/subresources/site_info/) |

The Core API, Core shell, Drive web and Drive storage Workers reported persistence on for Logs and Traces, full sampling, query-string redaction on and invocation logs off. Their configurations declare no export destinations. The rehearsal account's Observability destinations API returned an empty list. The service uses the provider-managed windows. The expiry figures are Cloudflare's published windows. [Core API](../../workers/api/wrangler.toml) · [Core shell](../../wrangler.toml) · [Drive web](https://github.com/TogetherWeOwn/riaklo-drive/blob/d2c688cc5918d291e825cc0eeed6db520f278df6/web/wrangler.toml) · [Drive storage](https://github.com/TogetherWeOwn/riaklo-drive/blob/d2c688cc5918d291e825cc0eeed6db520f278df6/workers/api/wrangler.toml)

## Rehearsal and findings

From 09:30 to 09:32 UTC on December 5, the rehearsal used isolated `*.workers.dev` Workers, fresh D1 databases, synthetic credentials and a disposable S3 fixture behind the tagged shared client. Drive redirected through the configured Core issuer. Core redeemed a one-time link using a seeded mail fixture, rendered **Your plan** with **No paid plan**, and issued an authorization code that Drive exchanged through its callback. The signed-in session completed a two-part upload and created a share. A separate guest session opened the share. The lane used synthetic accounts and sent no email or payment requests. [Core shell revision](https://github.com/TogetherWeOwn/riaklo/commit/3c6d85fd601bac0a60b25480bd7904f587fdbdca) · [Drive sign-in fix](https://github.com/TogetherWeOwn/riaklo-drive/pull/47)

| Rehearsal Worker | Observability event rows | Trace summaries |
| --- | ---: | ---: |
| Core API | 76 | 24 |
| Core shell | 14 | 4 |
| Drive web | 103 | 17 |
| Drive storage | 9 | 4 |
| S3 fixture | 29 | 5 |

The event query returned application logs and individual spans. One Drive web query window reached the 100-row cap. The sample found no synthetic email, filename, magic-link token, OIDC state, nonce, verifier or code, invitation, session cookie, share bearer, S3 credential, or client IP in the returned rows. The synthetic unmatched-path marker appeared in spans and trace summaries. Request IDs on the rejected link, missing pages and denied upload matched the response header and the corresponding application error logs.

The baseline Core shell error log included the inbound path in provider-supplied log metadata. The shell now suppresses SvelteKit's default exception logger and writes an allowlisted request ID and HTTP status through a loopback RPC. The hosted rerun found that ID in the application log without the inbound URL. The regression test supplies an email-shaped value in an unmatched path, query and inbound request-ID header and checks the rendered error, generated ID and structured log. [Shell Worker](../../workers/web/index.js) · [Server hook](../../src/hooks.server.ts) · [Regression test](../../scripts/observability.test.mjs)

Cloudflare's automatic HTTP spans on the Core API, Core shell and Drive web retained intentionally crafted paths in `url.full`, `url.path` and trace transaction names. `redact_query_string` removes query values. The Worker cannot rewrite metadata that Cloudflare captures on ingress. Keep emails, file names and credentials out of application-generated path segments. Drive uses a public share identifier in the path with an independent bearer key, which it exchanges for an HttpOnly cookie before rendering. [Cloudflare span attributes](https://developers.cloudflare.com/workers/observability/traces/spans-and-attributes/) · [Drive share exchange](https://github.com/TogetherWeOwn/riaklo-drive/blob/d2c688cc5918d291e825cc0eeed6db520f278df6/web/src/lib/server/share-request.ts)

Chromium intercepted the official Cloudflare browser beacon for sign-in confirmation, the free-plan page, a guest share and a shell 404. The payloads contained no sampled email, filename, IP field, magic token, share bearer, query, or fragment. The guest beacon included the public share identifier and the shell 404 included the crafted path. This verifies what the browser sent. The staging credential received HTTP 403 from the Web Analytics site-registration API, so the rehearsal used a dummy site token and intercepted the POST before it reached Cloudflare. Account-level ingestion, IP handling and queryable history were not verified.

## Cleanup and disposition

The rehearsal deleted its Workers and D1 databases and verified their absence. Worker deletion also removed the lane's secrets and Durable Object fixture bindings. No Web Analytics registration was created. Synthetic diagnostic rows remain on Cloudflare's managed retention clock. Raw telemetry and browser payloads were inspected in memory and omitted from the pack.

Production stayed off. Item 7 remains open until evidence covers raw paths collected by traces and Web Analytics, and an isolated Web Analytics check with a live registration. Member data requires [release evidence](suite-golive-pack.md#evidence-needed-before-live-enablement) before launch. The rehearsal covers Core and Drive. Docs, Sheets, Analytics Engine and D1 restore retention are tracked separately in the pack.
