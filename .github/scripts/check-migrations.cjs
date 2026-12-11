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
