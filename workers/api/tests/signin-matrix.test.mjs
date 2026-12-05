// Synthetic sign-in matrix: ten scenarios on three browser profiles, thirty runs.
// A run passes when the member ends signed in using only the retry the page
// offered, and every failure the page showed named its step, offered a retry and
// carried the request ID the Worker returned. Set SIGNIN_MATRIX_REPORT to write
// the JSON report; SIGNIN_MATRIX_MODE=measure reports without asserting.
import assert from "node:assert/strict";
import { writeFile } from "node:fs/promises";
import { createHash, randomBytes } from "node:crypto";
import { test } from "node:test";
import { chromium, devices, request as createRequest } from "playwright";
import { recipient, startWorker } from "./worker-harness.mjs";

const REQUIRED_RATE = 0.99;
const RETRY = /try again|new (sign-in )?link|send (me )?(a )?new|sign in again|start (sign-in )?again|reload|retry/i;

function mobile(name) {
  const { defaultBrowserType: _ignored, ...descriptor } = devices[name];
  return descriptor;
}

const PROFILES = [
  { name: "desktop-chrome", context: { viewport: { width: 1280, height: 800 } } },
  { name: "mobile-chrome", context: mobile("Pixel 7") },
  // Chromium emulates the Safari user agent and viewport. WebKit has no virtual
  // authenticator, so the passkey scenarios share one engine across profiles.
  { name: "mobile-safari-ua", context: mobile("iPhone 15") },
];

const SCENARIOS = [
  ["email-link", emailLink],
  ["passkey", passkey],
  ["expired-link", expiredLink],
  ["second-device", secondDevice],
  ["replayed-link", replayedLink],
  ["stale-flow-passkey", staleFlowPasskey],
  ["stale-passkey", stalePasskey],
  ["passkey-cancelled", passkeyCancelled],
  ["offline-confirm", offlineConfirm],
  ["rate-limited-confirm", rateLimitedConfirm],
];

