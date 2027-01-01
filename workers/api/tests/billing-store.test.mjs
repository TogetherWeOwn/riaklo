import assert from "node:assert/strict";
import { readdirSync, readFileSync } from "node:fs";
import { DatabaseSync } from "node:sqlite";
import { test } from "node:test";

const sql = (path) => readFileSync(new URL(path, import.meta.url), "utf8");

function billingDatabase() {
    const db = new DatabaseSync(":memory:");
    for (const migration of readdirSync(new URL("../migrations", import.meta.url)).sort()) {
        db.exec(sql(`../migrations/${migration}`));
    }
    db.exec(`
        INSERT INTO accounts VALUES ('subject', 'fixture@example.test', 0);
        INSERT INTO billing_checkouts (id, issuer, sub, plan, monthly_cents, expires_at, stripe_session)
          VALUES ('checkout', 'https://issuer.example.test', 'subject', 'bundle', 1200, 3600, 'cs_test_fixture');
    `);
    return db;
}

test("a Checkout Session grants one subscription across deliveries and cancellation", () => {
    const db = billingDatabase();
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

test("a checkout takes the one pending slot and never overlaps a paid plan", () => {
    const db = billingDatabase();
    const issuer = "https://issuer.example.test";
    const reserve = db.prepare(sql("../src/billing/sql/reserve.sql"));
    const start = (id, plan, conflicts) =>
        reserve.get(id, issuer, "subject", plan, 600, 3600, issuer, "subject", conflicts)?.id;
    assert.equal(start("second", "docs", "|docs|"), undefined);
    db.prepare(sql("../src/billing/sql/fulfill.sql"))
        .get("sub_fixture", "checkout", "cs_test_fixture", "sub_fixture");
    assert.equal(start("overlap", "drive", "|drive|bundle|"), undefined);
    assert.equal(start("docs", "docs", "|docs|"), "docs");
    db.close();
});

test("an expired checkout closes only in the state its caller observed", () => {
    const db = billingDatabase();
    const close = db.prepare(sql("../src/billing/sql/close_checkout.sql"));
    const state = db.prepare("SELECT state FROM billing_checkouts WHERE id = ?");
    assert.equal(close.run("checkout", null, null).changes, 0);
    db.prepare(sql("../src/billing/sql/fulfill.sql"))
        .get("sub_fixture", "checkout", "cs_test_fixture", "sub_fixture");
    assert.equal(close.run("checkout", "cs_test_fixture", null).changes, 0);
    assert.equal(state.get("checkout").state, "paid");
    db.exec(`INSERT INTO billing_checkouts (id, issuer, sub, plan, monthly_cents, expires_at)
        VALUES ('expired', 'https://issuer.example.test', 'subject', 'docs', 500, 0)`);
    assert.equal(close.run("expired", null, null).changes, 1);
    assert.equal(state.get("expired").state, "closed");
    db.close();
});

test("a closing or closed account starts no checkout and renews no paid checkout", () => {
    const db = billingDatabase();
    const closing = db.prepare(sql("../src/billing/sql/closing.sql"));
    const checkoutClosing = db.prepare(sql("../src/billing/sql/closing_checkout.sql"));
    const blocked = () => [closing.all("subject").length, checkoutClosing.all("checkout").length];
    db.exec(`INSERT INTO accounts VALUES ('other', 'other@example.test', 0);
        INSERT INTO account_closure_windows (id, sub, delete_after) VALUES ('other-window', 'other', 0);`);
    assert.deepEqual(blocked(), [0, 0]);
    db.exec("INSERT INTO account_closure_windows (id, sub, delete_after) VALUES ('window', 'subject', 0)");
    assert.deepEqual(blocked(), [1, 1]);
    db.exec(`DELETE FROM account_closure_windows WHERE sub = 'subject';
        INSERT INTO account_closures (id, sub, closed_at) VALUES ('closure', 'subject', 0);`);
    assert.deepEqual(blocked(), [1, 1]);
    db.close();
});

test("duplicate events and racing snapshots leave one receipt and preserve export", () => {
    const db = billingDatabase();
    db.prepare(sql("../src/billing/sql/fulfill.sql"))
        .get("sub_fixture", "checkout", "cs_test_fixture", "sub_fixture");
    const record = db.prepare(sql("../src/billing/sql/record_entitlement_event.sql"));
    const update = db.prepare(sql("../src/billing/sql/update_entitlement.sql"));
    const state = db.prepare(`
        SELECT state, active_plan, export_apps, entitlement_revision FROM billing_checkouts
    `);
    const apply = (event, revision, activePlan, exportApps, terminal = false) => {
        const key = { "?1": event, "?2": "checkout", "?3": revision };
        db.exec("BEGIN");
        try {
            if (event) record.run(key);
            const result = update.run({
                ...key, "?4": Number(terminal), "?5": activePlan, "?6": exportApps,
            });
            db.exec("COMMIT");
            return result.changes;
        } catch (error) {
            db.exec("ROLLBACK");
            throw error;
        }
    };

    assert.equal(apply("evt_checkout", 0, "bundle", 3), 1);
    assert.equal(apply("evt_checkout", 1, "bundle", 3), 0);
    assert.equal(apply("evt_downgrade", 1, "drive", 1), 1);
    assert.deepEqual({ ...state.get() }, {
        state: "paid", active_plan: "drive", export_apps: 3, entitlement_revision: 2,
    });

    assert.equal(apply("evt_cancel", 2, null, 0, true), 1);
    assert.equal(apply("evt_delayed_update", 2, "bundle", 3), 0);
    assert.equal(apply("evt_delayed_update", 3, null, 0, true), 1);
    assert.equal(apply("evt_cancel", 4, null, 0, true), 0);
    assert.deepEqual({ ...state.get() }, {
        state: "closed", active_plan: null, export_apps: 3, entitlement_revision: 4,
    });
    assert.equal(db.prepare("SELECT COUNT(*) AS count FROM billing_entitlement_events").get().count, 4);
    db.exec("DELETE FROM accounts WHERE sub = 'subject'");
    assert.equal(db.prepare("SELECT COUNT(*) AS count FROM billing_entitlement_events").get().count, 0);
    db.close();
});

test("the signed delivery audit counts retries and keeps the first arrival order per object", () => {
    const db = billingDatabase();
    const record = db.prepare(sql("../src/billing/reconciliation/record_delivery.sql"));
    const deliver = (id, object, created, received, subscription = "sub_fixture") =>
        record.run(id, "https://issuer.example.test", subscription, object, "invoice.paid", created, received);
    const all = db.prepare("SELECT id, deliveries, out_of_order, last_received FROM billing_recon_events ORDER BY id");

    assert.equal(deliver("evt_unlinked", "in_fixture", 100, 101).changes, 0);
    db.prepare(sql("../src/billing/sql/fulfill.sql"))
        .get("sub_fixture", "checkout", "cs_test_fixture", "sub_fixture");
    deliver("evt_latest", "in_fixture", 200, 201);
    deliver("evt_old", "in_fixture", 100, 202);
    deliver("evt_old", "in_fixture", 100, 203);
    deliver("evt_latest", "in_fixture", 200, 204);
    deliver("evt_same_second", "in_fixture", 200, 205);
    deliver("evt_other_object", "in_other", 50, 206);
    assert.equal(deliver("evt_old", "in_other", 100, 207).changes, 0);
    assert.equal(deliver("evt_foreign", "in_fixture", 100, 208, "sub_other").changes, 0);
    assert.deepEqual(all.all().map(row => ({ ...row })), [
        { id: "evt_latest", deliveries: 2, out_of_order: 0, last_received: 204 },
        { id: "evt_old", deliveries: 2, out_of_order: 1, last_received: 203 },
        { id: "evt_other_object", deliveries: 1, out_of_order: 0, last_received: 206 },
        { id: "evt_same_second", deliveries: 1, out_of_order: 0, last_received: 205 },
    ]);
    db.exec("DELETE FROM accounts WHERE sub = 'subject'");
    assert.equal(all.all().length, 0);
    db.close();
});

test("the entitlement lookup skips abandoned checkouts and retains canceled subscriptions", () => {
    const db = billingDatabase();
    const issuer = "https://issuer.example.test";
    const lookup = sql("../src/billing/sql/account_entitlements.sql");
    db.exec(`
        INSERT INTO accounts VALUES ('other', 'other@example.test', 0);
        INSERT INTO billing_checkouts (
            id, issuer, sub, plan, monthly_cents, expires_at, state, stripe_session, stripe_subscription,
            entitlement_revision, export_apps
        ) VALUES
            ('abandoned', 'https://issuer.example.test', 'subject', 'drive', 100, 0, 'closed', 'cs_test_abandoned', NULL, 0, 0),
            ('canceled', 'https://issuer.example.test', 'subject', 'drive', 100, 0, 'closed', 'cs_test_canceled', 'sub_canceled', 2, 1),
            ('paid', 'https://issuer.example.test', 'subject', 'drive', 100, 0, 'paid', 'cs_test_paid', 'sub_paid', 1, 1),
            ('other-issuer', 'https://other.example.test', 'subject', 'drive', 100, 0, 'pending', NULL, NULL, 0, 0),
            ('other-member', 'https://issuer.example.test', 'other', 'drive', 100, 0, 'pending', NULL, NULL, 0, 0);
    `);
    const plan = db.prepare(`EXPLAIN QUERY PLAN ${lookup}`).all(issuer, "subject");
    assert.ok(plan.some(({ detail }) => detail.includes("billing_checkouts_entitlement_lookup")));
    const rows = db.prepare(lookup).all(issuer, "subject");
    assert.deepEqual(rows.map(({ id }) => id).sort(), ["canceled", "checkout", "paid"]);
    assert.equal(rows.find(({ id }) => id === "canceled").export_apps, 1);
    db.close();
});
