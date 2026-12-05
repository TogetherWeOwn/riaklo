import assert from 'node:assert/strict';
import { readFile, readdir, writeFile } from 'node:fs/promises';
import { resolve } from 'node:path';
import { convertV4MiniflareOptions, Miniflare } from 'miniflare';
import { chromium } from 'playwright';
import { measureMobileVitals, testOrigin } from './mobile-vitals-runner.mjs';

async function localSite() {
  const bundle = resolve('.svelte-kit/test-site');
  const modulesRoot = resolve(bundle, 'test-worker');
  const files = await readdir(modulesRoot);
  const compatibilityDate = '2026-11-01';
  const bindings = { APP_NAME: 'Shell fixture', CF_WEB_ANALYTICS_TOKEN: '0'.repeat(32), GIT_SHA: 'mobile-fixture' };
  return new Miniflare(convertV4MiniflareOptions({
    host: '127.0.0.1',
    workers: [
      {
        name: 'browser-entry',
        compatibilityDate,
        modules: true,
        script: `export default { fetch(request, env) {
          const worker = new URL(request.url).pathname.startsWith('/account/') ? env.ACCOUNT : env.WEB;
          return worker.fetch(request);
        } };`,
        serviceBindings: { WEB: 'shell', ACCOUNT: 'account-fixture' }
      },
      {
        name: 'shell',
        compatibilityDate,
        compatibilityFlags: ['nodejs_compat'],
        modulesRoot,
        modules: [
          { type: 'ESModule', path: resolve(modulesRoot, 'index.js') },
          ...files.filter((name) => name.endsWith('.html')).map((name) => ({
            type: 'Text', path: resolve(modulesRoot, name)
          }))
        ],
        assets: {
          directory: resolve(bundle, 'cloudflare'),
          binding: 'ASSETS',
          routerConfig: { has_user_worker: true },
          run_worker_first: ['/*', '!/_app/*']
        },
        bindings: {
          ...bindings,
          PRICING_PAGE_ENABLED: 'true',
          PAID_BILLING_ENABLED: 'true',
          BILLING_CATALOG: await readFile('crates/core/tests/fixtures/billing-test-mode.json', 'utf8'),
          ACCOUNT_SIGNUP_URL: 'https://accounts.example.test/signin'
        }
      },
      {
        name: 'account-fixture',
        compatibilityDate,
        modules: true,
        scriptPath: 'scripts/fixtures/mobile-account.mjs',
        bindings,
        serviceBindings: { SHELL: { name: 'shell', entrypoint: 'SessionPage' } }
      }
    ]
  }));
}

async function skipToContent(page) {
  await page.keyboard.press('Tab');
  assert.equal(await page.locator(':focus').textContent(), 'Skip to content');
  await page.keyboard.press('Enter');
  assert.equal(await page.locator(':focus').getAttribute('id'), 'main-content');
}

const { MOBILE_WEB_URL, MOBILE_ACCOUNT_URL, MOBILE_SHA, MOBILE_SAMPLES, MOBILE_REPORT } = process.env;
assert.equal(Boolean(MOBILE_WEB_URL), Boolean(MOBILE_ACCOUNT_URL), 'Supply both hosted test-site origins');
if (MOBILE_WEB_URL) assert.match(MOBILE_SHA ?? '', /^[a-f0-9]{40}$/);
const worker = MOBILE_WEB_URL ? undefined : await localSite();
try {
  const web = testOrigin(MOBILE_WEB_URL ?? (await worker.ready).origin);
  const account = testOrigin(MOBILE_ACCOUNT_URL ?? web);
  const appName = MOBILE_WEB_URL
    ? (await readFile('workers/api/wrangler.toml', 'utf8')).match(/^APP_NAME = "([^"]+)"$/m)[1]
    : 'Shell fixture';
  const report = await measureMobileVitals({
    chromium,
    instrumentation: new URL('web-vitals.iife.js', import.meta.resolve('web-vitals')),
    samples: Number(MOBILE_SAMPLES ?? '5'),
    revision: MOBILE_SHA ?? 'mobile-fixture',
    budget: !process.argv.includes('--report-only'),
    scenarios: [
      { name: '/', url: web, heading: appName, interact: skipToContent },
      { name: '/signup', url: web + '/signup', heading: 'Sign up', interact: skipToContent },
      {
        name: '/pricing', url: web + '/pricing', heading: 'Plans & pricing',
        async interact(page) {
          const faq = page.locator('details').first();
          await faq.locator('summary').tap();
          assert.equal(await faq.getAttribute('open'), '');
        }
      },
      ...[
        ['/account/apps', 'Apps'],
        ['/account/plan', 'Your plan'],
        ['/account/sessions', 'Active sessions']
      ].map(([path, heading]) => ({ name: path, url: account + path, heading, interact: skipToContent }))
    ]
  });
  assert.ok(report.every(({ visits }) => visits.every(({ fonts, blockingCss }) => fonts === 0 && blockingCss === 0)),
    'The shell must render without font or stylesheet requests');
  if (MOBILE_REPORT) await writeFile(MOBILE_REPORT, JSON.stringify(report, null, 2) + '\n');
} finally {
  await worker?.dispose();
}