test("thirty synthetic sign-ins recover from every failure with a step, a retry and a request ID", { timeout: 1_800_000 }, async (t) => {
  const redirect = "http://localhost:4173/callback";
  const { issuer, readRows } = await startWorker(t, [{
    id: "staging-client", name: "Staging client",
    redirect_uris: [redirect], post_logout_redirect_uris: ["http://localhost:4173/signed-out"],
  }]);
  const browser = await chromium.launch();
  t.after(() => browser.close());
  const mailbox = `${issuer}/cdn-cgi/local/explorer/api/local/email/sending`;
  const mail = await createRequest.newContext({ ignoreHTTPSErrors: true });
  t.after(() => mail.dispose());
  const seen = new Set();

  async function newLink() {
    for (let attempt = 0; attempt < 40; attempt += 1) {
      const { result } = await (await mail.get(mailbox)).json();
      const fresh = result.find((item) => !seen.has(item.messageId));
      if (fresh) {
        seen.add(fresh.messageId);
        const detail = await (await mail.get(`${mailbox}?email_id=${encodeURIComponent(fresh.messageId)}`)).json();
        const link = detail.result?.text?.match(/https:\/\/localhost:\d+\/signin\/confirm#[\w-]{43}/)?.[0];
        assert.ok(link, "the email contains a magic link");
        return link;
      }
      await new Promise((resolve) => setTimeout(resolve, 250));
    }
    assert.fail("no sign-in email arrived");
  }

  // The Worker limits sign-in requests per connecting address, and thirty runs
  // from one address exceed that limit within a minute. Each run gets its own
  // documentation-range address so the matrix measures failures, not its own load.
  let address = "192.0.2.1";
  async function open(profile) {
    const context = await browser.newContext({
      ignoreHTTPSErrors: true,
      reducedMotion: "reduce",
      extraHTTPHeaders: { "CF-Connecting-IP": address },
      ...profile.context,
    });
    await context.route("https://static.cloudflareinsights.com/**", (route) => route.abort());
    await context.route(`${redirect}**`, (route) => route.fulfill({ body: "Synthetic client" }));
    const page = await context.newPage();
    page.responses = [];
    page.on("response", (response) => {
      if (response.status() >= 400) {
        page.responses.push({ url: response.url(), status: response.status(), id: response.headers()["x-request-id"] });
      }
    });
    return { context, page, failures: [], profile };
  }

  const scenarioContext = (run) => ({
    issuer, readRows, newLink, open, run,
    sql: (statement) => readRows(statement),
  });

  const report = [];
  for (const profile of PROFILES) {
    for (const [name, scenario] of SCENARIOS) {
      const started = Date.now();
      readRows("DELETE FROM email_limits");
      readRows("DELETE FROM passkeys");
      readRows("DELETE FROM auth_sessions");
      address = `192.0.2.${report.length + 1}`;
      const run = { scenario: name, profile: profile.name, signedIn: false, failures: [], error: null };
      const opened = [];
      const track = async () => {
        const session = await open(profile);
        opened.push(session);
        return session;
      };
      try {
        const env = scenarioContext(run);
        env.open = track;
        await scenario(env);
      } catch (error) {
        run.error = String(error?.message ?? error).replace(/\s+/g, " ").slice(0, 400);
      } finally {
        await Promise.all(opened.map((session) => session.context.close()));
      }
      run.passed = run.signedIn && !run.error && run.failures.every((failure) => failure.step && failure.retry && failure.requestId);
      run.limited = opened.reduce((sum, session) => sum + session.page.responses.filter((response) => response.status === 429).length, 0);
      run.seconds = Math.round((Date.now() - started) / 100) / 10;
      report.push(run);
    }
  }

  const signedIn = report.filter((run) => run.signedIn).length;
  const passed = report.filter((run) => run.passed).length;
  const failures = report.flatMap((run) => run.failures);
  const summary = {
    runs: report.length,
    signedIn,
    signInSuccess: signedIn / report.length,
    passed,
    passRate: passed / report.length,
    failuresShown: failures.length,
    withStep: failures.filter((failure) => failure.step).length,
    withRetry: failures.filter((failure) => failure.retry).length,
    withRequestId: failures.filter((failure) => failure.requestId).length,
  };
  console.log(`SIGNIN_MATRIX ${JSON.stringify(summary)}`);
  for (const run of report.filter((entry) => !entry.passed)) console.log(`SIGNIN_MATRIX_FAIL ${JSON.stringify(run)}`);
  if (process.env.SIGNIN_MATRIX_REPORT) {
    await writeFile(process.env.SIGNIN_MATRIX_REPORT, JSON.stringify({ summary, report }, null, 2));
  }
  assert.equal(report.length, 30);
  if (process.env.SIGNIN_MATRIX_MODE !== "measure") {
    assert.ok(summary.passRate >= REQUIRED_RATE, `sign-in matrix passed ${passed}/30: ${JSON.stringify(report.filter((run) => !run.passed))}`);
  }
});

function authorizeUrl(issuer) {
  const verifier = randomBytes(32).toString("base64url");
  const url = new URL("/authorize", issuer);
  url.search = new URLSearchParams({
    client_id: "staging-client", redirect_uri: "http://localhost:4173/callback", response_type: "code",
    scope: "openid", state: "matrix", nonce: "matrix",
    code_challenge_method: "S256", code_challenge: createHash("sha256").update(verifier).digest("base64url"),
  });
  return url.href;
}

async function start(env, session) {
  await session.page.goto(authorizeUrl(env.issuer));
  await session.page.getByRole("heading", { name: "Sign in" }).waitFor();
}

async function requestLink(env, session) {
  env.sql("DELETE FROM email_limits");
  await session.page.getByLabel("Email address").fill(recipient);
  await session.page.getByRole("button", { name: "Email me a sign-in link" }).click();
  await session.page.getByRole("heading", { name: "Check your inbox" }).waitFor();
  return env.newLink();
}

async function openLink(session, link) {
  await session.page.goto(link);
  await session.page.getByRole("checkbox", { name: "I agree to the Terms of Service." }).check();
}

// Wait for the account page or for the page to show a failure.
async function outcome(session) {
  const { page } = session;
  await page.waitForFunction(() => {
    const status = document.querySelector("#status")?.textContent.trim();
    const heading = document.querySelector("h1")?.textContent;
    return Boolean(status) || heading === "Your account" || heading === "Something went wrong";
  }, null, { timeout: 15_000 });
  const heading = await page.locator("h1").first().textContent();
  if (heading === "Your account") return { ok: true };
  return { ok: false, failure: await inspectFailure(session) };
}

async function inspectFailure(session) {
  const { page } = session;
  const seen = await page.evaluate((retry) => {
    const main = document.querySelector("main");
    const matcher = new RegExp(retry.source, retry.flags);
    const controls = [...main.querySelectorAll("a[href], button")]
      .filter((element) => !element.hidden && !element.disabled && matcher.test(element.textContent));
    return {
      text: main.innerText,
      step: main.querySelector("[data-failure-step]")?.textContent.trim() || null,
      retry: controls.map((element) => element.textContent.trim())[0] ?? null,
    };
  }, { source: RETRY.source, flags: RETRY.flags });
  const shown = seen.text.match(/Request ID ([0-9a-f]{32})/i)?.[1] ?? null;
  const last = page.responses.at(-1);
  const failure = {
    step: seen.step,
    retry: seen.retry,
    requestId: shown && (!last?.id || last.id === shown) ? shown : null,
    text: seen.text.replace(/\s+/g, " ").slice(0, 200),
  };
  session.failures.push(failure);
  return failure;
}

// Use the retry the page offered. Without one the member would have to find the
// way back themselves, so the run falls back to the sign-in page.
async function retry(env, session, failure) {
  if (failure.retry) {
    await session.page.locator("main").getByText(failure.retry, { exact: true }).first().click();
  } else {
    await session.page.goto(authorizeUrl(env.issuer));
  }
  await session.page.waitForLoadState("domcontentloaded");
}

// The failure must name the actual cause, not a generic message.
function cause(result, pattern) {
  assert.match(result.failure.text, pattern);
}

function record(env, session) {
  env.run.failures.push(...session.failures);
}

async function finish(env, session) {
  await session.page.goto(env.issuer + "/");
  env.run.signedIn = (await session.page.locator("h1").first().textContent()) === "Your account";
  record(env, session);
}

async function signInByEmail(env, session) {
  await start(env, session);
  await openLink(session, await requestLink(env, session));
  await session.page.getByRole("button", { name: "Confirm sign-in" }).click();
  const result = await outcome(session);
  assert.ok(result.ok, "email sign-in should succeed");
}

async function emailLink(env) {
  const session = await env.open();
  await signInByEmail(env, session);
  await finish(env, session);
}

async function authenticator(session) {
  const cdp = await session.context.newCDPSession(session.page);
  await cdp.send("WebAuthn.enable");
  await cdp.send("WebAuthn.addVirtualAuthenticator", {
    options: {
      protocol: "ctap2", transport: "internal", hasResidentKey: true, hasUserVerification: true,
      isUserVerified: true, automaticPresenceSimulation: true,
    },
  });
}

async function enrol(env) {
  const session = await env.open();
  await authenticator(session);
  await signInByEmail(env, session);
  await session.page.getByRole("button", { name: "Add a passkey" }).click();
  await session.page.getByText("Passkey added.").waitFor();
  await session.page.goto(env.issuer + "/logout");
  await session.page.getByRole("button", { name: "Sign out" }).click();
  await session.page.getByRole("heading", { name: "Signed out" }).waitFor();
  session.failures.length = 0;
  return session;
}

async function usePasskey(session) {
  await session.page.getByRole("button", { name: "Sign in with a passkey" }).click();
  return outcome(session);
}

async function passkey(env) {
  const session = await enrol(env);
  await start(env, session);
  assert.ok((await usePasskey(session)).ok, "passkey sign-in should succeed");
  await finish(env, session);
}

async function expiredLink(env) {
  const session = await env.open();
  await start(env, session);
  const link = await requestLink(env, session);
  env.sql("UPDATE magic_links SET expires_at = unixepoch() - 1");
  await openLink(session, link);
  await session.page.getByRole("button", { name: "Confirm sign-in" }).click();
  const result = await outcome(session);
  assert.ok(!result.ok, "an expired link must not sign in");
  cause(result, /expired/);
  await retry(env, session, result.failure);
  await session.page.getByLabel("Email address").waitFor();
  await openLink(session, await requestLink(env, session));
  await session.page.getByRole("button", { name: "Confirm sign-in" }).click();
  assert.ok((await outcome(session)).ok, "a new link should sign in");
  await finish(env, session);
}

async function secondDevice(env) {
  const first = await env.open();
  await start(env, first);
  const link = await requestLink(env, first);
  const second = await env.open();
  await openLink(second, link);
  await second.page.getByRole("button", { name: "Confirm sign-in" }).click();
  const result = await outcome(second);
  assert.ok(!result.ok, "a link opened on another device must not sign in");
  cause(result, /another browser or device/);
  await retry(env, second, result.failure);
  await second.page.getByLabel("Email address").waitFor();
  await openLink(second, await requestLink(env, second));
  await second.page.getByRole("button", { name: "Confirm sign-in" }).click();
  assert.ok((await outcome(second)).ok, "the second device should sign in with its own link");
  await finish(env, second);
  record(env, first);
}

async function replayedLink(env) {
  const session = await env.open();
  await start(env, session);
  const link = await requestLink(env, session);
  await openLink(session, link);
  await session.page.getByRole("button", { name: "Confirm sign-in" }).click();
  assert.ok((await outcome(session)).ok, "the first use of the link should sign in");
  await openLink(session, link);
  await session.page.getByRole("button", { name: "Confirm sign-in" }).click();
  const result = await outcome(session);
  assert.ok(!result.ok, "a used link must not sign in again");
  cause(result, /already used/);
  await finish(env, session);
}

async function staleFlowPasskey(env) {
  const session = await enrol(env);
  await start(env, session);
  env.sql("UPDATE signin_flows SET expires_at = unixepoch() - 1");
  const result = await usePasskey(session);
  assert.ok(!result.ok, "a passkey on an expired page must not sign in");
  cause(result, /sign-in page has expired/);
  await retry(env, session, result.failure);
  await session.page.getByRole("heading", { name: "Sign in" }).waitFor();
  assert.ok((await usePasskey(session)).ok, "the passkey should work after the retry");
  await finish(env, session);
}

async function stalePasskey(env) {
  const session = await enrol(env);
  await start(env, session);
  env.sql("DELETE FROM passkeys");
  const result = await usePasskey(session);
  assert.ok(!result.ok, "a removed passkey must not sign in");
  cause(result, /not registered/);
  await retry(env, session, result.failure);
  await session.page.getByLabel("Email address").waitFor();
  await openLink(session, await requestLink(env, session));
  await session.page.getByRole("button", { name: "Confirm sign-in" }).click();
  assert.ok((await outcome(session)).ok, "the email link should sign in");
  await finish(env, session);
}

async function passkeyCancelled(env) {
  const session = await enrol(env);
  await start(env, session);
  await session.page.evaluate(() => {
    const original = navigator.credentials.get.bind(navigator.credentials);
    navigator.credentials.get = async () => {
      navigator.credentials.get = original;
      throw new DOMException("cancelled", "NotAllowedError");
    };
  });
  const result = await usePasskey(session);
  assert.ok(!result.ok, "a cancelled passkey prompt must not sign in");
  cause(result, /cancelled/);
  assert.ok(await session.page.getByRole("button", { name: "Sign in with a passkey" }).isEnabled(), "the passkey button stays usable");
  assert.ok((await usePasskey(session)).ok, "the passkey should work when tried again");
  await finish(env, session);
}

async function offlineConfirm(env) {
  const session = await env.open();
  await start(env, session);
  await openLink(session, await requestLink(env, session));
  await session.context.setOffline(true);
  await session.page.getByRole("button", { name: "Confirm sign-in" }).click();
  const result = await outcome(session);
  assert.ok(!result.ok, "an offline confirmation must not sign in");
  cause(result, /offline/);
  await session.context.setOffline(false);
  await retry(env, session, result.failure);
  assert.ok((await outcome(session)).ok, "confirming again online should sign in");
  await finish(env, session);
}

async function rateLimitedConfirm(env) {
  const session = await env.open();
  await start(env, session);
  await openLink(session, await requestLink(env, session));
  let limited = true;
  await session.page.route("**/signin/confirm", async (route) => {
    if (limited && route.request().method() === "POST") {
      limited = false;
      await route.fulfill({
        status: 429,
        headers: { "Retry-After": "60", "X-Request-ID": "0123456789abcdef0123456789abcdef" },
        json: { error: "rate_limited", request_id: "0123456789abcdef0123456789abcdef" },
      });
    } else {
      await route.fallback();
    }
  });
  await session.page.getByRole("button", { name: "Confirm sign-in" }).click();
  const result = await outcome(session);
  assert.ok(!result.ok, "a rate-limited confirmation must not sign in");
  cause(result, /Too many attempts/);
  await retry(env, session, result.failure);
  assert.ok((await outcome(session)).ok, "confirming again should sign in");
  await finish(env, session);
}
