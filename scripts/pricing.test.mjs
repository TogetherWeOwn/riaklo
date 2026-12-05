import assert from 'node:assert/strict';
import { readFileSync } from 'node:fs';
import test from 'node:test';
import { pricingCatalog } from '../src/lib/server/pricing-catalog.ts';

const fixture = readFileSync(
  new URL('../crates/core/tests/fixtures/billing-test-mode.json', import.meta.url),
  'utf8'
);

test('omits the entire paid catalog unless paid billing is explicitly enabled', () => {
  for (const flag of [undefined, 'false', 'TRUE', ' true', true]) {
    assert.equal(pricingCatalog(fixture, flag), null);
  }
  assert.equal(pricingCatalog(), null);
  assert.throws(() => pricingCatalog(undefined, 'true'));
});

test('publishes the billing fixture with prices, allowances, and app availability', () => {
  const pricing = pricingCatalog(fixture, 'true');
  assert.deepEqual(pricing.bundle, {
    price: '$12.00',
    storage: '250 GB',
    launchedApps: ['Drive'],
    upcomingApps: ['Docs', 'Sheets']
  });
  assert.deepEqual(pricing.drive, {
    name: 'Drive', price: '$6.00', storage: '100 GB', launched: true
  });
  assert.deepEqual(pricing.otherApps.map(({ name, launched }) => [name, launched]), [
    ['Docs', false], ['Sheets', false], ['Mail', false]
  ]);
  assert.equal(pricing.storageRate, '$0.05');
});

test('uses catalog edits for all displayed terms and keeps sub-cent storage rates', () => {
  const input = JSON.parse(fixture);
  input.launched_apps = ['docs', 'sheets'];
  input.bundle.apps = ['drive', 'docs'];
  input.bundle.offer = { monthly_cents: 1599, storage_gb: 512 };
  input.standalone.sheets = { monthly_cents: 899, storage_gb: 42 };
  input.payg_microusd_per_gb_month = 123;
  const pricing = pricingCatalog(JSON.stringify(input), 'true');
  assert.deepEqual(pricing.bundle, {
    price: '$15.99', storage: '512 GB', launchedApps: ['Docs'], upcomingApps: ['Drive']
  });
  assert.equal(pricing.drive.launched, false);
  assert.deepEqual(pricing.otherApps[1], {
    name: 'Sheets', price: '$8.99', storage: '42 GB', launched: true
  });
  assert.equal(pricing.storageRate, '$0.000123');
});

test('fails closed when the catalog is malformed or has invalid display data', () => {
  for (const value of ['{', '{}', fixture.replace('50000', '-1'), fixture.replace('"drive"', '"unknown"')]) {
    assert.throws(() => pricingCatalog(value, 'true'));
  }
});
