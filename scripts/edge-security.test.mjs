import assert from 'node:assert/strict';
import { test } from 'node:test';
import { secureResponse, withinRateLimit } from '../src/lib/edge-security.js';

test('security headers cover documents, redirects and downloads', () => {
  for (const [label, source, expectedReferrer] of [
    ['fallback HTML', { 'content-type': 'text/html' }, 'same-origin'],
    ['redirect', { 'referrer-policy': 'no-referrer' }, 'no-referrer'],
    ['JSON', { 'content-type': 'application/json' }, 'same-origin'],
    ['download', { 'content-security-policy': "default-src 'none'; sandbox" }, 'same-origin']
  ]) {
    const headers = new Headers(source);
    const nonce = secureResponse(headers);
    const policy = headers.get('content-security-policy');
    assert.equal(headers.get('strict-transport-security'), 'max-age=31536000', label);
    assert.equal(headers.get('x-frame-options'), 'DENY', label);
    assert.equal(headers.get('x-content-type-options'), 'nosniff', label);
    assert.equal(headers.get('permissions-policy'), 'camera=(), geolocation=(), microphone=()', label);
    assert.equal(headers.get('referrer-policy'), expectedReferrer, label);
    assert.match(policy, /frame-ancestors 'none'/, label);
    assert.match(policy, /object-src 'none'/, label);
    if (label === 'fallback HTML') {
      assert.ok(nonce);
      assert.ok(policy.includes(`script-src 'nonce-${nonce}' 'strict-dynamic'`));
      assert.equal(headers.get('cache-control'), 'private, no-store');
    } else {
      assert.equal(nonce, undefined, label);
    }
    if (label === 'download') assert.match(policy, /\bsandbox\b/);
  }
});

test('documents reuse the framework script nonce and only allow exact HTTPS form redirect origins', () => {
  const headers = new Headers({
    'content-type': 'text/html',
    'content-security-policy': "script-src 'self' 'nonce-c3Ny'; style-src 'self' 'nonce-c3Ny'; form-action 'self'",
    etag: '"cached"'
  });
  assert.equal(secureResponse(headers, [
    'https://accounts.example.test', 'https://accounts.example.test/path',
    'https://account@another.example.test', 'http://cleartext.example.test', 'invalid'
  ]), 'c3Ny');
  const policy = headers.get('content-security-policy');
  assert.ok(policy.includes("script-src 'nonce-c3Ny' 'strict-dynamic'"));
  assert.ok(policy.includes("style-src 'self' 'nonce-c3Ny'"));
  assert.ok(policy.split('; ').includes("form-action 'self' https://accounts.example.test"));
  assert.ok(policy.includes("connect-src 'self' https://cloudflareinsights.com"));
  assert.ok(!headers.has('etag'));
});

test('an app can allow WebAssembly but no other script source', () => {
  for (const [sources, allowed] of [["'self' 'wasm-unsafe-eval' 'unsafe-eval' https://scripts.example.test", true], ["'self'", false]]) {
    const headers = new Headers({
      'content-type': 'text/html', 'content-security-policy': `script-src ${sources} 'nonce-c3Ny'`
    });
    secureResponse(headers);
    const scripts = headers.get('content-security-policy').split('; ').find((part) => part.startsWith('script-src '));
    assert.equal(scripts, "script-src 'nonce-c3Ny' 'strict-dynamic' 'self' https://static.cloudflareinsights.com"
      + (allowed ? " 'wasm-unsafe-eval'" : ''));
  }
});

test('rate limiting uses the Cloudflare address or the shared fallback and rejects on unavailable bindings', async () => {
  for (const [headers, expectedKey, permitted] of [
    [{ 'CF-Connecting-IP': '192.0.2.1', 'x-forwarded-for': '192.0.2.2' }, 'support:192.0.2.1', true],
    [{ 'CF-Connecting-IP': '2001:db8::1' }, 'support:2001:db8::1', false],
    [{ 'CF-Connecting-IP': ' ' }, 'support:unknown', false],
    [{ 'x-forwarded-for': '192.0.2.2' }, 'support:unknown', false]
  ]) {
    const request = new Request('https://example.test', { headers });
    const binding = { limit: async ({ key }) => {
      assert.equal(key, `example.test:${expectedKey}`);
      return { success: permitted };
    } };
    assert.equal(await withinRateLimit(binding, request, 'support'), permitted);
  }
  const request = new Request('https://example.test');
  await assert.rejects(withinRateLimit(undefined, request), /Rate limiter unavailable/);
  await assert.rejects(withinRateLimit({ limit: async () => { throw new Error('Binding failed'); } }, request), /Binding failed/);
});
