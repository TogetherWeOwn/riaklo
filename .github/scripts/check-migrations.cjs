const { execFileSync } = require("node:child_process");
const { readFileSync } = require("node:fs");

const MIGRATIONS = /^workers\/api\/migrations\/[^/]+\.sql$/;
const CONTRACT = /^[ \t]*--[ \t]*contract:[ \t]*\S/im;
const isMigration = (file) => MIGRATIONS.test(file);
const number = (file) => Number(/\/(\d+)_[^/]+\.sql$/.exec(file)?.[1]);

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
  return files.filter(isMigration).flatMap((file) => problems(read(file)).map((p) => `${file} ${p}`));
}

// Wrangler applies unapplied files in name order, so a file numbered at or below the last one
// runs in a different order on production (merge order) than on a fresh database.
function misnumbered(added, existing) {
  const last = Math.max(0, ...existing.filter(isMigration).map(number));
  return added
    .filter((file) => isMigration(file) && !(number(file) > last))
    .map((file) => {
      const name = `${String(last + 1).padStart(4, "0")}_${file.split("/").pop().replace(/^\d+_/, "")}`;
      return `${file} is not numbered after ${last}, the last existing migration. Rename it to ${name}.`;
    });
}

function rewritten(changed) {
  return changed
    .filter(isMigration)
    .map((file) => `${file} changes a migration that production already applied. Put the change in a new migration file.`);
}

function main() {
  const git = (...args) => execFileSync("git", args, { encoding: "utf8" }).split("\n").filter(Boolean);
  const added = git("diff", "--name-only", "--diff-filter=A", "HEAD^1", "HEAD").filter(isMigration);
  const changed = git("diff", "--name-status", "--diff-filter=MDR", "HEAD^1", "HEAD").map((line) => line.split("\t")[1]);
  const existing = git("ls-tree", "--name-only", "HEAD^1", "workers/api/migrations/");
  const unsafe = check(added, (file) => readFileSync(file, "utf8"));
  const errors = [...rewritten(changed), ...misnumbered(added, existing), ...unsafe];
  for (const line of errors) console.error(`::error::${line}`);
  if (unsafe.length > 0) {
    console.error(
      "A migration must stay safe for the release that is still running. Add the new column or table now and drop or rename the old one in a later release, with `-- contract: <release that stopped using it>`.",
    );
  }
  if (errors.length > 0) process.exit(1);
  console.log(`${added.length} new migration(s) are rollback-safe.`);
}

if (require.main === module) main();
module.exports = { check, misnumbered, problems, rewritten };
