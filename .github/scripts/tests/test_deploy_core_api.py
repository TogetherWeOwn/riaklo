import os
from pathlib import Path
import shutil
import subprocess
import tempfile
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


class PreflightTest(unittest.TestCase):
    READY = {
        "CLOUDFLARE_API_TOKEN": "web-token",
        "CORE_API_CLOUDFLARE_API_TOKEN": "api-token",
        "CLOUDFLARE_ACCOUNT_ID": "account",
        "WEB_URL": "https://example.test",
        "CF_WEB_ANALYTICS_TOKEN": "0" * 32,
    }

    def run_preflight(self, env, databases=(), rejected=""):
        calls, notes = [], []

        def fake(method, path, body=None, *, statuses=(200,)):
            token = os.environ["CLOUDFLARE_API_TOKEN"]
            calls.append((method, token))
            if token == rejected:
                raise RuntimeError(f"Cloudflare {method} {path} returned HTTP 401")
            if path.startswith("d1/database?"):
                return 200, list(databases)
            return 404, None

        with mock.patch.object(release, "cloudflare", fake), mock.patch.object(release, "note", notes.append), \
                mock.patch.dict(os.environ, env, clear=True):
            try:
                release.preflight(SHA)
                error = ""
            except SystemExit as stopped:
                error = str(stopped)
        self.assertEqual({method for method, _ in calls} - {"GET"}, set())
        return error, calls, "\n".join(notes)

    def test_lists_every_blank_setting_at_once_without_calling_cloudflare(self):
        # An unset secret or variable reaches the job as an empty string.
        error, calls, _ = self.run_preflight({name: "" for name in self.READY})
        for name in self.READY:
            self.assertIn(name, error)
        self.assertEqual(calls, [])

    def test_names_the_secret_that_cloudflare_rejects(self):
        for token, secret in (("web-token", "CLOUDFLARE_API_TOKEN"), ("api-token", "CORE_API_CLOUDFLARE_API_TOKEN")):
            with self.subTest(secret=secret):
                error, _, _ = self.run_preflight(self.READY, rejected=token)
                self.assertIn(f"reading with the production secret {secret}", error)
                self.assertIn("HTTP 401", error)

    def test_reads_both_workers_and_the_database_and_never_writes(self):
        name = release.config_for(SHA)["d1_databases"][0]["database_name"]
        error, calls, notes = self.run_preflight(self.READY, databases=[{"name": name, "uuid": ID}])
        self.assertEqual(error, "")
        self.assertEqual({token for _, token in calls}, {"web-token", "api-token"})
        self.assertIn(f"Found production D1 database {name} ({ID})", notes)

    def test_reports_an_absent_database_without_creating_it(self):
        error, _, notes = self.run_preflight(self.READY)
        self.assertEqual(error, "")
        self.assertIn("does not exist yet", notes)


# Stands in for the API deploy. Like Cloudflare, it rejects a service binding whose
# target Worker is not deployed, after the migrations have already run.
API_DEPLOY = """
import os, sys
log = lambda step: open(os.environ["STEP_LOG"], "a").write(step + "\\n")
if sys.argv[1:] == ["--preflight"]:
    log("preflight")
    sys.exit(int(os.environ["PREFLIGHT_EXIT"]))
log("migrations")
for service in os.environ["BOUND_SERVICES"].split():
    if not os.path.exists(os.path.join(os.environ["ACCOUNT"], service)):
        sys.exit(f"service binding target {service} does not exist")
log("api")
"""


def production(path):
    return tomllib.loads((release.ROOT / path).read_text())["env"]["production"]


class ReleaseOrderTest(unittest.TestCase):
    def release(self, preflight_exit=0):
        with tempfile.TemporaryDirectory() as directory:
            tree = Path(directory)
            for folder in ("scripts", ".github/scripts", "workers/api", "bin", "account"):
                (tree / folder).mkdir(parents=True)
            shutil.copy(release.ROOT / "scripts/release-deploy.sh", tree / "scripts")
            (tree / ".github/scripts/deploy_core_api.py").write_text(API_DEPLOY)
            (tree / ".github/scripts/wasm_budget.py").write_text("")
            (tree / "scripts/deploy-web.sh").write_text(
                'echo web >> "$STEP_LOG"\ntouch "$ACCOUNT/$WEB_WORKER"\n')
            for tool in ("worker-build", "npm"):
                stub = tree / "bin" / tool
                stub.write_text(f'#!/bin/sh\necho build >> "$STEP_LOG"\n')
                stub.chmod(0o755)
            env = os.environ | {
                "PATH": f"{tree / 'bin'}{os.pathsep}{os.environ['PATH']}",
                "STEP_LOG": str(tree / "steps"),
                "ACCOUNT": str(tree / "account"),
                "WEB_WORKER": production("wrangler.toml")["name"],
                "BOUND_SERVICES": " ".join(
                    s["service"] for s in production("workers/api/wrangler.toml")["services"]),
                "PREFLIGHT_EXIT": str(preflight_exit),
                "CLOUDFLARE_API_TOKEN": "synthetic",
            }
            run = subprocess.run(["bash", str(tree / "scripts/release-deploy.sh")],
                                 env=env, capture_output=True, text=True)
            return run, (tree / "steps").read_text().split()

    def test_a_first_release_deploys_the_bound_web_worker_before_the_api(self):
        run, steps = self.release()
        self.assertEqual(run.returncode, 0, run.stderr)
        self.assertEqual(steps, ["preflight", "build", "build", "web", "migrations", "api"])

    def test_a_failed_preflight_builds_and_changes_nothing(self):
        run, steps = self.release(preflight_exit=1)
        self.assertNotEqual(run.returncode, 0)
        self.assertEqual(steps, ["preflight"])


if __name__ == "__main__":
    unittest.main()
