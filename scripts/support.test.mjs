import assert from 'node:assert/strict';
import { readdir, readFile } from 'node:fs/promises';
import { resolve } from 'node:path';
import { test } from 'node:test';
import { exportJWK, generateKeyPair, SignJWT } from 'jose';
import { convertV4MiniflareOptions, Miniflare, Response } from 'miniflare';
import wrangler from 'wrangler';
import { cleanSupportUrl } from '../src/lib/support-navigation.js';

const origin = 'https://support.example.test';
const issuer = 'https://support-test.cloudflareaccess.com';
const reportPath = '/support/report';
const staffPath = '/support/staff/cases';
const beaconToken = '00000000000000000000000000000000';
const report = {
  replyAddress: 'synthetic@example.test',
  requestId: '392ef5e0-84a4-4ba3-b772-4eb69113280f',
  incidentTime: '2026-12-05T03:25',
  description: 'Synthetic editor reported an error.'
};

test('support URLs discard the entire query and fragment before rendering', async () => {
  const crafted = `?%72equestId=${report.requestId}&requestId=duplicate&title=%ZZ&next=%2F%2Fexample.test`;
  const fragment = `#requestId=${report.requestId}`;
  const nestedEscape = '%' + '25'.repeat(4_000);
  for (const [pathname, suffix, method] of [
    ['/support', crafted, 'GET'],
    ['/support/', '?unexpected', 'HEAD'],
    [reportPath, crafted + fragment, 'GET'],
    ['/SuPpOrT/Report', crafted, 'GET'],
    ['/%73upport', crafted, 'GET'],
    ['/support%2F', crafted, 'GET'],
    ['/%2573upport%252fReport', crafted, 'GET'],
    ['/%25%37%33upport%2f%ZZ', crafted, 'GET'],
    [`/${nestedEscape}73upport`, crafted, 'GET'],
    ['/support', '?', 'GET']
  ]) {
    const response = cleanSupportUrl(new Request(origin + pathname + suffix, { method }), 'fresh-id');
    assert.equal(response?.status, 303, pathname);
    assert.equal(response.headers.get('location'), pathname + '#');
    assert.equal(response.headers.get('referrer-policy'), 'no-referrer');
    assert.equal(response.headers.get('cache-control'), 'no-store');
    assert.equal(response.headers.get('x-request-id'), 'fresh-id');
    assert.equal(await response.text(), '');
  }

  for (const path of ['/support', reportPath, '/supporter' + crafted, '/%73upporting' + crafted, `/${nestedEscape}6fther${crafted}`]) {
    assert.equal(cleanSupportUrl(new Request(origin + path), 'fresh-id'), null, path);
  }

  const post = new Request(origin + '/support%2Freport' + crafted, { method: 'POST' });
  const rejected = cleanSupportUrl(post, 'fresh-id');
  assert.equal(rejected?.status, 400);
  assert.equal(rejected.headers.get('location'), null);
  assert.equal(await rejected.text(), 'Use the support page URL.\nRequest ID fresh-id');
});

async function fixture(t, enabled) {
  const { privateKey, publicKey } = await generateKeyPair('RS256');
  const key = { ...await exportJWK(publicKey), kid: 'local', alg: 'RS256' };
  const modulesRoot = resolve('.svelte-kit/test-site/test-worker');
  const errorPage = (await readdir(modulesRoot)).find((name) => name.endsWith('-error.html'));
  const worker = new Miniflare(convertV4MiniflareOptions({
    unsafeTriggerHandlers: true,
    unsafeLocalExplorer: enabled,
    unsafeObservability: enabled,
    name: 'support',
    modulesRoot,
    modules: [
      { type: 'ESModule', path: resolve(modulesRoot, 'index.js') },
      { type: 'Text', path: resolve(modulesRoot, errorPage) }
    ],
    compatibilityDate: '2026-11-01',
    compatibilityFlags: ['nodejs_compat'],
    serviceBindings: { ASSETS: () => new Response(null, { status: 404 }) },
    bindings: {
      APP_NAME: 'Support fixture',
      CF_WEB_ANALYTICS_TOKEN: beaconToken,
      SUPPORT_INTAKE_ENABLED: String(enabled),
      SUPPORT_ACCESS_ISSUER: issuer,
      SUPPORT_ACCESS_AUD: 'staff-queue',
      SUPPORT_EMAIL_FROM: 'notices@example.test',
      SUPPORT_EMAIL: 'support@example.test'
    },
    d1Databases: { SUPPORT_DB: 'support-fixture' },
    ratelimits: { SUPPORT_RATE_LIMIT: { namespace_id: '1001', simple: { limit: 5, period: 60 } } },
    email: {
      send_email: [{
        name: 'SUPPORT_EMAIL_ROUTE',
        destination_address: 'support@example.test',
        allowed_sender_addresses: ['notices@example.test']
      }]
    },
    outboundService: (request) => {
      assert.equal(request.url, issuer + '/cdn-cgi/access/certs');
      return Response.json({ keys: [key] });
    }
  }));
  t.after(() => worker.dispose());
  const db = await worker.getD1Database('SUPPORT_DB');
  const schema = await readFile('workers/web/support/schema.sql', 'utf8');
  await db.batch(schema.split(';').filter((sql) => sql.trim()).map((sql) => db.prepare(sql)));
  const fetch = (path, init) => worker.dispatchFetch(origin + path, { redirect: 'manual', ...init });
  const postReport = (fields, site = origin) => fetch(reportPath, {
    method: 'POST', headers: { origin: site, accept: 'text/html' },
    body: new URLSearchParams(fields)
  });
  const token = (audience) => new SignJWT({ email: 'staff@example.test' })
    .setProtectedHeader({ alg: 'RS256', kid: 'local' })
    .setIssuer(issuer).setAudience(audience).setSubject('staff-fixture')
    .setIssuedAt().setExpirationTime('5m').sign(privateKey);
  const staff = (input, jwt) => fetch(staffPath, {
    method: 'POST',
    headers: {
      'content-type': 'application/json',
      ...(jwt ? { 'cf-access-jwt-assertion': jwt } : {})
    },
    body: JSON.stringify(input)
  });
  return { db, fetch, postReport, staff, token };
}

