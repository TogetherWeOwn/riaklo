import assert from 'node:assert/strict';
import { readFileSync } from 'node:fs';
import test from 'node:test';
import { acceptTerms, versionOfTerms } from '../src/lib/server/legal/acceptance.ts';
import { isLegalPreview, renderLegal } from '../src/lib/server/legal/render.ts';

const directory = new URL('../src/lib/server/legal/', import.meta.url);
const read = (file) => readFileSync(new URL(file, directory), 'utf8');
const config = { ...JSON.parse(read('preview.json')), APP_NAME: 'Example & Co' };
const privacy = read('privacy.md');
const terms = read('terms.md');

test('hosted drafts require the preview binding and a workers.dev hostname', () => {
  const worker = new URL('https://test.example.workers.dev');
  assert.equal(isLegalPreview(worker, 'true'), true);
  assert.equal(isLegalPreview(worker, 'false'), false);
  assert.equal(isLegalPreview(worker, undefined), false);
  assert.equal(isLegalPreview(new URL('https://account.example.com'), 'true'), false);
  assert.equal(isLegalPreview(new URL('http://127.0.0.1'), undefined), true);
});

test('both drafts render with configured text, semantic headings and a valid privacy policy link', () => {
  const html = renderLegal(privacy, config);
  assert.match(html, /<h1>Example &amp; Co Privacy Policy<\/h1>/);
  assert.match(html, /href="https:\/\/mail\.example\.test\/privacy"/);
  assert.match(html, /<table>/);
  assert.match(renderLegal(terms, config), /href="\/legal\/privacy"/);
});

test('both documents fail closed for each missing legal value', () => {
  for (const key of Object.keys(config)) {
    assert.throws(() => renderLegal(privacy, { ...config, [key]: '' }), new RegExp(key));
  }
});

test('unresolved markers and invalid values fail the same renderer used by the production build', () => {
  for (const marker of ['{UNRECOGNIZED}', '[[BILLING TERMS]]', '[link]({UNKNOWN_URL})']) {
    assert.throws(() => renderLegal(`${terms}\n\n${marker}`, config), /placeholder/i);
  }
  assert.throws(() => renderLegal(privacy, { ...config, EMAIL_PROVIDER: '{VENUE}' }), /EMAIL_PROVIDER/);
  assert.throws(() => renderLegal(privacy, { ...config, KOFRA_MAIL_PRIVACY_URL: 'javascript:alert(1)' }), /KOFRA_MAIL_PRIVACY_URL/);
  assert.match(renderLegal(terms, { ...config, DMCA_AGENT: '<script>hello</script>' }), /&lt;script&gt;hello&lt;\/script&gt;/);
});

test('sign-up accepts only the current version and issues its own UTC timestamp', async () => {
  const current = await versionOfTerms(renderLegal(terms, config));
  const previous = await versionOfTerms(renderLegal(terms, { ...config, SUPPORT_EMAIL: 'older@example.test' }));
  assert.notEqual(current, previous);
  const form = new FormData();
  form.set('termsVersion', current);
  assert.equal(acceptTerms(form, current), undefined);
  form.set('acceptTerms', 'yes');
  form.set('termsVersion', previous);
  assert.equal(acceptTerms(form, current), undefined);
  form.set('termsVersion', current);
  form.set('acceptedAt', '2000-01-01');
  const before = Date.now();
  const record = acceptTerms(form, current);
  assert.equal(record.termsVersion, current);
  assert.ok(Date.parse(record.acceptedAt) >= before && Date.parse(record.acceptedAt) <= Date.now());
  form.append('termsVersion', previous);
  assert.equal(acceptTerms(form, current), undefined);
});
