import assert from "node:assert/strict";
import { execFileSync } from "node:child_process";
import { createHash, generateKeyPairSync, randomBytes } from "node:crypto";
import { readFile, readdir } from "node:fs/promises";
import { resolve } from "node:path";
import { DatabaseSync } from "node:sqlite";
import { test } from "node:test";
import { setTimeout as delay } from "node:timers/promises";
import { createTestHarness, unstable_splitSqlQuery } from "wrangler";

const token = () => randomBytes(32).toString("base64url");
const digest = (value) => createHash("sha256").update(value).digest("base64url");
const initialEmail = "fixture@example.test";
const nextEmail = "changed@example.test";
const localIssuer = "https://ts-suite-mailproof-api.local.workers.dev";
const localClient = "https://mail.example.test";
const registry = (client) => JSON.stringify([
  { id: "mail", name: "Mail", redirect_uris: [`${client}/callback`] },
  { id: "legacy", name: "Legacy", redirect_uris: [`${client}/callback`] },
]);

async function local(t, enabled = true, paidBilling = true) {
  const { privateKey } = generateKeyPairSync("ec", { namedCurve: "prime256v1" });
  const testKey = token();
  const updaterKey = token();
  const settings = { compatibility_date: "2026-11-01", workers_dev: false, routes: [] };
  const harness = createTestHarness({ workers: [
    { config: {
      ...settings, name: "account", main: resolve("build/index.js"),
      compatibility_flags: ["enable_ctx_exports"],
      vars: {
        APP_NAME: "Account", AUTH_ENABLED: "true", AUTH_ISSUER: localIssuer,
        AUTH_TERMS_URL: "https://localhost/legal/terms",
        AUTH_EMAIL_FROM: "signin@example.test", AUTH_STAGING_RECIPIENT: initialEmail,
        CF_RUM_TOKEN: "0".repeat(32), OIDC_CLIENTS: registry(localClient),
        OIDC_SIGNING_KEY: privateKey.export({ format: "jwk" }).d,
        MAIL_OIDC_ENABLED: String(enabled), ACCOUNT_EMAIL_UPDATER_KEY: updaterKey,
        BILLING_TEST_ENABLED: "true", STRIPE_TEST_SECRET_KEY: `sk_test_${randomBytes(24).toString("hex")}`,
        ...(paidBilling ? { PAID_BILLING_ENABLED: "true" }
          : { BILLING_METERING_TEST_ENABLED: "true", SUITE_NAV_ENABLED: "true" }),
      },
      d1_databases: [{ binding: "ACCOUNTS_DB", database_name: "account", database_id: crypto.randomUUID() }],
      services: [{ binding: "MAIL_LOGOUT", service: "mail-fixture" }],
      ratelimits: [{ name: "AUTH_RATE", namespace_id: "1001", simple: { limit: 60, period: 60 } }],
    } },
    { config: {
      ...settings, name: "mail-fixture", main: resolve("tests/mail-client.mjs"),
      vars: { ISSUER: localIssuer, TEST_KEY: testKey },
      services: [{ binding: "ACCOUNT", service: "account" }],
      durable_objects: { bindings: [{ name: "SESSIONS", class_name: "MailSessionFixture" }] },
      migrations: [{ tag: "v1", new_sqlite_classes: ["MailSessionFixture"] }],
    } },
  ] });
  t.after(() => harness.close());
  await harness.listen();
  const account = harness.getWorker("account");
  const client = harness.getWorker("mail-fixture");
  const { ACCOUNTS_DB } = await account.getEnv();
  const sql = (statement) => ACCOUNTS_DB.batch(unstable_splitSqlQuery(statement).map((part) => ACCOUNTS_DB.prepare(part)));
  for (const migration of (await readdir("migrations")).filter((name) => name.endsWith(".sql")).sort()) {
    await sql(await readFile(`migrations/${migration}`, "utf8"));
  }
  return {
    issuer: localIssuer, client: localClient, testKey, updaterKey, sql,
    issuerFetch: account.fetch, clientFetch: client.fetch,
    logs: () => harness.getLogs(), clearLogs: () => harness.clearLogs(),
    retry: () => account.scheduled({ cron: "* * * * *", scheduledTime: new Date() }),
  };
}

