// Production deploys on every merge, so a new D1 migration must leave the previous release
// working: add first (expand), remove only after a release stopped using it (contract).
// Flags what a rollback would break: dropping or renaming a table or column, and a new
// NOT NULL column without a DEFAULT. A migration that contracts on purpose says so with
// `-- contract: <the release that stopped using it>`.
const { execFileSync } = require("node:child_process");
const { readFileSync } = require("node:fs");

const MIGRATIONS = /^workers\/api\/migrations\/[^/]+\.sql$/;
const CONTRACT = /^[ \t]*--[ \t]*contract:[ \t]*\S/im;

function problems(sql) {
  if (CONTRACT.test(sql)) return [];
  const found = [];
  const code = sql.replace(/--.*$/gm, "").replace(/\/\*[\s\S]*?\*\//g, "");
  for (const statement of code.split(";")) {
    const text = statement.replace(/\s+/g, " ").trim();
    if (/\bDROP (TABLE|COLUMN)\b/i.test(text) || /\bALTER TABLE .* DROP\b/i.test(text)) {
      found.push(`drops a table or column: ${text}`);
    } else if (/\bRENAME\b/i.test(text)) {
      found.push(`renames a table or column: ${text}`);
    } else if (/\bADD (COLUMN )?.*\bNOT NULL\b/i.test(text) && !/\bDEFAULT\b/i.test(text)) {
      found.push(`adds a NOT NULL column without a DEFAULT: ${text}`);
    }
  }
  return found;
}

function check(files, read) {
  return files.filter((file) => MIGRATIONS.test(file)).flatMap((file) => problems(read(file)).map((p) => `${file} ${p}`));
}

function main() {
  // The checkout is the PR's merge commit, or main's squash commit: its first parent is the base.
  const added = execFileSync("git", ["diff", "--name-only", "--diff-filter=A", "HEAD^1", "HEAD"], { encoding: "utf8" })
    .split("\n")
    .filter(Boolean);
  const found = check(added, (file) => readFileSync(file, "utf8"));
  for (const line of found) console.error(`::error::${line}`);
  if (found.length > 0) {
    console.error(
      "A migration must stay safe for the release that is still running. Add the new column or table now and drop or rename the old one in a later release, with `-- contract: <release that stopped using it>`.",
    );
    process.exit(1);
  }
  console.log(`${added.filter((file) => MIGRATIONS.test(file)).length} new migration(s) are rollback-safe.`);
}

if (require.main === module) main();
module.exports = { check, problems };
