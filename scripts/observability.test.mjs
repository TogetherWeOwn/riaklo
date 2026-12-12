import assert from 'node:assert/strict';
import { globSync } from 'node:fs';
import { readFile, readdir, stat } from 'node:fs/promises';
import { dirname, resolve } from 'node:path';
import { test } from 'node:test';
import { convertV4MiniflareOptions, Miniflare } from 'miniflare';

const origin = 'https://localhost';
const token = '0123456789abcdef0123456789abcdef';
const revision = 'observability-fixture';
const bundle = resolve('.svelte-kit/test-site/test-worker');
const client = resolve('.svelte-kit/test-site/cloudflare');
const budgetFile = new URL('./route-budgets.json', import.meta.url);

const publicRoutes = {
  '/': 'Shell fixture',
  '/legal/privacy': 'Privacy Policy',
  '/legal/terms': 'Terms of Service',
  '/pricing': 'Pricing',
  '/signup': 'Sign up',
  '/support/report': 'Report a problem',
  '/support/report/received': 'Report received'
};

const suite = { launcher: [], entitlements: { active_plans: [], included_storage_bytes: 0 }, exports: [] };
const accountRoutes = {
  '/account/apps': { view: { suite }, title: 'Apps' },
  '/account/plan': { view: { suite, plans: [] }, title: 'Your plan' },
  '/account/sessions': { view: { sessions: [], csrf_token: 'fixture' }, title: 'Active sessions' }
};

function requestId(response, format = /^[0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12}$/) {
  const id = response.headers.get('x-request-id');
  assert.match(id ?? '', format);
  return id;
}

async function htmlPage(response, status, title) {
  assert.equal(response.status, status, title);
  assert.match(response.headers.get('content-type'), /^text\/html\b/);
  assert.equal(response.headers.get('cf-mitigated'), null);
  const html = await response.text();
  const beacons = [...html.matchAll(/<script\b[^>]*\bsrc="https:\/\/static\.cloudflareinsights\.com\/beacon\.min\.js"[^>]*>/g)];
  assert.equal(beacons.length, 1, title);
  assert.match(beacons[0][0], /\sdefer\b/);
  assert.match(beacons[0][0], /\sfetchpriority="low"/);
  const match = beacons[0][0].match(/\bdata-cf-beacon='([^']+)'/);
  assert.equal(JSON.parse(match?.[1]).token, token, title);
  const csp = response.headers.get('content-security-policy');
  const nonce = csp?.match(/\bscript-src\s+'nonce-([^']+)'/)?.[1];
  assert.ok(nonce, `Missing script nonce for ${title}`);
  assert.equal(beacons[0][0].match(/\snonce="([^"]+)"/)?.[1], nonce, `CSP blocks the beacon for ${title}`);
  assert.ok(html.match(/<title>(.*?)<\/title>/s)?.[1].includes(title), `Missing title "${title}"`);
  if (status >= 400) {
    assert.match(html, new RegExp(`<code data-request-id(?:="")?>${requestId(response)}</code>`));
  }
  return html;
}

async function measure(html) {
  const assets = new Set();
  const totals = { js: 0, css: 0 };
  for (const [, attributes, body] of html.matchAll(/<script\b([^>]*)>([\s\S]*?)<\/script>/g)) {
    const source = attributes.match(/\bsrc="([^"]+)"/)?.[1];
    if (source) assets.add(source);
    else totals.js += Buffer.byteLength(body);
  }
  for (const [, body] of html.matchAll(/<style\b[^>]*>([\s\S]*?)<\/style>/g)) {
    totals.css += Buffer.byteLength(body);
  }
  for (const [link] of html.matchAll(/<link\b[^>]+>/g)) {
    if (/\sdisabled(?:[\s=>])/.test(link)) continue;
    const source = link.match(/\bhref="([^"]+)"/)?.[1];
    if (source) assets.add(source);
  }
  for (const asset of assets) {
    const url = new URL(asset, origin);
    const kind = url.pathname.match(/\.(js|css)$/)?.[1];
    if (url.origin === origin && kind) totals[kind] += (await stat(client + url.pathname)).size;
  }
  return totals;
}