test("paid routes stay closed when the paid billing binding is absent", {
  timeout: 90_000, skip: Boolean(process.env.MAIL_TEST_ISSUER),
}, async (t) => {
  const { issuer, issuerFetch } = await local(t, true, false);
  for (const [method, path] of [
    ["POST", "/billing/checkout"],
    ["POST", "/billing/webhook"],
    ["GET", "/billing/v1/offers"],
    ["GET", "/billing/v1/suite"],
    ["GET", "/billing/v1/storage"],
    ["POST", "/billing/v1/storage/quote"],
    ["POST", "/billing/v1/storage/activate"],
    ["POST", "/billing/v1/storage/snapshots"],
  ]) {
    const response = await issuerFetch(issuer + path, { method });
    assert.equal(response.status, 404, path);
    const requestId = response.headers.get("x-request-id");
    assert.match(requestId, /^[a-f0-9]{32}$/);
    assert.deepEqual(await response.json(), { error: "not_found", request_id: requestId });
  }
});

function hosted() {
  const { MAIL_TEST_ISSUER: issuer, MAIL_TEST_CLIENT: client, MAIL_TEST_KEY: testKey,
    MAIL_TEST_CONFIG: config, MAIL_TEST_SHA: sha, MAIL_TEST_UPDATER_KEY: updaterKey } = process.env;
  assert.match(issuer, /^https:\/\/ts-[a-z0-9]+-[a-z0-9]+-api\.[a-z0-9-]+\.workers\.dev$/);
  assert.equal(client, issuer.replace(/-api\./, "-mail."));
  assert.ok(testKey && updaterKey && config);
  assert.match(sha, /^[0-9a-f]{40}$/);
  return {
    issuer, client, testKey, updaterKey, sha, issuerFetch: fetch, clientFetch: fetch,
    sql: (statement) => JSON.parse(execFileSync("./node_modules/.bin/wrangler", [
      "d1", "execute", "ACCOUNTS_DB", "--remote", "--config", config, "--command", statement, "--json",
    ], { encoding: "utf8", stdio: ["ignore", "pipe", "inherit"] })),
  };
}

const cookie = (key, value) => ({ Cookie: `__Host-${key}=${value}` });
const setCookie = (response, key) => response.headers.getSetCookie().find((value) =>
  value.startsWith(`__Host-${key}=`)).split(";", 1)[0].split("=")[1];
const claimsOf = (jwt) => JSON.parse(Buffer.from(jwt.split(".")[1], "base64url"));

async function waitForReceipt(read, message, timeout = 10_000, interval = timeout > 10_000 ? 1000 : 100) {
  const until = Date.now() + timeout;
  do {
    const receipt = await read();
    if (receipt) return receipt;
    await delay(interval);
  } while (Date.now() < until);
  assert.fail(message);
}

