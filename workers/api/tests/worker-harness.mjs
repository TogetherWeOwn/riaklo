import assert from "node:assert/strict";
import { execFileSync, spawn } from "node:child_process";
import { createHash, generateKeyPairSync, randomBytes } from "node:crypto";
import { mkdtemp, readFile, rm, writeFile } from "node:fs/promises";
import { createServer } from "node:http";
import { tmpdir } from "node:os";
import { dirname, join, resolve } from "node:path";
import { once } from "node:events";
import axe from "axe-core";
import { request as createRequest } from "playwright";
import { waitForWorker } from "../../../scripts/wait-for-worker.mjs";
import { suiteVars } from "./suite-fixture.mjs";

export const wrangler = "./node_modules/.bin/wrangler";
const config = "wrangler.auth-staging.toml";
export const recipient = "fixture@example.test";
export const webhookSecret = "whsec_fixturesecret0123456789";
export const rumToken = "0123456789abcdef0123456789abcdef";

export async function assertAccessible(page) {
  await page.evaluate(axe.source);
  const { violations } = await page.evaluate(() => window.axe.run({
    runOnly: { type: "tag", values: ["wcag2a", "wcag2aa", "wcag21a", "wcag21aa", "wcag22aa"] },
  }));
  assert.deepEqual(violations.map(({ id, nodes }) => ({ id, targets: nodes.map(({ target }) => target) })), []);
  assert.equal(await page.evaluate(() => document.documentElement.scrollWidth), 320);
}

async function openPort() {
  const server = createServer().listen(0);
  await once(server, "listening");
  const { port } = server.address();
  await new Promise((resolve) => server.close(resolve));
  return port;
}

