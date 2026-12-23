import assert from "node:assert/strict";
import { createHash, randomBytes } from "node:crypto";

const token = () => randomBytes(32).toString("base64url");
const digest = (value) => createHash("sha256").update(value).digest("base64url");
const redirect = "https://fixture.example.test/callback";
const client = "staging-client";
const otherClient = "other-fixture";

export async function assertPageSecurity(response) {
  const headers = response.headers();
  const policy = headers["content-security-policy"];
  const nonce = policy.match(/script-src 'nonce-([^']+)' 'strict-dynamic'/)[1];
  assert.match(policy, /frame-ancestors 'none'/);
  assert.match(policy, /connect-src 'self' https:\/\/cloudflareinsights\.com/);
  assert.equal(headers["strict-transport-security"], "max-age=31536000");
  assert.equal(headers["x-frame-options"], "DENY");
  assert.equal(headers["x-content-type-options"], "nosniff");
  assert.equal(headers["permissions-policy"], "camera=(), geolocation=(), microphone=()");
  assert.equal(headers["referrer-policy"], "same-origin");
  const scripts = [...(await response.text()).matchAll(/<script\b[^>]*>/g)].map(([tag]) => tag);
  assert.ok(scripts.some((tag) => tag.includes("beacon.min.js")));
  assert.ok(scripts.every((tag) => tag.includes(`nonce="${nonce}"`)));
}

export function sessionFixture() {
  const sub = token();
  const otherSub = token();
  const undatedSub = token();
  const windowedSub = token();
  const cookies = Array.from({ length: 5 }, token);
  const keys = { publisher: token(), consumers: { [client]: token(), [otherClient]: token() } };
  const time = Math.floor(Date.now() / 1000);
  const sql = [
    `INSERT INTO accounts VALUES ('${sub}', 'member@example.test', ${time}),
       ('${otherSub}', 'other@example.test', ${time});`,
    ...cookies.map((cookie, index) => {
      const expiration = time + (index === 4 ? -1 : 7200);
      const owner = index === 3 ? otherSub : sub;
      const hash = digest(cookie);
      const session = `INSERT INTO auth_sessions VALUES ('${hash}', '${owner}', ${time - 300}, ${expiration});`;
      if (index === 2) return session;
      return `${session}
        INSERT INTO session_details VALUES ('${hash}', lower(hex(randomblob(16))),
          'Browser ${index + 1}', ${time - 300});`;
    }),
  ].join("\n");
  const clients = [client, otherClient].map((id) => ({
    id, name: "Synthetic client", redirect_uris: [redirect], allow_refresh: true,
  }));
  return { sub, otherSub, undatedSub, windowedSub, cookies, keys, time, sql, clients };
}

