import argparse
import contextlib
import gzip
import io
import json
from pathlib import Path
import tempfile
import threading
import unittest
from http.server import BaseHTTPRequestHandler, HTTPServer
from unittest import mock

import wasm_cold_start as w

# What `wrangler deploy` prints for a Worker with D1, a rate limiter and vars.
DEPLOY_OUTPUT = """
 \x1b[32m⛅️ wrangler 4.171.0\x1b[0m
-------------------

Total Upload: \x1b[32m1840.84 KiB / gzip: 640.88 KiB\x1b[0m
Worker Startup Time: 14 ms
Your Worker has access to the following bindings:
Binding                                       Resource
env.ACCOUNTS_DB (ts-riaklo-wasmsizebefore-db) D1 Database
Uploaded ts-riaklo-wasmsizebefore-api (3.41 sec)
Deployed ts-riaklo-wasmsizebefore-api triggers (1.20 sec)
  https://ts-riaklo-wasmsizebefore-api.example.workers.dev
Current Version ID: 3f1c2a9e-0000-4000-8000-000000000000
"""


class MathTests(unittest.TestCase):
    def test_percentile_interpolates_between_ranks(self):
        data = [10, 20, 30, 40]
        self.assertEqual(w.percentile(data, 0), 10)
        self.assertEqual(w.percentile(data, 50), 25)
        self.assertEqual(w.percentile(data, 100), 40)
        self.assertAlmostEqual(w.percentile(data, 95), 38.5)
        self.assertEqual(w.percentile([7], 95), 7)
        with self.assertRaises(ValueError):
            w.percentile([], 50)

    def test_percentile_of_thirty_samples(self):
        data = list(range(1, 31))
        self.assertAlmostEqual(w.percentile(data, 50), 15.5)
        self.assertAlmostEqual(w.percentile(data, 95), 28.55)

    def test_stats_skips_missing_samples(self):
        self.assertIsNone(w.stats([None, None]))
        self.assertEqual(w.stats([None, 4.0, 2.0]), {"n": 2, "p50": 3.0, "p95": 3.9, "min": 2.0, "max": 4.0})

    def test_summarize_cold_keeps_each_figure_apart(self):
        runs = [{"startup_ms": 10.0, "first_ms": 90.0, "cold_extra_ms": 40.0},
                {"startup_ms": None, "first_ms": None, "cold_extra_ms": None},
                {"startup_ms": 20.0, "first_ms": 110.0, "cold_extra_ms": 60.0}]
        summary = w.summarize_cold(runs)
        self.assertEqual(summary["startup_ms"]["n"], 2)
        self.assertEqual(summary["startup_ms"]["p50"], 15.0)
        self.assertEqual(summary["cold_extra_ms"]["p50"], 50.0)


class ParsingTests(unittest.TestCase):
    def test_reads_startup_time_through_colour_codes(self):
        self.assertEqual(w.parse_startup_ms(DEPLOY_OUTPUT), 14.0)
        self.assertEqual(w.parse_startup_ms("Worker Startup Time: \x1b[1m7\x1b[0m ms"), 7.0)
        self.assertEqual(w.parse_startup_ms("Worker Startup Time: 12.5 ms"), 12.5)

    def test_takes_the_last_startup_line(self):
        self.assertEqual(w.parse_startup_ms("Worker Startup Time: 3 ms\nWorker Startup Time: 9 ms\n"), 9.0)

    def test_fails_closed_without_a_startup_line(self):
        for text in ("", "Uploaded x (3 sec)", "Worker Startup Time: unknown ms", "Worker Startup Time: ms",
                     "Worker startup time: 5 ms"):
            self.assertIsNone(w.parse_startup_ms(text), text)

    def test_reads_the_upload_gzip_size(self):
        self.assertEqual(w.parse_upload_gzip_kib(DEPLOY_OUTPUT), 640.88)
        self.assertEqual(w.parse_upload_gzip_kib("Total Upload: 2.00 MiB / gzip: 1.00 MiB"), 1024.0)
        self.assertIsNone(w.parse_upload_gzip_kib("nothing here"))

    def test_sizes_use_deterministic_gzip_nine(self):
        data = (b"riaklo wasm " * 4000) + bytes(range(256)) * 20
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "index_bg.wasm"
            path.write_bytes(data)
            first = w.wasm_sizes(path)
            self.assertEqual(w.wasm_sizes(path), first)
            self.assertEqual(first["raw_bytes"], len(data))
            self.assertEqual(first["gzip9_bytes"], len(gzip.compress(data, compresslevel=9, mtime=0)))
            path.write_bytes(b"")
            with self.assertRaises(RuntimeError):
                w.wasm_sizes(path)

    def test_the_row_plan_stays_far_below_the_cap(self):
        self.assertLess(w.planned_rows(w.MEMBERS, w.REFRESHES), 500)
        self.assertLess(w.planned_rows(10, w.REFRESHES), 1000)


