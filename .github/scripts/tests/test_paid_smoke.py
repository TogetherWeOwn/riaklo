import os
from pathlib import Path
import sys
import unittest
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[3] / "scripts"))
import paid_smoke


class SubprocessCredentials(unittest.TestCase):
    def setUp(self):
        env = {"STRIPE_TEST_SECRET_KEY": "sk_test_private", "CLOUDFLARE_API_TOKEN": "cf-private"}
        patcher = mock.patch.dict(os.environ, env)
        patcher.start()
        self.addCleanup(patcher.stop)

    def child_env(self, call):
        with mock.patch.object(paid_smoke.subprocess, "run") as run:
            call()
        return run.call_args.kwargs.get("env") or dict(os.environ)

    def test_build_gets_neither_credential(self):
        env = self.child_env(lambda: paid_smoke.run_build(Path("."), "npm", "run", "build"))
        self.assertNotIn("STRIPE_TEST_SECRET_KEY", env)
        self.assertNotIn("CLOUDFLARE_API_TOKEN", env)

    def test_deploy_gets_no_stripe_key(self):
        site = object.__new__(paid_smoke.Site)
        env = self.child_env(lambda: site.wrangler("deploy"))
        self.assertNotIn("STRIPE_TEST_SECRET_KEY", env)
        self.assertEqual(env["CLOUDFLARE_API_TOKEN"], "cf-private")
