import assert from "node:assert/strict";
import { readdirSync, readFileSync } from "node:fs";
import { DatabaseSync } from "node:sqlite";
import { test } from "node:test";

const sql = (path) => readFileSync(new URL(path, import.meta.url), "utf8");
const issuer = "https://issuer.example.test";
const start = 1_767_225_600;
const allowance = 100_000_000_000;

function setup(t) {
    const db = new DatabaseSync(":memory:");
    t.after(() => db.close());
    for (const migration of readdirSync(new URL("../migrations", import.meta.url)).sort()) {
        db.exec(sql(`../migrations/${migration}`));
    }
    db.prepare("INSERT INTO accounts VALUES (?, ?, ?)").run("subject", "fixture@example.test", start);
    db.prepare("INSERT INTO accounts VALUES (?, ?, ?)").run("other", "other@example.test", start);
    db.prepare(`INSERT INTO billing_checkouts
                  (id, issuer, sub, plan, monthly_cents, expires_at, state, stripe_session,
                   stripe_subscription, active_plan)
                VALUES ('checkout', ?, 'subject', 'drive', 600, ?, 'paid', 'cs_test_fixture',
                        'sub_fixture', 'drive')`).run(issuer, start + 3600);
    return db;
}

const statement = (db, name) => db.prepare(sql(`../src/billing/metering/${name}.sql`));

function snapshot(db, id, sequence, at, bytes, subject = "subject") {
    return statement(db, "record").get({
        "?1": subject, "?2": start, "?3": id, "?4": at, "?5": sequence, "?6": bytes,
    });
}

function activate(db, quote, time, subject = "subject") {
    return statement(db, "activate").get({
        "?1": subject, "?2": start, "?3": quote, "?4": issuer, "?5": time,
    })?.accepted_at;
}

function saveQuote(db, id, count, plan = "drive") {
    const plans = JSON.stringify([["checkout", plan]]);
    return statement(db, "save_quote").get("subject", start, id, start + 10, start + 310,
        plans, count, allowance, 20, 25_000, 45)?.quote_id;
}

test("trusted snapshots accept exact retries and bounded out-of-order delivery", (t) => {
    const db = setup(t);
    assert.equal(snapshot(db, "opening", 0, start, allowance)?.id, "opening");
    assert.equal(snapshot(db, "later", 2, start + 30, allowance + 4)?.id, "later");
    assert.equal(snapshot(db, "middle", 1, start + 40, allowance), undefined);
    assert.equal(snapshot(db, "middle", 1, start + 20, allowance + 2)?.id, "middle");
    assert.equal(snapshot(db, "middle", 1, start + 20, allowance + 2)?.id, "middle");
    assert.equal(snapshot(db, "middle", 1, start + 20, allowance + 3), undefined);
    assert.equal(snapshot(db, "duplicate-position", 1, start + 20, allowance), undefined);
    assert.equal(snapshot(db, "old", 3, start + 10, allowance), undefined);
    assert.equal(db.prepare("SELECT count(*) AS count FROM billing_storage_snapshots").get().count, 3);
});

test("activation binds the member, current plan and usage to an unexpired quote", (t) => {
    const db = setup(t);
    snapshot(db, "opening", 0, start, allowance);
    assert.equal(saveQuote(db, "first", 1), "first");
    assert.equal(activate(db, "first", start + 310), undefined);
    assert.equal(activate(db, "first", start + 11, "other"), undefined);
    snapshot(db, "change", 1, start + 11, allowance + 1);
    assert.equal(activate(db, "first", start + 11), undefined);
    assert.equal(saveQuote(db, "second", 2), "second");
    db.exec("UPDATE billing_checkouts SET active_plan = 'bundle'");
    assert.equal(activate(db, "second", start + 12), undefined);
    assert.equal(saveQuote(db, "third", 2, "bundle"), "third");
    assert.equal(activate(db, "third", start + 13), start + 13);
    assert.equal(activate(db, "third", start + 500), start + 13);
    assert.equal(saveQuote(db, "fourth", 2, "bundle"), undefined);
    db.exec("DELETE FROM accounts WHERE sub = 'subject'");
    for (const table of ["billing_storage_snapshots", "billing_storage_opt_ins"]) {
        assert.equal(db.prepare(`SELECT count(*) AS count FROM ${table}`).get().count, 0);
    }
});
