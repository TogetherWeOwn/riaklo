SELECT 1 AS closing WHERE EXISTS (SELECT 1 FROM account_closure_windows WHERE sub = ?1)
    OR EXISTS (SELECT 1 FROM account_closures WHERE sub = ?1)
