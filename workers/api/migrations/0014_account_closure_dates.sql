-- NULL means the date is unknown: the row predates this column or came from an earlier release.
ALTER TABLE account_closure_windows ADD COLUMN account_closed_at INTEGER CHECK (account_closed_at <= delete_after);
ALTER TABLE account_closures ADD COLUMN account_closed_at INTEGER CHECK (account_closed_at <= closed_at);
