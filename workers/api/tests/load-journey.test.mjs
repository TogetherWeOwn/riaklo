import assert from "node:assert/strict";
import { test } from "node:test";
import { MIX, percentile, pick, summarize } from "./load-journey.mjs";

test("percentiles use the nearest rank", () => {
  const values = Array.from({ length: 100 }, (_, i) => i + 1);
  assert.equal(percentile(values, 50), 50);
  assert.equal(percentile(values, 95), 95);
  assert.equal(percentile(values, 99), 99);
  assert.equal(percentile([], 99), null);
});

test("the request mix covers every route and its weights add to 100", () => {
  assert.equal(MIX.reduce((sum, [, weight]) => sum + weight, 0), 100);
  assert.equal(pick(MIX, 0), MIX[0][0]);
  assert.equal(pick(MIX, 99.9), MIX.at(-1)[0]);
});

test("a route summary keeps status counts and latency percentiles", () => {
  const routes = summarize({ "GET /x": { statuses: { 200: 3, 503: 1 }, latencies: [30, 10, 20, 40] } });
  assert.deepEqual(routes["GET /x"].statuses, { 200: 3, 503: 1 });
  assert.equal(routes["GET /x"].p50_ms, 20);
  assert.equal(routes["GET /x"].max_ms, 40);
});