test("K7-shaped client signs in, observes a verified email update and is invalidated on revoke", { timeout: 360_000 }, async (t) => {
  const env = process.env.MAIL_TEST_ISSUER ? hosted() : await local(t);
  const { issuer, client, sql, testKey } = env;
  const core = (path, init) => env.issuerFetch(issuer + path, { redirect: "manual", ...init });
  const rp = (path, init) => env.clientFetch(client + path, {
    ...init, headers: { Authorization: `Bearer ${testKey}`, ...init?.headers },
  });
  const post = (path, fields, cookies = {}) => core(path, {
    method: "POST", body: new URLSearchParams(fields), headers: { Origin: issuer, ...cookies },
  });
  if (env.sha) assert.equal((await (await core("/health")).json()).sha, env.sha);
  const subject = token();
  const otherSubject = token();
  const admin = token();
  const start = Math.floor(Date.now() / 1000);
  await sql(`INSERT INTO accounts VALUES ('${subject}', '${initialEmail}', ${start}),
    ('${otherSubject}', 'taken@example.test', ${start});
    INSERT INTO auth_sessions VALUES ('${digest(admin)}', '${subject}', ${start}, ${start + 7200});`);

  const discovery = await (await core("/.well-known/openid-configuration")).json();
  assert.equal(discovery.issuer, issuer);
  assert.equal(discovery.backchannel_logout_session_supported, true);
  assert.deepEqual(discovery.scopes_supported, ["openid", "email"]);
  const verifier = token();
  const authorization = (id = "mail", scope = "openid email") => new URLSearchParams({
    client_id: id, scope, redirect_uri: `${client}/callback`, response_type: "code",
    code_challenge_method: "S256", code_challenge: digest(verifier),
    nonce: "mail-proof", state: "mail-state", max_age: "600",
  });
  const begin = await core(`/authorize?${authorization()}`);
  assert.equal(begin.status, 303);
  assert.equal(begin.headers.get("Location"), `${issuer}/signin`);
  const flow = setCookie(begin, "signin");
  const magic = token();
  await sql(`INSERT INTO magic_links VALUES ('${digest(magic)}', '${digest(flow)}', '${initialEmail}', ${start + 600});`);
  const confirm = await core("/signin/confirm");
  assert.equal(confirm.status, 200);
  const version = (await confirm.text()).match(/name="terms_version" value="([a-f0-9]{64})"/)[1];
  const signedIn = await post("/signin/confirm", { token: magic, terms_version: version }, cookie("signin", flow));
  assert.equal(signedIn.status, 200);
  const session = setCookie(signedIn, "session");
  const signInCookie = { Cookie: `__Host-signin=${flow}; __Host-session=${session}` };

  async function exchange(callback, id = "mail") {
    assert.equal(callback.status, 303);
    const url = new URL(callback.headers.get("Location"));
    assert.equal(url.origin + url.pathname, `${client}/callback`);
    assert.equal(url.searchParams.get("iss"), issuer);
    assert.equal(url.searchParams.get("state"), "mail-state");
    const response = await post("/token", {
      grant_type: "authorization_code", client_id: id, redirect_uri: `${client}/callback`,
      code: url.searchParams.get("code"), code_verifier: verifier,
    });
    assert.equal(response.status, 200, await response.clone().text());
    return response.json();
  }

  const first = await exchange(await post("/signin/continue", {}, signInCookie));
  const claims = claimsOf(first.id_token);
  const { sid } = claims;
  assert.match(sid, /^[a-f0-9]{32}$/);
  assert.equal(claims.iss, issuer);
  assert.equal(claims.sub, subject);
  assert.equal(claims.aud, "mail");
  assert.ok(claims.auth_time >= start);
  assert.equal(claims.credential_epoch, 1);
  assert.equal(claims.email, initialEmail);
  assert.equal(claims.email_verified, true);
  assert.equal(claims.email_version, 1);
  assert.equal(first.scope, "openid email");
  assert.equal(first.refresh_token, undefined);
  const auth = { headers: { Authorization: `Bearer ${first.access_token}` } };
  const userinfo = () => core("/userinfo", auth);
  assert.deepEqual(await (await userinfo()).json(), {
    sub: subject, email: initialEmail, email_verified: true, email_version: 1,
  });
  if (!env.sha) assert.equal((await core("/billing/entitlements", auth)).status, 401);
  const open = () => rp("/open", { method: "POST", body: first.id_token });
  const cached = async () => (await rp(`/cached?sid=${sid}`)).json();
  const receipt = async () => (await rp(`/receipt?sid=${sid}`)).json();
  const check = async (sub = subject) => (await rp(`/check?sid=${sid}&sub=${sub}`)).json();
  assert.equal((await open()).status, 204);
  assert.equal((await cached()).auth_time, claims.auth_time);
  assert.equal(await check(token()), null);
  assert.equal((await core(`/checkMailSession?sid=${sid}`)).status, 404);

  const update = async (email, key = env.updaterKey, version = 1) => (await rp("/update", {
    method: "POST", body: JSON.stringify({ key, sub: subject, email, version }),
  })).json();
  assert.equal(await update(nextEmail, testKey), false);
  assert.equal(await update(nextEmail, env.updaterKey, 2 ** 32 + 1), false);
  assert.equal(await update(nextEmail, env.updaterKey, 1.5), false);
  assert.equal(await update("taken@example.test"), false);
  assert.equal(await update(nextEmail), true);
  assert.equal(await update(nextEmail), true, "a retry keeps the original email version");
  assert.equal(await update("stale@example.test"), false);
  assert.equal((await cached()).email, initialEmail);
  const current = await (await rp(`/recheck?sid=${sid}`)).json();
  assert.deepEqual([current.iss, current.sub, current.sid], [issuer, subject, sid]);
  assert.equal(current.credential_epoch, claims.credential_epoch);
  assert.deepEqual([current.email, current.email_version], [nextEmail, 2]);
  assert.deepEqual(await (await userinfo()).json(), {
    sub: subject, email: nextEmail, email_verified: true, email_version: 2,
  });

  const next = await exchange(await core(`/authorize?${authorization()}`, { headers: cookie("session", session) }));
  assert.deepEqual([claimsOf(next.id_token).sub, claimsOf(next.id_token).email], [subject, nextEmail]);
  const legacy = await exchange(await core(`/authorize?${authorization("legacy", "openid")}`, {
    headers: cookie("session", session),
  }), "legacy");
  assert.equal(claimsOf(legacy.id_token).email, undefined);
  assert.deepEqual(await (await core("/userinfo", { headers: { Authorization: `Bearer ${legacy.access_token}` } })).json(), { sub: subject });

  const { csrf_token } = await (await core("/api/sessions", { headers: cookie("session", admin) })).json();
  const revoke = await post("/api/sessions/revoke", { csrf_token, session_id: sid }, cookie("session", admin));
  assert.equal(revoke.status, 204);
  const event = await waitForReceipt(receipt, "Core did not deliver the revoke before any RP recheck");
  assert.equal(await cached(), null, "logout cleared the RP cache without a session recheck");
  assert.equal(await check(), null);
  assert.equal((await userinfo()).status, 401);
  assert.equal((await open()).status, 401);
  assert.deepEqual([event.iss, event.aud, event.sub, event.sid], [issuer, "mail", subject, sid]);
  assert.equal((await core(`/logout?id_token_hint=${first.id_token}`)).status, 200);

  const second = await exchange(await core(`/authorize?${authorization()}`, { headers: cookie("session", admin) }));
  const secondSid = claimsOf(second.id_token).sid;
  assert.notEqual(secondSid, sid);
  assert.equal((await rp("/open", { method: "POST", body: second.id_token })).status, 204);
  assert.equal((await rp(`/pause?sid=${secondSid}&paused=true`)).status, 204);
  assert.equal((await post("/logout", {}, cookie("session", admin))).status, 200);
  const failed = await waitForReceipt(async () => (await rp(`/failed?sid=${secondSid}`)).json(),
    "The paused receiver did not observe the first delivery attempt");
  assert.equal(await (await rp(`/check?sid=${secondSid}&sub=${subject}`)).json(), null);
  assert.ok(await (await rp(`/cached?sid=${secondSid}`)).json(), "unavailable reader kept its cache");
  assert.equal((await rp(`/pause?sid=${secondSid}&paused=false`)).status, 204);
  if (env.retry) {
    await sql(`UPDATE mail_logout_events SET next_attempt_at = 0 WHERE sid = '${secondSid}';`);
    await env.retry();
  }
  const retried = await waitForReceipt(async () => (await rp(`/receipt?sid=${secondSid}`)).json(),
    "The scheduled run did not retry the logout", env.retry ? 10_000 : 150_000);
  assert.equal(await (await rp(`/cached?sid=${secondSid}`)).json(), null);
  assert.equal(retried.sid, secondSid);
  assert.equal(retried.jti, failed, "logout retries preserve the event identity");

  async function checkNaturalExpiry() {
    const expiring = token();
    const hash = digest(expiring);
    const issued = Math.floor(Date.now() / 1000);
    await sql(`INSERT INTO auth_sessions VALUES ('${hash}', '${subject}', ${issued}, ${issued + 7200});`);
    const third = await exchange(await core(`/authorize?${authorization()}`, { headers: cookie("session", expiring) }));
    const thirdSid = claimsOf(third.id_token).sid;
    assert.equal((await rp("/open", { method: "POST", body: third.id_token })).status, 204);
    const recheckExpiry = async () => (await rp(`/recheck?sid=${thirdSid}`)).json();
    assert.equal((await recheckExpiry()).sid, thirdSid);

    const [{ results: [{ expires_at: expiresAt }] }] = await sql(
      `UPDATE auth_sessions SET expires_at = unixepoch() + 2 WHERE token_hash = '${hash}' RETURNING expires_at;`,
    );
    const readExpiryState = async () => {
      const [{ results: [state] }] = await sql(`
        SELECT unixepoch() > ${expiresAt} AS expired,
               EXISTS(SELECT 1 FROM auth_sessions WHERE token_hash = '${hash}') AS session_exists,
               EXISTS(SELECT 1 FROM mail_logout_events WHERE sid = '${thirdSid}') AS logout_queued;`);
      return state;
    };
    await waitForReceipt(async () => (await readExpiryState()).expired,
      "D1 time did not advance past the synthetic session expiry", 10_000, env.retry ? 100 : 1000);
    assert.equal(await recheckExpiry(), null, "the cached session fails recheck as soon as it expires");
    const stillStored = (await readExpiryState()).session_exists === 1;
    await env.retry?.();
    const expiryState = await waitForReceipt(async () => {
      const state = await readExpiryState();
      return state.session_exists ? null : state;
    }, "The scheduler did not prune the expired synthetic session", env.retry ? 10_000 : 150_000, env.retry ? 100 : 5000);
    assert.equal(expiryState.logout_queued, 0, "natural expiry does not queue a logout");
    assert.equal(await recheckExpiry(), null, "the cached session still fails recheck after pruning");
    assert.equal(await (await rp(`/receipt?sid=${thirdSid}`)).json(), null, "natural expiry does not deliver a logout");
    return stillStored;
  }

  let checkedBeforePrune = await checkNaturalExpiry();
  // Hosted cron can win the race with recheck. Repeat with a fresh session if it did.
  if (!checkedBeforePrune && !env.retry) {
    checkedBeforePrune = await checkNaturalExpiry();
  }
  assert.ok(checkedBeforePrune, "the expired session still exists when its cached profile fails recheck");
});