export async function assertSessions(request, issuer, fixture, page) {
  const { cookies, keys, sub, otherSub, undatedSub, windowedSub, time } = fixture;
  const [current, revoked, remaining, stranger, expired] = cookies;
  const cookie = (value) => ({ Cookie: `__Host-session=${value}` });
  const auth = (value) => ({ Authorization: `Bearer ${value}` });
  const origin = { Origin: issuer };
  const get = (path, session) => request.get(issuer + path, { headers: session ? cookie(session) : {} });
  const post = (path, form, headers = {}) => request.post(issuer + path, { form, headers });
  const status = (response, expected) => assert.equal(response.status(), expected);
  async function error(response, expected, code) {
    if (response.status() !== expected) {
      assert.equal(response.status(), expected, `${response.url()} returned ${(await response.text()).slice(0, 240)}`);
    }
    const body = await response.json();
    assert.equal(body.error, code);
    assert.ok(body.request_id);
    assert.equal(body.request_id, response.headers()["x-request-id"]);
  }
  async function list(session) {
    const response = await get("/api/sessions", session);
    status(response, 200);
    assert.equal(response.headers()["cache-control"], "no-store");
    return response.json();
  }
  async function authorize(session) {
    const verifier = token();
    const params = new URLSearchParams({
      client_id: client, redirect_uri: redirect, response_type: "code",
      scope: "openid", prompt: "none", code_challenge_method: "S256",
      code_challenge: digest(verifier),
    });
    const response = await request.get(`${issuer}/authorize?${params}`, {
      headers: cookie(session), maxRedirects: 0,
    });
    status(response, 303);
    return { params: new URL(response.headers().location).searchParams, verifier };
  }
  const exchange = ({ params, verifier }) => post("/token", {
    client_id: client, grant_type: "authorization_code", redirect_uri: redirect,
    code: params.get("code"), code_verifier: verifier,
  });
  const refresh = (value, id = client) => post("/token", {
    client_id: id, grant_type: "refresh_token", refresh_token: value,
  });
  const userinfo = (access) => request.get(issuer + "/userinfo", { headers: auth(access) });
  const withSession = { ...cookie(current), ...origin };

  await error(await get("/api/sessions"), 401, "session_required");
  await error(await get("/api/sessions", expired), 401, "session_required");
  const { csrf_token, sessions } = await list(current);
  const [here] = sessions;
  const target = sessions.find((session) => session.device === "Browser 2");
  assert.deepEqual(sessions.map(({ device }) => device).sort(), ["Browser 1", "Browser 2", "Unknown browser"]);
  assert.equal(here.device, "Browser 1");
  assert.equal(here.created_at, time - 300);
  assert.ok(here.last_seen_at >= time);
  assert.equal(here.current, true);
  assert.ok(sessions.slice(1).every((session) => !session.current));
  assert.deepEqual(Object.keys(here).sort(), ["created_at", "current", "device", "id", "last_seen_at"]);
  const unrelated = (await list(stranger)).sessions[0];

  await error(await post("/api/sessions/revoke", { session_id: target.id, csrf_token }, {
    ...cookie(current), Origin: "https://unregistered.example.test",
  }), 403, "invalid_origin");
  await error(await post("/api/sessions/revoke", { session_id: target.id }, withSession), 403, "invalid_csrf");
  await error(await post("/api/sessions/revoke", { session_id: unrelated.id, csrf_token }, withSession), 404, "session_not_found");

  const redeemed = await exchange(await authorize(revoked));
  status(redeemed, 200);
  const tokens = await redeemed.json();
  assert.ok(tokens.refresh_token);
  await error(await refresh(tokens.refresh_token, otherClient), 400, "invalid_grant");
  const rotation = await refresh(tokens.refresh_token);
  status(rotation, 200);
  const rotated = await rotation.json();
  assert.notEqual(rotated.refresh_token, tokens.refresh_token);
  assert.deepEqual(await (await userinfo(rotated.access_token)).json(), { sub });
  const outstanding = await authorize(revoked);

  await page.revoke(current, target.device);

  await error(await get("/api/sessions", revoked), 401, "session_required");
  await error(await exchange(outstanding), 400, "invalid_grant");
  await error(await userinfo(rotated.access_token), 401, "invalid_token");
  await error(await refresh(rotated.refresh_token), 400, "invalid_grant");
  assert.equal((await authorize(revoked)).params.get("error"), "login_required");
  assert.equal((await list(current)).sessions.length, 2);

  const firstFamily = await (await exchange(await authorize(remaining))).json();
  const secondFamily = await (await exchange(await authorize(remaining))).json();
  const replacement = await (await refresh(firstFamily.refresh_token)).json();
  await error(await refresh(firstFamily.refresh_token), 400, "invalid_grant");
  await error(await refresh(replacement.refresh_token), 400, "invalid_grant");
  const active = await refresh(secondFamily.refresh_token);
  status(active, 200);
  const otherDevice = await active.json();
  const thisDevice = await (await exchange(await authorize(current))).json();
  const memberClosurePage = "/account/close";
  const memberClose = (form) => request.post(issuer + memberClosurePage, {
    form, headers: withSession, maxRedirects: 0,
  });
  const appSession = () => request.get(issuer + "/api/v1/account-session", {
    headers: auth(thisDevice.access_token),
  });
  const appClosures = "/api/v1/account-closures";
  const driveHeaders = auth(keys.consumers[client]);
  const downloadWindow = 30 * 86400;
  const deliveries = async (id = client) => {
    const response = await request.get(issuer + appClosures, { headers: auth(keys.consumers[id]) });
    status(response, 200);
    return (await response.json()).closures;
  };
  const open = await appSession();
  status(open, 200);
  const openAccount = await open.json();
  assert.equal(openAccount.sub, sub);
  assert.match(openAccount.account_id, /^[a-f0-9]{64}$/);
  assert.equal(openAccount.delete_after, null);
  const confirmPage = await get(memberClosurePage, current);
  status(confirmPage, 200);
  const confirmHtml = await confirmPage.text();
  assert.match(confirmHtml, /For 30 days you can still sign in to open, download and export your files/);
  const closeCsrf = confirmHtml.match(/name="csrf_token" value="([^"]+)"/)[1];
  const refused = await memberClose({ confirm: "close", csrf_token });
  status(refused, 403);
  assert.ok((await refused.text()).includes(refused.headers()["x-request-id"]));
  status(await memberClose({ confirm: "close", csrf_token: closeCsrf }), 303);
  status(await memberClose({ confirm: "close", csrf_token: closeCsrf }), 303);
  const closingPage = await get(memberClosurePage, current);
  status(closingPage, 200);
  const closingHtml = await closingPage.text();
  const shownDeadline = Date.parse(closingHtml.match(/<time datetime="([\d-]+)">/)[1]);
  assert.ok(Math.abs(shownDeadline - (Date.now() + 30 * 86_400_000)) <= 86_400_000);
  const [delivery] = await deliveries();
  assert.equal(delivery.phase, "window");
  assert.equal(delivery.account_id, openAccount.account_id);
  assert.ok(Math.abs(delivery.account_closed_at - Math.floor(Date.now() / 1000)) < 60);
  assert.equal(delivery.delete_after, delivery.account_closed_at + downloadWindow);
  assert.deepEqual(await (await appSession()).json(), { ...openAccount, delete_after: delivery.delete_after });
  assert.deepEqual(await (await request.get(issuer + "/api/account-closures", { headers: driveHeaders })).json(), { closures: [] });
  await error(await post("/api/account-closures", { sub }, auth(keys.publisher)), 409, "download_window_active");
  status(await post(appClosures + "/ack", { phase: "purge", id: delivery.id }, driveHeaders), 204);
  assert.deepEqual(await deliveries(), [delivery]);
  status(await post(appClosures + "/ack", { phase: "window", id: delivery.id }, driveHeaders), 204);
  assert.deepEqual(await deliveries(), []);
  await page.revokeAll();
  for (const [session, tok] of [[current, thisDevice], [remaining, otherDevice]]) {
    await error(await get("/api/sessions", session), 401, "session_required");
    await error(await refresh(tok.refresh_token), 400, "invalid_grant");
    await error(await userinfo(tok.access_token), 401, "invalid_token");
  }
  await error(await appSession(), 401, "invalid_token");
  assert.equal((await list(stranger)).sessions.length, 1);

  if (fixture.expireClosure) {
    fixture.expireClosure();
    status(await request.get(issuer + "/__scheduled"), 200);
    const [purge] = await deliveries();
    assert.equal(purge.phase, "purge");
    assert.equal(purge.id, delivery.id);
    assert.equal(purge.account_id, delivery.account_id);
    assert.ok(purge.delete_after <= Math.floor(Date.now() / 1000));
    assert.equal(purge.account_closed_at, purge.delete_after - downloadWindow);
    status(await request.get(issuer + "/__scheduled"), 200);
    assert.deepEqual(await deliveries(), [purge]);
    status(await post(appClosures + "/ack", { phase: "purge", id: purge.id }, driveHeaders), 204);
    assert.deepEqual(await deliveries(), []);
    const [undated, missedWindow] = await deliveries(otherClient);
    assert.deepEqual(missedWindow, purge);
    assert.equal(undated.id, undatedSub);
    assert.ok(!("account_closed_at" in undated), "an unknown closure date is left out, not null or guessed");
    fixture.holdPurges(100);
    const polls = [await deliveries(otherClient), await deliveries(otherClient)];
    assert.deepEqual(polls.map((page) => page.length), [100, 100]);
    assert.ok(!polls[0].some(({ id }) => id === purge.id));
    assert.deepEqual(polls[1].find(({ id }) => id === purge.id), purge, "held purges cannot block a later one");
    assert.equal(new Set(polls.flat().map(({ id }) => id)).size, 102, "every held purge is still delivered");
    fixture.dropHeldPurges();
    for (const { id } of [undated, purge]) {
      status(await post("/api/account-closures/ack", { id }, auth(keys.consumers[otherClient])), 204);
    }
  }

  const closurePath = "/api/account-closures";
  const publish = (key = keys.publisher, form = {}) => post(closurePath, { sub: otherSub, ...form }, auth(key));
  const pending = async (id) => {
    const response = await request.get(issuer + closurePath, { headers: auth(keys.consumers[id]) });
    status(response, 200);
    return (await response.json()).closures;
  };
  const ack = (id, key) => post(closurePath + "/ack", { id }, auth(keys.consumers[key]));
  await error(await publish(keys.consumers[client]), 401, "invalid_token");
  await error(await request.get(issuer + closurePath, { headers: auth(keys.publisher) }), 401, "invalid_token");
  const now = Math.floor(Date.now() / 1000);
  for (const account_closed_at of ["", "0", "soon", now + 3600, now * 1000]) {
    await error(await publish(undefined, { account_closed_at }), 400, "invalid_account_closed_at");
  }
  const strangerTokens = await (await exchange(await authorize(stranger))).json();
  const published = await publish();
  status(published, 202);
  const event = await published.json();
  assert.equal(event.sub, otherSub);
  assert.equal(event.account_closed_at, event.closed_at);
  assert.deepEqual(await (await publish()).json(), event);
  assert.deepEqual(await (await publish(undefined, { account_closed_at: now - downloadWindow })).json(), event);
  const [immediate] = await deliveries();
  assert.deepEqual([immediate.account_closed_at, immediate.delete_after], [event.closed_at, event.closed_at]);
  await error(await get("/api/sessions", stranger), 401, "session_required");
  await error(await userinfo(strangerTokens.access_token), 401, "invalid_token");
  await error(await refresh(strangerTokens.refresh_token), 400, "invalid_grant");
  assert.deepEqual(await pending(client), [event]);
  assert.deepEqual(await pending(otherClient), [event]);
  status(await ack(event.id, client), 204);
  status(await ack(event.id, client), 204);
  assert.deepEqual(await (await publish()).json(), event);
  assert.deepEqual(await pending(client), []);
  assert.deepEqual(await pending(otherClient), [event]);
  status(await ack(event.id, otherClient), 204);
  assert.deepEqual(await pending(otherClient), []);

  if (fixture.expireClosure) {
    const account_closed_at = now - downloadWindow;
    const windowed = await publish(undefined, { sub: windowedSub, account_closed_at });
    status(windowed, 202);
    const [delivered] = await deliveries();
    assert.deepEqual([delivered.phase, delivered.account_closed_at], ["purge", account_closed_at]);
    assert.ok(delivered.delete_after >= now);
    assert.deepEqual(await (await publish(undefined, { sub: windowedSub })).json(), await windowed.json());
  }
}

