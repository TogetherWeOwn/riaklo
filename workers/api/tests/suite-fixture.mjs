import assert from "node:assert/strict";
import { createHash, randomBytes } from "node:crypto";
import { readFileSync } from "node:fs";
import { sessionFixture } from "./session-fixture.mjs";

const catalog = JSON.parse(readFileSync(
  new URL("../../../crates/core/tests/fixtures/billing-test-mode.json", import.meta.url)
));
catalog.launched_apps = ["drive", "sheets"];
const destinations = Object.fromEntries(["drive", "docs", "sheets"].map((app) => [
  app, { launch: `https://${app}.example.test/`, export: `https://${app}.example.test/export` },
]));

export const dunningEnabledAt = Math.floor(Date.now() / 1000) - 60 * 86_400;

export const suiteVars = {
  SUITE_NAV_ENABLED: "true",
  BILLING_TEST_ENABLED: "true",
  PAID_BILLING_ENABLED: "true",
  BILLING_METERING_TEST_ENABLED: "true",
  BILLING_DUNNING_ENABLED: "true",
  BILLING_DUNNING_ENABLED_AT: String(dunningEnabledAt),
  BILLING_CATALOG: JSON.stringify(catalog),
  SUITE_APP_LINKS: JSON.stringify(destinations),
  STRIPE_TEST_PORTAL_CONFIGURATION: "bpc_fixture",
};

export function suiteFixture() {
  const fixture = sessionFixture();
  const ids = { bundle: randomBytes(16).toString("hex"), drive: randomBytes(16).toString("hex") };
  const time = new Date();
  const month = Date.UTC(time.getUTCFullYear(), time.getUTCMonth(), 1) / 1000;
  fixture.seedSuite = (issuer) => `
    INSERT INTO billing_checkouts
      (id, issuer, sub, plan, monthly_cents, expires_at, state, stripe_session,
       stripe_subscription, entitlement_revision, active_plan, export_apps)
    VALUES
      ('${ids.bundle}', '${issuer}', '${fixture.sub}', 'bundle', 1200, 1, 'paid', 'cs_test_ab',
       'sub_ab', 1, 'bundle', 7),
      ('${ids.drive}', '${issuer}', '${fixture.otherSub}', 'drive', 600, 1, 'paid', 'cs_test_cd',
       'sub_cd', 1, 'drive', 1);
    INSERT INTO billing_storage_snapshots VALUES
      ('${fixture.sub}', ${month}, 'opening', ${month}, 0, 260000000000),
      ('${fixture.otherSub}', ${month}, 'opening', ${month}, 0, 2000000000);
    INSERT INTO billing_storage_opt_ins VALUES
      ('${fixture.sub}', ${month}, 'bundle-quote', ${month}, ${month + 300},
       '[["${ids.bundle}","bundle"]]', 1, 250000000000, 20, 50000, 50, ${month});`;
  fixture.setBundlePlan = (plan) => plan
    ? `UPDATE billing_checkouts SET active_plan = 'drive', entitlement_revision = 2 WHERE id = '${ids.bundle}';`
    : `UPDATE billing_checkouts SET active_plan = NULL, state = 'closed', entitlement_revision = 3 WHERE id = '${ids.bundle}';`;
  fixture.failedRenewal = (daysAgo, state = "open") => {
    const failed = Math.floor(Date.now() / 1000) - daysAgo * 86_400;
    return `INSERT OR REPLACE INTO billing_dunning
      (checkout_id, state, invoice_id, first_failed_at, last_failed_at, last_event_at, last_event_id,
       attempts, recovered_at, version, request_id)
      VALUES ('${ids.bundle}', '${state}', 'in_fixture', ${failed}, ${failed}, ${failed}, 'evt_fixture',
       1, ${state === "open" ? "NULL" : failed}, 1, 'fixture-webhook');`;
  };
  fixture.storageSnapshot = (sub, sequence, bytes) => `INSERT INTO billing_storage_snapshots VALUES
    ('${sub}', ${month}, 'usage-${sequence}', ${month}, ${sequence}, ${bytes});`;
  return Object.assign(fixture, { ids });
}

