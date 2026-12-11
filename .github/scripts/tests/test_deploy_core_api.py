import os
import tomllib
import unittest
import urllib.parse
from unittest import mock

import deploy_core_api as release

SHA = "a" * 40
ID = "11111111-2222-3333-4444-555555555555"


class ProductionHostTest(unittest.TestCase):
    def test_accepts_one_exact_custom_domain(self):
        config = {"routes": [{"pattern": "account.example.test", "custom_domain": True}]}
        self.assertEqual(release.production_host(config), "account.example.test")

    def test_rejects_every_other_route_shape(self):
        for routes in (
            [],
            [{"pattern": "example.test/*", "zone_name": "example.test"}],
            [{"pattern": "*.example.test", "custom_domain": True}],
            [{"pattern": "account.example.test", "custom_domain": False}],
            [{"pattern": "a.example.test", "custom_domain": True}, {"pattern": "b.example.test", "custom_domain": True}],
            [{"pattern": "x.example.workers.dev", "custom_domain": True}],
            [{"pattern": "account.example.test", "custom_domain": True, "zone_id": "z"}],
        ):
            with self.subTest(routes=routes):
                self.assertIsNone(release.production_host({"routes": routes}))


class ConfigTest(unittest.TestCase):
    def test_production_declares_its_custom_domain_and_keeps_the_pins(self):
        config = release.config_for(SHA)
        self.assertIsNotNone(release.production_host(config))
        self.assertFalse(config["workers_dev"])
        self.assertFalse(config["preview_urls"])
        self.assertEqual(config["vars"]["AUTH_ENABLED"], "false")
        self.assertEqual(config["vars"]["SIGNUP_OPEN"], "false")

    def test_auth_staging_keeps_local_defaults_until_a_lane_supplies_its_own(self):
        staging = tomllib.loads((release.API / "wrangler.auth-staging.toml").read_text())
        self.assertEqual(urllib.parse.urlsplit(staging["vars"]["AUTH_ISSUER"]).hostname, "localhost")
        self.assertTrue(staging["d1_databases"])
        for database in staging["d1_databases"]:
            self.assertEqual(database["database_id"], "00000000-0000-0000-0000-000000000000")


class ProductionWorkflowTest(unittest.TestCase):
    MAIN_RUN = {
        "GITHUB_REF": "refs/heads/main",
        "GITHUB_SHA": SHA,
        "GITHUB_REPOSITORY": "owner/repo",
        "GITHUB_WORKFLOW_REF": "owner/repo/.github/workflows/deploy-production.yml@refs/heads/main",
    }

    def test_accepts_the_production_workflow_on_mains_own_commit(self):
        release.require_production_workflow(self.MAIN_RUN, SHA)

    def test_refuses_any_other_branch_commit_or_workflow(self):
        for overrides in (
            {"GITHUB_REF": "refs/heads/feature",
             "GITHUB_WORKFLOW_REF": "owner/repo/.github/workflows/deploy-production.yml@refs/heads/feature"},
            {"GITHUB_SHA": "b" * 40},
            {"GITHUB_WORKFLOW_REF": "owner/repo/.github/workflows/ci.yml@refs/heads/main"},
            {"GITHUB_WORKFLOW_REF": "fork/repo/.github/workflows/deploy-production.yml@refs/heads/main"},
        ):
            with self.subTest(overrides=overrides), self.assertRaises(RuntimeError):
                release.require_production_workflow({**self.MAIN_RUN, **overrides}, SHA)
        with self.assertRaises(RuntimeError):
            release.require_production_workflow({}, SHA)


class ProductionDatabaseTest(unittest.TestCase):
    def run_with(self, replies, env_overrides=None):
        calls = []

        def fake(method, path, body=None, *, statuses=(200,)):
            calls.append((method, path.split("?")[0]))
            return 200, replies[(method, path.split("?")[0])]

        env = {key: value for key, value in os.environ.items() if key != "CORE_API_D1_ID"}
        env.update(env_overrides or {}, GITHUB_STEP_SUMMARY=os.devnull)
        with mock.patch.object(release, "cloudflare", fake), mock.patch.dict(os.environ, env, clear=True):
            try:
                return release.production_database_id("db-name"), calls
            except RuntimeError as error:
                return error, calls

    def test_uses_the_configured_id_after_checking_its_name(self):
        result, calls = self.run_with({("GET", f"d1/database/{ID}"): {"name": "db-name"}}, {"CORE_API_D1_ID": ID})
        self.assertEqual(result, ID)
        self.assertEqual(calls, [("GET", f"d1/database/{ID}")])

    def test_rejects_a_configured_id_with_another_name(self):
        result, _ = self.run_with({("GET", f"d1/database/{ID}"): {"name": "other"}}, {"CORE_API_D1_ID": ID})
        self.assertIsInstance(result, RuntimeError)

    def test_finds_an_existing_database_by_exact_name_without_creating(self):
        result, calls = self.run_with({("GET", "d1/database"): [{"name": "db-name-2", "uuid": "x"}, {"name": "db-name", "uuid": ID}]})
        self.assertEqual(result, ID)
        self.assertNotIn("POST", [method for method, _ in calls])

    def test_creates_the_database_when_none_exists(self):
        result, calls = self.run_with({("GET", "d1/database"): [], ("POST", "d1/database"): {"uuid": ID}})
        self.assertEqual(result, ID)
        self.assertEqual(calls, [("GET", "d1/database"), ("POST", "d1/database")])

    def test_refuses_a_full_page_of_matches(self):
        rows = [{"name": "db-name", "uuid": ID}] + [{"name": f"other-{n}", "uuid": ID} for n in range(99)]
        result, calls = self.run_with({("GET", "d1/database"): rows})
        self.assertIsInstance(result, RuntimeError)
        self.assertNotIn("POST", [method for method, _ in calls])

    def test_refuses_duplicate_names(self):
        result, calls = self.run_with({("GET", "d1/database"): [{"name": "db-name", "uuid": ID}, {"name": "db-name", "uuid": ID}]})
        self.assertIsInstance(result, RuntimeError)
        self.assertNotIn("POST", [method for method, _ in calls])


if __name__ == "__main__":
    unittest.main()
