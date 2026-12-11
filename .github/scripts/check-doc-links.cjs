const { execFileSync } = require("node:child_process");
const { readFileSync, existsSync } = require("node:fs");
const path = require("node:path");

const files = execFileSync("git", ["ls-files", "*.md"], { encoding: "utf8" }).split("\n").filter(Boolean);
const lineCitation = /[\w./-]+\.(rs|py|cjs|mjs|js|ts|toml|yml|yaml|sh|sql|json|svelte|md):\d+/;
const slug = (heading) => heading.trim().toLowerCase().replace(/[^\w\- ]/g, "").replace(/ /g, "-");

function anchors(file) {
  const text = readFileSync(file, "utf8");
  const found = new Set([...text.matchAll(/<a id="([^"]+)"/g)].map((m) => m[1]));
  const seen = new Map();
  for (const [, heading] of text.matchAll(/^#{1,6}\s+(.*)$/gm)) {
    const base = slug(heading);
    const n = seen.get(base) ?? 0;
    found.add(n === 0 ? base : `${base}-${n}`);
    seen.set(base, n + 1);
  }
  return found;
}

const problems = [];
for (const file of files) {
  readFileSync(file, "utf8").split("\n").forEach((line, i) => {
    const where = `${file}:${i + 1}`;
    const cited = line.match(lineCitation);
    if (cited) problems.push(`${where}: ${cited[0]} cites a line number, which drifts as the file changes. Name the file and quote the code instead.`);
    for (const [, target] of line.matchAll(/\]\(([^)\s]+)\)/g)) {
      if (/^([a-z]+:|\/|\{)/i.test(target)) continue;
      const [link, anchor] = target.split("#");
      const resolved = link ? path.normalize(path.join(path.dirname(file), link)) : file;
      if (link && !existsSync(resolved)) problems.push(`${where}: ${target} does not exist.`);
      else if (anchor && resolved.endsWith(".md") && !anchors(resolved).has(anchor))
        problems.push(`${where}: ${target} has no #${anchor} heading or <a id>.`);
    }
  });
}
for (const problem of problems) console.error(`::error::${problem}`);
if (problems.length > 0) process.exit(1);