test('flag-off report page has RUM on its canonical URL and rejects submissions', async (t) => {
  for (const env of [undefined, 'staging', 'production', 'test']) {
    const config = wrangler.unstable_readConfig({ env });
    assert.equal(config.observability.redact_query_string, true, 'Worker removes query from trace URLs');
    assert.equal(config.observability.traces.enabled, true);
    assert.equal(config.observability.logs.invocation_logs, false);
    assert.notEqual(config.vars.SUPPORT_INTAKE_ENABLED, 'true');
  }
  const { db, fetch, postReport } = await fixture(t, false);
  const legacy = await fetch(`${reportPath}?requestId=${report.requestId}&title=Synthetic%20title`);
  assert.equal(legacy.status, 303);
  assert.equal(legacy.headers.get('location'), reportPath + '#');
  assert.equal(legacy.headers.get('referrer-policy'), 'no-referrer');
  assert.equal(await legacy.text(), '');
  const page = await fetch(reportPath);
  const html = await page.text();
  const csp = page.headers.get('content-security-policy');
  const nonce = csp.match(/script-src 'nonce-([^']+)' 'strict-dynamic'/)[1];
  const beacon = html.match(/<script\b[^>]*\ssrc="https:\/\/static\.cloudflareinsights\.com\/beacon\.min\.js"[^>]*>/)?.[0] ?? '';
  assert.match(beacon, /\sdefer(?:\s|>)/);
  assert.equal(beacon.match(/\snonce="([^"]+)"/)?.[1], nonce);
  assert.ok(csp.includes("connect-src 'self' https://cloudflareinsights.com"));
  assert.equal(page.headers.get('x-frame-options'), 'DENY');
  assert.match(html, /Reports are currently closed/);
  assert.match(html, new RegExp(beaconToken));
  assert.ok(!html.includes(report.requestId) && !html.includes('Synthetic title'));
  const rejected = await postReport(report);
  assert.equal(rejected.status, 404);
  assert.match(await rejected.text(), new RegExp(rejected.headers.get('x-request-id')));
  assert.equal(await db.prepare('SELECT count(*) AS total FROM support_cases').first('total'), 0);
});

