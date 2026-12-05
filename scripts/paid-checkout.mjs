import { chromium } from 'playwright';

// Read the one-time Checkout URL over stdin so it cannot appear in process arguments.
let input = '';
for await (const chunk of process.stdin) input += chunk;
const { checkout, issuer, email } = JSON.parse(input);
const url = new URL(checkout);
if (url.origin !== 'https://checkout.stripe.com' || url.username || url.password ||
    !/^cs_test_[a-zA-Z\d]+$/.test(url.pathname.split('/').at(-1)) || !email.endsWith('@example.test')) {
  throw new Error('Expected Stripe test Checkout and a synthetic email');
}

let step = 'launch Chromium';
let browser;
let providerRequestId;
try {
  browser = await chromium.launch();
  const page = await browser.newPage();
  page.setDefaultTimeout(20_000);
  page.on('response', async (response) => {
    if (new URL(response.url()).hostname.endsWith('.stripe.com')) {
      const id = await response.headerValue('request-id');
      if (id?.startsWith('req_')) providerRequestId = id;
    }
  });
  step = 'open Stripe test Checkout';
  await page.goto(url.href, { waitUntil: 'domcontentloaded' });
  step = 'fill Stripe test card';
  await page.locator('#email').fill(email);
  await page.locator('#cardNumber').fill('4242424242424242');
  await page.locator('#cardExpiry').fill(`12${String(new Date().getUTCFullYear() + 2).slice(-2)}`);
  await page.locator('#cardCvc').fill('123');
  await page.locator('#billingName').fill('Synthetic Paid Smoke');
  const country = page.locator('#billingCountry');
  if (await country.isVisible()) await country.selectOption('US');
  const zip = page.locator('#billingPostalCode');
  if (await zip.isVisible()) await zip.fill('10001');
  step = 'submit Stripe test payment and return to Core';
  await page.getByRole('button', { name: /^(subscribe|pay)\b/i }).click();
  await page.waitForURL(`${issuer}/?billing=success`, { timeout: 60_000, waitUntil: 'commit' });
  console.log('Stripe test Checkout accepted the card and returned to Core.');
} catch {
  // Playwright errors can include the one-time URL and form values.
  console.error(`Checkout failed at ${step}; Stripe request ID ${providerRequestId ?? 'unavailable'}.`);
  process.exitCode = 1;
} finally {
  await browser?.close();
}
