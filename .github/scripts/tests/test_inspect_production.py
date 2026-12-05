import io
import os
from contextlib import redirect_stdout
import unittest
from unittest import mock

import inspect_production as inspect_mod


class InspectProductionTest(unittest.TestCase):
    def run_main(self, responses):
        calls = []

        def fake_http(method, url, token, body=None, ctype="application/json"):
            calls.append((method, url, token, body))
            for suffix, reply in responses.items():
                if suffix in url:
                    return reply
            return 404, {"errors": [{"code": 7003}]}

        env = {"CLOUDFLARE_API_TOKEN": "tok-secret-value", "CLOUDFLARE_ACCOUNT_ID": "acct"}
        out = io.StringIO()
        with mock.patch.object(inspect_mod, "http", fake_http), \
                mock.patch.dict(os.environ, env, clear=False), \
                mock.patch("sys.argv", ["inspect", "--zone-name", "example.test"]), \
                redirect_stdout(out):
            inspect_mod.main()
        return calls, out.getvalue()

    def test_reads_only_and_never_prints_the_token(self):
        calls, out = self.run_main({
            "zones?name=example.test": (200, {"result": [{"id": "z1", "name": "example.test", "status": "active",
                                                          "account": {"id": "acct"}, "plan": {"name": "Free"}}]}),
            "dns_records": (200, {"result": [
                {"type": "TXT", "name": "example.test", "proxied": False, "content": "v=spf1 " + "x" * 80},
                {"type": "A", "name": "example.test", "proxied": True, "content": "192.0.2.1"},
            ]}),
        })
        self.assertTrue(calls)
        self.assertEqual({method for method, *_ in calls}, {"GET"})
        self.assertTrue(all(body is None for *_, body in calls))
        self.assertNotIn("tok-secret-value", out)
        self.assertIn("account_match=True", out)
        self.assertIn("A example.test proxied=True -> 192.0.2.1", out)
        self.assertNotIn("x" * 40, out)

    def test_missing_zone_skips_zone_probes(self):
        calls, out = self.run_main({"zones?name=example.test": (200, {"result": []})})
        self.assertIn("The zone was not found", out)
        self.assertFalse([url for _, url, *_ in calls if "dns_records" in url])


if __name__ == "__main__":
    unittest.main()
