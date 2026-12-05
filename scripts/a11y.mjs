import assert from 'node:assert/strict';
import { readdir, readFile } from 'node:fs/promises';
import { resolve } from 'node:path';
import axe from 'axe-core';
import { convertV4MiniflareOptions, Miniflare } from 'miniflare';
import { chromium } from 'playwright';
import { unstable_splitSqlQuery } from 'wrangler';

const account = {
  suite: {
    entitlements: {
      account_id: 'accessibility-fixture',
      active_plans: ['drive'],
      bundle_active: false,
      apps: ['drive'],
      included_storage_bytes: 250_000_000_000,
      export_apps: ['drive']
    },
    launcher: [{ app: 'drive', href: 'https://files.example.test/' }],
    exports: [{ app: 'drive', href: 'https://files.example.test/data' }],
    storage: null
  },
  plans: [{ checkout: 'fixture', plan: 'drive' }],
  csrf_token: 'fixture',
  close_account: true,
  closing: false
};

export const bindings = {
  APP_NAME: 'Accessibility fixture',
  CF_WEB_ANALYTICS_TOKEN: '00000000000000000000000000000000',
  PRICING_PAGE_ENABLED: 'true',
  PAID_BILLING_ENABLED: 'true',
  ACCOUNT_SIGNUP_URL: 'https://account.example.test/signin',
  BILLING_CATALOG: await readFile('crates/core/tests/fixtures/billing-test-mode.json', 'utf8'),
  LEGAL_PREVIEW: 'true',
  MEMBER_SUITE: account,
  MEMBER_SESSIONS: {
    csrf_token: 'fixture',
    sessions: [
      { id: 'one', device: 'This browser', current: true, created_at: 1700000000, last_seen_at: 1700000000 },
      { id: 'two', device: 'SyntheticDevice'.repeat(12), created_at: 1700000000, last_seen_at: 1700000000 }
    ]
  },
  SUPPORT_INTAKE_ENABLED: 'true',
  SUPPORT_EMAIL_FROM: 'notices@example.test',
  SUPPORT_EMAIL: 'support@example.test'
};

async function localSite() {
  const bundle = resolve('.svelte-kit/test-site');
  const modulesRoot = resolve(bundle, 'test-worker');
  const files = await readdir(modulesRoot);
  const worker = new Miniflare(convertV4MiniflareOptions({
    modulesRoot,
    modules: [
      { type: 'ESModule', path: resolve(modulesRoot, 'index.js') },
      ...files.filter((name) => name.endsWith('.html')).map((name) => ({
        type: 'Text', path: resolve(modulesRoot, name)
      }))
    ],
    compatibilityDate: '2026-11-01',
    compatibilityFlags: ['nodejs_compat'],
    assets: {
      directory: resolve(bundle, 'cloudflare'),
      binding: 'ASSETS',
      routerConfig: { has_user_worker: true },
      run_worker_first: ['/*', '!/_app/*']
    },
    bindings,
    d1Databases: ['SUPPORT_DB'],
    ratelimits: { SUPPORT_RATE_LIMIT: { namespace_id: '1001', simple: { limit: 10, period: 60 } } },
    // This check renders the form and submits only an invalid report. There is no mail delivery.
    serviceBindings: { SUPPORT_EMAIL_ROUTE: () => new Response(null, { status: 501 }) }
  }));
  try {
    const db = await worker.getD1Database('SUPPORT_DB');
    const schema = await readFile('workers/web/support/schema.sql', 'utf8');
    await db.batch(unstable_splitSqlQuery(schema).map((sql) => db.prepare(sql)));
    return worker;
  } catch (error) {
    await worker.dispose();
    throw error;
  }
}