test('every shell route and error renderer serves RUM and stays within its bundle budget', async (t) => {
  const inventory = globSync('src/routes/**/+page.svelte').map((file) => '/' + dirname(file).slice('src/routes'.length + 1));
  assert.deepEqual(inventory.sort(), [...Object.keys(publicRoutes), ...Object.keys(accountRoutes)].sort());
  const files = await readdir(bundle);
  const catalog = await readFile('crates/core/tests/fixtures/billing-test-mode.json', 'utf8');
  const app = {
    compatibilityDate: '2026-11-01',
    compatibilityFlags: ['nodejs_compat'],
    modulesRoot: bundle,
    modules: [
      { type: 'ESModule', path: resolve(bundle, 'index.js') },
      ...files.filter((file) => file.endsWith('.html')).map((file) => ({ type: 'Text', path: resolve(bundle, file) }))
    ],
    serviceBindings: { ASSETS: () => new Response(null, { status: 404 }) },
    bindings: {
      APP_NAME: 'Shell fixture',
      GIT_SHA: revision,
      PRICING_PAGE_ENABLED: 'true',
      PAID_BILLING_ENABLED: 'true',
      BILLING_CATALOG: catalog,
      ACCOUNT_SIGNUP_URL: 'https://accounts.example.test/signin',
      CF_WEB_ANALYTICS_TOKEN: token
    }
  };
  // V8 quotes a JSON source shorter than 21 characters whole in its parse error.
  const canary = 'private@example.test';
  const requestErrors = [];
  const runtime = new Miniflare(convertV4MiniflareOptions({ workers: [
    { ...app, name: 'shell' },
    { ...app, name: 'free-pricing', bindings: { ...app.bindings, PAID_BILLING_ENABLED: 'false', ACCOUNT_SIGNUP_URL: '', NOINDEX: 'true' } },
    { ...app, name: 'unavailable-pricing', bindings: { ...app.bindings, BILLING_CATALOG: '{' } },
    {
      name: 'account-fixture',
      compatibilityDate: app.compatibilityDate,
      modules: true,
      script: `export default { async fetch(request, env) {
        if (new URL(request.url).pathname !== '/test-log') return env.SHELL.fetch(request);
        await env.LOG.write('private@example.test', 404);
        return new Response(null, { status: 204 });
      } };`,
      serviceBindings: {
        SHELL: { name: 'shell', entrypoint: 'SessionPage' },
        LOG: { name: 'shell', entrypoint: 'RequestLog' }
      }
    }
  ], handleStructuredLogs({ message }) { requestErrors.push(message); } }));
  t.after(() => runtime.dispose());
  const web = await runtime.getWorker('shell');
  const accept = { accept: 'text/html' };
  const get = (path, headers = accept) => web.fetch(origin + path, { headers, redirect: 'manual' });
  const measured = {};
  for (const [path, title] of Object.entries(publicRoutes)) {
    const response = await get(path);
    assert.equal(response.headers.get('x-app-revision'), revision);
    assert.equal(response.headers.get('x-robots-tag'), path.startsWith('/support/') ? 'noindex, nofollow' : null, path);
    requestId(response);
    measured[path] = await measure(await htmlPage(response, 200, title));
  }
  const freePricing = await runtime.getWorker('free-pricing');
  const free = await freePricing.fetch(origin + '/pricing', { headers: accept });
  requestId(free);
  assert.equal(free.headers.get('x-robots-tag'), 'noindex, nofollow');
  assert.match(free.headers.get('cache-control'), /\bno-store\b/);
  const freeHtml = await htmlPage(free, 200, 'Pricing · Shell fixture');
  assert.match(freeHtml, /Free beta/);
  assert.match(freeHtml, /<strong\b[^>]*>\$0<\/strong>/);
  assert.match(freeHtml, /Account sign-up opens when the beta launches\./);
  assert.doesNotMatch(freeHtml, /Suite bundle|Pay-as-you-go storage|GB-month|\$12\.00/);
  assert.doesNotMatch(freeHtml, /https:\/\/accounts\.example\.test\/signin/);
  const freeData = await freePricing.fetch(origin + '/pricing/__data.json', { headers: { accept: 'application/json' } });
  assert.equal(freeData.status, 200);
  assert.match(freeData.headers.get('cache-control'), /\bno-store\b/);
  assert.doesNotMatch(await freeData.text(), /storageRate|otherApps|\$12\.00/);
  const account = await runtime.getWorker('account-fixture');
  for (const [path, status, body] of [
    ['/missing', 404, '{}'],
    ['/account/sessions', 503, JSON.stringify({ view: { sessions: canary }, appName: canary })],
    ['/account/sessions', 503, canary]
  ]) {
    const response = await account.fetch(origin + path, { method: 'POST', body });
    assert.equal(response.status, status);
    assert.equal((await response.json()).requestId, requestId(response, /^[0-9a-f]{32}$/));
  }
  for (const [path, { view, title }] of Object.entries(accountRoutes)) {
    await htmlPage(await get(path), 404, 'Page not found');
    const id = crypto.randomUUID().replaceAll('-', '');
    const response = await account.fetch(origin + path, {
      method: 'POST',
      body: JSON.stringify({ view, appName: 'Account fixture', rumToken: token, requestId: id })
    });
    assert.equal(requestId(response, /^[0-9a-f]{32}$/), id);
    measured[path] = await measure(await htmlPage(response, 200, title));
  }

  measured['@not-found'] = await measure(await htmlPage(await get('/missing-observability-page'), 404, 'Page not found'));
  const rejected = await get(`/missing/${encodeURIComponent(canary)}?token=${encodeURIComponent(canary)}`, {
    ...accept, 'x-request-id': canary
  });
  const generated = requestId(rejected);
  assert.ok(!(await htmlPage(rejected, 404, 'Page not found')).includes(canary));
  assert.equal((await account.fetch(origin + '/test-log')).status, 204);
  await new Promise((resolve, reject) => {
    const timer = setInterval(() => {
      if (!requestErrors.some((line) => line.includes('Web request returned an error') && line.includes(generated))) return;
      clearInterval(timer);
      clearTimeout(timeout);
      resolve();
    }, 10);
    const timeout = setTimeout(() => {
      clearInterval(timer);
      reject(new Error('Missing structured log for the visible request ID'));
    }, 5000);
  });
  assert.ok(requestErrors.every((line) => !line.includes(canary) && !line.includes(encodeURIComponent(canary))));
  measured['@fallback'] = await measure(await htmlPage(await get('/missing-observability-page', {
    ...accept, 'x-sveltekit-error': 'true'
  }), 404, 'Request failed'));

  const unavailable = await runtime.getWorker('unavailable-pricing');
  const failed = await unavailable.fetch(origin + '/pricing', { headers: accept });
  measured['@unavailable'] = await measure(await htmlPage(failed, 503, 'Request failed'));
  for (const [method, status] of [['POST', 404], ['GET', 405]]) {
    const response = await web.fetch(origin + '/support/staff/cases', { method, headers: { accept: 'application/json', origin } });
    assert.equal(response.status, status);
    assert.match(response.headers.get('content-type'), /^application\/json\b/);
    const body = await response.json();
    assert.equal(body.requestId, requestId(response));
    if (status === 405) assert.equal(body.message, 'GET method not allowed');
  }
  const methodNotAllowed = await get('/support/staff/cases');
  assert.equal(methodNotAllowed.headers.get('allow'), 'POST');
  await htmlPage(methodNotAllowed, 405, 'Request failed');

  if (process.env.PRINT_ROUTE_BUDGETS === '1') {
    console.log(JSON.stringify(measured, null, 2));
    return;
  }
  const baseline = JSON.parse(await readFile(budgetFile, 'utf8'));
  assert.deepEqual(Object.keys(measured).sort(), Object.keys(baseline).sort(), 'Update the route budget inventory');
  for (const [route, totals] of Object.entries(measured)) {
    for (const [kind, size] of Object.entries(totals)) {
      const bytes = baseline[route][kind];
      assert.ok(Number.isInteger(bytes) && bytes >= 0, `Invalid ${kind} baseline for ${route}`);
      assert.ok(size * 10 <= bytes * 11, `${route} ${kind}: ${size} bytes exceeds 110% of ${bytes}`);
    }
  }
});
