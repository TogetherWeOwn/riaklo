// Deploy or delete the workers.dev Core API test site used by the purge proof:
// Worker ts-riaklo-purgeproof-api with its own D1 database, synthetic data only.
//   node scripts/purge-proof/test-site.mjs check # fails if the site already exists
//   node scripts/purge-proof/test-site.mjs up    # writes .purge-proof/site.json
//   node scripts/purge-proof/test-site.mjs down  # deletes the Worker and D1
// Needs CLOUDFLARE_ACCOUNT_ID and CLOUDFLARE_API_TOKEN for the staging account.
import { execFileSync } from "node:child_process";
import { generateKeyPairSync, randomBytes } from "node:crypto";
import { mkdirSync, readFileSync, rmSync, writeFileSync } from "node:fs";
import { dirname, join, resolve } from "node:path";

const root = resolve(dirname(new URL(import.meta.url).pathname), "../..");
const apiDir = join(root, "workers/api");
const work = join(root, ".purge-proof");
const worker = "ts-riaklo-purgeproof-api";
const database = "ts-riaklo-purgeproof-db";
const wrangler = join(apiDir, "node_modules/.bin/wrangler");
const token = () => randomBytes(32).toString("base64url");
for (const name of ["CLOUDFLARE_ACCOUNT_ID", "CLOUDFLARE_API_TOKEN"]) {
  if (!process.env[name]) throw new Error(`Set ${name} for the staging account.`);
}
const run = (...args) => execFileSync(wrangler, args, { cwd: apiDir, encoding: "utf8", stdio: ["ignore", "pipe", "inherit"] });

function down() {
  execFileSync("python3", [
    join(root, ".github/scripts/test_site_sweep.py"), "--project", "riaklo", "--workers-and-d1",
    "--only", "ts-riaklo-purgeproof", "--apply", "--delete-site",
  ], { stdio: "inherit" });
  rmSync(join(work, "site.json"), { force: true });
  rmSync(join(work, "site.toml"), { force: true });
}
if (process.argv[2] === "down") {
  down();
  process.exit(0);
}
if (!["check", "up"].includes(process.argv[2])) throw new Error("Usage: test-site.mjs check|up|down");

const account = process.env.CLOUDFLARE_ACCOUNT_ID;
// The names are fixed, so a site that already exists belongs to another run.
// Refuse rather than share or delete it.
const script = await fetch(`https://api.cloudflare.com/client/v4/accounts/${account}/workers/scripts/${worker}/settings`, {
  headers: { authorization: `Bearer ${process.env.CLOUDFLARE_API_TOKEN}` },
});
const existing = JSON.parse(run("d1", "list", "--json")).find((db) => db.name === database);
if (script.status !== 404 || existing) {
  throw new Error(`${worker} or ${database} already exists. Wait for the other run, or delete it with test-site.mjs down.`);
}
if (process.argv[2] === "check") process.exit(0);
const subdomain = await fetch(`https://api.cloudflare.com/client/v4/accounts/${account}/workers/subdomain`, {
  headers: { authorization: `Bearer ${process.env.CLOUDFLARE_API_TOKEN}` },
}).then((response) => response.json()).then((body) => body.result?.subdomain);
if (!subdomain) throw new Error("The staging account has no workers.dev subdomain.");
const issuer = `https://${worker}.${subdomain}.workers.dev`;

mkdirSync(work, { recursive: true, mode: 0o700 });
const databaseId = run("d1", "create", database).match(/[0-9a-f]{8}-(?:[0-9a-f]{4}-){3}[0-9a-f]{12}/)[0];
// This run created the site, so a failed start deletes it here. prove.sh sets
// its own cleanup only after a successful start, so it never deletes another run's site.
process.on("exit", (code) => { if (code !== 0) down(); });
const clients = ["drive", "docs", "sheets"].map((id) => ({
  id: `purgeproof-${id}`, name: `Synthetic ${id}`, redirect_uris: [`https://${id}.purge-proof.test/auth/callback`],
}));
const keys = { publisher: token(), consumers: Object.fromEntries(clients.map(({ id }) => [id, token()])) };
const appName = readFileSync(join(apiDir, "wrangler.toml"), "utf8").match(/^APP_NAME = "([^"]+)"$/m)[1];
const sha = execFileSync("git", ["rev-parse", "HEAD"], { cwd: root, encoding: "utf8" }).trim();
const config = readFileSync(join(apiDir, "wrangler.auth-staging.toml"), "utf8")
  .replace(/^name = .*$/m, `name = "${worker}"`)
  .replace(/^main = .*$/m, `main = ${JSON.stringify(join(apiDir, "build/index.js"))}`)
  .replace(/^\[build\]\ncommand = .*\n/m, "")
  .replace(/^crons = .*$/m, 'crons = ["* * * * *"]')
  .replace(/^APP_NAME = .*$/m, `APP_NAME = ${JSON.stringify(appName)}\nGIT_SHA = "${sha}"\nMULTIPART_RETENTION_ENABLED = "false"`)
  .replace(/^AUTH_ISSUER = .*$/m, `AUTH_ISSUER = "${issuer}"`)
  .replace(/^AUTH_TERMS_URL = .*$/m, `AUTH_TERMS_URL = "${issuer}/legal/terms"`)
  .replace(/^OIDC_CLIENTS = '''\n[\s\S]*?\n'''$/m, `OIDC_CLIENTS = '${JSON.stringify(clients)}'`)
  .replace('["OIDC_SIGNING_KEY"]', '["OIDC_SIGNING_KEY", "ACCOUNT_CLOSURE_KEYS"]')
  .replace(/^database_name = .*$/m, `database_name = "${database}"`)
  .replace(/^database_id = .*$/m, `database_id = "${databaseId}"`)
  .replace(/^migrations_dir = .*$/m, `migrations_dir = ${JSON.stringify(join(apiDir, "migrations"))}`);
const configPath = join(work, "site.toml");
writeFileSync(configPath, config, { mode: 0o600 });
const secrets = join(work, "site-secrets.json");
writeFileSync(secrets, JSON.stringify({
  OIDC_SIGNING_KEY: generateKeyPairSync("ec", { namedCurve: "prime256v1" }).privateKey.export({ format: "jwk" }).d,
  ACCOUNT_CLOSURE_KEYS: JSON.stringify(keys),
}), { mode: 0o600 });
try {
  run("d1", "migrations", "apply", "ACCOUNTS_DB", "--remote", "--config", configPath);
  run("deploy", "--config", configPath, "--secrets-file", secrets);
} finally {
  rmSync(secrets, { force: true });
}
for (let attempt = 0; ; attempt++) {
  const response = await fetch(`${issuer}/.well-known/openid-configuration`).catch(() => null);
  if (response?.ok && (await response.json()).issuer === issuer) break;
  if (attempt > 30) throw new Error("The test site did not come up.");
  await new Promise((done) => setTimeout(done, 5000));
}
writeFileSync(join(work, "site.json"), JSON.stringify({ issuer, worker, database, config: configPath, keys }), { mode: 0o600 });
console.log(`Core test site ready at ${issuer}`);
