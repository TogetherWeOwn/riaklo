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