export function sessionPageChecks(browser, issuer, ignoreHTTPSErrors = false) {
  let context;
  let page;
  return {
    async revoke(current, target) {
      context = await browser.newContext({ ignoreHTTPSErrors, javaScriptEnabled: false });
      await context.addCookies([{
        name: "__Host-session", value: current, url: issuer,
        secure: true, httpOnly: true, sameSite: "Lax",
      }]);
      page = await context.newPage();
      await page.route("https://static.cloudflareinsights.com/**", (route) => route.abort());
      const account = await page.goto(issuer);
      assert.equal(account.status(), 200);
      const [sessions] = await Promise.all([
        page.waitForResponse(issuer + "/account/sessions"),
        page.getByRole("link", { name: "Manage sessions" }).click(),
      ]);
      await assertPageSecurity(sessions);
      await page.getByRole("heading", { name: "Active sessions" }).waitFor();
      assert.equal(page.url(), issuer + "/account/sessions");
      assert.equal(await page.locator("[data-cf-beacon]").count(), 1);
      assert.ok(await page.locator("style").count());
      assert.equal(await page.locator("time[datetime]").count(), 6);
      await page.getByRole("button", { name: "Sign out this session " + target }).click();
      await page.getByRole("heading", { name: target }).waitFor({ state: "detached" });

      const invalid = await context.request.post(issuer + "/account/sessions/revoke", {
        headers: { Origin: issuer }, form: { session_id: "invalid" },
      });
      assert.equal(invalid.status(), 403);
      const ref = invalid.headers()["x-request-id"];
      assert.ok(ref);
      assert.ok((await invalid.text()).includes("Request ID " + ref));
    },
    async revokeAll() {
      const [response] = await Promise.all([
        page.waitForResponse((response) => response.url() === issuer + "/account/sessions/revoke-all"),
        page.getByRole("button", { name: "Sign out everywhere" }).click(),
      ]);
      assert.equal(response.status(), 303);
      assert.match(await response.headerValue("set-cookie"), /__Host-session=;.*Max-Age=0/);
      await page.waitForURL(issuer + "/signin");
      await context.close();
    },
  };
}
