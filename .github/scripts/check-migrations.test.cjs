const assert = require("node:assert/strict");
const test = require("node:test");
const { check, misnumbered, problems, rewritten } = require("./check-migrations.cjs");

test("adding tables, nullable columns, defaulted columns and indexes is safe", () => {
  assert.deepEqual(
    problems(`
      CREATE TABLE t (id TEXT PRIMARY KEY, name TEXT NOT NULL);
      ALTER TABLE t ADD COLUMN note TEXT;
      ALTER TABLE t ADD COLUMN state TEXT NOT NULL DEFAULT 'open';
      CREATE INDEX t_name ON t (name);
    `),
    [],
  );
});

for (const sql of [
  "DROP TABLE t;",
  "ALTER TABLE t DROP COLUMN note;",
  "alter table t rename to u;",
  "ALTER TABLE t RENAME COLUMN a TO b;",
  "ALTER TABLE t ADD COLUMN note TEXT NOT NULL;",
]) {
  test(`rejects ${sql}`, () => assert.equal(problems(sql).length, 1));
}

test("ignores comments that mention a drop", () => {
  assert.deepEqual(problems("-- DROP TABLE t;\n/* RENAME */ ALTER TABLE t ADD COLUMN a TEXT;"), []);
});

test("a contract marker with a reason allows the removal", () => {
  assert.deepEqual(problems("-- contract: nothing reads note since 2026-12-01\nALTER TABLE t DROP COLUMN note;"), []);
  assert.equal(problems("-- contract:\nDROP TABLE t;").length, 1);
});

test("only migration files are read", () => {
  const read = () => "DROP TABLE t;";
  assert.deepEqual(check(["src/app.ts"], read), []);
  assert.equal(check(["workers/api/migrations/0014_x.sql"], read).length, 1);
});

test("a new migration is numbered after every existing one", () => {
  const existing = ["workers/api/migrations/0012_a.sql", "workers/api/migrations/0013_b.sql"];
  assert.deepEqual(misnumbered(["workers/api/migrations/0014_c.sql"], existing), []);
  for (const file of ["workers/api/migrations/0013_c.sql", "workers/api/migrations/0002_c.sql"]) {
    assert.match(misnumbered([file], existing)[0], /Rename it to 0014_c\.sql\.$/);
  }
});

test("an applied migration is never edited, renamed or deleted", () => {
  assert.equal(rewritten(["workers/api/migrations/0001_accounts.sql", "src/app.ts"]).length, 1);
});
