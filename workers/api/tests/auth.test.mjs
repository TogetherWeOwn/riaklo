import assert from "node:assert/strict";
import { createHash, randomBytes } from "node:crypto";
import { createServer } from "node:http";
import { once } from "node:events";
import { test } from "node:test";
import { chromium, request as createRequest } from "playwright";
import { assertPageSecurity, assertSessions, sessionFixture, sessionPageChecks } from "./session-fixture.mjs";
import { assertDunningJourney } from "./dunning-journey.mjs";
import { assertSuite, suiteFixture } from "./suite-fixture.mjs";
import { assertAccessible, recipient, rumToken, startWorker } from "./worker-harness.mjs";
import { verifyAuthentication, verifyRegistration } from "../src/auth/webauthn.mjs";

test("magic link and passkey issue the same OIDC subject, with one-time grants and logout", { timeout: 240_000 }, async (t) => {
  const relyingParty = createServer((_request, response) => response.end("Synthetic client")).listen(0);
  await once(relyingParty, "listening");
  t.after(() => new Promise((resolve) => relyingParty.close(resolve)));
  const clientOrigin = `http://localhost:${relyingParty.address().port}`;
  const redirect = `${clientOrigin}/callback`;
  const signout = `${clientOrigin}/signed-out`;
  const { issuer, readRows } = await startWorker(t, [{
    id: "staging-client", name: "Staging client",
    redirect_uris: [redirect], post_logout_redirect_uris: [signout],
  }]);
  const browser = await chromium.launch();
  t.after(() => browser.close());
  const context = await browser.newContext({
    ignoreHTTPSErrors: true, viewport: { width: 320, height: 800 }, reducedMotion: "reduce",
  });
  const page = await context.newPage();
  const request = context.request;
  await page.route("https://static.cloudflareinsights.com/**", (route) => route.abort());
  const cdp = await context.newCDPSession(page);
  await cdp.send("WebAuthn.enable");
  await cdp.send("WebAuthn.addVirtualAuthenticator", {
    options: {
      protocol: "ctap2",
      transport: "internal",
      hasResidentKey: true,
      hasUserVerification: true,
      isUserVerified: true,
      automaticPresenceSimulation: true,
    },
  });
  const metadata = await request.get(`${issuer}/.well-known/openid-configuration`);
  assert.equal(metadata.status(), 200, await metadata.text());
  const discovery = await metadata.json();
  for (const [path, status] of [["/signin", 200], ["/signin/confirm", 200], ["/logout", 200], ["/missing", 404]]) {
    const response = await request.get(issuer + path, { maxRedirects: 0 });
    assert.equal(response.status(), status, path);
    assert.match(response.headers()["content-type"], /^text\/html\b/);
    const body = await response.text();
    assert.equal(body.split("static.cloudflareinsights.com/beacon.min.js").length, 2);
    assert.ok(body.includes(`"token":"${rumToken}"`), path);
    if (status >= 400) {
      const requestId = response.headers()["x-request-id"];
      assert.match(requestId, /^[0-9a-f]{32}$/);
      assert.ok(body.includes(`Request ID ${requestId}`), path);
    }
  }
  assert.equal(discovery.issuer, issuer);
  const { keys: [jwk] } = await (await request.get(discovery.jwks_uri)).json();
  const verifyKey = await crypto.subtle.importKey("jwk", jwk, { name: "ECDSA", namedCurve: "P-256" }, false, ["verify"]);
  const verifier = randomBytes(32).toString("base64url");
  const challenge = createHash("sha256").update(verifier).digest("base64url");
  const authorize = new URL(discovery.authorization_endpoint);
  authorize.search = new URLSearchParams({
    client_id: "staging-client", redirect_uri: redirect, response_type: "code",
    scope: "openid", state: "client-state", nonce: "client-nonce",
    code_challenge_method: "S256", code_challenge: challenge,
  });

  const badRedirect = new URL(authorize);
  badRedirect.searchParams.set("redirect_uri", "https://unregistered.example.test/callback");
  const rejected = await request.get(badRedirect.href, { maxRedirects: 0 });
  assert.equal(rejected.status(), 400);
  const rejectedId = rejected.headers()["x-request-id"];
  assert.match(rejectedId, /^[0-9a-f]{32}$/);
  assert.ok((await rejected.text()).includes(`Request ID ${rejectedId}`));
  assert.equal(rejected.headers().location, undefined);

  await assertPageSecurity(await page.goto(authorize.href));
  assert.equal(new URL(page.url()).pathname, "/signin");
  assert.equal(await page.locator("[data-cf-beacon]").count(), 1);
  await assertAccessible(page);
  const uninvited = await page.request.post(`${issuer}/signin/email`, {
    headers: { Origin: issuer }, form: { email: "stranger@example.test" },
  });
  assert.equal(uninvited.status(), 403);
  const refusalId = uninvited.headers()["x-request-id"];
  assert.match(refusalId, /^[0-9a-f]{32}$/);
  const refusal = await uninvited.text();
  assert.ok(refusal.includes("invite-only") && refusal.includes(`Request ID ${refusalId}`));
  assert.deepEqual(readRows("SELECT count(*) AS n FROM accounts"), [{ n: 0 }]);
  assert.deepEqual(readRows("SELECT count(*) AS n FROM magic_links"), [{ n: 0 }]);
  const stranger = await request.get(`${issuer}/cdn-cgi/local/explorer/api/local/email/sending`);
  assert.deepEqual((await stranger.json()).result ?? [], []);
  await page.getByLabel("Email address").fill(recipient);
  const [delivery] = await Promise.all([
    page.waitForResponse((response) => response.url() === `${issuer}/signin/email`),
    page.getByRole("button", { name: "Email me a sign-in link" }).click(),
  ]);
  assert.equal(delivery.status(), 200, await delivery.text());
  await page.getByRole("heading", { name: "Check your inbox" }).waitFor();

  const mailboxUrl = `${issuer}/cdn-cgi/local/explorer/api/local/email/sending`;
  const mailbox = await request.get(mailboxUrl);
  assert.equal(mailbox.status(), 200);
  const { result: [mail] } = await mailbox.json();
  assert.ok(mail, "the Email Service binding delivered the synthetic email");
  const mailDetail = await (await request.get(`${mailboxUrl}?email_id=${encodeURIComponent(mail.messageId)}`)).json();
  const link = mailDetail.result?.text?.match(/https:\/\/localhost:\d+\/signin\/confirm#[\w-]{43}/)?.[0];
  assert.ok(link, "the email contains a magic link");
  const linkToken = new URL(link).hash.slice(1);
  await page.goto(link);
  const consent = page.getByRole("checkbox", { name: "I agree to the Terms of Service." });
  const version = await consent.getAttribute("value");
  assert.match(version, /^[a-f0-9]{64}$/);
  const termsLink = await page.getByRole("link", { name: /Terms of Service/ }).getAttribute("href");
  assert.equal(new URL(termsLink).searchParams.get("version"), version);
  await assertAccessible(page);
  for (const fields of [{}, { terms_version: "old-version" }]) {
    const refused = await request.post(`${issuer}/signin/confirm`, {
      headers: { Origin: issuer }, form: { token: linkToken, ...fields },
    });
    assert.equal(refused.status(), 400);
    assert.equal((await refused.json()).error, "terms_acceptance_required");
    assert.ok(refused.headers()["x-request-id"]);
  }
  const acceptances = () => readRows("SELECT terms_version, accepted_at FROM account_terms_acceptances");
  assert.deepEqual(acceptances(), []);
  const wrongOrigin = await request.post(`${issuer}/signin/confirm`, {
    headers: { Origin: "https://unregistered.example.test" }, form: { token: linkToken },
  });
  assert.equal(wrongOrigin.status(), 403);
  const otherBrowser = await browser.newContext({ ignoreHTTPSErrors: true });
  const unbound = await otherBrowser.request.post(`${issuer}/signin/confirm`, {
    headers: { Origin: issuer }, form: { token: linkToken, terms_version: version },
  });
  assert.equal(unbound.status(), 400);
  await otherBrowser.close();

  await consent.check();
  const before = Math.floor(Date.now() / 1000);
  await page.getByRole("button", { name: "Confirm sign-in" }).click();
  await page.getByRole("heading", { name: "Your account" }).waitFor();
  await assertAccessible(page);
  const records = acceptances();
  assert.equal(records.length, 1);
  assert.equal(records[0].terms_version, version);
  assert.ok(records[0].accepted_at >= before && records[0].accepted_at <= Math.floor(Date.now() / 1000));
  const replay = await request.post(`${issuer}/signin/confirm`, {
    headers: { Origin: issuer }, form: { token: linkToken, terms_version: version },
  });
  assert.equal(replay.status(), 400);
  assert.deepEqual(acceptances(), records);

  await page.getByRole("button", { name: "Add a passkey" }).click();
  await page.getByText("Passkey added.").waitFor();
  await page.getByRole("button", { name: "Continue to Staging client" }).click();
  await page.waitForURL(`${redirect}?*`);

  const exchange = (code, codeVerifier = verifier) => request.post(discovery.token_endpoint, {
    form: {
      client_id: "staging-client", grant_type: "authorization_code", redirect_uri: redirect,
      code, code_verifier: codeVerifier,
    },
  });

  function codeFromCallback() {
    const params = new URL(page.url()).searchParams;
    assert.equal(params.get("state"), "client-state");
    assert.equal(params.get("iss"), issuer);
    assert.ok(params.get("code"));
    return params.get("code");
  }

  async function checkToken(response) {
    assert.equal(response.status(), 200);
    const token = await response.json();
    const [header, claims, signature] = token.id_token.split(".");
    const decode = (segment) => JSON.parse(Buffer.from(segment, "base64url"));
    assert.equal(decode(header).kid, jwk.kid);
    assert.equal(decode(header).alg, "ES256");
    assert.ok(await crypto.subtle.verify(
      { name: "ECDSA", hash: "SHA-256" }, verifyKey,
      Buffer.from(signature, "base64url"), Buffer.from(`${header}.${claims}`),
    ));
    const identity = decode(claims);
    assert.equal(identity.iss, issuer);
    assert.equal(identity.aud, "staging-client");
    assert.equal(identity.nonce, "client-nonce");
    assert.ok(identity.exp > identity.iat);
    assert.ok(identity.sub);
    assert.equal(identity.email, undefined);
    const userinfo = await request.get(discovery.userinfo_endpoint, {
      headers: { Authorization: `Bearer ${token.access_token}` },
    });
    assert.deepEqual(await userinfo.json(), { sub: identity.sub });
    return { token, identity };
  }

  const code = codeFromCallback();
  assert.equal((await exchange(code, randomBytes(32).toString("base64url"))).status(), 400);
  const race = await Promise.all([exchange(code), exchange(code)]);
  assert.deepEqual(race.map((response) => response.status()).sort(), [200, 400]);
  const first = await checkToken(race.find((response) => response.status() === 200));
  const logout = new URL(discovery.end_session_endpoint);
  logout.search = new URLSearchParams({
    post_logout_redirect_uri: signout, id_token_hint: first.token.id_token, state: "signed-out",
  });
  await page.goto(logout.href);
  await page.getByRole("button", { name: "Sign out" }).click();
  await page.waitForURL(`${signout}?state=signed-out`);
  assert.equal((await request.get(discovery.userinfo_endpoint, {
    headers: { Authorization: `Bearer ${first.token.access_token}` },
  })).status(), 401);

  const silent = new URL(authorize);
  silent.searchParams.set("prompt", "none");
  const loggedOut = await request.get(silent.href, { maxRedirects: 0 });
  assert.equal(new URL(loggedOut.headers().location).searchParams.get("error"), "login_required");

  await page.goto(authorize.href);
  await page.getByRole("button", { name: "Sign in with a passkey" }).click();
  await page.getByRole("heading", { name: "Your account" }).waitFor();
  await page.getByRole("button", { name: "Continue to Staging client" }).click();
  await page.waitForURL(`${redirect}?*`);
  const second = await checkToken(await exchange(codeFromCallback()));
  assert.equal(second.identity.sub, first.identity.sub);
  const sessionList = await request.get(`${issuer}/api/sessions`);
  assert.equal(sessionList.status(), 200);
  const { sessions: [current] } = await sessionList.json();
  assert.match(current.device, /^Chrome/);
  assert.equal(current.current, true);
});

test("manage sessions, rotate or revoke app grants, and deliver closure events", { timeout: 240_000 }, async (t) => {
  const fixture = sessionFixture();
  const { issuer, readRows } = await startWorker(t, fixture.clients, fixture);
  const request = await createRequest.newContext({ ignoreHTTPSErrors: true });
  const browser = await chromium.launch();
  t.after(() => request.dispose());
  t.after(() => browser.close());
  await assertSessions(request, issuer, fixture, sessionPageChecks(browser, issuer, true));
  const rows = (...subs) => subs.sort().map((sub) => ({ sub }));
  assert.deepEqual(readRows("SELECT sub FROM account_tombstones ORDER BY sub"), rows(fixture.sub, fixture.undatedSub));
  assert.deepEqual(readRows("SELECT sub FROM accounts ORDER BY sub"), rows(fixture.otherSub, fixture.windowedSub));
  assert.deepEqual(readRows(`SELECT sub FROM account_closures WHERE sub = '${fixture.sub}'`), []);
});

test("the suite shell isolates and confirms member caps while preserving exports", { timeout: 240_000 }, async (t) => {
  const fixture = suiteFixture();
  const { issuer } = await startWorker(t, fixture.clients, fixture);
  const request = await createRequest.newContext({ ignoreHTTPSErrors: true });
  t.after(() => request.dispose());
  await assertSuite(request, issuer, fixture, fixture.execute, rumToken);
});

test("the failed-renewal journey: retries, grace, read-only with exports kept, recovery and webhook replays", { timeout: 240_000 }, async (t) => {
  const fixture = suiteFixture();
  const { issuer, readRows } = await startWorker(t, fixture.clients, fixture);
  const request = await createRequest.newContext({ ignoreHTTPSErrors: true });
  t.after(() => request.dispose());
  await assertDunningJourney(request, issuer, fixture, fixture.execute, readRows);
});

test("invalid passkey data is refused without an error or a log line", async (t) => {
  const logged = [];
  for (const method of ["debug", "error", "info", "log", "trace", "warn"]) {
    t.mock.method(console, method, (...args) => logged.push(args));
  }
  const sentinel = "credential-sentinel";
  const credential = JSON.stringify({
    id: sentinel,
    rawId: sentinel,
    type: "public-key",
    response: {
      clientDataJSON: sentinel,
      attestationObject: sentinel,
      authenticatorData: sentinel,
      signature: sentinel,
      userHandle: sentinel,
    },
  });
  const origin = "https://account.example.test";
  const rpID = "account.example.test";
  assert.equal(await verifyRegistration(origin, rpID, "challenge", credential), null);
  assert.equal(await verifyAuthentication(origin, rpID, "challenge", credential, sentinel, sentinel, 0), null);
  assert.deepEqual(logged, []);
});