class ConfigTests(unittest.TestCase):
    def config(self, key="wasmsizebefore", marker="abc.cold01"):
        return w.wasm_site_config(w.API, key, "https://ts-riaklo-wasmsizebefore-api.acct.workers.dev", "a" * 40, marker)

    def test_site_is_workers_dev_only_with_observability_on(self):
        config = self.config()
        self.assertEqual(config["name"], "ts-riaklo-wasmsizebefore-api")
        self.assertIs(config["workers_dev"], True)
        self.assertIs(config["preview_urls"], False)
        self.assertEqual(config["routes"], [])
        self.assertNotIn("route", config)
        self.assertNotIn("custom_domain", json.dumps(config))
        self.assertTrue(config["observability"]["enabled"])
        self.assertTrue(config["observability"]["logs"]["enabled"])
        self.assertTrue(config["observability"]["traces"]["enabled"])
        self.assertEqual(config["d1_databases"][0]["database_name"], "ts-riaklo-wasmsizebefore-db")
        self.assertNotIn("triggers", config)

    def test_every_deploy_gets_its_own_version_marker(self):
        self.assertEqual(self.config(marker="abc.cold01")["vars"]["GIT_SHA"], "abc.cold01")
        self.assertEqual(self.config(marker="abc.cold02")["vars"]["GIT_SHA"], "abc.cold02")
        self.assertEqual(self.config(marker=None)["vars"]["GIT_SHA"], "a" * 40)

    def test_test_site_rate_limits_are_raised(self):
        for limiter in self.config().get("ratelimits", []):
            self.assertEqual(limiter["simple"]["limit"], w.RATE_LIMIT)

    def test_keys_outside_the_lane_are_refused(self):
        for key in ("footprintbefore", "wasmsize", "wasmsize-before", "WasmSizeBefore", "wasmsize" + "a" * 25):
            with self.assertRaises(RuntimeError, msg=key):
                self.config(key=key)

    def test_a_route_or_custom_domain_is_refused(self):
        real = w.site_config

        def with_route(*args):
            config = real(*args)
            config["routes"] = [{"pattern": "x.example.test", "custom_domain": True}]
            return config

        with mock.patch.object(w, "site_config", with_route):
            with self.assertRaises(RuntimeError):
                self.config()


class Handler(BaseHTTPRequestHandler):
    sha = "old"
    hits = 0

    def do_GET(self):
        type(self).hits += 1
        body = json.dumps({"ok": True, "app": "A", "sha": type(self).sha}).encode()
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, *args):
        pass


