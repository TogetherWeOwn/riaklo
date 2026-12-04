import assert from "node:assert/strict";
import { readFileSync } from "node:fs";
import { DatabaseSync } from "node:sqlite";
import { test } from "node:test";

const sql = (path) => readFileSync(new URL(path, import.meta.url), "utf8");

test("a Checkout Session grants one subscription across deliveries and cancellation", () => {
    const db = new DatabaseSync(":memory:");
    db.exec(sql("../migrations/0001_accounts.sql"));
    db.exec(sql("../migrations/0002_billing.sql"));
    db.exec(`
        INSERT INTO accounts VALUES ('subject', 'fixture@example.test', 0);
        INSERT INTO billing_checkouts (id, issuer, sub, plan, monthly_cents, expires_at, stripe_session)
          VALUES ('checkout', 'https://issuer.example.test', 'subject', 'drive', 600, 3600, 'cs_test_fixture');
    `);

    const fulfill = db.prepare(sql("../src/billing/sql/fulfill.sql"));
    const apply = (subscription, session = "cs_test_fixture") =>
        fulfill.get(subscription, "checkout", session, subscription)?.id;
    const paid = db.prepare("SELECT COUNT(*) AS count FROM billing_checkouts WHERE state = 'paid'");
    assert.equal(apply("sub_fixture", "cs_test_wrong"), undefined);
    assert.equal(paid.get().count, 0);
    assert.equal(apply("sub_fixture"), "checkout");
    assert.equal(apply("sub_fixture"), "checkout");
    assert.equal(apply("sub_other"), undefined);
    assert.equal(paid.get().count, 1);

    db.exec("UPDATE billing_checkouts SET state = 'closed' WHERE id = 'checkout'");
    assert.equal(apply("sub_fixture"), "checkout");
    assert.equal(paid.get().count, 0);
    db.close();
});
