# Paid plans and storage metering in test mode

Apps call the shared core HTTP API with a CORE-AUTH access token. `GET /billing/v1/offers` returns the available plans, each monthly USD price in cents, the included apps, and the pooled allowance in decimal bytes. The day-one catalog offers Drive standalone with 100 GB and the suite bundle with Drive and 250 GB. Checkout and subscription changes flow through Stripe test mode. Use `/billing/v1/entitlements` for paid app access and use its `export_apps` field with app ownership checks for exports. Cancellation or a downgrade may remove paid access and storage allowance while export remains available.

## Show the quote before confirming

1. Fetch `GET /billing/v1/storage` for the member’s current allowance, write limit, and opt-in status. Until the member accepts a quote, the write limit equals the included allowance.
2. Send `POST /billing/v1/storage/quote` with `{"extra_storage_gb": 20}` after the member chooses a cap. Display `included_storage_bytes`, `retained_bytes`, `extra_storage_gb`, the per-GB-month rate, `projected_charge_cents`, and `monthly_spend_cap_cents`. The spend cap in USD cents is the most the extra capacity can cost over a full month at the quoted rate. The estimate carries the latest retained balance through `period_end`. Divide `projected_overage_byte_seconds` by `gb_month_byte_seconds` to display projected decimal GB-months above the allowance before the cap. The estimate begins at `projection_starts_at` and the charge is limited by the chosen cap. All timestamps are UTC Unix seconds.
3. On explicit confirmation, send `POST /billing/v1/storage/activate` with the returned `quote_id`. Obtain a fresh quote if activation returns `storage_quote_stale`. Quotes expire after five minutes or at the end of the month, whichever comes first. New usage, changed terms, or a new quote can invalidate an unaccepted quote. Retrying successful activation with the same quote returns the original acceptance time while its plan and terms still apply.
4. Check the current write limit via `GET /billing/v1/storage` when admitting writes. Reserve capacity against the projected account-wide retained total, including outstanding reservations, and reject totals above the limit. Use the included allowance if the paid plan or its terms change. This test opt-in authorizes the cap from acceptance through the end of the current UTC month. The response exposes the current projected charge once active. A new month requires a new quote. Each interval after acceptance contributes its time-weighted retained bytes above the pool, up to the extra cap. The exact UTC month length determines proration.

## Show cap notices and pause uploads

`GET /billing/v1/storage` and the `storage` field of `GET /billing/v1/suite` expose the same member status. The account plan page uses it for the usage meter and notices.

| Field | Meaning |
| --- | --- |
| `monthly_spend_cap_cents` | Full-month USD cap for the active opt-in, or `null` |
| `cap_notice_percent` | `80` from 80% of the cap through just below 100%, `100` once reached, and `null` otherwise |
| `uploads_paused` | `true` when the retained balance reaches the write limit or the limit is zero, `false` below the limit, and `null` when the balance is unknown |
| `can_quote` | Whether the member has a paid plan and a reported balance and can request a quote for the current month |

Compare the current balance above the allowance to the extra capacity for the notices. This measures the current monthly spend rate against the full-month cap. The separately displayed `projected_charge_cents` includes proration and can stay below the cap even when uploads pause. If retained usage falls below the write limit, uploads can resume. Use the write limit with authoritative reservations for every new upload. Apply the cap only to writes that consume storage. Continue to authorize reads, downloads, and exports using the existing app access, export grants, and ownership checks.

## Publish retained usage

For synthetic metering, set `PAID_BILLING_ENABLED`, `BILLING_TEST_ENABLED`, and `BILLING_METERING_TEST_ENABLED` to `true` on the isolated workers.dev site. Set `BILLING_METERING_WRITER_SECRET` to a separate random 32-byte value encoded as unpadded base64url. The trusted producer uses it as the bearer credential for `POST /billing/v1/storage/snapshots`. Member tokens authorize quotes and activation. Keep the writer credential in the producer and the core Worker’s secret stores.

The producer sends `subject`, a stable `id`, `at` in UTC Unix seconds, `sequence`, and `total_bytes` across all enabled apps. For each member and UTC month, send sequence zero at the month boundary with the authoritative opening balance. Assign consecutive sequence numbers to snapshots, ordering timestamps and same-second updates by the authoritative mutation order. The test lane accepts up to 4,096 snapshots per account per month, exact retries, and out-of-order delivery. Quotes wait for a contiguous sequence from the opening balance. Retained bytes include all retained member data across the enabled apps. The same pool and allowance apply once per member.

This path records test authorization and projections in the isolated D1 database. Invoice settlement and reconciliation are managed separately. Live activation requires the owner’s price decision and [release evidence](../privacy/suite-golive-pack.md#evidence-needed-before-live-enablement).