class RequestPathTests(unittest.TestCase):
    def setUp(self):
        Handler.sha, Handler.hits = "old", 0
        self.server = HTTPServer(("127.0.0.1", 0), Handler)
        self.origin = f"http://127.0.0.1:{self.server.server_port}"
        threading.Thread(target=self.server.serve_forever, daemon=True).start()
        self.addCleanup(self.server.server_close)
        self.addCleanup(self.server.shutdown)

    def test_waits_for_the_new_version_and_times_only_that_request(self):
        polls = []

        def sleep(_):
            polls.append(1)
            if len(polls) == 2:
                Handler.sha = "new"

        seconds = w.first_request_after_deploy(self.origin, "new", sleep=sleep, interval=0)
        self.assertIsNotNone(seconds)
        self.assertEqual(len(polls), 2)
        self.assertEqual(Handler.hits, 3)

    def test_gives_up_when_the_new_version_never_serves(self):
        ticks = iter(range(0, 1000))
        result = w.first_request_after_deploy(
            self.origin, "never", timeout=3, sleep=lambda _: None, clock=lambda: next(ticks))
        self.assertIsNone(result)

    def test_cold_run_subtracts_the_warm_median_and_clamps_at_zero(self):
        Handler.sha = "m"
        timings = iter([0.200] + [0.050] * 9 + [0.060])
        fetch = lambda url, context: (200, json.dumps({"sha": "m"}), next(timings))
        run = w.cold_run(self.origin, "m", 10, fetch=fetch)
        self.assertEqual(run["first_ms"], 200.0)
        self.assertEqual(run["warm_median_ms"], 50.0)
        self.assertEqual(run["cold_extra_ms"], 150.0)
        timings = iter([0.010] + [0.050] * 10)
        run = w.cold_run(self.origin, "m", 10, fetch=lambda u, c: (200, json.dumps({"sha": "m"}), next(timings)))
        self.assertEqual(run["cold_extra_ms"], 0.0)

    def test_cold_run_without_a_new_version_reports_nothing(self):
        run = w.cold_run(self.origin, "zzz", 10, timeout=0, sleep=lambda _: None)
        self.assertEqual(run, {"first_ms": None, "warm_median_ms": None, "cold_extra_ms": None})

    def test_sequential_requests_counts_failures(self):
        responses = iter([(200, "{}", 0.01), (503, "", 0.02), (None, "", 0.0), (200, "{}", 0.03)])
        result = w.sequential_requests("https://x", "/p", 4, fetch=lambda url, context: next(responses))
        self.assertEqual(result["failures"], 2)
        self.assertEqual(result["client_wall_ms"]["n"], 2)

    def test_an_unreachable_host_is_a_failed_request_not_a_crash(self):
        status, body, _ = w.http_get("http://127.0.0.1:1/health", timeout=2)
        self.assertIsNone(status)
        self.assertEqual(body, "")

    def test_marker_check_rejects_other_versions_and_bad_bodies(self):
        self.assertTrue(w.serves_marker(200, '{"sha":"m"}', "m"))
        for status, body in ((200, '{"sha":"x"}'), (500, '{"sha":"m"}'), (200, "not json"), (200, "[]"), (None, "")):
            self.assertFalse(w.serves_marker(status, body, "m"))


class AnalyticsTests(unittest.TestCase):
    def reading(self, requests, p50=900, p99=4000):
        return {"requests": requests, "subrequests": 0, "errors": 0, "cpu_time_p50_us": p50, "cpu_time_p99_us": p99}

    def test_settles_after_two_equal_complete_readings(self):
        readings = iter([self.reading(10), self.reading(298), self.reading(300), self.reading(300)])
        result = w.settle_stats("n", "s", "e", 300, fetch=lambda *a: next(readings), sleep=lambda _: None)
        self.assertTrue(result["settled"])
        self.assertEqual(result["requests"], 300)
        self.assertEqual(result["expected_requests"], 300)

    def test_is_bounded_when_the_analytics_never_fill_in(self):
        ticks = iter(range(0, 10000, 100))
        result = w.settle_stats("n", "s", "e", 300, deadline_s=500, interval=1, clock=lambda: next(ticks),
                                fetch=lambda *a: self.reading(3), sleep=lambda _: None)
        self.assertFalse(result["settled"])

    def test_unavailable_analytics_never_count_as_settled(self):
        ticks = iter(range(0, 10000, 100))
        result = w.settle_stats("n", "s", "e", 300, deadline_s=500, clock=lambda: next(ticks),
                                fetch=lambda *a: {"unavailable": "GraphQL HTTP 403"}, sleep=lambda _: None)
        self.assertFalse(result["settled"])
        self.assertIn("unavailable", result)

    def test_windows_start_on_a_minute_and_end_just_after(self):
        start, end = w.window(1_700_000_030.0, 1_700_000_050.0)
        self.assertEqual(start, "2023-11-14T22:13:00Z")
        self.assertEqual(end, "2023-11-14T22:14:11Z")


def side(label, sha, gzip9, raw, startup, extra, cpu50, cpu99, jcpu50, jcpu99, rows):
    def cpu(p50, p99, expected):
        return {"requests": expected, "expected_requests": expected, "settled": True,
                "cpu_time_p50_us": p50, "cpu_time_p99_us": p99}
    return {
        "label": label, "sha": sha, "wasm": {"raw_bytes": raw, "gzip9_bytes": gzip9, "upload_gzip_kib": 600.5},
        "cold": {"requested": 30, "runs": [], "summary": {
            "startup_ms": {"n": 30, "p50": startup, "p95": startup + 5, "min": 1, "max": 99},
            "first_request_ms": {"n": 30, "p50": 100, "p95": 150, "min": 1, "max": 99},
            "cold_extra_ms": {"n": 29, "p50": extra, "p95": extra + 20, "min": 0, "max": 99}}},
        "warm_discovery": {"requests": 300, "cpu": cpu(cpu50, cpu99, 300)},
        "warm_journey": {"requests": 50, "cpu": cpu(jcpu50, jcpu99, 50)},
        "d1_rows_written_total": rows,
    }


