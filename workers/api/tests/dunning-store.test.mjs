import assert from "node:assert/strict";
import { readdirSync, readFileSync } from "node:fs";
import { DatabaseSync } from "node:sqlite";
import { test } from "node:test";

const sql = (path) => readFileSync(new URL(path, import.meta.url), "utf8");

function database() {
    const db = new DatabaseSync(":memory:");
    db.exec("PRAGMA foreign_keys = ON");
    for (const migration of readdirSync(new URL("../migrations", import.meta.url)).sort()) {
        db.exec(sql(`../migrations/${migration}`));
    }
    db.exec(`
        INSERT INTO accounts VALUES ('subject', 'fixture@example.test', 0);
        INSERT INTO billing_checkouts (id, issuer, sub, plan, monthly_cents, expires_at, stripe_session)
          VALUES ('checkout', 'https://issuer.example.test', 'subject', 'drive', 600, 3600, 'cs_test_fixture');
    `);
    return db;
}

const upsert = (db) => db.prepare(sql("../src/billing/dunning/upsert_cycle.sql"));
const record = (db) => db.prepare(sql("../src/billing/dunning/record_event.sql"));

function write(db, event, { state = "open", at = 1000, previous = 0, applied = 1 } = {}) {
    db.exec("BEGIN");
    try {
        const cycle = applied
            ? upsert(db).run({
                  "?1": "checkout", "?2": state, "?3": "in_fixture", "?4": 1000, "?5": at,
                  "?6": at, "?7": event, "?8": 1, "?9": state === "open" ? null : at,
                  "?10": "req-fixture", "?11": previous,
                  "?12": 1000, "?13": 0,
              }).changes
            : 0;
        const receipt = record(db).run({
            "?1": event, "?2": "checkout", "?3": "invoice.payment_failed", "?4": at,
            "?5": at, "?6": "req-fixture", "?7": applied, "?8": previous,
        }).changes;
        db.exec("COMMIT");
        return { cycle: Number(cycle), receipt: Number(receipt) };
    } catch (error) {
        db.exec("ROLLBACK");
        throw error;
    }
}

const events = (db) => db.prepare("SELECT COUNT(*) AS count FROM billing_dunning_events").get().count;
const cycle = (db) => db.prepare("SELECT state, version, last_event_id FROM billing_dunning").get();

test("a failed payment opens one cycle and a replayed event changes nothing", () => {
    const db = database();
    assert.deepEqual(write(db, "evt_1"), { cycle: 1, receipt: 1 });
    assert.deepEqual({ ...cycle(db) }, { state: "open", version: 1, last_event_id: "evt_1" });
    // The Worker checks for the receipt first. The event primary key backs it up.
    assert.deepEqual(write(db, "evt_1", { previous: 1 }), { cycle: 1, receipt: 0 });
    assert.equal(events(db), 1);
    db.close();
});

test("a lost version race leaves no receipt so Stripe can redeliver", () => {
    const db = database();
    write(db, "evt_1");
    assert.deepEqual(write(db, "evt_2", { previous: 0, at: 2000 }), { cycle: 0, receipt: 0 });
    assert.equal(events(db), 1);
    assert.equal(cycle(db).last_event_id, "evt_1");
    assert.deepEqual(write(db, "evt_2", { previous: 1, at: 2000 }), { cycle: 1, receipt: 1 });
    assert.deepEqual({ ...cycle(db) }, { state: "open", version: 2, last_event_id: "evt_2" });
    db.close();
});

test("a stale event is recorded without touching the cycle", () => {
    const db = database();
    write(db, "evt_1");
    assert.deepEqual(write(db, "evt_old", { applied: 0, previous: 1 }), { cycle: 0, receipt: 1 });
    assert.equal(events(db), 2);
    assert.equal(cycle(db).version, 1);
    db.close();
});

test("an ignored event decided on a stale read leaves no receipt", () => {
    const db = database();
    // The decision was made when no cycle existed, then another delivery opened one.
    write(db, "evt_1");
    assert.deepEqual(write(db, "evt_paid", { applied: 0, previous: 0 }), { cycle: 0, receipt: 0 });
    assert.equal(events(db), 1);
    assert.deepEqual(write(db, "evt_paid", { applied: 0, previous: 1 }), { cycle: 0, receipt: 1 });
    db.close();
});

test("a payment can be stored as a closed cycle before any failure", () => {
    const db = database();
    assert.deepEqual(write(db, "evt_paid", { state: "recovered", at: 2000 }), { cycle: 1, receipt: 1 });
    assert.equal(cycle(db).state, "recovered");
    db.close();
});

test("recovery closes the cycle and removing the checkout removes dunning rows", () => {
    const db = database();
    write(db, "evt_1");
    write(db, "evt_2", { state: "recovered", at: 3000, previous: 1 });
    assert.equal(cycle(db).state, "recovered");
    assert.throws(() => db.exec("UPDATE billing_dunning SET recovered_at = NULL"));
    db.exec("DELETE FROM accounts WHERE sub = 'subject'");
    assert.equal(db.prepare("SELECT COUNT(*) AS count FROM billing_dunning").get().count, 0);
    assert.equal(events(db), 0);
    db.close();
});
