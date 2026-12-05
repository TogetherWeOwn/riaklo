// Concurrent synthetic members for the performance ceiling load test.
// Usage: node load-journey.mjs <config.json>
// The config lists pre-seeded browser session cookies (the member pool) and a
// concurrency. Each pool member signs in once; then `concurrency` virtual
// members loop for `durationS` seconds, each reusing one pool member's tokens
// and cookie, and mix app session reads, billing reads and session lists.
// Prints per-route status counts and latency percentiles as JSON.
import { createHash, randomBytes } from "node:crypto";
import { readFileSync } from "node:fs";
import { setTimeout as sleep } from "node:timers/promises";

const token = () => randomBytes(32).toString("base64url");
const digest = (value) => createHash("sha256").update(value).digest("base64url");

export const MIX = [
  ["GET /api/v1/account-session", 55],
  ["GET /billing/v1/entitlements", 20],
  ["GET /billing/v1/offers", 5],
  ["GET /api/sessions", 20],
];

export function percentile(sorted, p) {
  if (sorted.length === 0) return null;
  return sorted[Math.min(sorted.length - 1, Math.ceil((p / 100) * sorted.length) - 1)];
}

export function summarize(stats) {
  const routes = {};
  for (const [route, entry] of Object.entries(stats)) {
    const latencies = entry.latencies.sort((a, b) => a - b);
    routes[route] = {
      requests: latencies.length,
      statuses: entry.statuses,
      p50_ms: percentile(latencies, 50),
      p95_ms: percentile(latencies, 95),
      p99_ms: percentile(latencies, 99),
      max_ms: latencies.at(-1) ?? null,
    };
  }
  return routes;
}

export function pick(mix, roll) {
  let total = 0;
  for (const [route, weight] of mix) {
    total += weight;
    if (roll < total) return route;
  }
  return mix.at(-1)[0];
}

export async function runLoad({
  origin, client, redirect, cookies, concurrency, durationS, thinkMs, signInParallel = 10, billing = true,
}) {
  const stats = {};
  const setup = {};
  let target = setup;
  const record = (route, status, ms) => {
    const entry = (target[route] ??= { statuses: {}, latencies: [] });
    entry.statuses[status] = (entry.statuses[status] ?? 0) + 1;
    entry.latencies.push(Math.round(ms));
  };
  async function timed(route, path, init) {
    const started = performance.now();
    let status = 0;
    try {
      const response = await fetch(origin + path, { redirect: "manual", ...init });
      status = response.status;
      await response.arrayBuffer();
      record(route, status, performance.now() - started);
      return response;
    } catch {
      record(route, "network_error", performance.now() - started);
      return null;
    }
  }
  const form = (fields) => ({
    method: "POST",
    headers: { "content-type": "application/x-www-form-urlencoded" },
    body: new URLSearchParams(fields),
  });

  // Phase 1: one real code-grant sign-in per pool member.
  const members = new Array(cookies.length);
  let next = 0;
  async function signIn() {
    for (let index = next++; index < cookies.length; index = next++) {
      const cookie = cookies[index];
      const verifier = token();
      const params = new URLSearchParams({
        client_id: client, redirect_uri: redirect, response_type: "code", scope: "openid",
        prompt: "none", code_challenge_method: "S256", code_challenge: digest(verifier),
      });
      let started = performance.now();
      const authorize = await fetch(`${origin}/authorize?${params}`, {
        redirect: "manual", headers: { Cookie: `__Host-session=${cookie}` },
      });
      record("GET /authorize", authorize.status, performance.now() - started);
      await authorize.arrayBuffer();
      if (authorize.status !== 303) throw new Error(`/authorize returned ${authorize.status} for pool member ${index}`);
      const code = new URL(authorize.headers.get("location")).searchParams.get("code");
      started = performance.now();
      const exchange = await fetch(`${origin}/token`, form({
        client_id: client, grant_type: "authorization_code", redirect_uri: redirect,
        code, code_verifier: verifier,
      }));
      record("POST /token (code)", exchange.status, performance.now() - started);
      if (exchange.status !== 200) throw new Error(`/token returned ${exchange.status} for pool member ${index}`);
      members[index] = { cookie, access: (await exchange.json()).access_token };
    }
  }
  await Promise.all(Array.from({ length: Math.min(signInParallel, cookies.length) }, signIn));

  // Phase 2: closed-loop virtual members. Only these requests count toward throughput.
  target = stats;
  const mix = billing ? MIX : MIX.filter(([route]) => !route.includes("/billing/"));
  const deadline = performance.now() + durationS * 1000;
  async function virtualMember(id) {
    const member = members[id % members.length];
    // Spread the first requests so the run does not open with one synchronized burst.
    await sleep((id / concurrency) * thinkMs);
    while (performance.now() < deadline) {
      const route = pick(mix, Math.random() * mix.reduce((sum, [, weight]) => sum + weight, 0));
      const path = route.slice(route.indexOf("/"));
      const headers = route === "GET /api/sessions"
        ? { Cookie: `__Host-session=${member.cookie}` }
        : { authorization: `Bearer ${member.access}` };
      await timed(route, path, { headers });
      await sleep(thinkMs * (0.5 + Math.random()));
    }
  }
  const started = performance.now();
  await Promise.all(Array.from({ length: concurrency }, (_, id) => virtualMember(id)));
  const seconds = (performance.now() - started) / 1000;
  const routes = summarize(stats);
  const requests = Object.values(routes).reduce((sum, route) => sum + route.requests, 0);
  const count = (test) => Object.values(routes).reduce((sum, route) => sum
    + Object.entries(route.statuses).filter(([status]) => test(status)).reduce((inner, [, n]) => inner + n, 0), 0);
  const serverErrors = count((status) => /^5/.test(status) || status === "network_error");
  const clientErrors = count((status) => /^4/.test(status));
  const all = Object.values(stats).flatMap((entry) => entry.latencies).sort((a, b) => a - b);
  return {
    concurrency, pool: cookies.length, seconds: Math.round(seconds), requests,
    requests_per_second: Math.round(requests / seconds), server_errors: serverErrors,
    client_errors: clientErrors, sign_in: summarize(setup),
    p50_ms: percentile(all, 50), p95_ms: percentile(all, 95), p99_ms: percentile(all, 99),
    routes,
  };
}

if (import.meta.url === `file://${process.argv[1]}`) {
  const config = JSON.parse(readFileSync(process.argv[2], "utf8"));
  process.stdout.write(JSON.stringify(await runLoad(config)));
}