class ReportTests(unittest.TestCase):
    def setUp(self):
        self.before = side("before", "a" * 40, 656210, 1884989, 20.0, 80.0, 1200, 5000, 3000, 9000, 250)
        self.after = side("after", "b" * 40, 547409, 1500000, 16.0, 60.0, 1000, 4000, 2500, 8000, 250)

    def test_render_has_one_table_with_deltas(self):
        text = w.render(self.before, self.after)
        self.assertIn("Before `aaaaaaaaa`, after `bbbbbbbbb`", text)
        self.assertIn("| wasm gzip -9 bytes | 656,210 | 547,409 | -108,801 (-16.6%) |", text)
        self.assertIn("| Worker Startup Time, platform-reported, ms p50 (n=30 / 30) | 20.00 | 16.00 | -4.00 (-20.0%) |", text)
        self.assertIn("| Warm CPU, discovery route p50, ms (Cloudflare analytics) | 1.200 | 1.000 | -0.200 (-16.7%) |", text)
        self.assertIn("| Warm CPU, member journey routes p99, ms (Cloudflare analytics) | 9.000 | 8.000 | -1.000 (-11.1%) |", text)
        self.assertIn("| D1 rows written (cap 5,000) | 250 | 250 | +0 (+0.0%) |", text)
        self.assertEqual(text.count("| Metric | Before | After | Change |"), 1)
        self.assertIn("only these quantiles", text)

    def test_render_says_so_when_a_figure_is_missing(self):
        self.after["cold"]["summary"]["startup_ms"] = None
        self.after["warm_discovery"]["cpu"] = {"unavailable": "GraphQL HTTP 403"}
        self.after["error"] = "RuntimeError: boom"
        text = w.render(self.before, self.after)
        self.assertIn("| Worker Startup Time, platform-reported, ms p50 (n=30 / n/a) | 20.00 | n/a | n/a |", text)
        self.assertIn("after: Worker Startup Time could not be read from any deploy (failed closed).", text)
        self.assertIn("after warm_discovery CPU analytics unavailable: GraphQL HTTP 403", text)
        self.assertIn("after: incomplete run: RuntimeError: boom", text)

    def test_render_copes_with_a_partial_report(self):
        text = w.render({"error": "x"}, {})
        self.assertIn("n/a", text)
        self.assertIn("before: incomplete run: x", text)

    def test_unsettled_and_noisy_windows_are_flagged(self):
        self.before["warm_discovery"]["cpu"].update(settled=False, requests=120)
        self.after["warm_journey"]["cpu"].update(requests=500)
        text = w.render(self.before, self.after)
        self.assertIn("had not settled at the deadline (120 of 300 requests counted)", text)
        self.assertIn("may include other traffic", text)

    def test_a_complete_report_has_no_problems_and_a_failed_read_does(self):
        self.assertEqual(w.report_problems(self.before), [])
        self.before["cold"]["summary"]["startup_ms"] = None
        self.assertIn("Worker Startup Time could not be read from any deploy", w.report_problems(self.before)[0])
        self.before["cold"]["summary"]["startup_ms"] = {"n": 10, "p50": 1, "p95": 2}
        self.assertIn("only 10 of 30", w.report_problems(self.before)[0])
        self.assertTrue(any("not settled" in p for p in w.report_problems({"cold": {}, "warm_discovery": {}})))

    def test_compare_writes_the_table_and_the_summary(self):
        with tempfile.TemporaryDirectory() as directory:
            directory = Path(directory)
            (directory / "b.json").write_text(json.dumps(self.before))
            (directory / "a.json").write_text(json.dumps(self.after))
            summary = directory / "summary.md"
            args = argparse.Namespace(before=str(directory / "b.json"), after=str(directory / "a.json"), out=str(directory / "t.md"))
            with mock.patch.dict("os.environ", {"GITHUB_STEP_SUMMARY": str(summary)}), contextlib.redirect_stdout(io.StringIO()):
                w.compare(args)
            self.assertIn("| wasm gzip -9 bytes |", summary.read_text())
            self.assertEqual((directory / "t.md").read_text().strip(), w.render(self.before, self.after))