export async function accessTokenFor(request, issuer, fixture, session) {
  const client = fixture.clients[0];
  const verifier = randomBytes(32).toString("base64url");
  const params = new URLSearchParams({
    client_id: client.id, redirect_uri: client.redirect_uris[0], response_type: "code",
    scope: "openid", prompt: "none", code_challenge_method: "S256",
    code_challenge: createHash("sha256").update(verifier).digest("base64url"),
  });
  const authorization = await request.get(`${issuer}/authorize?${params}`, {
    headers: { Cookie: `__Host-session=${session}` }, maxRedirects: 0,
  });
  assert.equal(authorization.status(), 303);
  const code = new URL(authorization.headers().location).searchParams.get("code");
  assert.ok(code);
  const response = await request.post(issuer + "/token", { form: {
    client_id: client.id, redirect_uri: client.redirect_uris[0], grant_type: "authorization_code",
    code, code_verifier: verifier,
  }});
  assert.equal(response.status(), 200);
  return (await response.json()).access_token;
}

export async function assertSuite(request, issuer, fixture, execute, rumToken) {
  const [member, , , stranger, expired] = fixture.cookies;
  const cookie = (value) => ({ Cookie: `__Host-session=${value}` });
  const get = (path, session) => request.get(issuer + path, {
    headers: session ? cookie(session) : {}, maxRedirects: 0,
  });
  const api = (path, token) => request.get(issuer + path, {
    headers: token ? { Authorization: `Bearer ${token}` } : {}, maxRedirects: 0,
  });
  const post = (session, origin, form, path = "/account/plan/manage") => request.post(issuer + path, {
    headers: { ...cookie(session), Origin: origin }, form, maxRedirects: 0,
  });
  async function html(response, status = 200) {
    assert.equal(response.status(), status, (await response.text()).slice(0, 300));
    const headers = response.headers();
    const ref = headers["x-request-id"];
    const body = await response.text();
    assert.match(ref, /^[a-f0-9]{32}$/);
    assert.equal(headers["cache-control"], "no-store");
    assert.equal(body.split("static.cloudflareinsights.com/beacon.min.js").length, 2);
    assert.ok(body.includes(`<meta name="request-id" content="${ref}">`));
    if (rumToken) assert.ok(body.includes(rumToken), "expected configured RUM site");
    if (status >= 400) assert.ok(body.includes(`Request ID ${ref}`));
    return body;
  }
  const accessToken = (session) => accessTokenFor(request, issuer, fixture, session);

  for (const [path, session] of [["/account/apps", undefined], ["/account/plan", expired]]) {
    const denied = await get(path, session);
    assert.equal(denied.status(), 303);
    assert.equal(denied.headers().location, issuer + "/signin");
  }
  const launcher = await html(await get("/account/apps", member));
  assert.ok(launcher.includes(destinations.drive.launch));
  assert.ok(launcher.includes(destinations.sheets.launch));
  assert.ok(!launcher.includes(destinations.docs.launch));

  const plan = await html(await get("/account/plan", member));
  for (const text of ["Suite bundle", "260 GB", "250 GB", "$0.50", "Cancel or change Suite bundle", "Export from Docs", 'href="/account/close"']) {
    assert.ok(plan.includes(text), text);
  }
  const otherPlan = await html(await get("/account/plan", stranger));
  assert.ok(otherPlan.includes("2 GB"));
  assert.ok(otherPlan.includes("100 GB"));
  for (const text of [fixture.ids.bundle, "260 GB", "250 GB", "Suite bundle", "Export from Docs"]) {
    assert.ok(!otherPlan.includes(text), text);
  }
  const csrf = otherPlan.match(/name="csrf_token" value="([^"]+)"/)[1];
  await html(await post(stranger, issuer, { checkout: fixture.ids.bundle, csrf_token: csrf }), 404);
  await html(await post(member, issuer, { checkout: fixture.ids.bundle, csrf_token: csrf }), 403);
  await html(await post(stranger, "https://other.example.test", { checkout: fixture.ids.drive, csrf_token: csrf }), 403);

  const endpoint = "/billing/v1/suite";
  const anonymous = await api(endpoint);
  assert.equal(anonymous.status(), 401);
  assert.equal((await anonymous.json()).request_id, anonymous.headers()["x-request-id"]);
  const memberToken = await accessToken(member);
  const otherToken = await accessToken(stranger);
  async function readSuite(token, query = "") {
    const response = await api(endpoint + query, token);
    assert.equal(response.status(), 200);
    assert.equal(response.headers()["cache-control"], "no-store");
    return response.json();
  }
  const bundle = await readSuite(memberToken);
  const drive = await readSuite(otherToken, `?account_id=${bundle.entitlements.account_id}`);
  assert.notEqual(bundle.entitlements.account_id, drive.entitlements.account_id);
  assert.deepEqual(bundle.launcher.map(({ app }) => app), ["drive", "sheets"]);
  assert.deepEqual(drive.launcher.map(({ app }) => app), ["drive"]);
  assert.equal(bundle.storage.storage_limit_bytes, 270_000_000_000);
  assert.equal(bundle.storage.projected_charge_cents, 50);
  assert.equal(drive.storage.retained_bytes, 2_000_000_000);
  assert.equal(drive.storage.storage_limit_bytes, 100_000_000_000);
  assert.equal(drive.storage.projected_charge_cents, null);
  assert.equal(bundle.storage.monthly_spend_cap_cents, 100);
  assert.equal(bundle.storage.cap_notice_percent, null);
  assert.equal(bundle.storage.uploads_paused, false);

  for (const [sequence, bytes, notice, paused] of [
    [1, 265_999_999_999, null, false],
    [2, 266_000_000_000, 80, false],
    [3, 269_999_999_999, 80, false],
    [4, 270_000_000_000, 100, true],
    [5, 265_000_000_000, null, false],
  ]) {
    await execute(fixture.storageSnapshot(fixture.sub, sequence, bytes));
    const suite = await readSuite(memberToken);
    assert.equal(suite.storage.cap_notice_percent, notice);
    assert.equal(suite.storage.uploads_paused, paused);
    assert.deepEqual(suite.exports, bundle.exports);
    assert.deepEqual(suite.launcher, bundle.launcher);
    assert.deepEqual(suite.entitlements, bundle.entitlements);
    if (notice === 80 && sequence === 2) {
      assert.match(await html(await get("/account/plan", member)), /80% of your storage spend cap reached/);
    }
    if (paused) {
      const pausedPlan = await html(await get("/account/plan", member));
      assert.match(pausedPlan, /100% of your storage spend cap reached/);
      assert.match(pausedPlan, /New uploads are paused/);
      assert.match(pausedPlan, /Export from Docs/);
    }
  }

  const dunning = async (daysAgo, state) => {
    await execute(fixture.failedRenewal(daysAgo, state));
    const response = await api(endpoint, memberToken);
    assert.equal(response.status(), 200);
    const requestId = response.headers()["x-request-id"];
    return { suite: await response.json(), requestId };
  };
  const retrying = await dunning(1, "open");
  assert.equal(retrying.suite.entitlements.access, "full");
  assert.equal(retrying.suite.entitlements.dunning.code, "payment_failed_retrying");
  assert.equal(retrying.suite.entitlements.dunning.request_id, retrying.requestId);
  assert.equal(retrying.suite.entitlements.dunning.exports_kept, true);
  assert.deepEqual(retrying.suite.launcher, bundle.launcher);
  assert.equal(retrying.suite.storage.uploads_paused, false);
  assert.ok(!JSON.stringify(retrying.suite).includes("in_fixture"));
  const retryPage = await html(await get("/account/plan", member));
  assert.ok(retryPage.includes("Your last payment did not go through"));
  assert.ok(retryPage.includes("Support reference"));

  const readOnly = await dunning(8, "open");
  assert.equal(readOnly.suite.entitlements.access, "read_only");
  assert.equal(readOnly.suite.entitlements.dunning.code, "payment_failed_read_only");
  assert.equal(readOnly.suite.storage.uploads_paused, true);
  assert.equal(readOnly.suite.storage.can_quote, false);
  assert.ok(readOnly.suite.storage.storage_limit_bytes <= (readOnly.suite.storage.retained_bytes ?? 0));
  assert.deepEqual(readOnly.suite.launcher, bundle.launcher);
  assert.deepEqual(readOnly.suite.exports, bundle.exports);
  assert.ok((await html(await get("/account/plan", member))).includes("Your files are read-only"));

  const lapsed = await dunning(22, "open");
  assert.equal(lapsed.suite.entitlements.access, "suspended");
  assert.deepEqual(lapsed.suite.entitlements.active_plans, []);
  assert.deepEqual(lapsed.suite.launcher, []);
  assert.deepEqual(lapsed.suite.exports, bundle.exports);
  assert.ok((await html(await get("/account/plan", member))).includes("Export from Docs"));

  const recovered = await dunning(22, "recovered");
  assert.equal(recovered.suite.entitlements.access, undefined);
  assert.equal(recovered.suite.entitlements.dunning, undefined);
  assert.deepEqual(recovered.suite.entitlements, bundle.entitlements);
  assert.deepEqual(recovered.suite.launcher, bundle.launcher);
  assert.deepEqual(await readSuite(otherToken), drive);

  await execute(fixture.setBundlePlan("drive"));
  const changed = await readSuite(memberToken);
  assert.deepEqual(changed.entitlements.active_plans, ["drive"]);
  assert.deepEqual(changed.launcher.map(({ app }) => app), ["drive"]);
  assert.equal(changed.storage.suspended, true);
  assert.equal(changed.storage.storage_limit_bytes, 100_000_000_000);
  assert.ok((await html(await get("/account/plan", member))).includes("Export from Sheets"));

  await execute(fixture.setBundlePlan(null));
  const canceled = await readSuite(memberToken);
  assert.deepEqual(canceled.entitlements.active_plans, []);
  assert.deepEqual(canceled.launcher, []);
  assert.deepEqual(canceled.exports, bundle.exports);
  const after = await html(await get("/account/plan", member));
  assert.ok(after.includes("No paid plan"));
  assert.ok(after.includes("Export from Drive"));
  assert.ok(!after.includes("Cancel or change Drive"));
  assert.ok(after.includes("Your plan has ended"));
  assert.ok(after.includes("open, download and export"));
  assert.ok(!plan.includes("Your plan has ended"));
  assert.deepEqual(await readSuite(otherToken), drive);

  const submit = (values, session = stranger, origin = issuer, token = csrf) =>
    post(session, origin, { csrf_token: token, ...values }, "/account/plan");
  await html(await submit({ action: "activate" }), 400);
  await html(await submit({ action: "activate", quote_id: "missing" }), 409);
  const estimate = { action: "quote", extra_storage_gb: "20" };
  await html(await submit(estimate, stranger, "https://other.example.test"), 403);
  // Miniflare's rate-limit windows align to the wall clock, so 121 posts
  // within a minute put at least 61 into one 60-request window.
  for (let i = 0; i <= 120; i++) await html(await submit(estimate, stranger, issuer, "bad-csrf"), 403);
  const quotePage = async () => html(await submit(estimate));
  const quotePageHtml = await quotePage();
  for (const text of ["Review metered storage", "100 GB", "$0.05", "$0.00", "$1.00", "Confirm and turn on metered storage"]) {
    assert.ok(quotePageHtml.includes(text), text);
  }
  const acceptedForm = (page) => ({
    action: "activate", quote_id: page.match(/name="quote_id" value="([^"]+)"/)[1],
  });
  const pending = await readSuite(otherToken);
  assert.equal(pending.storage.accepted_at, null);
  assert.equal(pending.storage.storage_limit_bytes, 100_000_000_000);
  await execute(fixture.storageSnapshot(fixture.otherSub, 1, 2_000_000_001));
  await html(await submit(acceptedForm(quotePageHtml)), 409);
  const confirmation = acceptedForm(await quotePage());
  const memberCsrf = plan.match(/name="csrf_token" value="([^"]+)"/)[1];
  await html(await submit(confirmation, member, issuer, memberCsrf), 409);
  const activated = await submit(confirmation);
  assert.equal(activated.status(), 303);
  assert.equal(activated.headers().location, issuer + "/account/plan");
  const active = await readSuite(otherToken);
  assert.ok(active.storage.accepted_at);
  assert.equal(active.storage.storage_limit_bytes, 120_000_000_000);
  assert.equal((await submit(confirmation)).status(), 303);
  assert.deepEqual((await readSuite(otherToken)).storage, active.storage);

  execute("DROP TABLE billing_checkouts");
  await html(await get("/account/plan", member), 503);
  const unavailable = await api(endpoint, memberToken);
  assert.equal(unavailable.status(), 503);
  const id = unavailable.headers()["x-request-id"];
  assert.match(id, /^[0-9a-f]{32}$/);
  assert.equal((await unavailable.json()).request_id, id);

  const closeForm = await html(await get("/account/close", member));
  const closeCsrf = closeForm.match(/name="csrf_token" value="([^"]+)"/)[1];
  const renewing = { confirm: "close", csrf_token: closeCsrf };
  const kept = await html(await post(member, issuer, renewing, "/account/close"), 503);
  assert.ok(kept.includes("your account is still open"));
  assert.ok((await html(await get("/account/close", member))).includes('action="/account/close"'));
}
