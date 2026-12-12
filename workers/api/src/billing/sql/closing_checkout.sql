SELECT 1 AS closing FROM billing_checkouts b WHERE b.id = ?1 AND (
    EXISTS (SELECT 1 FROM account_closure_windows w WHERE w.sub = b.sub)
    OR EXISTS (SELECT 1 FROM account_closures c WHERE c.sub = b.sub))