test("operators see failed and expired logout deliveries as counts without member data", {
  timeout: 90_000, skip: Boolean(process.env.MAIL_TEST_ISSUER),
}, async (t) => {
  const env = await local(t);
  const events = (count, discardAt) => Array.from({ length: count }, () => (
    { sid: randomBytes(16).toString("hex"), sub: token(), discardAt }));
  const queue = (rows) => env.sql(rows.map(({ sid, sub, discardAt }) =>
    `INSERT INTO mail_logout_events (sid, sub, next_attempt_at, discard_at) VALUES ('${sid}', '${sub}', 0, ${discardAt});`).join("\n"));
  const pause = async (sid, paused) => assert.equal((await env.clientFetch(
    `${env.client}/pause?sid=${sid}&paused=${paused}`, { headers: { Authorization: `Bearer ${env.testKey}` } })).status, 204);
  const reports = () => env.logs().filter(({ message }) => message.includes("Mail logout delivery incomplete"));
  const settledReports = async () => {
    await waitForReceipt(() => reports().length > 0, "No delivery report was logged");
    await delay(500);
    return reports().map(({ level, message }) => {
      const [, requestId] = message.match(/requestId: '([a-f0-9]{32})'/);
      const count = (field) => Number(message.match(new RegExp(`${field}: (\\d+)`))[1]);
      return { level, requestId, failed: count("failed_attempts"), expired: count("expired_events") };
    });
  };
  const assertPrivate = (values) => {
    const written = JSON.stringify(env.logs());
    for (const value of values) assert.equal(written.includes(value), false, `A log line contains ${value}`);
    assert.doesNotMatch(written, /eyJ|logout_token|@example\.test/);
  };
  const farFuture = 2 ** 32;

  const failing = events(18, farFuture);
  const delivered = events(1, farFuture);
  const expired = events(2, 1);
  await Promise.all(failing.map(({ sid }) => pause(sid, true)));
  await queue([...failing, ...delivered, ...expired]);
  env.clearLogs();
  await env.retry();
  const [mixed, ...extra] = await settledReports();
  assert.deepEqual(extra, [], "one scheduled run writes one report across its batches");
  assert.deepEqual([mixed.level, mixed.failed, mixed.expired], ["error", 18, 2]);
  const members = [...failing, ...delivered, ...expired].flatMap(({ sid, sub }) => [sid, sub]);
  assertPrivate(members);

  await env.sql("UPDATE mail_logout_events SET next_attempt_at = 0;");
  env.clearLogs();
  await env.retry();
  const [retried] = await settledReports();
  assert.deepEqual([retried.level, retried.failed, retried.expired], ["warn", 18, 0]);
  assert.notEqual(retried.requestId, mixed.requestId);

  await Promise.all(failing.map(({ sid }) => pause(sid, false)));
  await env.sql("UPDATE mail_logout_events SET next_attempt_at = 0;");
  env.clearLogs();
  await env.retry();
  await delay(500);
  assert.deepEqual(reports(), [], "a run that delivers everything stays quiet");

  const session = token();
  const [{ sid, sub }] = events(1);
  const start = Math.floor(Date.now() / 1000);
  await env.sql(`INSERT INTO accounts VALUES ('${sub}', '${initialEmail}', ${start});
    INSERT INTO auth_sessions VALUES ('${digest(session)}', '${sub}', ${start}, ${start + 7200});
    INSERT INTO session_details (session_hash, id, last_seen_at) VALUES ('${digest(session)}', '${sid}', ${start});
    INSERT INTO mail_sessions VALUES ('${digest(session)}');`);
  await pause(sid, true);
  env.clearLogs();
  const query = "query-sentinel";
  const response = await env.issuerFetch(`${env.issuer}/logout?hint=${query}`, {
    method: "POST", body: new URLSearchParams(), headers: { Origin: env.issuer, ...cookie("session", session) },
  });
  assert.equal(response.status, 200);
  assert.deepEqual(await settledReports(), [
    { level: "warn", requestId: response.headers.get("x-request-id"), failed: 1, expired: 0 },
  ]);
  assertPrivate([sid, sub, session, digest(session), query]);
});

