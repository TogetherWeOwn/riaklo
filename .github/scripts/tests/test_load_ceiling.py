import argparse
import json
import tempfile
import unittest
from pathlib import Path
from unittest import mock

import load_ceiling


def row(query, read, written, runs):
    return {"query": query, "totalRowsRead": read, "totalRowsWritten": written, "numberOfTimesRun": runs}


class LoadCeilingTests(unittest.TestCase):
    def test_plan_for_the_largest_pool_stays_under_the_cap(self):
        self.assertLess(load_ceiling.planned_rows(100, load_ceiling.MAX_DURATION), load_ceiling.ROW_CAP)
        self.assertLess(load_ceiling.planned_rows(150, load_ceiling.MAX_DURATION), load_ceiling.ROW_CAP)

    def test_a_thousand_members_do_not_need_a_thousand_sign_ins(self):
        self.assertGreater(load_ceiling.planned_rows(1000, 120), load_ceiling.ROW_CAP)

    def test_ranks_statements_and_drops_setup(self):
        rows = [
            row("CREATE TABLE a (b TEXT)", 5000, 5000, 1),
            row("SELECT 1 FROM small", 10, 0, 10),
            row("SELECT *\n  FROM wide", 9000, 0, 3),
            row("INSERT INTO access_tokens VALUES (1)", 0, 100, 100),
        ]
        ranked = load_ceiling.rank_queries(rows)
        self.assertEqual([r["rows_read"] for r in ranked], [9000, 0, 10])
        self.assertEqual(ranked[0]["query"], "SELECT * FROM wide")

    def test_summary_and_compare_read_the_same_report(self):
        report = {
            "label": "after", "concurrency": 200,
            "load": {"requests": 100, "requests_per_second": 10, "server_errors": 0, "p50_ms": 5, "p95_ms": 9, "p99_ms": 12,
                     "routes": {"GET /x": {"requests": 100, "p50_ms": 5, "p95_ms": 9, "p99_ms": 12, "statuses": {"200": 100}}}},
            "workers": {"cpu_time_p50_us": 1500, "cpu_time_p99_us": 4000},
            "d1": {"rows_read_total": 7, "rows_written_total": 3, "top_queries": []},
        }
        self.assertEqual(load_ceiling.summary(report)["cpu_p99_ms"], 4.0)
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "r.json"
            path.write_text(json.dumps(report))
            with mock.patch.object(load_ceiling, "note") as note:
                load_ceiling.compare(argparse.Namespace(reports=[str(path), str(path)]))
        self.assertIn("| after | 200 |", note.call_args.args[0])
        self.assertIn("GET /x", note.call_args.args[0])

    def test_billing_config_keeps_the_site_on_workers_dev_with_test_limits(self):
        with tempfile.TemporaryDirectory() as directory:
            worker = Path(directory)
            (worker / "migrations").mkdir()
            (worker / "wrangler.toml").write_text(
                'compatibility_date = "2026-01-01"\ncompatibility_flags = []\n'
                '[vars]\nAPP_NAME = "Name"\n[observability]\nenabled = true\nhead_sampling_rate = 1\n'
                '[observability.logs]\nenabled = true\nhead_sampling_rate = 1\ninvocation_logs = false\n'
                '[observability.traces]\nenabled = true\nhead_sampling_rate = 1\n'
            )
            config = load_ceiling.load_config(worker, "loadceilingtest", "https://x.workers.dev", "abc")
        self.assertTrue(config["workers_dev"])
        self.assertEqual(config["routes"], [])
        self.assertEqual(config["vars"]["PAID_BILLING_ENABLED"], "true")
        self.assertIn("STRIPE_TEST_SECRET_KEY", config["secrets"]["required"])
        self.assertTrue(all(l["simple"]["limit"] == load_ceiling.RATE_LIMIT for l in config["ratelimits"]))
        self.assertEqual(config["name"], "ts-riaklo-loadceilingtest-api")


if __name__ == "__main__":
    unittest.main()