async function audit() {
  const hosted = process.env.A11Y_URL && new URL(process.env.A11Y_URL);
  if (hosted) {
    assert.match(hosted.origin, /^https:\/\/ts-riaklo-[a-z0-9]+-web\.[a-z0-9-]+\.workers\.dev$/);
    assert.ok(process.env.A11Y_SITE_KEY, 'A workers.dev check requires a synthetic site key');
  }
  const worker = hosted ? undefined : await localSite();
  const problems = [];
  let browser;
  try {
    const origin = hosted?.origin ?? (await worker.ready).origin;
    browser = await chromium.launch();
    for (const [width, colorScheme] of [[320, 'light'], [320, 'dark'], [1280, 'light']]) {
      const context = await browser.newContext({ viewport: { width, height: 800 }, colorScheme, reducedMotion: 'reduce' });
      await context.route('https://static.cloudflareinsights.com/**', (route) => route.abort());
      if (hosted) {
        await context.route(origin + '/**', (route) => route.continue({
          headers: { ...route.request().headers(), 'x-test-site-key': process.env.A11Y_SITE_KEY }
        }));
      }
      const page = await context.newPage();
      page.setDefaultTimeout(10_000);
      async function auditPage(path) {
        await page.evaluate(axe.source);
        const violations = await page.evaluate(async () => (await window.axe.run({
          runOnly: { type: 'tag', values: ['wcag2a', 'wcag2aa', 'wcag21a', 'wcag21aa', 'wcag22aa'] }
        })).violations.map(({ id, nodes }) => ({ id, targets: nodes.map(({ target }) => target) })));
        const label = `${path} at ${width}px (${colorScheme})`;
        const scrollWidth = await page.evaluate(() => document.documentElement.scrollWidth);
        if (scrollWidth > width) problems.push(`${label}: page overflows to ${scrollWidth}px`);
        if (violations.length) problems.push(`${label}: ${JSON.stringify(violations)}`);
        return label;
      }
      for (const [path, title] of [
        ['/', null],
        ['/pricing', 'Plans & pricing'],
        ['/account/apps', 'Apps'],
        ['/account/plan', 'Your plan'],
        ['/account/sessions', 'Active sessions'],
        ['/signup', 'Sign up'],
        ['/support/report', 'Report a problem'],
        ['/support/report/received', 'Report received']
      ]) {
        const response = await page.goto(origin + path);
        assert.equal(response.status(), 200, path);
        if (process.env.A11Y_SHA) assert.equal(response.headers()['x-app-revision'], process.env.A11Y_SHA);
        if (title) assert.equal(await page.getByRole('heading', { level: 1 }).textContent(), title);
        if (path === '/signup') await page.getByRole('checkbox').waitFor();
        if (path === '/support/report') await page.getByLabel('Reply email address').waitFor();
        const label = await auditPage(path);
        await page.keyboard.press('Tab');
        const skip = page.getByRole('link', { name: 'Skip to content' });
        if (!(await skip.count()) || !(await skip.evaluate((link) => document.activeElement === link && getComputedStyle(link).outlineStyle !== 'none'))) {
          problems.push(`${label}: the first Tab does not visibly focus the skip link`);
        } else {
          await page.keyboard.press('Enter');
          if (!(await page.getByRole('main').evaluate((main) => document.activeElement === main))) {
            problems.push(`${label}: the skip link does not focus main content`);
          }
        }
        if (path === '/pricing') {
          const question = page.getByText('How does shared storage work?', { exact: true });
          await question.focus();
          await page.keyboard.press('Space');
          assert.equal(await question.locator('..').getAttribute('open'), '');
        }
        if (path === '/support/report' && width === 320) {
          const inputs = [
            [page.getByLabel('Reply email address'), 'synthetic@example.test'],
            [page.getByLabel('Request ID', { exact: true }), '392ef5e0-84a4-4ba3-b772-4eb69113280f'],
            [page.getByLabel('Time of the problem (UTC)'), '2026-01-01T10:30'],
            [page.getByLabel('What happened?'), ' ']
          ];
          for (const [input, text] of inputs) await input.fill(text);
          assert.equal(await page.locator('form').evaluate((form) => form.checkValidity()), true);
          const [invalid] = await Promise.all([
            page.waitForResponse((response) => response.request().method() === 'POST'),
            page.getByRole('button', { name: 'Send report' }).press('Enter')
          ]);
          assert.equal(invalid.status(), 400);
          assert.match(invalid.headers()['cache-control'], /\bno-store\b/);
          const error = page.getByRole('alert');
          await error.waitFor();
          assert.match(await error.textContent(), /Request ID [a-f0-9-]{36}/);
          await page.waitForFunction(() => document.activeElement?.id === 'report-error');
          for (const [input, text] of inputs) assert.equal(await input.inputValue(), text);
          const description = page.getByLabel('What happened?');
          assert.equal(await description.getAttribute('aria-invalid'), 'true');
          await auditPage('support report validation error');
          await page.keyboard.press('Tab');
          const correction = error.getByRole('link', { name: /enter a description/i });
          assert.ok(await correction.evaluate((link) => document.activeElement === link));
          await page.keyboard.press('Enter');
          assert.ok(await description.evaluate((input) => document.activeElement === input));
        }
      }
      await context.close();
    }
  } finally {
    await browser?.close();
    await worker?.dispose();
  }
  assert.deepEqual(problems, []);
  console.log('Core axe and keyboard checks passed on 8 routes at 320px (light and dark) and 1280px.');
}

if (process.argv[1] === new URL(import.meta.url).pathname) await audit();
