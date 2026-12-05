import assert from 'node:assert/strict';
import { readFile } from 'node:fs/promises';

const profile = {
  viewport: { width: 390, height: 844 },
  deviceScaleFactor: 2,
  isMobile: true,
  hasTouch: true
};

const limits = { LCP: 1800, INP: 150, CLS: 0.05 };
const rum = 'https://static.cloudflareinsights.com/beacon.min.js';
const eventTimingFloor = 16;
const observer = `
  window.mobileVitals = { INP: null, CLS: 0 };
  const recordVital = ({ name, value }) => { window.mobileVitals[name] = value; };
  webVitals.onLCP(recordVital, { reportAllChanges: true });
  webVitals.onCLS(recordVital, { reportAllChanges: true });
  webVitals.onINP(recordVital, { reportAllChanges: true, durationThreshold: ${eventTimingFloor} });
`;

export function testOrigin(value) {
  const url = new URL(value);
  assert.equal(url.href, url.origin + '/');
  assert.ok(
    (url.protocol === 'https:' && /^ts-[a-z0-9]+-[a-z0-9]+-[a-z0-9]+\.[a-z0-9-]+\.workers\.dev$/.test(url.hostname)) ||
    (url.protocol === 'http:' && url.hostname === '127.0.0.1'),
    'Use a disposable workers.dev site or loopback'
  );
  return url.origin;
}

function percentile(samples, field) {
  const sorted = samples.map((sample) => sample[field]).sort((a, b) => a - b);
  return sorted[Math.ceil(sorted.length * 0.75) - 1];
}

async function navigate(page, url) {
  try {
    return await page.goto(url, { waitUntil: 'commit' });
  } catch (error) {
    // Chromium can abort a navigation when the host network changes. Nothing
    // was rendered in that visit, so retry the navigation once.
    if (!String(error).includes('net::ERR_NETWORK_CHANGED')) throw error;
    return page.goto(url, { waitUntil: 'commit' });
  }
}

async function sample(page, scenario, revision) {
  const response = await navigate(page, scenario.url);
  assert.equal(response.status(), 200, scenario.name);
  if (revision) assert.equal(response.headers()['x-app-revision'], revision, scenario.name);
  await page.getByRole('heading', { level: 1, name: scenario.heading, exact: true }).waitFor();
  await page.waitForFunction(() => window.mobileVitals.LCP > 0);
  assert.equal(await page.locator(`script[src="${rum}"][data-cf-beacon]`).count(), 1, scenario.name);
  const interactions = await page.evaluate(() => performance.interactionCount);
  await scenario.interact(page);
  await page.waitForFunction((previous) => performance.interactionCount > previous, interactions);
  await page.waitForLoadState('networkidle');

  // Flush Event Timing after the interaction has painted and the page has settled.
  await page.evaluate(() => new Promise((resolve) => {
    requestAnimationFrame(() => requestAnimationFrame(() => requestAnimationFrame(resolve)));
  }));
  return page.evaluate((durationThreshold) => {
    const navigation = performance.getEntriesByType('navigation')[0];
    const allResources = performance.getEntriesByType('resource');
    const resources = allResources.filter((entry) => new URL(entry.name).origin === location.origin);
    const styles = resources.filter((entry) => new URL(entry.name).pathname.endsWith('.css'));
    const bytes = (entries) => entries.reduce((sum, entry) => sum + entry.encodedBodySize, 0);
    return {
      ...window.mobileVitals,
      // Use a conservative bound if Event Timing counted a fast interaction
      // whose duration was below the observer's reporting threshold.
      INP: window.mobileVitals.INP ?? durationThreshold,
      ttfb: navigation.responseStart,
      html: navigation.encodedBodySize,
      js: bytes(resources.filter((entry) => new URL(entry.name).pathname.endsWith('.js'))),
      css: bytes(styles),
      fonts: allResources.filter((entry) => /\.(woff2?|ttf|otf)$/.test(new URL(entry.name).pathname)).length,
      blockingCss: styles.filter((entry) => entry.renderBlockingStatus === 'blocking').length
    };
  }, eventTimingFloor);
}

// The hosted run measures the actual beacon. CI uses a dummy token and blocks
// its external script request through CDP while retaining browser caching.
export async function measureMobileVitals({ chromium, instrumentation, scenarios, samples, revision, budget = true }) {
  assert.ok(Number.isInteger(samples) && samples >= 3, 'Collect at least three visits per cache state');
  const script = await readFile(instrumentation, 'utf8');
  const browser = await chromium.launch();
  const report = [];
  try {
    for (const scenario of scenarios) {
      const byCache = { cold: [], warm: [] };
      for (let i = 0; i < samples; i++) {
        const context = await browser.newContext({ ...profile, storageState: scenario.storageState });
        try {
          await context.addInitScript({ content: script + '\n' + observer });
          const page = await context.newPage();
          page.setDefaultTimeout(12_000);
          const cdp = await context.newCDPSession(page);
          await cdp.send('Emulation.setCPUThrottlingRate', { rate: 4 });
          await cdp.send('Network.enable');
          await cdp.send('Network.emulateNetworkConditions', {
            offline: false,
            latency: 150,
            downloadThroughput: 200_000,
            uploadThroughput: 93_750,
            connectionType: 'cellular4g'
          });
          if (new URL(scenario.url).protocol === 'http:') {
            await cdp.send('Network.setBlockedURLs', { urls: [rum] });
          }
          byCache.cold.push(await sample(page, scenario, revision));
          await page.goto('about:blank');
          byCache.warm.push(await sample(page, scenario, revision));
        } finally {
          await context.close();
        }
      }
      for (const [cache, visits] of Object.entries(byCache)) {
        const p75 = Object.fromEntries(Object.keys(visits[0]).map((field) => [field, percentile(visits, field)]));
        report.push({ route: scenario.name, cache, p75, visits });
        console.log(JSON.stringify({ route: scenario.name, cache, ...p75 }));
      }
    }
  } finally {
    await browser.close();
  }
  if (budget) {
    const failures = report.flatMap(({ route, cache, p75 }) => Object.entries(limits)
      .filter(([name, limit]) => p75[name] > limit)
      .map(([name, limit]) => `${route} ${cache} ${name}: ${p75[name]} > ${limit}`));
    assert.deepEqual(failures, [], 'Mobile performance budget exceeded');
  }
  return report;
}
