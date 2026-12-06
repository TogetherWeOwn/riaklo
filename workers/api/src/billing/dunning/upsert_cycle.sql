INSERT INTO billing_dunning
    (checkout_id, state, invoice_id, first_failed_at, last_failed_at, last_event_at,
     last_event_id, attempts, recovered_at, version, request_id, invoice_created_at, floor_at)
VALUES (?1, ?2, ?3, ?4, ?5, ?6, ?7, ?8, ?9, 1, ?10, ?12, ?13)
ON CONFLICT(checkout_id) DO UPDATE SET
    state = excluded.state,
    invoice_id = excluded.invoice_id,
    first_failed_at = excluded.first_failed_at,
    last_failed_at = excluded.last_failed_at,
    last_event_at = excluded.last_event_at,
    last_event_id = excluded.last_event_id,
    attempts = excluded.attempts,
    recovered_at = excluded.recovered_at,
    version = billing_dunning.version + 1,
    request_id = excluded.request_id,
    invoice_created_at = excluded.invoice_created_at,
    floor_at = excluded.floor_at
WHERE billing_dunning.version = ?11
