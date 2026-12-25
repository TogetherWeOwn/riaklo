import assert from "node:assert/strict";
import { createHmac, randomBytes } from "node:crypto";
import { accessTokenFor, dunningEnabledAt } from "./suite-fixture.mjs";
import { webhookSecret } from "./worker-harness.mjs";

const DAY = 86_400;
const ENTITLEMENTS = "/billing/v1/entitlements";
const SUITE = "/billing/v1/suite";

export async function assertDunningJourney(request, issuer, fixture, execute, readRows) {
  const checkout = fixture.ids.bundle;
  const subscription = "sub_ab";
  const member = fixture.cookies[0];
  const token = await accessTokenFor(request, issuer, fixture, member);
  const now = Math.floor(Date.now() / 1000);

  const call = (path) => request.get(issuer + path, {
    headers: { Authorization: `Bearer ${token}` }, maxRedirects: 0,
  });
  async function view(path = ENTITLEMENTS) {
    const response = await call(path);
    assert.equal(response.status(), 200);
    return { body: await response.json(), requestId: response.headers()["x-request-id"] };
  }

  function sign(body, at = Math.floor(Date.now() / 1000), secret = webhookSecret) {
    const mac = createHmac("sha256", secret).update(`${at}.${body}`).digest("hex");
    return { "Content-Type": "application/json", "Stripe-Signature": `t=${at},v1=${mac}` };
  }
  async function post(body, headers = sign(body)) {
    return request.post(issuer + "/billing/webhook", { headers, data: body, maxRedirects: 0 });
  }
  const eventId = () => `evt_${randomBytes(12).toString("hex")}`;
  function invoiceEvent(type, invoice, created, extra = {}) {
    const { invoiceCreated = created, ...object } = extra;
    return JSON.stringify({
      id: eventId(), type, livemode: false, created,
      data: { object: {
        id: invoice, livemode: false, subscription, attempt_count: 1,
        billing_reason: "subscription_cycle", created: invoiceCreated, ...object,
      } },
    });
  }
  async function deliver(body) {
    const response = await post(body);
    assert.equal(response.status(), 200, await response.text());
    assert.equal(await response.text(), "received");
    return JSON.parse(body);
  }
  const cycle = () => readRows(
    `SELECT state, invoice_id, first_failed_at, last_failed_at, last_event_at, attempts,
            invoice_created_at, floor_at, version
     FROM billing_dunning WHERE checkout_id = '${checkout}'`)[0];
  const receipts = () => readRows("SELECT COUNT(*) AS n FROM billing_dunning_events")[0].n;
  const backdate = (days) => execute(
    `UPDATE billing_dunning SET first_failed_at = ${now - days * DAY},
       last_failed_at = ${now - days * DAY}, last_event_at = ${now - days * DAY}
     WHERE checkout_id = '${checkout}';`);

  const baseline = await view();
  assert.equal(baseline.body.access, undefined);
  assert.equal(baseline.body.dunning, undefined);
  const forged = await post("{}", sign("{}", Math.floor(Date.now() / 1000), "whsec_forged"));
  assert.equal(forged.status(), 400);
  assert.match((await forged.json()).request_id, /^[0-9a-f]{32}$/);

  await deliver(invoiceEvent("invoice.payment_failed", "in_one", now - DAY));
  const retrying = await view();
  assert.equal(retrying.body.access, "full");
  assert.equal(retrying.body.dunning.code, "payment_failed_retrying");
  assert.equal(retrying.body.dunning.request_id, retrying.requestId);
  assert.equal(retrying.body.dunning.exports_kept, true);
  assert.ok(retrying.body.dunning.next_retry_at > now);
  assert.deepEqual(retrying.body.apps, baseline.body.apps);
  assert.deepEqual(retrying.body.export_apps, baseline.body.export_apps);
  assert.ok(!JSON.stringify(retrying.body).includes("in_one"));
  assert.equal(cycle().first_failed_at, now - DAY);

  const replay = invoiceEvent("invoice.payment_failed", "in_one", now - DAY);
  for (let attempt = 0; attempt < 3; attempt += 1) await deliver(replay);
  assert.equal(readRows(`SELECT COUNT(*) AS n FROM billing_dunning_events WHERE id = '${JSON.parse(replay).id}'`)[0].n, 1);
  const afterReplay = { ...cycle() };
  const receiptCount = receipts();
  const sameBody = invoiceEvent("invoice.payment_failed", "in_one", now - DAY / 2, { attempt_count: 2 });
  await deliver(sameBody);
  await deliver(sameBody);
  assert.equal(cycle().attempts, 2);
  assert.equal(cycle().first_failed_at, afterReplay.first_failed_at);
  assert.equal(receipts(), receiptCount + 1);

  const settled = { ...cycle() };
  await deliver(invoiceEvent("invoice.payment_failed", "in_one", now - 3 * DAY));
  await deliver(invoiceEvent("invoice.paid", "in_other", now));
  await deliver(invoiceEvent("invoice.paid", "in_one", now, { billing_reason: "subscription_update" }));
  await deliver(invoiceEvent("invoice.payment_failed", "in_change", now, { billing_reason: "subscription_update" }));
  assert.deepEqual(cycle(), settled);
  assert.equal((await view()).body.dunning.code, "payment_failed_retrying");

  await deliver(invoiceEvent("invoice.payment_failed", "in_two", now - 100, { invoiceCreated: now - 100 }));
  assert.equal(cycle().invoice_id, "in_two");
  assert.equal(cycle().first_failed_at, now - DAY);
  await deliver(invoiceEvent("invoice.payment_failed", "in_one", now - 50, { invoiceCreated: now - DAY }));
  assert.equal(cycle().invoice_id, "in_two");
  assert.equal(cycle().invoice_created_at, now - 100);
  await deliver(invoiceEvent("invoice.paid", "in_one", now - 10));
  assert.equal(cycle().state, "open");
  assert.equal((await view()).body.access, "full");

  backdate(8);
  const readOnly = await view();
  assert.equal(readOnly.body.access, "read_only");
  assert.equal(readOnly.body.dunning.code, "payment_failed_read_only");
  assert.equal(readOnly.body.dunning.request_id, readOnly.requestId);
  assert.deepEqual(readOnly.body.active_plans, baseline.body.active_plans);
  assert.deepEqual(readOnly.body.export_apps, baseline.body.export_apps);
  const readOnlySuite = await view(SUITE);
  assert.equal(readOnlySuite.body.entitlements.dunning.code, "payment_failed_read_only");
  assert.equal(readOnlySuite.body.storage.uploads_paused, true);
  assert.equal(readOnlySuite.body.storage.can_quote, false);
  assert.ok(readOnlySuite.body.storage.storage_limit_bytes <= (readOnlySuite.body.storage.retained_bytes ?? 0));
  assert.ok(readOnlySuite.body.exports.length > 0, "exports stay available");

  backdate(22);
  const lapsed = await view();
  assert.equal(lapsed.body.access, "suspended");
  assert.equal(lapsed.body.dunning.code, "payment_failed_lapsed");
  assert.deepEqual(lapsed.body.active_plans, []);
  assert.deepEqual(lapsed.body.export_apps, baseline.body.export_apps);
  const lapsedSuite = await view(SUITE);
  assert.deepEqual(lapsedSuite.body.launcher, []);
  assert.deepEqual(lapsedSuite.body.exports, readOnlySuite.body.exports);

  const paid = invoiceEvent("invoice.paid", "in_two", Math.floor(Date.now() / 1000));
  await deliver(paid);
  const recovered = await view();
  assert.equal(recovered.body.access, undefined);
  assert.equal(recovered.body.dunning, undefined);
  assert.deepEqual(recovered.body.active_plans, baseline.body.active_plans);
  assert.deepEqual((await view(SUITE)).body.launcher.map(({ app }) => app), ["drive", "sheets"]);
  const closed = { ...cycle() };
  assert.equal(closed.state, "recovered");
  await deliver(paid);
  await deliver(invoiceEvent("invoice.payment_failed", "in_two", now - 5));
  assert.deepEqual(cycle(), closed);
  assert.equal((await view()).body.access, undefined);

  execute(`UPDATE billing_dunning SET last_event_at = last_event_at - ${DAY} WHERE checkout_id = '${checkout}';`);
  const before = { ...cycle() };
  await deliver(invoiceEvent("invoice.paid", "in_change", Math.floor(Date.now() / 1000),
    { billing_reason: "subscription_update" }));
  assert.deepEqual(cycle(), before);
  await deliver(invoiceEvent("invoice.paid", "in_four", Math.floor(Date.now() / 1000)));
  assert.equal(cycle().last_event_at > before.last_event_at, true, "a renewal payment moves the clock");

  execute(`UPDATE billing_dunning SET state = 'open', recovered_at = NULL,
             first_failed_at = ${dunningEnabledAt - 40 * DAY}, last_failed_at = ${dunningEnabledAt - 40 * DAY},
             last_event_at = ${dunningEnabledAt - 40 * DAY} WHERE checkout_id = '${checkout}';`);
  const stale = await view();
  assert.equal(stale.body.access, undefined);
  assert.equal(stale.body.dunning, undefined);
  await deliver(invoiceEvent("invoice.payment_failed", "in_three", Math.floor(Date.now() / 1000)));
  assert.equal(cycle().invoice_id, "in_three");
  assert.equal(cycle().state, "open");
  assert.equal((await view()).body.dunning.code, "payment_failed_retrying");
  await deliver(invoiceEvent("invoice.paid", "in_three", Math.floor(Date.now() / 1000)));
  assert.equal((await view()).body.access, undefined);

  const resetDunning = (activePlan = "'bundle'") => execute(`
    DELETE FROM billing_dunning WHERE checkout_id = '${checkout}';
    DELETE FROM billing_dunning_events WHERE checkout_id = '${checkout}';
    UPDATE billing_checkouts SET active_plan = ${activePlan} WHERE id = '${checkout}';
  `);

  resetDunning();
  const tZ1 = now - 59 * DAY;
  const tA1 = now - 30 * DAY;
  const tB1Create = now - 200;
  const tB1Fail = now - 100;
  const paidZ1Raw = invoiceEvent("invoice.paid", "in_z1", tZ1);
  const paidZ1 = await deliver(paidZ1Raw);
  await deliver(invoiceEvent("invoice.payment_failed", "in_a1", tA1, { invoiceCreated: tA1 }));
  await deliver(invoiceEvent("invoice.payment_failed", "in_b1", tB1Fail, { invoiceCreated: tB1Create }));
  const beforeReplayF1 = await view();
  assert.equal(beforeReplayF1.body.access, "suspended");
  assert.deepEqual(beforeReplayF1.body.apps, []);
  assert.deepEqual(beforeReplayF1.body.active_plans, []);
  execute(`DELETE FROM billing_dunning_events WHERE id = '${paidZ1.id}';`);
  await deliver(paidZ1Raw);
  const afterReplayF1 = await view();
  assert.equal(afterReplayF1.body.access, "suspended");
  assert.equal(afterReplayF1.body.dunning.code, "payment_failed_lapsed");
  assert.deepEqual(afterReplayF1.body.active_plans, []);
  assert.deepEqual(afterReplayF1.body.apps, []);
  assert.deepEqual((await view(SUITE)).body.launcher, []);
  assert.equal(cycle().first_failed_at, tA1);

  for (const withdrawn of [false, true]) {
    resetDunning();
    const tZ2 = now - 58 * DAY;
    const tA2 = now - 28 * DAY;
    const tB2 = now - 200;
    const tZ2Paid = tB2 - 3600;
    await deliver(invoiceEvent("invoice.payment_failed", "in_z2", tZ2, { invoiceCreated: tZ2 }));
    await deliver(invoiceEvent("invoice.payment_failed", "in_a2", tA2, { invoiceCreated: tA2 }));
    await deliver(invoiceEvent("invoice.payment_failed", "in_b2", tB2, { invoiceCreated: tB2 }));
    if (withdrawn) {
      execute(`UPDATE billing_checkouts SET active_plan = NULL WHERE id = '${checkout}';`);
    }
    const beforeLateZ2 = await view();
    assert.equal(beforeLateZ2.body.access, "suspended");
    assert.deepEqual(beforeLateZ2.body.apps, []);
    await deliver(invoiceEvent("invoice.paid", "in_z2", tZ2Paid));
    const afterLateZ2 = await view();
    assert.equal(afterLateZ2.body.access, "suspended");
    assert.equal(afterLateZ2.body.dunning.code, "payment_failed_lapsed");
    assert.deepEqual(afterLateZ2.body.active_plans, []);
    assert.deepEqual(afterLateZ2.body.apps, []);
    assert.deepEqual((await view(SUITE)).body.launcher, []);
    assert.equal(cycle().first_failed_at, tZ2);
  }

  resetDunning();
  const tB3Fail = now - 7200;
  const tA3Paid = now - 3600;
  const tStatus3 = now - 1800;
  const tB3Paid = now - 60;
  execute(`
    INSERT INTO billing_dunning
      (checkout_id, state, invoice_id, first_failed_at, last_failed_at, last_event_at,
       last_event_id, attempts, recovered_at, version, request_id, invoice_created_at, floor_at)
    VALUES ('${checkout}', 'open', 'unknown', ${tStatus3}, ${tStatus3}, ${tStatus3},
            'reconciled', 1, NULL, 1, 'fixture-status-only', 0, 0);
  `);
  await deliver(invoiceEvent("invoice.paid", "in_a3", tA3Paid));
  await deliver(invoiceEvent("invoice.payment_failed", "in_b3", tB3Fail, { invoiceCreated: tB3Fail }));
  assert.equal(cycle().invoice_id, "in_b3");
  assert.equal(cycle().first_failed_at, tB3Fail);
  await deliver(invoiceEvent("invoice.paid", "in_b3", tB3Paid));
  assert.equal(cycle().state, "recovered");
  const recoveredF3 = await view();
  assert.equal(recoveredF3.body.access, undefined);
  assert.equal(recoveredF3.body.dunning, undefined);
  assert.deepEqual(recoveredF3.body.active_plans, baseline.body.active_plans);
}