class FakeCloudflare:
    """Records account API calls; a deleted resource answers 404 afterwards."""

    def __init__(self, worker_exists=False, db_exists=False):
        self.calls = []
        self.worker_exists, self.db_exists = worker_exists, db_exists
        self.worker_deleted = self.db_deleted = False
        self.keep_alive = False

    def __call__(self, method, path, body=None, *, statuses=(200,)):
        self.calls.append((method, path))
        if path == "workers/subdomain":
            return 200, {"subdomain": "acct"}
        if path.endswith("/settings"):
            alive = (self.worker_exists and not self.worker_deleted) or (self.keep_alive and self.worker_deleted)
            return (200 if alive else 404), None
        if path.startswith("d1/database?name="):
            return 200, [{"name": "ts-riaklo-wasmsizebefore-db"}] if self.db_exists else []
        if method == "POST" and path == "d1/database":
            return 201, {"uuid": "11111111-2222-4333-8444-555555555555"}
        if method == "DELETE" and path.startswith("workers/scripts/"):
            self.worker_deleted = True
            return 200, None
        if method == "DELETE" and path.startswith("d1/database/"):
            self.db_deleted = True
            return 200, None
        if method == "GET" and path.startswith("d1/database/"):
            return (404 if self.db_deleted else 200), None
        raise AssertionError((method, path))


class HostedSiteTests(unittest.TestCase):
    def args(self):
        return argparse.Namespace(worker_dir=None, key="wasmsizebefore", label="before", members=5,
                                  cold_runs=3, warm_requests=20, out="x.json")

    def run_site(self, fake, body=None):
        with tempfile.TemporaryDirectory() as directory:
            worker_dir = Path(directory) / "workers/api"
            (worker_dir / "build").mkdir(parents=True)
            (worker_dir / "build/index_bg.wasm").write_bytes(b"\0asm")
            args = self.args()
            args.worker_dir = str(worker_dir)
            with (mock.patch.object(w, "cloudflare", fake), mock.patch.object(w, "run_wrangler"),
                  mock.patch.object(w, "signing_key", return_value="k"),
                  mock.patch.object(w.subprocess, "check_output", return_value="c" * 40),
                  mock.patch.object(w, "note"), mock.patch.object(w, "wasm_site_config", self.fake_config)):
                with w.hosted_site(args, sleep=lambda _: None) as site:
                    if body:
                        body(site)

    @staticmethod
    def fake_config(worker_dir, key, origin, sha, marker=None):
        import copy
        config = copy.deepcopy(w.site_config(w.API, key, origin, sha))
        return config

    def test_refuses_an_existing_worker_without_touching_anything(self):
        fake = FakeCloudflare(worker_exists=True)
        with self.assertRaises(RuntimeError):
            self.run_site(fake)
        self.assertFalse([c for c in fake.calls if c[0] in ("POST", "DELETE")])

    def test_refuses_an_existing_database_without_touching_anything(self):
        fake = FakeCloudflare(db_exists=True)
        with self.assertRaises(RuntimeError):
            self.run_site(fake)
        self.assertFalse([c for c in fake.calls if c[0] in ("POST", "DELETE")])

    def test_deletes_and_verifies_the_site_after_success(self):
        fake = FakeCloudflare()
        self.run_site(fake)
        deletes = [c for c in fake.calls if c[0] == "DELETE"]
        self.assertEqual([p for _, p in deletes], [
            "workers/scripts/ts-riaklo-wasmsizebefore-api",
            "d1/database/11111111-2222-4333-8444-555555555555"])
        self.assertEqual(fake.calls[-2:], [("GET", "workers/scripts/ts-riaklo-wasmsizebefore-api/settings"),
                                           ("GET", "d1/database/11111111-2222-4333-8444-555555555555")])

    def test_deletes_the_site_when_the_measurement_fails(self):
        fake = FakeCloudflare()

        def boom(site):
            raise ValueError("measurement failed")

        with self.assertRaises(ValueError):
            self.run_site(fake, boom)
        self.assertTrue(fake.worker_deleted and fake.db_deleted)

    def test_fails_loudly_when_the_site_is_still_there(self):
        fake = FakeCloudflare()
        fake.keep_alive = True
        with self.assertRaisesRegex(RuntimeError, "still exists"):
            self.run_site(fake)
        self.assertTrue(fake.db_deleted)

    def test_run_counts_outside_the_limits_are_refused_before_any_call(self):
        args = self.args()
        args.members = 40
        with mock.patch.object(w, "cloudflare") as cf, self.assertRaises(SystemExit):
            with w.hosted_site(args):
                pass
        cf.assert_not_called()


if __name__ == "__main__":
    unittest.main()
