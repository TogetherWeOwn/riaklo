CREATE TABLE account_tombstones (
    sub TEXT PRIMARY KEY NOT NULL
) STRICT;

CREATE TABLE account_terms_acceptances (
    sub TEXT NOT NULL REFERENCES accounts(sub) ON DELETE CASCADE,
    terms_version TEXT NOT NULL,
    accepted_at INTEGER NOT NULL,
    PRIMARY KEY (sub, terms_version)
) STRICT;

CREATE INDEX magic_links_email ON magic_links(email);
CREATE INDEX account_closure_deliveries_closure ON account_closure_deliveries(closure_id);
CREATE INDEX account_closures_due ON account_closures(closed_at, id);

INSERT INTO account_tombstones (sub)
SELECT c.sub FROM account_closures c WHERE NOT EXISTS (SELECT 1 FROM accounts WHERE sub = c.sub);

DELETE FROM account_closures WHERE sub IN (SELECT sub FROM account_tombstones)
  AND NOT EXISTS (SELECT 1 FROM account_closure_deliveries WHERE closure_id = account_closures.id);

CREATE TRIGGER reject_erased_account BEFORE INSERT ON accounts
WHEN EXISTS (SELECT 1 FROM account_tombstones WHERE sub = NEW.sub)
BEGIN
    SELECT RAISE(ABORT, 'account erased');
END;

CREATE TRIGGER finish_account_erasure AFTER DELETE ON accounts
BEGIN
    INSERT INTO account_tombstones (sub) VALUES (OLD.sub);
    DELETE FROM magic_links WHERE email = OLD.email;
    DELETE FROM account_closures WHERE sub = OLD.sub
      AND NOT EXISTS (SELECT 1 FROM account_closure_deliveries WHERE closure_id = account_closures.id);
END;

CREATE TRIGGER retire_acknowledged_closure AFTER DELETE ON account_closure_deliveries
BEGIN
    DELETE FROM account_closures WHERE id = OLD.closure_id
      AND NOT EXISTS (SELECT 1 FROM accounts WHERE sub = account_closures.sub)
      AND NOT EXISTS (SELECT 1 FROM account_closure_deliveries WHERE closure_id = OLD.closure_id);
END;
