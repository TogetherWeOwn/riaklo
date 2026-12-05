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

export const suiteVars = {
  SUITE_NAV_ENABLED: "true",
  BILLING_TEST_ENABLED: "true",
  PAID_BILLING_ENABLED: "true",
  BILLING_METERING_TEST_ENABLED: "true",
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
  return Object.assign(fixture, { ids });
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
  const post = (session, origin, form) => request.post(issuer + "/account/plan/manage", {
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
  async function accessToken(session) {
    const client = fixture.clients[0];
    const verifier = randomBytes(32).toString("base64url");
    const params = new URLSearchParams({
      client_id: client.id, redirect_uri: client.redirect_uris[0], response_type: "code",
      scope: "openid", prompt: "none", code_challenge_method: "S256",
      code_challenge: createHash("sha256").update(verifier).digest("base64url"),
    });
    const authorization = await get(`/authorize?${params}`, session);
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
  for (const text of ["Suite bundle", "260 GB", "250 GB", "$0.50", "Manage Suite bundle", "Export from Docs"]) {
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
  assert.ok(!after.includes("Manage Drive"));
  assert.deepEqual(await readSuite(otherToken), drive);

  // Break this ephemeral D1 fixture to exercise the real Worker error renderers.
  execute("DROP TABLE billing_checkouts");
  await html(await get("/account/plan", member), 503);
  const unavailable = await api(endpoint, memberToken);
  assert.equal(unavailable.status(), 503);
  const id = unavailable.headers()["x-request-id"];
  assert.match(id, /^[0-9a-f]{32}$/);
  assert.equal((await unavailable.json()).request_id, id);
}
