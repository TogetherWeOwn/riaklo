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

function write(
    db,
    event,
    {
        state = "open",
        invoice = "in_fixture",
        firstFailedAt = 1000,
        lastFailedAt,
        at = 1000,
        attempts = 1,
        recoveredAt,
        previous = 0,
        applied = 1,
        invoiceCreatedAt = 1000,
        floorAt = 0,
        kind = "invoice.payment_failed",
    } = {},
) {
    const failedAt = lastFailedAt ?? at;
    const recovered = recoveredAt !== undefined ? recoveredAt : (state === "open" ? null : at);
    db.exec("BEGIN");
    try {
        const cycle = applied
            ? upsert(db).run({
                  "?1": "checkout", "?2": state, "?3": invoice, "?4": firstFailedAt, "?5": failedAt,
                  "?6": at, "?7": event, "?8": attempts, "?9": recovered,
                  "?10": "req-fixture", "?11": previous,
                  "?12": invoiceCreatedAt, "?13": floorAt,
              }).changes
            : 0;
        const receipt = record(db).run({
            "?1": event, "?2": "checkout", "?3": kind, "?4": at,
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
const fullCycle = (db) => db.prepare(
    `SELECT state, invoice_id, first_failed_at, last_failed_at, last_event_at,
            attempts, recovered_at, version, invoice_created_at, floor_at, last_event_id
     FROM billing_dunning WHERE checkout_id = 'checkout'`,
).get();

test("a failed payment opens one cycle and a replayed event changes nothing", () => {
    const db = database();
    assert.deepEqual(write(db, "evt_1"), { cycle: 1, receipt: 1 });
    assert.deepEqual({ ...cycle(db) }, { state: "open", version: 1, last_event_id: "evt_1" });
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

function writeReconciled(db, row, previous) {
    return Number(
        upsert(db).run({
            "?1": "checkout",
            "?2": row.state,
            "?3": row.invoice_id,
            "?4": row.first_failed_at,
            "?5": row.last_failed_at,
            "?6": row.last_event_at,
            "?7": "reconciled",
            "?8": row.attempts,
            "?9": row.recovered_at,
            "?10": "req-fixture",
            "?11": previous,
            "?12": row.invoice_created_at,
            "?13": row.floor_at,
        }).changes,
    );
}

function transition(previous, step) {
    if (step.op === "status_only") {
        if (previous && previous.state === "open") return null;
        const floorAt = Math.max(previous ? previous.last_event_at : 0, step.notBefore);
        const opened = Math.max(step.now, floorAt, 1);
        return {
            state: "open",
            invoice_id: "unknown",
            invoice_created_at: 0,
            floor_at: floorAt,
            first_failed_at: opened,
            last_failed_at: opened,
            last_event_at: opened,
            attempts: 1,
            recovered_at: null,
        };
    }
    if (step.op === "failed") {
        if (step.created === 0 || step.invoice === "unknown") return null;
        if (!previous) {
            return {
                state: "open",
                invoice_id: step.invoice,
                invoice_created_at: step.invoiceCreated,
                floor_at: 0,
                first_failed_at: step.created,
                last_failed_at: step.created,
                last_event_at: step.created,
                attempts: step.attempts,
                recovered_at: null,
            };
        }
        if (previous.state === "recovered") {
            if (step.created <= previous.last_event_at) return null;
            return {
                state: "open",
                invoice_id: step.invoice,
                invoice_created_at: step.invoiceCreated,
                floor_at: previous.last_event_at,
                first_failed_at: step.created,
                last_failed_at: step.created,
                last_event_at: step.created,
                attempts: step.attempts,
                recovered_at: null,
            };
        }
        if (previous.invoice_id === "unknown") {
            if (step.created <= previous.floor_at) return null;
            return {
                ...previous,
                invoice_id: step.invoice,
                invoice_created_at: step.invoiceCreated,
                first_failed_at: Math.min(step.created, previous.first_failed_at),
                last_failed_at: Math.max(step.created, previous.last_failed_at),
                last_event_at: Math.max(step.created, previous.last_event_at),
                attempts: Math.max(step.attempts, previous.attempts),
            };
        }
        if (step.created < previous.last_event_at) return null;
        const newest =
            step.invoice === previous.invoice_id ||
            step.invoiceCreated >= previous.invoice_created_at;
        return {
            ...previous,
            invoice_id: newest ? step.invoice : previous.invoice_id,
            invoice_created_at: newest ? step.invoiceCreated : previous.invoice_created_at,
            last_failed_at: Math.max(step.created, previous.last_failed_at),
            last_event_at: step.created,
            attempts: newest ? Math.max(step.attempts, previous.attempts) : previous.attempts,
        };
    }
    if (step.op === "paid") {
        if (step.created === 0) return null;
        if (!previous) {
            return {
                state: "recovered",
                invoice_id: step.invoice,
                invoice_created_at: step.created,
                floor_at: 0,
                first_failed_at: step.created,
                last_failed_at: step.created,
                last_event_at: step.created,
                attempts: 0,
                recovered_at: step.created,
            };
        }
        if (previous.state === "recovered") {
            if (step.created <= previous.last_event_at) return null;
            return { ...previous, last_event_at: step.created };
        }
        if (previous.invoice_id === "unknown") {
            return null;
        }
        if (
            previous.invoice_id === step.invoice &&
            step.created >= previous.first_failed_at &&
            step.created >= previous.invoice_created_at &&
            step.created > previous.floor_at
        ) {
            return {
                ...previous,
                state: "recovered",
                last_event_at: Math.max(step.created, previous.last_event_at),
                recovered_at: step.created,
            };
        }
        return null;
    }
    throw new Error(`unexpected op: ${step.op}`);
}

function permutations(items) {
    if (items.length <= 1) return [items];
    const out = [];
    for (let i = 0; i < items.length; i += 1) {
        const rest = [...items.slice(0, i), ...items.slice(i + 1)];
        for (const tail of permutations(rest)) out.push([items[i], ...tail]);
    }
    return out;
}

test("floor_at and invoice_created_at survive version races and block stale paid invoices in SQLite", () => {
    const db = database();
    assert.deepEqual(
        write(db, "evt_paid_1", {
            state: "recovered",
            invoice: "in_1",
            firstFailedAt: 2000,
            lastFailedAt: 2000,
            at: 2000,
            attempts: 0,
            recoveredAt: 2000,
            invoiceCreatedAt: 2000,
            floorAt: 0,
            kind: "invoice.paid",
        }),
        { cycle: 1, receipt: 1 },
    );

    const status = transition(fullCycle(db), { op: "status_only", now: 5000, notBefore: 0 });
    assert.equal(writeReconciled(db, status, 1), 1);
    const storedStatus = fullCycle(db);
    assert.equal(storedStatus.version, 2);
    assert.equal(storedStatus.invoice_id, "unknown");
    assert.equal(storedStatus.floor_at, 2000);

    assert.deepEqual(
        write(db, "evt_stale_same_sec", {
            state: "open",
            invoice: "in_1",
            firstFailedAt: 2000,
            lastFailedAt: 2000,
            at: 2000,
            previous: 1,
            applied: 1,
            invoiceCreatedAt: 1000,
            floorAt: 0,
        }),
        { cycle: 0, receipt: 0 },
    );
    assert.equal(fullCycle(db).version, 2);
    assert.equal(events(db), 1);

    assert.equal(
        transition(fullCycle(db), {
            op: "failed",
            invoice: "in_1",
            invoiceCreated: 1000,
            created: 2000,
            attempts: 2,
        }),
        null,
    );
    assert.deepEqual(
        write(db, "evt_stale_same_sec", { previous: 2, applied: 0, at: 2000 }),
        { cycle: 0, receipt: 1 },
    );
    assert.equal(fullCycle(db).invoice_id, "unknown");
    assert.equal(fullCycle(db).floor_at, 2000);

    const adopted = transition(fullCycle(db), {
        op: "failed",
        invoice: "in_2",
        invoiceCreated: 4000,
        created: 4000,
        attempts: 1,
    });
    assert.deepEqual(
        write(db, "evt_fail_2", {
            state: adopted.state,
            invoice: adopted.invoice_id,
            firstFailedAt: adopted.first_failed_at,
            lastFailedAt: adopted.last_failed_at,
            at: adopted.last_event_at,
            attempts: adopted.attempts,
            recoveredAt: adopted.recovered_at,
            previous: 2,
            applied: 1,
            invoiceCreatedAt: adopted.invoice_created_at,
            floorAt: adopted.floor_at,
        }),
        { cycle: 1, receipt: 1 },
    );
    const storedAdopted = fullCycle(db);
    assert.equal(storedAdopted.invoice_id, "in_2");
    assert.equal(storedAdopted.invoice_created_at, 4000);
    assert.equal(storedAdopted.first_failed_at, 4000);
    assert.equal(storedAdopted.floor_at, 2000);
    db.close();
});

test("all permutations of settled-floor three-invoice events preserve floor_at and never advance grace in SQLite", () => {
    const db = database();
    const seenStmt = db.prepare("SELECT id FROM billing_dunning_events WHERE id = ?");
    const steps = [
        { id: "evt_z_early", op: "failed", kind: "invoice.payment_failed", invoice: "in_z", invoiceCreated: 1000, created: 1000, attempts: 1 },
        { id: "evt_z_same", op: "failed", kind: "invoice.payment_failed", invoice: "in_z", invoiceCreated: 1000, created: 2000, attempts: 2 },
        { id: "evt_z_replay", op: "paid", kind: "invoice.paid", invoice: "in_z", created: 2000 },
        { id: null, op: "status_only", now: 5000, notBefore: 0 },
        { id: "evt_a_fail", op: "failed", kind: "invoice.payment_failed", invoice: "in_a", invoiceCreated: 4000, created: 4000, attempts: 1 },
        { id: "evt_b_fail", op: "failed", kind: "invoice.payment_failed", invoice: "in_b", invoiceCreated: 6000, created: 7000, attempts: 1 },
    ];

    const orders = permutations(steps);
    assert.equal(orders.length, 720);

    for (const order of orders) {
        db.exec("DELETE FROM billing_dunning; DELETE FROM billing_dunning_events;");
        assert.deepEqual(
            write(db, "evt_z_paid_initial", {
                state: "recovered",
                invoice: "in_z",
                firstFailedAt: 2000,
                lastFailedAt: 2000,
                at: 2000,
                attempts: 0,
                recoveredAt: 2000,
                invoiceCreatedAt: 2000,
                floorAt: 0,
                kind: "invoice.paid",
            }),
            { cycle: 1, receipt: 1 },
        );
        let openDeadline = 0;
        let aRecorded = false;
        let c2PastDue = false;

        for (const step of order) {
            const beforeStep = fullCycle(db);
            const deliver = () => {
                if (step.id && seenStmt.get(step.id)) return;
                const previous = fullCycle(db) ?? null;
                const prevVersion = previous ? previous.version : 0;
                const next = transition(previous, step);
                if (step.op === "status_only") {
                    if (next) assert.equal(writeReconciled(db, next, prevVersion), 1);
                    return;
                }
                if (next) {
                    const res = write(db, step.id, {
                        state: next.state,
                        invoice: next.invoice_id,
                        firstFailedAt: next.first_failed_at,
                        lastFailedAt: next.last_failed_at,
                        at: next.last_event_at,
                        attempts: next.attempts,
                        recoveredAt: next.recovered_at,
                        previous: prevVersion,
                        applied: 1,
                        invoiceCreatedAt: next.invoice_created_at,
                        floorAt: next.floor_at,
                        kind: step.kind,
                    });
                    assert.deepEqual(res, { cycle: 1, receipt: 1 });
                } else {
                    const res = write(db, step.id, {
                        at: step.created,
                        previous: prevVersion,
                        applied: 0,
                        kind: step.kind,
                    });
                    assert.deepEqual(res, { cycle: 0, receipt: 1 });
                }
            };

            deliver();
            if (step.op === "status_only") c2PastDue = true;

            const afterFirst = fullCycle(db);
            deliver();
            assert.deepEqual(fullCycle(db), afterFirst);

            if (afterFirst?.state === "open") {
                const wasOpen = beforeStep?.state === "open";
                openDeadline = wasOpen
                    ? Math.min(openDeadline, afterFirst.first_failed_at)
                    : afterFirst.first_failed_at;
                if (afterFirst.invoice_id === "in_a" && afterFirst.first_failed_at <= 4000) {
                    aRecorded = true;
                }
            } else {
                openDeadline = 0;
                aRecorded = false;
            }

            if (beforeStep?.state === "open" && afterFirst?.state === "open") {
                assert.ok(afterFirst.first_failed_at <= beforeStep.first_failed_at);
            }
            if (afterFirst && afterFirst.state === "open") {
                assert.ok(afterFirst.first_failed_at <= openDeadline);
                assert.notEqual(afterFirst.invoice_id, "in_z");
                if (c2PastDue) assert.ok(afterFirst.first_failed_at >= 4000);
                if (aRecorded) assert.ok(afterFirst.first_failed_at <= 4000);
                if (afterFirst.invoice_id !== "unknown" && afterFirst.floor_at > 0) {
                    assert.ok(afterFirst.first_failed_at > afterFirst.floor_at);
                }
            }
        }
    }
    db.close();
});

test("replayed floor payment and delayed older payment never move first_failed_at past unpaid debt in SQLite", () => {
    const DAY = 86_400;
    const T = 1_800_000_000;
    const db = database();
    const seenStmt = db.prepare("SELECT id FROM billing_dunning_events WHERE id = ?");

    const deliver = (step) => {
        if (step.id && seenStmt.get(step.id)) return;
        const previous = fullCycle(db) ?? null;
        const prevVersion = previous ? previous.version : 0;
        const next = transition(previous, step);
        if (step.op === "status_only") {
            if (next) assert.equal(writeReconciled(db, next, prevVersion), 1);
            return;
        }
        if (next) {
            assert.deepEqual(
                write(db, step.id, {
                    state: next.state,
                    invoice: next.invoice_id,
                    firstFailedAt: next.first_failed_at,
                    lastFailedAt: next.last_failed_at,
                    at: next.last_event_at,
                    attempts: next.attempts,
                    recoveredAt: next.recovered_at,
                    previous: prevVersion,
                    applied: 1,
                    invoiceCreatedAt: next.invoice_created_at,
                    floorAt: next.floor_at,
                    kind: step.kind,
                }),
                { cycle: 1, receipt: 1 },
            );
        } else {
            assert.deepEqual(
                write(db, step.id, {
                    at: step.created,
                    previous: prevVersion,
                    applied: 0,
                    kind: step.kind,
                }),
                { cycle: 0, receipt: 1 },
            );
        }
    };

    deliver({ id: "evt_z_paid", op: "paid", kind: "invoice.paid", invoice: "in_z", created: T + DAY });
    deliver({ id: "evt_a_fail", op: "failed", kind: "invoice.payment_failed", invoice: "in_a", invoiceCreated: T + 30 * DAY + 100, created: T + 30 * DAY + 100, attempts: 1 });
    deliver({ id: "evt_b_fail", op: "failed", kind: "invoice.payment_failed", invoice: "in_b", invoiceCreated: T + 60 * DAY, created: T + 60 * DAY + 100, attempts: 1 });
    db.exec("DELETE FROM billing_dunning_events WHERE id = 'evt_z_paid'");
    deliver({ id: "evt_z_paid", op: "paid", kind: "invoice.paid", invoice: "in_z", created: T + DAY });
    const afterF1 = fullCycle(db);
    assert.equal(afterF1.state, "open");
    assert.equal(afterF1.invoice_id, "in_b");
    assert.equal(afterF1.first_failed_at, T + 30 * DAY + 100);

    db.exec("DELETE FROM billing_dunning; DELETE FROM billing_dunning_events;");
    deliver({ id: "evt_z2_fail", op: "failed", kind: "invoice.payment_failed", invoice: "in_z2", invoiceCreated: T, created: T, attempts: 1 });
    deliver({ id: "evt_a2_fail", op: "failed", kind: "invoice.payment_failed", invoice: "in_a2", invoiceCreated: T + 30 * DAY, created: T + 30 * DAY, attempts: 1 });
    deliver({ id: "evt_b2_fail", op: "failed", kind: "invoice.payment_failed", invoice: "in_b2", invoiceCreated: T + 60 * DAY, created: T + 60 * DAY, attempts: 1 });
    deliver({ id: "evt_z2_paid_late", op: "paid", kind: "invoice.paid", invoice: "in_z2", created: T + 60 * DAY - 3600 });
    const afterF2 = fullCycle(db);
    assert.equal(afterF2.state, "open");
    assert.equal(afterF2.invoice_id, "in_b2");
    assert.equal(afterF2.first_failed_at, T);

    db.exec("DELETE FROM billing_dunning; DELETE FROM billing_dunning_events;");
    deliver({ id: null, op: "status_only", now: T + 30 * DAY + 7200, notBefore: 0 });
    deliver({ id: "evt_a3_paid", op: "paid", kind: "invoice.paid", invoice: "in_a3", created: T + 30 * DAY + 3600 });
    deliver({ id: "evt_b3_fail", op: "failed", kind: "invoice.payment_failed", invoice: "in_b3", invoiceCreated: T + 30 * DAY, created: T + 30 * DAY, attempts: 1 });
    const afterF3Fail = fullCycle(db);
    assert.equal(afterF3Fail.state, "open");
    assert.equal(afterF3Fail.invoice_id, "in_b3");
    assert.equal(afterF3Fail.first_failed_at, T + 30 * DAY);
    deliver({ id: "evt_b3_paid", op: "paid", kind: "invoice.paid", invoice: "in_b3", created: T + 30 * DAY + 10_000 });
    assert.equal(fullCycle(db).state, "recovered");

    db.close();
});
