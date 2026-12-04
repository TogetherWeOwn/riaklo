INSERT INTO billing_storage_opt_ins
  (sub, period_start, quote_id, quoted_at, quote_expires_at, plans, snapshot_count,
   included_bytes, extra_gb, rate_microusd, projected_charge_cents)
VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
ON CONFLICT (sub, period_start) DO UPDATE SET quote_id = excluded.quote_id,
   quoted_at = excluded.quoted_at, quote_expires_at = excluded.quote_expires_at,
   plans = excluded.plans,
   snapshot_count = excluded.snapshot_count, included_bytes = excluded.included_bytes,
   extra_gb = excluded.extra_gb, rate_microusd = excluded.rate_microusd,
   projected_charge_cents = excluded.projected_charge_cents
WHERE accepted_at IS NULL RETURNING quote_id