test('only the four report fields reach staff, and case operations are audited and retained', async (t) => {
  const { db, fetch, postReport, staff, token } = await fixture(t, true);
  const form = await fetch(reportPath);
  assert.deepEqual([...((await form.text()).matchAll(/<(?:input|textarea)\b[^>]+\bname="([^"]+)"/g))]
    .map((match) => match[1]), Object.keys(report));
  assert.equal((await postReport(report, 'https://other.example.test')).status, 403);
  for (const invalid of [
    { ...report, title: 'Unrequested data' },
    { ...report, incidentTime: '2026-02-30T12:00' },
    { ...report, description: 'x'.repeat(501) }
  ]) {
    const rejected = await postReport(invalid);
    assert.equal(rejected.status, 400);
    assert.match(await rejected.text(), new RegExp(rejected.headers.get('x-request-id')));
  }

  const sent = await postReport(report);
  assert.equal(sent.status, 303);
  assert.equal(sent.headers.get('location'), reportPath + '/received');
  const received = await fetch(reportPath + '/received');
  assert.match(await received.text(), /Report received/);
  assert.equal((await staff({ operation: 'find' })).status, 404);
  assert.equal((await staff({ operation: 'find' }, await token('other-app'))).status, 404);
  assert.equal(await db.prepare('SELECT count(*) AS total FROM support_access_log').first('total'), 0);

  const jwt = await token('staff-queue');
  const result = await staff({ operation: 'find', query: report.requestId.toUpperCase() }, jwt);
  assert.equal(result.status, 200);
  const { reports: [saved] } = await result.json();
  const id = saved.id;
  assert.deepEqual(saved, {
    id, reply_address: report.replyAddress, request_id: report.requestId,
    incident_time: report.incidentTime + ':00.000Z', description: report.description, closed_at: null
  });
  const notice = await fetch('/cdn-cgi/local/scheduled');
  assert.equal(notice.status, 200, await notice.text());
  assert.ok(await db.prepare('SELECT notified_at FROM support_cases WHERE id = ?').bind(id).first('notified_at'));

  const exported = await staff({ operation: 'export', id: id.toUpperCase() }, jwt);
  assert.equal(exported.headers.get('content-disposition'), 'attachment; filename="support-report.json"');
  assert.deepEqual(await exported.json(), { report: saved });
  assert.deepEqual(await (await staff({ operation: 'close', id }, jwt)).json(), { changed: true });
  const expiry = await db.prepare(`SELECT purge_at = datetime(closed_at, '+3 years', 'floor') AS valid
    FROM support_cases WHERE id = ?`).bind(id).first('valid');
  assert.equal(expiry, 1);
  assert.deepEqual(await (await staff({ operation: 'close', id }, jwt)).json(), { changed: false });
  const audit = await db.prepare('SELECT actor, operation, case_id FROM support_access_log ORDER BY rowid').all();
  assert.deepEqual(audit.results, ['find', 'export', 'close', 'close'].map((operation) => ({
    actor: 'staff-fixture', operation, case_id: id
  })));

  await db.prepare("UPDATE support_cases SET purge_at = datetime('now') WHERE id = ?").bind(id).run();
  assert.deepEqual(await (await staff({ operation: 'find', query: report.replyAddress }, jwt)).json(), { reports: [] });
  assert.deepEqual(await (await staff({ operation: 'export', id }, jwt)).json(), { report: null });
  assert.equal((await fetch('/cdn-cgi/local/scheduled')).status, 200);
  assert.equal(await db.prepare('SELECT count(*) AS total FROM support_cases').first('total'), 0);

  const multiline = 'Synthetic note.\n'.padEnd(500, 'x');
  assert.equal((await postReport({ ...report, description: multiline.replace('\n', '\r\n') })).status, 303);
  const open = await db.prepare('SELECT id FROM support_cases').first('id');
  assert.equal(await db.prepare('SELECT description FROM support_cases WHERE id = ?').bind(open).first('description'), multiline);
  const limited = await postReport(report);
  assert.equal(limited.status, 429);
  assert.match(limited.headers.get('cache-control'), /\bno-store\b/);
  const retryForm = (await limited.text()).match(/<form\b[\s\S]*?<\/form>/)?.[0];
  assert.ok(retryForm, 'Rate-limited submissions return the form');
  for (const value of Object.values(report)) assert.ok(retryForm.includes(value), 'Preserve reports for retry');
  assert.deepEqual(await (await staff({ operation: 'delete', id: open }, jwt)).json(), { changed: true });
  assert.equal(await db.prepare('SELECT count(*) AS total FROM support_cases').first('total'), 0);
  assert.equal(await db.prepare("SELECT result_count FROM support_access_log WHERE operation = 'delete'").first('result_count'), 1);

  // Inspect the spans collected by workerd for the report flow. The Cloudflare
  // ingress configuration test above covers query redaction on legacy URLs.
  let spans = '';
  for (let attempt = 0; attempt < 20; ++attempt) {
    const response = await fetch('/cdn-cgi/local/explorer/api/local/observability/query', {
      method: 'POST',
      headers: { 'content-type': 'application/json' },
      body: JSON.stringify({ sql: 'SELECT CAST(attributes AS TEXT) AS attributes FROM spans' })
    });
    assert.equal(response.status, 200);
    spans = await response.text();
    if (spans.includes(origin + reportPath) && spans.includes(origin + staffPath)) break;
    await new Promise((resolve) => setTimeout(resolve, 50));
  }
  assert.ok(spans.includes(origin + reportPath), spans);
  assert.ok(spans.includes(origin + staffPath), spans);
  for (const value of [report.requestId, report.description, report.replyAddress, id, sent.headers.get('x-request-id')]) {
    assert.ok(!spans.includes(value), 'Report data must be absent from trace attributes');
  }

  // A failure in the isolated database exercises the real staff endpoint's 5xx response.
  await db.prepare('DROP TABLE support_access_log').run();
  const unavailable = await staff({ operation: 'find', query: report.requestId }, jwt);
  assert.equal(unavailable.status, 503);
  assert.match(unavailable.headers.get('content-type'), /^application\/json\b/);
  const requestId = unavailable.headers.get('x-request-id');
  assert.match(requestId, /^[0-9a-f-]{36}$/);
  assert.equal((await unavailable.json()).requestId, requestId);
});
