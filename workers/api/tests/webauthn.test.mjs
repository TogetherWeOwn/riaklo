import assert from 'node:assert/strict';
import { test } from 'node:test';
import { verifyAuthentication, verifyRegistration } from '../src/auth/webauthn.mjs';

test('invalid passkey data is refused without an error or a log line', async (t) => {
  const logged = [];
  for (const method of ['debug', 'error', 'info', 'log', 'trace', 'warn']) {
    t.mock.method(console, method, (...args) => logged.push(args));
  }
  const sentinel = 'credential-sentinel';
  const credential = JSON.stringify({
    id: sentinel,
    rawId: sentinel,
    type: 'public-key',
    response: {
      clientDataJSON: sentinel,
      attestationObject: sentinel,
      authenticatorData: sentinel,
      signature: sentinel,
      userHandle: sentinel
    }
  });
  const origin = 'https://account.example.test';
  const rpID = 'account.example.test';
  assert.equal(await verifyRegistration(origin, rpID, 'challenge', credential), null);
  assert.equal(await verifyAuthentication(origin, rpID, 'challenge', credential, sentinel, sentinel, 0), null);
  assert.deepEqual(logged, []);
});
