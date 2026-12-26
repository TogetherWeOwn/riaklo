ALTER TABLE account_closure_windows ADD COLUMN account_closed_at INTEGER CHECK (account_closed_at <= delete_after);
ALTER TABLE account_closures ADD COLUMN account_closed_at INTEGER CHECK (account_closed_at <= closed_at);
ALTER TABLE account_closure_deliveries ADD COLUMN last_sent_at INTEGER NOT NULL DEFAULT 0;

CREATE TRIGGER keep_window_closure_date AFTER INSERT ON account_closures
WHEN NEW.account_closed_at IS NULL
BEGIN
    UPDATE account_closures SET account_closed_at =
        (SELECT w.account_closed_at FROM account_closure_windows w WHERE w.id = NEW.id)
    WHERE id = NEW.id;
END;