test("Mail registration and private session checks require the flag", { timeout: 90_000, skip: Boolean(process.env.MAIL_TEST_ISSUER) }, async (t) => {
  const env = await local(t, false);
  const response = await env.issuerFetch(`${env.issuer}/.well-known/openid-configuration`);
  const metadata = await response.json();
  assert.deepEqual(metadata.scopes_supported, ["openid"]);
  assert.equal(metadata.backchannel_logout_supported, undefined);
  const auth = await env.issuerFetch(`${env.issuer}/authorize?client_id=mail&redirect_uri=${env.client}/callback`);
  assert.equal(auth.status, 400);
  assert.equal(await (await env.clientFetch(`${env.client}/check?sid=${"0".repeat(32)}&sub=${token()}`, {
    headers: { Authorization: `Bearer ${env.testKey}` },
  })).json(), null);
});

test("a logout delivery claim takes a due event once and retries it after the backoff", async (t) => {
  const db = new DatabaseSync(":memory:");
  t.after(() => db.close());
  for (const migration of (await readdir("migrations")).filter((name) => name.endsWith(".sql")).sort()) {
    db.exec(await readFile(`migrations/${migration}`, "utf8"));
  }
  let now = 1_000_000;
  db.function("unixepoch", () => now);
  db.prepare("INSERT INTO mail_logout_events (sid, sub, next_attempt_at, discard_at) VALUES (?, ?, ?, ?)")
    .run("sid", "sub", now, now + 86_400);
  const claim = db.prepare(await readFile("src/auth/claim_logout_events.sql", "utf8"));
  const claimed = (retries) => claim.all(retries, 16).map(({ sid }) => sid);
  assert.deepEqual(claimed(0), ["sid"]);
  assert.deepEqual(claimed(1), []);
  now += 3600;
  assert.deepEqual(claimed(1), ["sid"]);
  assert.equal(db.prepare("SELECT attempts FROM mail_logout_events").get().attempts, 2);
});