export async function startWorker(t, clients, fixture) {
  const directory = await mkdtemp(join(tmpdir(), "account-worker-"));
  const port = await openPort();
  const issuer = `https://localhost:${port}`;
  const secretFile = join(directory, "fixture.env");
  const { privateKey } = generateKeyPairSync("ec", { namedCurve: "prime256v1" });
  const secrets = [`OIDC_SIGNING_KEY=${privateKey.export({ format: "jwk" }).d}`];
  if (fixture) secrets.push(`ACCOUNT_CLOSURE_KEYS=${JSON.stringify(fixture.keys)}`);
  if (fixture?.seedSuite) {
    secrets.push("STRIPE_TEST_SECRET_KEY=sk_test_fixture", `STRIPE_WEBHOOK_SECRET=${webhookSecret}`);
  }
  await writeFile(secretFile, secrets.join("\n") + "\n", { mode: 0o600 });
  const env = {
    ...process.env,
    WRANGLER_SEND_METRICS: "false",
    CLOUDFLARE_LOAD_DEV_VARS_FROM_DOT_ENV: "true",
  };
  t.after(() => rm(directory, { recursive: true, force: true }));
  let workerConfig = config;
  let shellConfig;
  if (fixture) {
    workerConfig = join(directory, "wrangler.toml");
    const shellSource = resolve("../../wrangler.toml");
    shellConfig = join(directory, "web-shell.toml");
    const source = await readFile(config, "utf8");
    const shell = await readFile(shellSource, "utf8");
    const shellName = shell.match(/^name = "([^"]+)"$/m)[1];
    // Wrangler uses the upstream scheme of whichever Worker finishes bundling
    // last. Both fixtures must preserve the issuer's HTTPS origin.
    await writeFile(shellConfig, shell.replace(/^(main|directory) = "([^"]+)"$/gm,
      (_, field, path) => `${field} = ${JSON.stringify(resolve(dirname(shellSource), path))}`)
      + '\n[dev]\nupstream_protocol = "https"\n');
    await writeFile(workerConfig, source
      .replace(/^main = .*$/m, `main = ${JSON.stringify(resolve("build/index.js"))}`)
      .replace(/^command = .*$/m, `$&\ncwd = ${JSON.stringify(resolve("."))}`)
      .replace(/^migrations_dir = .*$/m, `migrations_dir = ${JSON.stringify(resolve("migrations"))}`)
      .replace('["OIDC_SIGNING_KEY"]', JSON.stringify([
        "OIDC_SIGNING_KEY", "ACCOUNT_CLOSURE_KEYS",
        ...(fixture.seedSuite ? ["STRIPE_TEST_SECRET_KEY", "STRIPE_WEBHOOK_SECRET"] : []),
      ])) + `
[[services]]
binding = "ACCOUNT_SHELL"
service = "${shellName}"
entrypoint = "SessionPage"
`);
  }
  execFileSync(wrangler, [
    "d1", "migrations", "apply", "ACCOUNTS_DB", "--local", "--config", workerConfig,
    "--persist-to", directory,
  ], { env });
  if (fixture) {
    fixture.expireClosure = () => {
      const sessionHash = createHash("sha256").update(randomBytes(32)).digest("base64url");
      const { sub, undatedSub, windowedSub, clients: [, { id: otherClient }] } = fixture;
      const sql = `UPDATE account_closure_windows SET delete_after = unixepoch() - 1,
          account_closed_at = account_closed_at - delete_after + unixepoch() - 1 WHERE sub = '${sub}';
        INSERT INTO accounts VALUES ('${undatedSub}', 'undated@example.test', 1), ('${windowedSub}', 'windowed@example.test', 1);
        INSERT INTO account_closure_windows (id, sub, delete_after) VALUES ('${undatedSub}', '${undatedSub}', unixepoch() - 2);
        INSERT INTO account_closure_window_deliveries (closure_id, client_id) VALUES ('${undatedSub}', '${otherClient}');
        INSERT INTO auth_sessions VALUES ('${sessionHash}', '${fixture.sub}', unixepoch(), unixepoch() + 3600);
        SELECT COUNT(*) AS issued FROM auth_sessions WHERE token_hash = '${sessionHash}';`;
      const result = JSON.parse(execFileSync(wrangler, [
        "d1", "execute", "ACCOUNTS_DB", "--local", "--config", workerConfig,
        "--persist-to", directory, "--command", sql, "--json",
      ], { env, encoding: "utf8" }));
      assert.equal(result.at(-1).results[0].issued, 0, "Expired closure should prevent a new session");
    };
    const seed = join(directory, "fixture.sql");
    await writeFile(seed, fixture.sql + (fixture.seedSuite?.(issuer) ?? ""), { mode: 0o600 });
    execFileSync(wrangler, [
      "d1", "execute", "ACCOUNTS_DB", "--local", "--config", workerConfig,
      "--persist-to", directory, "--file", seed,
    ], { env });
    fixture.execute = (sql) => execFileSync(wrangler, [
      "d1", "execute", "ACCOUNTS_DB", "--local", "--config", workerConfig,
      "--persist-to", directory, "--command", sql,
    ], { env, stdio: "pipe" });
    fixture.holdPurges = (count) => fixture.execute(`
      WITH RECURSIVE held(n) AS (SELECT 1 UNION ALL SELECT n + 1 FROM held WHERE n < ${count})
      INSERT INTO account_closures (id, sub, closed_at) SELECT 'held-' || n, 'held-' || n, n FROM held;
      INSERT INTO account_closure_deliveries (closure_id, client_id)
      SELECT id, '${clients[1].id}' FROM account_closures WHERE id LIKE 'held-%'`);
    fixture.dropHeldPurges = () => fixture.execute("DELETE FROM account_closures WHERE id LIKE 'held-%'");
  }
  const processGroup = spawn(wrangler, [
    "dev", "--local", "--config", workerConfig,
    ...(shellConfig ? ["--config", shellConfig] : []),
    "--local-protocol", "https", "--upstream-protocol", "https",
    "--ip", "127.0.0.1", "--port", String(port), "--persist-to", directory,
    "--var", `AUTH_ISSUER:${issuer}`, "--var", `OIDC_CLIENTS:${JSON.stringify(clients)}`,
    "--var", `CF_RUM_TOKEN:${rumToken}`,
    ...(fixture ? ["--var", "ACCOUNT_CLOSURE_REQUESTS_ENABLED:true", "--test-scheduled"] : []),
    ...(fixture?.seedSuite ? Object.entries(suiteVars).flatMap(([key, value]) => ["--var", `${key}:${value}`]) : []),
    "--env-file", secretFile, "--show-interactive-dev-session=false",
  ], { env, detached: true, stdio: ["ignore", "pipe", "pipe"] });
  let output = "";
  let startError;
  processGroup.on("error", (error) => { startError = error; });
  processGroup.stdout.on("data", (chunk) => { output = (output + chunk).slice(-6000); });
  processGroup.stderr.on("data", (chunk) => { output = (output + chunk).slice(-6000); });
  t.after(async () => {
    if (processGroup.pid && processGroup.exitCode === null && processGroup.signalCode === null) {
      const completed = once(processGroup, "exit");
      process.kill(-processGroup.pid, "SIGTERM");
      await completed;
    }
  });
  const url = `${issuer}/.well-known/openid-configuration`;
  const readiness = await createRequest.newContext({ ignoreHTTPSErrors: true });
  try {
    await waitForWorker({
      url,
      timeout: 180_000,
      running: () => !startError && processGroup.exitCode === null && processGroup.signalCode === null,
      async probe(timeout) {
        const response = await readiness.get(url, { timeout, maxRedirects: 0 });
        if (!response.ok()) return `discovery returned HTTP ${response.status()}`;
        return (await response.json()).issuer === issuer ? null : "discovery reported a different issuer";
      },
    });
    return {
      issuer,
      readRows: (sql) => JSON.parse(execFileSync(wrangler, [
        "d1", "execute", "ACCOUNTS_DB", "--local", "--config", workerConfig,
        "--persist-to", directory, "--command", sql, "--json",
      ], { env, encoding: "utf8" }))[0].results,
    };
  } catch (error) {
    assert.fail(`${startError ?? error}\n${output}`);
  } finally {
    await readiness.dispose();
  }
}
