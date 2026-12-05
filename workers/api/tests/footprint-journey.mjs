// Synthetic member journeys for the Cloudflare footprint measurement.
// Usage: node footprint-journey.mjs <config.json>
// The config lists pre-seeded browser session cookies. Each journey signs one
// synthetic member in to an app, makes app requests, rotates the refresh token
// and opens the account sessions list, then prints request counts as JSON.
import { createHash, randomBytes } from "node:crypto";
import { readFileSync } from "node:fs";
import { setTimeout as sleep } from "node:timers/promises";

const token = () => randomBytes(32).toString("base64url");
const digest = (value) => createHash("sha256").update(value).digest("base64url");

export async function runJourneys({ origin, client, redirect, cookies, appRequests, refreshes, paceMs }) {
  const counts = {};
  const record = (route, status) => {
    const key = `${route} ${status}`;
    counts[key] = (counts[key] ?? 0) + 1;
  };
  async function call(route, path, init, expected, limited = false) {
    if (limited) await sleep(paceMs);
    const response = await fetch(origin + path, { redirect: "manual", ...init });
    record(route, response.status);
    if (response.status !== expected) {
      const body = (await response.text()).slice(0, 200);
      throw new Error(`${route} returned ${response.status}, expected ${expected}: ${body}`);
    }
    return response;
  }
  const form = (fields) => ({
    method: "POST",
    headers: { "content-type": "application/x-www-form-urlencoded" },
    body: new URLSearchParams(fields),
  });

  for (const cookie of cookies) {
    const verifier = token();
    const params = new URLSearchParams({
      client_id: client, redirect_uri: redirect, response_type: "code", scope: "openid",
      prompt: "none", code_challenge_method: "S256", code_challenge: digest(verifier),
    });
    const authorize = await call(
      "GET /authorize", `/authorize?${params}`,
      { headers: { Cookie: `__Host-session=${cookie}` } }, 303, true,
    );
    const code = new URL(authorize.headers.get("location")).searchParams.get("code");
    let tokens = await (await call("POST /token (code)", "/token", form({
      client_id: client, grant_type: "authorization_code", redirect_uri: redirect,
      code, code_verifier: verifier,
    }), 200, true)).json();
    const appSession = async () => {
      const response = await call(
        "GET /api/v1/account-session", "/api/v1/account-session",
        { headers: { authorization: `Bearer ${tokens.access_token}` } }, 200,
      );
      await response.arrayBuffer();
    };
    for (let i = 0; i < appRequests; i += 1) await appSession();
    for (let i = 0; i < refreshes; i += 1) {
      tokens = await (await call("POST /token (refresh)", "/token", form({
        client_id: client, grant_type: "refresh_token", refresh_token: tokens.refresh_token,
      }), 200, true)).json();
      for (let j = 0; j < appRequests; j += 1) await appSession();
    }
    await (await call("GET /api/sessions", "/api/sessions", { headers: { Cookie: `__Host-session=${cookie}` } }, 200)).arrayBuffer();
  }
  return counts;
}

if (import.meta.url === `file://${process.argv[1]}`) {
  const config = JSON.parse(readFileSync(process.argv[2], "utf8"));
  process.stdout.write(JSON.stringify(await runJourneys(config)));
}