test("signing out everywhere advances the credential epoch and ends only that member's sessions", async (t) => {
  const db = new DatabaseSync(":memory:");
  t.after(() => db.close());
  for (const migration of (await readdir("migrations")).filter((name) => name.endsWith(".sql")).sort()) {
    db.exec(await readFile(`migrations/${migration}`, "utf8"));
  }
  db.exec(`
    INSERT INTO accounts (sub, email, created_at) VALUES
      ('member', 'member@example.test', 0), ('other', 'other@example.test', 0);
    INSERT INTO auth_sessions VALUES
      ('caller', 'member', 0, 2000), ('laptop', 'member', 0, 2000), ('stranger', 'other', 0, 2000);
  `);
  for (const sql of (await readFile("src/auth/revoke_all_sessions.sql", "utf8")).split(";").filter((sql) => sql.trim())) {
    db.prepare(sql).run("caller", 1000);
  }
  const epoch = (sub) =>
    db.prepare("SELECT credential_epoch FROM account_profile_versions WHERE sub = ?").get(sub)?.credential_epoch;
  assert.equal(epoch("member"), 2);
  assert.equal(epoch("other"), undefined);
  assert.deepEqual(db.prepare("SELECT token_hash FROM auth_sessions").all().map(({ token_hash }) => token_hash), ["stranger"]);
});
