import assert from "node:assert/strict";
import { execFileSync, spawn } from "node:child_process";
import { createHash, generateKeyPairSync, randomBytes } from "node:crypto";
import { mkdtemp, readFile, rm, writeFile } from "node:fs/promises";
import { createServer } from "node:http";
import { tmpdir } from "node:os";
import { dirname, join, resolve } from "node:path";
import { once } from "node:events";
import { test } from "node:test";
import axe from "axe-core";
import { chromium, request as createRequest } from "playwright";
import { waitForWorker } from "../../../scripts/wait-for-worker.mjs";
import { assertPageSecurity, assertSessions, sessionFixture, sessionPageChecks } from "./session-fixture.mjs";
import { assertSuite, suiteFixture, suiteVars } from "./suite-fixture.mjs";

const wrangler = "./node_modules/.bin/wrangler";
const config = "wrangler.auth-staging.toml";
const recipient = "fixture@example.test";
const rumToken = "0123456789abcdef0123456789abcdef";

async function assertAccessible(page) {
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

async function startWorker(t, clients, fixture) {
  const directory = await mkdtemp(join(tmpdir(), "account-worker-"));
  const port = await openPort();
  const issuer = `https://localhost:${port}`;
  const secretFile = join(directory, "fixture.env");
  const { privateKey } = generateKeyPairSync("ec", { namedCurve: "prime256v1" });
  const secrets = [`OIDC_SIGNING_KEY=${privateKey.export({ format: "jwk" }).d}`];
  if (fixture) secrets.push(`ACCOUNT_CLOSURE_KEYS=${JSON.stringify(fixture.keys)}`);
  if (fixture?.seedSuite) secrets.push("STRIPE_TEST_SECRET_KEY=sk_test_fixture");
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
        ...(fixture.seedSuite ? ["STRIPE_TEST_SECRET_KEY"] : []),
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
      const sql = `UPDATE account_closure_windows SET delete_after = unixepoch() - 1 WHERE sub = '${fixture.sub}';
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

test("magic link and passkey issue the same OIDC subject, with one-time grants and logout", { timeout: 240_000 }, async (t) => {
  const relyingParty = createServer((_request, response) => response.end("Synthetic client")).listen(0);
  await once(relyingParty, "listening");
  t.after(() => new Promise((resolve) => relyingParty.close(resolve)));
  const clientOrigin = `http://localhost:${relyingParty.address().port}`;
  const redirect = `${clientOrigin}/callback`;
  const signout = `${clientOrigin}/signed-out`;
  const { issuer, readRows } = await startWorker(t, [{
    id: "staging-client", name: "Staging client",
    redirect_uris: [redirect], post_logout_redirect_uris: [signout],
  }]);
  const browser = await chromium.launch();
  t.after(() => browser.close());
  const context = await browser.newContext({
    ignoreHTTPSErrors: true, viewport: { width: 320, height: 800 }, reducedMotion: "reduce",
  });
  const page = await context.newPage();
  const request = context.request;
  await page.route("https://static.cloudflareinsights.com/**", (route) => route.abort());
  const cdp = await context.newCDPSession(page);
  await cdp.send("WebAuthn.enable");
  await cdp.send("WebAuthn.addVirtualAuthenticator", {
    options: {
      protocol: "ctap2",
      transport: "internal",
      hasResidentKey: true,
      hasUserVerification: true,
      isUserVerified: true,
      automaticPresenceSimulation: true,
    },
  });
  const metadata = await request.get(`${issuer}/.well-known/openid-configuration`);
  assert.equal(metadata.status(), 200, await metadata.text());
  const discovery = await metadata.json();
  for (const [path, status] of [["/signin", 200], ["/signin/confirm", 200], ["/logout", 200], ["/missing", 404]]) {
    const response = await request.get(issuer + path, { maxRedirects: 0 });
    assert.equal(response.status(), status, path);
    assert.match(response.headers()["content-type"], /^text\/html\b/);
    const body = await response.text();
    assert.equal(body.split("static.cloudflareinsights.com/beacon.min.js").length, 2);
    assert.ok(body.includes(`"token":"${rumToken}"`), path);
    if (status >= 400) {
      const requestId = response.headers()["x-request-id"];
      assert.match(requestId, /^[0-9a-f]{32}$/);
      assert.ok(body.includes(`Request ID ${requestId}`), path);
    }
  }
  assert.equal(discovery.issuer, issuer);
  const { keys: [jwk] } = await (await request.get(discovery.jwks_uri)).json();
  const verifyKey = await crypto.subtle.importKey("jwk", jwk, { name: "ECDSA", namedCurve: "P-256" }, false, ["verify"]);
  const verifier = randomBytes(32).toString("base64url");
  const challenge = createHash("sha256").update(verifier).digest("base64url");
  const authorize = new URL(discovery.authorization_endpoint);
  authorize.search = new URLSearchParams({
    client_id: "staging-client", redirect_uri: redirect, response_type: "code",
    scope: "openid", state: "client-state", nonce: "client-nonce",
    code_challenge_method: "S256", code_challenge: challenge,
  });

  const badRedirect = new URL(authorize);
  badRedirect.searchParams.set("redirect_uri", "https://unregistered.example.test/callback");
  const rejected = await request.get(badRedirect.href, { maxRedirects: 0 });
  assert.equal(rejected.status(), 400);
  const rejectedId = rejected.headers()["x-request-id"];
  assert.match(rejectedId, /^[0-9a-f]{32}$/);
  assert.ok((await rejected.text()).includes(`Request ID ${rejectedId}`));
  assert.equal(rejected.headers().location, undefined);

  await assertPageSecurity(await page.goto(authorize.href));
  assert.equal(new URL(page.url()).pathname, "/signin");
  assert.equal(await page.locator("[data-cf-beacon]").count(), 1);
  await assertAccessible(page);
  // Sign-up is closed: an uninvited address is refused with a request ID and
  // leaves no account, link or email behind.
  const uninvited = await page.request.post(`${issuer}/signin/email`, {
    headers: { Origin: issuer }, form: { email: "stranger@example.test" },
  });
  assert.equal(uninvited.status(), 403);
  const refusalId = uninvited.headers()["x-request-id"];
  assert.match(refusalId, /^[0-9a-f]{32}$/);
  const refusal = await uninvited.text();
  assert.ok(refusal.includes("invite-only") && refusal.includes(`Request ID ${refusalId}`));
  assert.deepEqual(readRows("SELECT count(*) AS n FROM accounts"), [{ n: 0 }]);
  assert.deepEqual(readRows("SELECT count(*) AS n FROM magic_links"), [{ n: 0 }]);
  const stranger = await request.get(`${issuer}/cdn-cgi/local/explorer/api/local/email/sending`);
  assert.deepEqual((await stranger.json()).result ?? [], []);
  await page.getByLabel("Email address").fill(recipient);
  const [delivery] = await Promise.all([
    page.waitForResponse((response) => response.url() === `${issuer}/signin/email`),
    page.getByRole("button", { name: "Email me a sign-in link" }).click(),
  ]);
  assert.equal(delivery.status(), 200, await delivery.text());
  await page.getByRole("heading", { name: "Check your inbox" }).waitFor();

  const mailboxUrl = `${issuer}/cdn-cgi/local/explorer/api/local/email/sending`;
  const mailbox = await request.get(mailboxUrl);
  assert.equal(mailbox.status(), 200);
  const { result: [mail] } = await mailbox.json();
  assert.ok(mail, "the Email Service binding delivered the synthetic email");
  const mailDetail = await (await request.get(`${mailboxUrl}?email_id=${encodeURIComponent(mail.messageId)}`)).json();
  const link = mailDetail.result?.text?.match(/https:\/\/localhost:\d+\/signin\/confirm#[\w-]{43}/)?.[0];
  assert.ok(link, "the email contains a magic link");
  const linkToken = new URL(link).hash.slice(1);
  await page.goto(link);
  const consent = page.getByRole("checkbox", { name: "I agree to the Terms of Service." });
  const version = await consent.getAttribute("value");
  assert.match(version, /^[a-f0-9]{64}$/);
  const termsLink = await page.getByRole("link", { name: /Terms of Service/ }).getAttribute("href");
  assert.equal(new URL(termsLink).searchParams.get("version"), version);
  await assertAccessible(page);
  for (const fields of [{}, { terms_version: "old-version" }]) {
    const refused = await request.post(`${issuer}/signin/confirm`, {
      headers: { Origin: issuer }, form: { token: linkToken, ...fields },
    });
    assert.equal(refused.status(), 400);
    assert.equal((await refused.json()).error, "terms_acceptance_required");
    assert.ok(refused.headers()["x-request-id"]);
  }
  const acceptances = () => readRows("SELECT terms_version, accepted_at FROM account_terms_acceptances");
  assert.deepEqual(acceptances(), []);
  const wrongOrigin = await request.post(`${issuer}/signin/confirm`, {
    headers: { Origin: "https://unregistered.example.test" }, form: { token: linkToken },
  });
  assert.equal(wrongOrigin.status(), 403);
  const otherBrowser = await browser.newContext({ ignoreHTTPSErrors: true });
  const unbound = await otherBrowser.request.post(`${issuer}/signin/confirm`, {
    headers: { Origin: issuer }, form: { token: linkToken, terms_version: version },
  });
  assert.equal(unbound.status(), 400);
  await otherBrowser.close();

  await consent.check();
  const before = Math.floor(Date.now() / 1000);
  await page.getByRole("button", { name: "Confirm sign-in" }).click();
  await page.getByRole("heading", { name: "Your account" }).waitFor();
  await assertAccessible(page);
  const records = acceptances();
  assert.equal(records.length, 1);
  assert.equal(records[0].terms_version, version);
  assert.ok(records[0].accepted_at >= before && records[0].accepted_at <= Math.floor(Date.now() / 1000));
  const replay = await request.post(`${issuer}/signin/confirm`, {
    headers: { Origin: issuer }, form: { token: linkToken, terms_version: version },
  });
  assert.equal(replay.status(), 400);
  assert.deepEqual(acceptances(), records);

  await page.getByRole("button", { name: "Add a passkey" }).click();
  await page.getByText("Passkey added.").waitFor();
  await page.getByRole("button", { name: "Continue to Staging client" }).click();
  await page.waitForURL(`${redirect}?*`);

  const exchange = (code, codeVerifier = verifier) => request.post(discovery.token_endpoint, {
    form: {
      client_id: "staging-client", grant_type: "authorization_code", redirect_uri: redirect,
      code, code_verifier: codeVerifier,
    },
  });

  function codeFromCallback() {
    const params = new URL(page.url()).searchParams;
    assert.equal(params.get("state"), "client-state");
    assert.equal(params.get("iss"), issuer);
    assert.ok(params.get("code"));
    return params.get("code");
  }

  async function checkToken(response) {
    assert.equal(response.status(), 200);
    const token = await response.json();
    const [header, claims, signature] = token.id_token.split(".");
    const decode = (segment) => JSON.parse(Buffer.from(segment, "base64url"));
    assert.equal(decode(header).kid, jwk.kid);
    assert.equal(decode(header).alg, "ES256");
    assert.ok(await crypto.subtle.verify(
      { name: "ECDSA", hash: "SHA-256" }, verifyKey,
      Buffer.from(signature, "base64url"), Buffer.from(`${header}.${claims}`),
    ));
    const identity = decode(claims);
    assert.equal(identity.iss, issuer);
    assert.equal(identity.aud, "staging-client");
    assert.equal(identity.nonce, "client-nonce");
    assert.ok(identity.exp > identity.iat);
    assert.ok(identity.sub);
    assert.equal(identity.email, undefined);
    const userinfo = await request.get(discovery.userinfo_endpoint, {
      headers: { Authorization: `Bearer ${token.access_token}` },
    });
    assert.deepEqual(await userinfo.json(), { sub: identity.sub });
    return { token, identity };
  }

  const code = codeFromCallback();
  assert.equal((await exchange(code, randomBytes(32).toString("base64url"))).status(), 400);
  const race = await Promise.all([exchange(code), exchange(code)]);
  assert.deepEqual(race.map((response) => response.status()).sort(), [200, 400]);
  const first = await checkToken(race.find((response) => response.status() === 200));
  const logout = new URL(discovery.end_session_endpoint);
  logout.search = new URLSearchParams({
    post_logout_redirect_uri: signout, id_token_hint: first.token.id_token, state: "signed-out",
  });
  await page.goto(logout.href);
  await page.getByRole("button", { name: "Sign out" }).click();
  await page.waitForURL(`${signout}?state=signed-out`);
  assert.equal((await request.get(discovery.userinfo_endpoint, {
    headers: { Authorization: `Bearer ${first.token.access_token}` },
  })).status(), 401);

  const silent = new URL(authorize);
  silent.searchParams.set("prompt", "none");
  const loggedOut = await request.get(silent.href, { maxRedirects: 0 });
  assert.equal(new URL(loggedOut.headers().location).searchParams.get("error"), "login_required");

  await page.goto(authorize.href);
  await page.getByRole("button", { name: "Sign in with a passkey" }).click();
  await page.getByRole("heading", { name: "Your account" }).waitFor();
  await page.getByRole("button", { name: "Continue to Staging client" }).click();
  await page.waitForURL(`${redirect}?*`);
  const second = await checkToken(await exchange(codeFromCallback()));
  assert.equal(second.identity.sub, first.identity.sub);
  const sessionList = await request.get(`${issuer}/api/sessions`);
  assert.equal(sessionList.status(), 200);
  const { sessions: [current] } = await sessionList.json();
  assert.match(current.device, /^Chrome/);
  assert.equal(current.current, true);
});

test("manage sessions, rotate or revoke app grants, and deliver closure events", { timeout: 240_000 }, async (t) => {
  const fixture = sessionFixture();
  const { issuer, readRows } = await startWorker(t, fixture.clients, fixture);
  const request = await createRequest.newContext({ ignoreHTTPSErrors: true });
  const browser = await chromium.launch();
  t.after(() => request.dispose());
  t.after(() => browser.close());
  await assertSessions(request, issuer, fixture, sessionPageChecks(browser, issuer, true));
  assert.deepEqual(readRows("SELECT sub FROM account_tombstones"), [{ sub: fixture.sub }]);
  assert.deepEqual(readRows("SELECT sub FROM accounts ORDER BY sub"), [{ sub: fixture.otherSub }]);
  assert.deepEqual(readRows(`SELECT sub FROM account_closures WHERE sub = '${fixture.sub}'`), []);
});

test("the suite shell isolates and confirms member caps while preserving exports", { timeout: 240_000 }, async (t) => {
  const fixture = suiteFixture();
  const { issuer } = await startWorker(t, fixture.clients, fixture);
  const request = await createRequest.newContext({ ignoreHTTPSErrors: true });
  t.after(() => request.dispose());
  await assertSuite(request, issuer, fixture, fixture.execute, rumToken);
});
