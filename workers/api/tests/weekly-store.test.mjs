import assert from "node:assert/strict";
import { readdirSync, readFileSync } from "node:fs";
import { DatabaseSync } from "node:sqlite";
import { test } from "node:test";

const sql = (path) => readFileSync(new URL(path, import.meta.url), "utf8");
const statement = (db, name) => db.prepare(sql(`../src/weekly/sql/${name}.sql`));
const week = "2026-11-30";

function setup(t) {
    const db = new DatabaseSync(":memory:");
    t.after(() => db.close());
    for (const migration of readdirSync(new URL("../migrations", import.meta.url)).sort()) {
        db.exec(sql(`../migrations/${migration}`));
    }
    return db;
}

const counts = (db, key = week) => Object.fromEntries(
    statement(db, "read").all(key).map((row) => [`${row.metric}|${row.dimension}`, row.count]));

test("increments accumulate per week, metric and dimension", (t) => {
    const db = setup(t);
    for (let i = 0; i < 3; i++) statement(db, "increment").run(week, "signin_succeeded", "");
    statement(db, "increment").run(week, "error_server", "/signin");
    statement(db, "increment").run(week, "error_server", "/account/plan");
    statement(db, "increment").run("2026-12-07", "signin_succeeded", "");
    assert.deepEqual(counts(db), {
        "error_server|/account/plan": 1,
        "error_server|/signin": 1,
        "signin_succeeded|": 3,
    });
    assert.deepEqual(counts(db, "2026-12-07"), { "signin_succeeded|": 1 });
});

test("the table accepts only the closed metric list and a real week", (t) => {
    const db = setup(t);
    assert.throws(() => statement(db, "increment").run(week, "email", ""), /CHECK/);
    assert.throws(() => statement(db, "increment").run("last week", "signin_failed", ""), /CHECK/);
    assert.throws(() => statement(db, "increment").run(week, "error_client", "x".repeat(49)), /CHECK/);
});

test("a retried once-event counts one time", (t) => {
    const db = setup(t);
    const key = "a".repeat(64);
    for (let i = 0; i < 4; i++) statement(db, "once").run(key, week, "upgrade_completed", "");
    statement(db, "once").run("b".repeat(64), week, "upgrade_completed", "");
    statement(db, "once").run(key, "2026-12-07", "upgrade_completed", "");
    assert.deepEqual(counts(db), { "upgrade_completed|": 2 });
    // A malformed key is ignored rather than counted.
    statement(db, "once").run("short", week, "upgrade_started", "");
    assert.deepEqual(counts(db), { "upgrade_completed|": 2 });
});

test("close freezes sign-ups once and the first readout wins", (t) => {
    const db = setup(t);
    const start = Date.UTC(2026, 10, 30) / 1000;
    const insert = db.prepare("INSERT INTO accounts VALUES (?, ?, ?)");
    insert.run("s1", "one@example.test", start);
    insert.run("s2", "two@example.test", start + 86_400 * 6);
    insert.run("s3", "before@example.test", start - 1);
    insert.run("s4", "after@example.test", start + 86_400 * 7);
    const signups = () => statement(db, "signups").run(week, start, start + 86_400 * 7);
    signups();
    signups();
    assert.deepEqual(counts(db), { "account_created|": 2 });
    assert.equal(statement(db, "store_readout").run(week, "first", start).changes, 1);
    insert.run("s5", "late@example.test", start + 60);
    signups();
    assert.deepEqual(counts(db), { "account_created|": 2 });
    assert.equal(statement(db, "store_readout").run(week, "second", start + 1).changes, 0);
    assert.equal(statement(db, "read_readout").get(week).body, "first");
});

test("pruning removes only retry keys from older weeks", (t) => {
    const db = setup(t);
    statement(db, "once").run("a".repeat(64), "2026-11-16", "upgrade_started", "");
    statement(db, "once").run("b".repeat(64), "2026-11-23", "upgrade_started", "");
    statement(db, "prune").run("2026-11-23");
    assert.deepEqual(db.prepare("SELECT week FROM weekly_once").all().map((row) => row.week), ["2026-11-23"]);
    assert.deepEqual(counts(db, "2026-11-16"), { "upgrade_started|": 1 });
});

test("no counter table stores an identifier column", (t) => {
    const db = setup(t);
    for (const table of ["weekly_counters", "weekly_once", "weekly_readouts"]) {
        const columns = db.prepare(`SELECT name FROM pragma_table_info('${table}')`).all().map((row) => row.name);
        for (const name of columns) assert.doesNotMatch(name, /sub|email|account|session|ip|request/);
    }
});
