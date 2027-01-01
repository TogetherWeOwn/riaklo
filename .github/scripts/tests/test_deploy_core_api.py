import io
import json
import os
from pathlib import Path
import re
import resource
import shutil
import signal
import sqlite3
import subprocess
import sys
import tempfile
import tomllib
import unittest
import urllib.parse
from unittest import mock

import deploy_core_api as release
from fake_cloudflare import INCOMPLETE, kept, serve

SHA = "a" * 40
ROOT = release.ROOT
FAKE = Path(__file__).with_name("fake_cloudflare.py")
ABSENT = object()
FILES = ("scripts/release-deploy.sh", "scripts/deploy-web.sh", "wrangler.toml", "workers/api/wrangler.toml",
         ".github/wasm-budget.json", ".github/scripts/deploy_core_api.py", ".github/scripts/release_state.py",
         ".github/scripts/release_preflight.py", ".github/scripts/http_client.py", ".github/scripts/test_site_sweep.py",
         ".github/scripts/wasm_budget.py")
WEB, API = "riaklo-core-web", "riaklo-core-api"
SITE = "site.example.test"
ACCOUNT = tomllib.loads((ROOT / "workers/api/wrangler.toml").read_text())["env"]["production"]["routes"][0]["pattern"]
DB = "11111111-2222-4333-8444-555555555555"
OTHER = "aaaaaaaa-2222-4333-8444-555555555555"
RUNS = "https://api.github.com/repos/owner/repo/actions/runs"
MIGRATION_COUNT = len(list((ROOT / "workers/api/migrations").glob("*.sql")))
MIGRATE = f"migrate to {MIGRATION_COUNT}"
FIRST_WRITES = ["web upload", "create database", MIGRATE, "api publish", "attach api", "web upload",
                "attach web"]
UPGRADE_WRITES = [MIGRATE, "api publish", "web upload"]
JOURNAL = """
const [file, action, saved, run, lost] = process.argv.slice(1);
const statuses = JSON.parse(saved);
const createCommitStatus = async (entry) => {
  if (lost === "before") throw new Error("GitHub did not take the status");
  const at = `2026-01-01T00:${String(statuses.length).padStart(2, "0")}:00Z`;
  statuses.push({ ...entry, id: statuses.length + 1, created_at: at });
  if (lost === "after") throw new Error("GitHub took the status but its answer was lost");
};
const context = { repo: { owner: "o", repo: "r" }, serverUrl: "https://example.test", runId: run, sha: "abc" };
const journal = require(file);
(async () => {
  if (action === "summarize") return console.log(JSON.stringify(journal.summarize(statuses)));
  try {
    await journal[action]({ github: { rest: { repos: { createCommitStatus } } }, context });
  } catch (error) {
    if (!lost) throw error;
    process.exitCode = 1;
  }
  console.log(JSON.stringify(statuses));
})();
"""

JOURNAL_STEP = """
const [file, action, saved, main, fail, actions] = process.argv.slice(1);
const { runs, jobs, unlisted = {}, unreadable } = JSON.parse(actions);
const listed = (rows, name) => {
  if (unreadable) throw new Error(unreadable);
  return Object.assign(rows, { total_count: rows.length + (unlisted[name] ?? 0) });
};
const github = {
  rest: {
    git: { getRef: async () => ({ data: { object: { sha: main } } }) },
    repos: {
      listCommitStatusesForRef: () => {
        if (fail) throw new Error(fail);
        return JSON.parse(saved).sort((a, b) => b.id - a.id);
      },
    },
    actions: {
      listWorkflowRuns: ({ workflow_id }) => listed(workflow_id === "deploy-production.yml" ? runs : [], "runs"),
      listJobsForWorkflowRunAttempt: ({ run_id, attempt_number }) =>
        listed(jobs[`${run_id} ${attempt_number}`], `${run_id} ${attempt_number}`),
    },
  },
  paginate: async (method, params, map = ({ data }) => data) => map({ data: method(params) }),
};
const core = { exportVariable: (name, value) => console.log(JSON.stringify({ [name]: value })) };
require(file)[action]({ github, context: { repo: { owner: "o", repo: "r" }, sha: "abc" }, core })
  .catch((error) => { console.error(error.message); process.exit(1); });
"""

def git(*args):
    return subprocess.check_output(["git", *args], cwd=ROOT, text=True).strip()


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


class HostnameRequestTest(unittest.TestCase):
    def test_asks_for_a_free_hostname_without_permission_to_replace_anything(self):
        sent = []

        def transport(url, *, method, data, **_):
            sent.append((method, url, json.loads(data)))
            response = io.BytesIO(b'{"success": true, "result": null}')
            response.status = 200
            return response

        target = release.release_state.Target("web-worker", "site.example.test", "CLOUDFLARE_API_TOKEN")
        env = {"CLOUDFLARE_API_TOKEN": "t", "CLOUDFLARE_ACCOUNT_ID": "a"}
        with mock.patch("test_site_sweep.open_url", transport), mock.patch.dict(os.environ, env):
            release.attach(target)
        self.assertEqual(sent, [(
            "PUT", "https://api.cloudflare.com/client/v4/accounts/a/workers/scripts/web-worker/domains/records",
            {"override_scope": False, "override_existing_origin": False, "override_existing_dns_record": False,
             "origins": [{"hostname": "site.example.test"}]})])


class Account:
    def __init__(self, directory, live=False):
        self.tree = Path(directory)
        for file in FILES:
            (self.tree / file).parent.mkdir(parents=True, exist_ok=True)
            shutil.copy(ROOT / file, self.tree / file)
        shutil.copytree(ROOT / "workers/api/migrations", self.tree / "workers/api/migrations")
        for tool in ("bin/python3", "bin/worker-build", "bin/npm", "bin/node", "workers/api/node_modules/.bin/wrangler"):
            path = self.tree / tool
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(f'#!/bin/sh\nexec "{sys.executable}" -B "{FAKE}" "$0" "$@"\n')
            path.chmod(0o755)
        self.statuses, self.run, self.tried = [], 100, []
        self.world = {"workers": {}, "domains": {}, "dns": {}, "routes": [], "databases": {}, "zones": True,
                      "unreadable": [], "history": {}, "reads": [], "calls": [], "writes": []}
        if live:
            self.world["workers"] = {WEB: {"version": "web-old"}, API: {"version": "api-old", "db": DB}}
            self.world["domains"] = {SITE: WEB, ACCOUNT: API}
            self.world["databases"] = {DB: {"name": "riaklo-core-accounts", "applied": 10}}
            (self.tree / "release-plan.json").write_text(json.dumps({"journal": f"db={DB} web=web-0 api=api-0"}))
            (self.tree / "release-verified.json").write_text(json.dumps({"db": DB, "web": "web-old", "api": "api-old"}))
            self.starts("success")
            self.record("open")
            self.record("close")

    def starts(self, publish="skipped"):
        """A new attempt of self.run in GitHub Actions, a rerun if that run has one. publish: how its step that publishes
        ends."""
        attempt = 1 + sum(tried["run"] == self.run for tried in self.tried)
        at = f"2026-01-02T{len(self.tried) // 60:02}:{len(self.tried) % 60:02}"
        planned, opened = ("failure", "skipped") if publish == "skipped" else ("success", "success")
        steps = [{"name": "Plan the release and build", "conclusion": planned, "started_at": f"{at}:10Z"},
                 {"name": "Open the release in the journal", "conclusion": opened, "started_at": f"{at}:15Z"},
                 {"name": "Publish the release", "conclusion": publish, "started_at": f"{at}:20Z"}]
        job = {"status": "completed", "conclusion": "success" if publish == "success" else "failure",
               "created_at": f"{at}:01Z", "started_at": f"{at}:04Z", "completed_at": f"{at}:40Z",
               "runner_id": 7, "runner_name": "GitHub Actions 7", "steps": steps, "id": 9000 + len(self.tried),
               "run_id": self.run, "run_attempt": attempt, "run_url": f"{RUNS}/{self.run}"}
        created = next((tried["created_at"] for tried in self.tried if tried["run"] == self.run), f"{at}:00Z")
        self.tried.append({"run": self.run, "attempt": attempt, "status": "completed", "created_at": created,
                           "run_started_at": f"{at}:00Z", "updated_at": f"{at}:50Z", "jobs": [job]})
        return self.tried[-1]

    @staticmethod
    def never_started(tried, conclusion="cancelled"):
        """GitHub's record of a job that no runner took. It gives the time of its creation as its start."""
        job = tried["jobs"][0]
        job.update(conclusion=conclusion, started_at=job["created_at"], runner_id=0, runner_name="", steps=[])

    @staticmethod
    def startup_failure(tried):
        """GitHub's record of a run whose workflow file it could not use."""
        tried.update(conclusion="startup_failure", jobs=[])

    @staticmethod
    def publishing(tried):
        """The step of an attempt that publishes, or one that never began when no job of it ran."""
        return next((step for job in tried["jobs"] for step in job.get("steps", [])
                     if step["name"] == "Publish the release"), {"conclusion": "skipped"})

    def published_last(self):
        """The attempt that an operator finds in GitHub Actions as the last whose publish step began."""
        return max((tried for tried in self.tried if self.publishing(tried)["conclusion"] != "skipped"),
                   key=lambda tried: self.publishing(tried)["started_at"])

    def actions(self):
        """GitHub's answers about the workflow's runs. A rerun changes its run's row and leaves it in its old place. A run
        ends as its one job does. A test puts what a row says otherwise in the attempt's "row"."""
        def before(tried):
            return f"{RUNS}/{tried['run']}/attempts/{tried['attempt'] - 1}" if (tried["attempt"] or 1) > 1 else None

        runs = {tried["run"]: {"id": tried["run"], "run_attempt": tried["attempt"], "status": tried["status"],
                               "path": ".github/workflows/deploy-production.yml", "url": f"{RUNS}/{tried['run']}",
                               "previous_attempt_url": before(tried),
                               "conclusion": tried.get("conclusion", next(
                                   (job.get("conclusion") for job in tried["jobs"]), None)),
                               "created_at": tried["created_at"], "run_started_at": tried["run_started_at"],
                               "updated_at": tried["updated_at"]} | tried.get("row", {})
                for tried in self.tried}
        jobs = {f"{tried['run']} {tried['attempt']}": tried["jobs"] for tried in self.tried}
        return {"runs": list(runs.values())[::-1], "jobs": jobs}

    def journal_call(self, action, lost=""):
        attempt = str(self.tried[-1]["attempt"]) if self.tried else "1"
        call = subprocess.run(
            ["node", "-e", JOURNAL, str(ROOT / ".github/scripts/release-journal.cjs"), action,
             json.dumps(self.statuses), str(self.run), lost],
            env=os.environ | {"RUNNER_TEMP": str(self.tree), "GITHUB_RUN_ATTEMPT": attempt},
            capture_output=True, text=True)
        if call.returncode and not lost:
            raise AssertionError(f"the journal's {action} failed: {call.stderr}")
        return call.stdout

    def record(self, action, lost=""):
        """lost: GitHub's answer to the status is lost, before or after it kept the status, so the step fails."""
        self.statuses = json.loads(self.journal_call(action, lost))

    def journal(self):
        return self.journal_call("summarize")

    def command(self, command, **env):
        (self.tree / "world.json").write_text(json.dumps(self.world))
        base = {
            "PATH": f"{self.tree / 'bin'}:{os.environ['PATH']}", "HOME": str(self.tree), "RUNNER_TEMP": str(self.tree),
            "WORLD": str(self.tree / "world.json"), "GIT_DIR": git("rev-parse", "--absolute-git-dir"),
            "GIT_WORK_TREE": str(self.tree), "GITHUB_SHA": git("rev-parse", "HEAD"), "GITHUB_REF": "refs/heads/main",
            "GITHUB_REPOSITORY": "owner/repo", "GITHUB_EVENT_NAME": "workflow_dispatch",
            "GITHUB_WORKFLOW_REF": "owner/repo/.github/workflows/deploy-production.yml@refs/heads/main",
            "CLOUDFLARE_API_TOKEN": "web-token", "CORE_API_CLOUDFLARE_API_TOKEN": "api-token",
            "CLOUDFLARE_ACCOUNT_ID": "account", "WEB_URL": f"https://{SITE}", "CF_WEB_ANALYTICS_TOKEN": "0" * 32,
        }
        result = subprocess.run(command, cwd=self.tree, env=base | env, capture_output=True, text=True, timeout=60)
        self.world = json.loads((self.tree / "world.json").read_text())
        return result.returncode, result.stdout + result.stderr

    def phase(self, phase, **env):
        return self.command(["bash", "scripts/release-deploy.sh", phase], RELEASE_JOURNAL=self.journal(), **env)

    def release(self, between=None, lost=("", ""), **env):
        self.run += 1
        tried = self.starts()
        (self.tree / "release-database").unlink(missing_ok=True)
        self.world["api_published"] = False
        self.world.pop("lookups_fail", None)
        self.world.pop("drifted", None)
        self.world.pop("drifts", None)
        self.world.pop("put back tried", None)
        code, output = self.phase("build", **env)
        if code:
            return code, output
        plan, opening, _ = tried["jobs"][0]["steps"]
        plan["conclusion"], opening["conclusion"] = "success", "failure" if lost[0] == "open" else "success"
        journal = self.journal()
        self.record("open", lost[1] if lost[0] == "open" else "")
        if lost[0] == "open":
            return 1, output
        if between:
            between(self.world)
        code, output = self.command(
            ["bash", "scripts/release-deploy.sh", "publish"], RELEASE_JOURNAL=journal, **env)
        self.publishing(tried)["conclusion"] = "failure" if code else "success"
        tried["jobs"][0]["conclusion"] = "failure" if code or lost[0] else "success"
        self.record("remember")
        if not code:
            self.record("close", lost[1])
        return code or int(bool(lost[0])), output

    def open_entry(self):
        return json.loads(self.journal())["open"]

    def roll_back(self, *services):
        """What `wrangler rollback` leaves: a new deployment of the version each Worker served before."""
        for service in services:
            now = self.world["workers"][service]
            older = self.world["history"][service].pop()
            serve(self.world, service, older, **kept(now))


class ReleaseFlowTest(unittest.TestCase):
    def account(self, **kwargs):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        return Account(directory.name, **kwargs)

    def assert_both_hosts(self, account):
        self.assertEqual(account.world["domains"], {SITE: WEB, ACCOUNT: API})

    def test_a_first_release_publishes_the_web_hostname_last(self):
        account = self.account()
        code, output = account.release()
        self.assertEqual(code, 0, output)
        self.assertEqual(account.world["writes"], FIRST_WRITES)
        self.assert_both_hosts(account)
        self.assertIsNone(account.open_entry())

    def test_an_upgrade_keeps_its_database_and_publishes_web_after_the_api(self):
        account = self.account(live=True)
        code, output = account.release()
        self.assertEqual(code, 0, output)
        self.assertEqual(account.world["writes"], UPGRADE_WRITES)
        self.assertEqual(account.world["workers"][API]["db"], DB)
        self.assert_both_hosts(account)

    def test_another_ref_commit_or_workflow_reads_and_writes_nothing(self):
        for override in ({"GITHUB_REF": "refs/heads/topic"}, {"GITHUB_SHA": "b" * 40}, {"GITHUB_WORKFLOW_REF": "other"}):
            for phase in ("build", "publish"):
                with self.subTest(override=override, phase=phase):
                    account = self.account(live=True)
                    code, output = account.phase(phase, **override)
                    self.assertNotEqual(code, 0)
                    self.assertIn("Deploy production through", output)
                    self.assertEqual((account.world["reads"], account.world["calls"], account.world["writes"]),
                                     ([], [], []))

    def test_a_failed_upgrade_leaves_the_old_web_and_waits_for_an_explicit_resume(self):
        for fault, applied in (("migrate", 11), ("api-publish", MIGRATION_COUNT), ("api-smoke", MIGRATION_COUNT), ("web-publish", MIGRATION_COUNT)):
            with self.subTest(fault=fault):
                account = self.account(live=True)
                code, output = account.release(FAULT=fault)
                self.assertNotEqual(code, 0, output)
                self.assertEqual(account.world["workers"][WEB]["version"], "web-old")
                self.assertEqual(account.world["databases"][DB]["applied"], applied)
                self.assert_both_hosts(account)
                original = account.open_entry()
                self.assertEqual((original["db"], original["web"], original["api"]), (DB, "web-old", "api-old"))

                writes = list(account.world["writes"])
                code, output = account.release()
                self.assertIn(f"set CORE_API_RELEASE_RESUME to {original['run']}", output)
                self.assertEqual(account.world["writes"], writes)

                account.release(FAULT=fault, CORE_API_RELEASE_RESUME=original["run"])
                self.assertEqual(account.open_entry(), original, "a retry must not replace the recovery point")
                code, output = account.release(CORE_API_RELEASE_RESUME=original["run"])
                self.assertEqual(code, 0, output)
                self.assertIsNone(account.open_entry())
                self.assertEqual(account.world["databases"][DB]["applied"], MIGRATION_COUNT)

    def test_a_failed_web_smoke_keeps_the_original_versions_for_rollback(self):
        account = self.account(live=True)
        code, _ = account.release(FAULT="web-smoke")
        self.assertNotEqual(code, 0)
        for entry in account.statuses:
            entry["context"] = "release / production 2000-01"
        self.assertEqual((account.open_entry()["web"], account.open_entry()["api"]), ("web-old", "api-old"))

    def test_a_failed_first_release_never_publishes_the_web_hostname_and_resumes(self):
        for fault in ("create", "migrate", "api-publish", "attach-api", "api-smoke", "web-publish", "attach-web"):
            with self.subTest(fault=fault):
                account = self.account()
                code, output = account.release(FAULT=fault)
                self.assertNotEqual(code, 0, output)
                self.assertNotIn(SITE, account.world["domains"])
                original = account.open_entry()
                self.assertEqual((original["web"], original["api"]), ("none", "none"))
                self.assertEqual(original["db"], next(iter(account.world["databases"]), "new"))
                code, output = account.release(CORE_API_RELEASE_RESUME=original["run"])
                self.assertEqual(code, 0, output)
                self.assert_both_hosts(account)
                self.assertEqual(account.world["writes"].count("create database"), 1)

    def test_a_retry_is_held_to_the_database_the_first_attempt_created(self):
        def replace(world):
            (created,) = world["databases"]
            world["databases"] = {OTHER: world["databases"][created]}
            if API in world["workers"]:
                world["workers"][API]["db"] = OTHER

        for fault in ("migrate", "web-publish"):
            with self.subTest(fault=fault):
                account = self.account()
                account.release(FAULT=fault)
                replace(account.world)
                writes = list(account.world["writes"])
                code, output = account.release(CORE_API_RELEASE_RESUME=account.open_entry()["run"])
                self.assertNotEqual(code, 0)
                self.assertRegex(output, "Database drift|is missing")
                self.assertEqual(account.world["writes"], writes)

    def test_a_database_nothing_identifies_is_never_adopted(self):
        """docs/operations/03_release.md, A database nothing identifies: a create that lands but loses its answer and
        a create that fails before another writer makes the same name leave the same log, journal and stop. Only the
        Created line of an answered create names a database. A new name goes on and leaves the other untouched."""
        seen = {}
        for case, fault in (("landed", "create-unanswered"), ("another writer", "create-timeout")):
            account = self.account()
            code, output = account.release(FAULT=fault)
            self.assertNotEqual(code, 0)
            if case == "another writer":
                account.world["databases"][OTHER] = {"name": "riaklo-core-accounts", "applied": 3}
            (candidate,) = account.world["databases"]
            before = json.dumps(account.world["databases"])
            run = account.open_entry()["run"]
            writes = list(account.world["writes"])
            stops = [account.release(CORE_API_RELEASE_RESUME=run)[1].strip().splitlines()[-1] for _ in range(2)]
            self.assertEqual((account.world["writes"], json.dumps(account.world["databases"])), (writes, before))
            seen[case] = (output, account.journal(), stops)
            config = account.tree / "workers/api/wrangler.toml"
            config.write_text(config.read_text().replace('"riaklo-core-accounts"', '"riaklo-core-accounts-2"'))
            code, output = account.release(CORE_API_RELEASE_RESUME=run)
            self.assertEqual(code, 0, output)
            created = account.world["workers"][API]["db"]
            self.assertNotEqual(created, candidate)
            self.assertEqual(json.loads(account.journal())["releases"], [[created]])
            self.assertEqual(json.dumps({candidate: account.world["databases"][candidate]}), before)
        self.assertEqual(seen["landed"], seen["another writer"])
        output, _, (stop, _) = seen["landed"]
        self.assertNotIn("Created production D1 database", output)
        self.assertIn('follow "A database nothing identifies"', stop)

        account = self.account()
        code, output = account.release(FAULT="migrate")
        (created,) = account.world["databases"]
        account.statuses = account.statuses[:1]  # the runner was lost before the journal recorded the database
        self.assertIn(f"Created production D1 database riaklo-core-accounts ({created}).", output)
        code, output = account.release(CORE_API_RELEASE_RESUME=account.open_entry()["run"], CORE_API_D1_ID=created)
        self.assertEqual(code, 0, output)
        self.assertEqual(account.world["workers"][API]["db"], created)

    def test_a_push_never_resumes_so_a_merge_cannot_skip_the_inspection(self):
        """docs/operations/03_release.md, Fix forward: with CORE_API_RELEASE_RESUME left from a failed resume, the
        push of a merged fix stops before any write or journal entry. Only a manual run resumes."""
        account = self.account()
        account.release(FAULT="create-timeout")
        run = account.open_entry()["run"]
        self.assertNotEqual(account.release(FAULT="create-timeout", CORE_API_RELEASE_RESUME=run)[0], 0)
        config = account.tree / "workers/api/wrangler.toml"
        config.write_text(config.read_text().replace('"riaklo-core-accounts"', '"riaklo-core-accounts-2"'))
        for event in ("push", ""):
            before = (list(account.world["writes"]), list(account.statuses), json.dumps(account.world["databases"]))
            code, output = account.release(CORE_API_RELEASE_RESUME=run, GITHUB_EVENT_NAME=event)
            self.assertNotEqual(code, 0)
            self.assertIn(f"Only a manual run resumes run {run}", output)
            self.assertEqual((account.world["writes"], account.statuses, json.dumps(account.world["databases"])),
                             before)
        code, output = account.release(CORE_API_RELEASE_RESUME=run)
        self.assertEqual(code, 0, output)
        self.assertIsNone(account.open_entry())
        self.assertEqual(account.release(CORE_API_RELEASE_RESUME=run, GITHUB_EVENT_NAME="push")[0], 0)

    def refused(self, change, message, live=False, **env):
        account = self.account(live=live)
        change(account.world)
        code, output = account.release(**env)
        self.assertNotEqual(code, 0)
        self.assertIn(message, output)
        self.assertEqual((account.world["writes"], account.world["calls"]), ([], []))

    def test_a_hostname_it_cannot_safely_take_stops_the_release(self):
        nothing = lambda world: None
        self.refused(nothing, f"WEB_URL must not be {ACCOUNT}", WEB_URL=f"https://{ACCOUNT}")
        for host in (SITE, ACCOUNT):
            self.refused(lambda w: w["dns"].update({host: ["CNAME"]}), f"{host} has a CNAME record")
            self.refused(lambda w: w["domains"].update({host: "someone-else"}), "belongs to Worker someone-else")
        self.refused(lambda w: w["domains"].pop(SITE),
                     f"A release succeeded before but production has since lost {SITE}. No release", live=True)
        self.refused(lambda w: w.update(zones=False), "No zone")

    def test_another_workers_route_on_either_host_stops_the_release_before_any_write(self):
        for host in (SITE, ACCOUNT):
            parent = host.split(".", 1)[1]
            first = (f"{host}/*", f"http://{host}/*", f"https://{host}/*", f"https://{host}",
                     f"https://{host}/docs/*", f"*.{parent}/*", f"https://*{parent}/*", f"HTTPS://{host.upper()}/*")
            upgrade = (f"{host}/*", f"https://{host}/docs/*")
            for live, patterns in ((False, first), (True, upgrade)):
                for pattern in patterns:
                    with self.subTest(live=live, pattern=pattern):
                        self.refused(lambda w: w["routes"].append({"pattern": pattern, "script": "other"}),
                                     "would intercept", live=live)

    def test_routes_that_leave_both_hosts_alone_do_not_stop_a_release(self):
        unrelated = [{"pattern": pattern, "script": "other"} for pattern in (
            "different.example.test/*", "https://different.example.test/*", f"https://*.{SITE}/*",
            f"https://{SITE}.other.test/*", f"https://different.example.test/to/https://{SITE}/*")]
        own = [{"pattern": f"https://{SITE}/*", "script": WEB}, {"pattern": f"https://{ACCOUNT}/*", "script": API},
               {"pattern": "https://secondary.riaklo.com/*", "script": WEB},
               {"pattern": "https://secondary.example.test/*", "script": API}]
        for live, routes, writes in ((False, unrelated, FIRST_WRITES), (True, unrelated + own, UPGRADE_WRITES)):
            with self.subTest(live=live):
                account = self.account(live=live)
                account.world["routes"] = routes
                code, output = account.release()
                self.assertEqual(code, 0, output)
                self.assertEqual(account.world["writes"], writes)
                self.assert_both_hosts(account)

    def test_a_route_added_between_planning_and_publishing_stops_before_any_write(self):
        for live in (False, True):
            for host in (SITE, ACCOUNT):
                with self.subTest(live=live, host=host):
                    account = self.account(live=live)
                    route = {"pattern": f"https://{host}/docs/*", "script": "other"}
                    code, output = account.release(between=lambda world: world["routes"].append(route))
                    self.assertNotEqual(code, 0, output)
                    self.assertIn("would intercept", output)
                    self.assertEqual((account.world["writes"], account.world["calls"]), ([], []))

    def assert_competitor_kept(self, account, kind, host):
        if kind == "owner":
            self.assertEqual(account.world["domains"][host], "someone-else")
        elif kind == "dns":
            self.assertEqual(account.world["dns"][host], ["CNAME"])
            self.assertNotIn(host, account.world["domains"])
        else:
            self.assertEqual(account.world["routes"][0]["script"], "someone-else")

    def test_a_competing_change_during_a_release_survives_and_fails_the_release(self):
        first = [("migrate", "owner"), ("migrate", "dns"), ("migrate", "route"), ("support check", "owner"),
                 ("domain write", "owner"), ("domain write", "dns"), ("domain write", "route")]
        upgrade = [("migrate", "owner"), ("migrate", "route"), ("support check", "owner"), ("web upload", "owner"),
                   ("web upload", "route")]
        for live, cases in ((False, first), (True, upgrade)):
            for host in (SITE, ACCOUNT):
                for point, kind in cases:
                    with self.subTest(live=live, host=host, point=point, kind=kind):
                        account = self.account(live=live)
                        code, output = account.release(DRIFT=f"{point}|{kind}|{host}")
                        self.assertNotEqual(code, 0, output)
                        self.assert_competitor_kept(account, kind, host)
                        self.assertIsNotNone(account.open_entry())

    def test_an_attachment_removed_during_an_upgrade_is_not_taken_back(self):
        for host in (SITE, ACCOUNT):
            for point in ("migrate", "web upload"):
                with self.subTest(host=host, point=point):
                    account = self.account(live=True)
                    code, output = account.release(DRIFT=f"{point}|detach|{host}")
                    self.assertNotEqual(code, 0)
                    self.assertNotIn("Release verified", output)
                    self.assertNotIn(host, account.world["domains"])
                    self.assertIsNotNone(account.open_entry())

    def test_a_failed_ownership_lookup_publishes_nothing_more(self):
        for live, point, writes in ((False, "migrate", FIRST_WRITES[:3]), (False, "api smoke", FIRST_WRITES[:5]),
                                    (True, "migrate", UPGRADE_WRITES[:1]), (True, "api smoke", UPGRADE_WRITES[:2])):
            with self.subTest(live=live, point=point):
                account = self.account(live=live)
                code, output = account.release(DRIFT=f"{point}|lookup|{SITE}")
                self.assertNotEqual(code, 0)
                self.assertIn("returned HTTP 503", output)
                self.assertEqual(account.world["writes"], writes)

    def test_a_retry_must_target_the_original_hostnames(self):
        def move_api(account):
            config = account.tree / "workers/api/wrangler.toml"
            config.write_text(config.read_text().replace(f'pattern = "{ACCOUNT}"', 'pattern = "moved.example.test"'))

        def forget_hosts(account):
            for entry in account.statuses:
                entry["target_url"] = entry["target_url"].split("?")[0]

        for live, fault in ((True, "api-publish"), (False, "web-smoke")):
            for change, env in ((lambda account: None, {"WEB_URL": "https://alternate.example.test"}),
                                (move_api, {}), (forget_hosts, {})):
                with self.subTest(live=live, change=change.__name__, env=env):
                    account = self.account(live=live)
                    account.release(FAULT=fault)
                    entry = account.open_entry()
                    self.assertEqual((entry["web_host"], entry["api_host"]), (SITE, ACCOUNT))
                    before = (list(account.world["writes"]), account.world["workers"][WEB])
                    change(account)
                    code, output = account.release(CORE_API_RELEASE_RESUME=entry["run"], **env)
                    self.assertNotEqual(code, 0)
                    self.assertIn("Finish that release on its own hostnames", output)
                    self.assertEqual((account.world["writes"], account.world["workers"][WEB]), before)

    def test_an_attached_site_gets_no_new_web_until_the_api_passes(self):
        for live, fault in ((True, "api-publish"), (False, "web-smoke")):
            with self.subTest(live=live):
                account = self.account(live=live)
                account.release(FAULT=fault)
                resume = {"CORE_API_RELEASE_RESUME": account.open_entry()["run"]}
                version = account.world["workers"][WEB]
                for again in ("migrate", "api-publish", "api-smoke"):
                    code, _ = account.release(FAULT=again, **resume)
                    self.assertNotEqual(code, 0)
                    self.assertEqual(account.world["workers"][WEB], version, again)

    def test_a_hostname_on_a_worker_with_no_readable_deployment_stops_before_any_write(self):
        def unreadable(service):
            return lambda world: world["unreadable"].append(service)

        def gone(service):
            return lambda world: world["workers"].pop(service)

        for service in (WEB, API):
            for hide in (unreadable(service), gone(service)):
                for live, fault in ((True, "api-publish"), (False, "web-smoke")):
                    with self.subTest(service=service, hide=hide.__qualname__, live=live, when="retry"):
                        account = self.account(live=live)
                        account.release(FAULT=fault)
                        entry = account.open_entry()
                        hide(account.world)
                        before = (list(account.world["writes"]), json.dumps(account.world["workers"]),
                                  dict(account.world["domains"]))
                        code, output = account.release(FAULT="api-publish", CORE_API_RELEASE_RESUME=entry["run"])
                        self.assertNotEqual(code, 0)
                        self.assertIn("no readable deployment", output)
                        self.assertEqual((account.world["writes"], json.dumps(account.world["workers"]),
                                          account.world["domains"]), before)
                        self.assertEqual(account.open_entry(), entry)
                with self.subTest(service=service, hide=hide.__qualname__, when="inspection"):
                    self.refused(hide, "no readable deployment", live=True)
                with self.subTest(service=service, hide=hide.__qualname__, when="publication"):
                    account = self.account(live=True)
                    code, output = account.release(between=hide)
                    self.assertNotEqual(code, 0)
                    self.assertEqual(account.world["writes"], [])
            with self.subTest(service=service, when="another hostname"):
                self.refused(lambda w: w["domains"].update({"secondary.example.test": service}),
                             "no readable deployment")
            with self.subTest(service=service, when="a route elsewhere"):
                self.refused(lambda w: w["routes"].append({"pattern": "other.example.test/*", "script": service}),
                             "no readable deployment")

    def test_a_route_to_a_worker_with_no_deployment_stops_a_retry_before_any_write(self):
        for service, own, other, fault in ((WEB, "example.test", "riaklo.com", "migrate"),
                                           (API, "riaklo.com", "example.test", "attach-api")):
            for hide in ("gone", "unreadable"):
                for zone, late in ((own, False), (other, False), (own, True), (other, True)):
                    with self.subTest(service=service, hide=hide, zone=zone, late=late):
                        account = self.account()
                        account.release(FAULT=fault)
                        entry = account.open_entry()
                        if hide == "gone":
                            account.world["workers"].pop(service)
                        else:
                            account.world["unreadable"].append(service)
                        route = {"pattern": f"https://secondary.{zone}/*", "script": service}
                        env = {"DRIFT": f"publish routes read|routed|{service}@secondary.{zone}"} if late else {}
                        if not late:
                            account.world["routes"].append(route)
                        before = (list(account.world["writes"]), json.dumps(account.world["workers"]))
                        code, output = account.release(CORE_API_RELEASE_RESUME=entry["run"], **env)
                        self.assertNotEqual(code, 0)
                        self.assertIn("no readable deployment", output)
                        self.assertEqual((account.world["writes"], json.dumps(account.world["workers"])), before)
                        self.assertIn(route, account.world["routes"])
                        self.assertEqual(account.open_entry(), entry)

    def test_a_retry_without_routes_to_a_missing_worker_finishes(self):
        unrelated = [{"pattern": "https://other.example.test/*", "script": "other"},
                     {"pattern": "https://other.riaklo.com/*", "script": "other"}]
        for service, fault in ((WEB, "migrate"), (API, "attach-api")):
            with self.subTest(service=service):
                account = self.account()
                account.release(FAULT=fault)
                account.world["workers"].pop(service)
                account.world["routes"] = list(unrelated)
                code, output = account.release(CORE_API_RELEASE_RESUME=account.open_entry()["run"])
                self.assertEqual(code, 0, output)
                self.assertIsNone(account.open_entry())
                self.assert_both_hosts(account)
                self.assertEqual(account.world["routes"], unrelated)

    def test_a_route_to_a_worker_new_to_this_release_stops_it_before_the_next_upload(self):
        for point, kind, name, writes in (
                ("web upload", "routed", f"{WEB}@secondary.riaklo.com", FIRST_WRITES[:1]),
                ("migrate", "routed", f"{API}@secondary.riaklo.com", FIRST_WRITES[:3]),
                ("migrate", "attached", f"{WEB}@{SITE}", FIRST_WRITES[:3])):
            service = name.split("@")[0]
            with self.subTest(kind=kind, name=name):
                account = self.account()
                code, output = account.release(DRIFT=f"{point}|{kind}|{name}")
                self.assertNotEqual(code, 0)
                self.assertIn(f"routes to {service}", output)
                self.assertEqual(account.world["writes"], writes)
                self.assertIsNotNone(account.open_entry())

    def test_a_first_release_creates_no_database_once_its_web_upload_changes(self):
        for event, web in (("unreadable", {"version": "web-0"}), ("redeployed", {"version": f"{WEB}-restored"})):
            with self.subTest(event=event):
                account = self.account()
                code, output = account.release(DRIFT=f"web upload|{event}|{WEB}")
                self.assertNotEqual(code, 0)
                self.assertIn("where this release expected its own upload, version web-0", output)
                self.assertIn("This release has not created a database. Do not redeploy or resume", output)
                self.assertEqual(account.world["writes"], ["web upload"])
                self.assertEqual(account.world["databases"], {})
                self.assertEqual(account.world["workers"], {WEB: web})
                entry = account.open_entry()
                self.assertEqual((entry["db"], entry["web"], entry["api"]), ("new", "none", "none"))
                account.world["unreadable"] = []
                code, output = account.release(CORE_API_RELEASE_RESUME=entry["run"])
                self.assertEqual(code, 0, output)
                self.assertIsNone(account.open_entry())
                self.assert_both_hosts(account)
                self.assertEqual(account.world["writes"], ["web upload", *FIRST_WRITES[1:]])
                (database,) = account.world["databases"]
                self.assertEqual(account.world["workers"][API]["db"], database)

    def test_every_production_write_follows_a_fresh_read_of_both_workers_and_their_routes(self):
        for live in (False, True):
            with self.subTest(live=live):
                account = self.account(live=live)
                code, output = account.release()
                self.assertEqual(code, 0, output)
                reads, marks = account.world["reads"], account.world["reads_at_write"]
                for index, write in enumerate(account.world["writes"]):
                    since = reads[marks[index - 1] if index else 0:marks[index]]
                    for path in (f"workers/scripts/{WEB}/deployments", f"workers/scripts/{API}/deployments",
                                 "/workers/routes"):
                        self.assertTrue(any(path in read for read in since), (write, path))

    def stopped_first_release_without_web(self, hide):
        account = self.account()
        account.release(FAULT="migrate")
        if hide == "gone":
            account.world["workers"].pop(WEB)
        else:
            account.world["unreadable"].append(WEB)
        return account, account.open_entry()

    def test_a_restoration_during_the_web_checks_stops_the_early_upload(self):
        for kind, name, hide in (("restored", f"{WEB}@{SITE}", "gone"),
                                 ("attached", f"{WEB}@{SITE}", "unreadable"),
                                 ("routed", f"{WEB}@sibling.example.test", "unreadable"),
                                 ("routed", f"{WEB}@sibling.riaklo.com", "unreadable")):
            with self.subTest(kind=kind, name=name):
                account, entry = self.stopped_first_release_without_web(hide)
                site = {"version": f"{WEB}-restored"} if kind == "restored" else account.world["workers"][WEB]
                writes, databases = list(account.world["writes"]), json.dumps(account.world["databases"])
                code, output = account.release(CORE_API_RELEASE_RESUME=entry["run"],
                                               DRIFT=f"support check|{kind}|{name}")
                self.assertNotEqual(code, 0)
                self.assertIn(f"routes to {WEB}", output)
                self.assertEqual(account.world["writes"], writes)
                self.assertEqual(account.world["workers"].get(WEB), site)
                self.assertNotIn(API, account.world["workers"])
                self.assertEqual(json.dumps(account.world["databases"]), databases)
                self.assertEqual(account.open_entry(), entry)
                account.world["unreadable"] = []
                code, output = account.release(CORE_API_RELEASE_RESUME=entry["run"])
                self.assertEqual(code, 0, output)
                self.assertIsNone(account.open_entry())
                self.assert_both_hosts(account)
                self.assertEqual(account.world["workers"][API]["db"], entry["db"])
                self.assertEqual(account.world["databases"][entry["db"]]["applied"], MIGRATION_COUNT)
                attach = [] if kind in ("restored", "attached") else ["attach web"]
                self.assertEqual(account.world["writes"][len(writes):],
                                 [MIGRATE, "api publish", "attach api", "web upload", *attach])

    def test_a_worker_changed_during_a_release_keeps_its_version_and_stops_the_release(self):
        published = FIRST_WRITES[:5]
        for live, point, service, writes, retry in (
                (True, "support check", WEB, [MIGRATE, "api publish"], UPGRADE_WRITES),
                (True, "migrate", API, [MIGRATE], UPGRADE_WRITES),
                (False, "api smoke", WEB, published, [MIGRATE, "api publish", "web upload", "attach web"]),
                (False, "api smoke", API, published, [MIGRATE, "api publish", "web upload", "attach web"]),
                (None, "support check", WEB, [], [MIGRATE, "api publish", "attach api", "web upload",
                                                  "attach web"])):
            with self.subTest(live=live, point=point, service=service):
                if live is None:
                    account, entry = self.stopped_first_release_without_web("gone")
                    env = {"CORE_API_RELEASE_RESUME": entry["run"]}
                else:
                    account, env = self.account(live=live), {}
                before = list(account.world["writes"])
                databases = json.dumps(account.world["databases"])
                code, output = account.release(DRIFT=f"{point}|redeployed|{service}", **env)
                self.assertNotEqual(code, 0)
                self.assertIn(f"{service} has version {service}-restored where this release expected", output)
                self.assertEqual(account.world["writes"][len(before):], writes)
                self.assertEqual(account.world["workers"][service]["version"], f"{service}-restored")
                if not writes:
                    self.assertEqual(json.dumps(account.world["databases"]), databases)
                entry = account.open_entry()
                self.assertIsNotNone(entry)
                if live:
                    self.assertEqual((entry["web"], entry["api"]), ("web-old", "api-old"))
                done = len(account.world["writes"])
                code, output = account.release(CORE_API_RELEASE_RESUME=entry["run"])
                self.assertEqual(code, 0, output)
                self.assertIsNone(account.open_entry())
                self.assert_both_hosts(account)
                self.assertEqual(account.world["writes"][done:], retry)

    def overlapped(self, scenario):
        """An account ready for the release in scenario: an upgrade, a first launch, or the retry of a first launch
        that stopped before its web upload. Returns it, the resume settings and the entry the retry continues."""
        if scenario == "upgrade":
            return self.account(live=True), {}, None
        if scenario == "first launch":
            return self.account(), {}, None
        account, entry = self.stopped_first_release_without_web("gone")
        return account, {"CORE_API_RELEASE_RESUME": entry["run"]}, entry

    def deployments(self, account, service):
        code, output = account.command(["python3", "-c", "import json, sys; sys.path.insert(0, sys.argv[1]); "
                                        "import fake_cloudflare as f; "
                                        "print(json.dumps(f.deployments(f.load(), sys.argv[2])))",
                                        str(FAKE.parent), service])
        self.assertEqual(code, 0, output)
        return json.loads(output)

    def test_a_change_that_lands_just_before_an_upload_is_put_back_and_stops_the_release(self):
        cases = [("upgrade", "web handoff", WEB), ("upgrade", "api handoff", API),
                 ("first launch", "web handoff", WEB), ("first launch", "api handoff", API),
                 ("retry", "web handoff", WEB), ("retry", "api handoff", API)]
        for scenario, point, service in cases:
            role = "web" if service == WEB else "api"
            with self.subTest(scenario=scenario, service=service, control=True):
                account, env, entry = self.overlapped(scenario)
                code, output = account.release(**env)
                self.assertEqual(code, 0, output)
                self.assertNotIn("put back", account.world["writes"] + [output])
                self.assertIsNone(account.open_entry())
            with self.subTest(scenario=scenario, service=service):
                account, env, entry = self.overlapped(scenario)
                before = len(account.world["writes"])
                databases = json.dumps(account.world["databases"])
                code, output = account.release(DRIFT=f"{point}|redeployed|{service}", **env)
                self.assertNotEqual(code, 0, output)
                self.assertNotIn("Release verified", output)
                self.assertIn(f"{service} changed after this release last read it", output)
                self.assertIn(f"The release put {service}-restored at 100% back", output)
                # What serves: the restored version, in a new deployment directly above the release's own upload.
                listed = self.deployments(account, service)
                self.assertEqual(account.world["workers"][service]["version"], f"{service}-restored")
                top, upload, replaced = (row["versions"][0]["version_id"] for row in listed[:3])
                self.assertEqual((top, replaced), (f"{service}-restored", f"{service}-restored"))
                self.assertRegex(upload, rf"^{role}-\d+$")
                writes = account.world["writes"][before:]
                self.assertEqual(writes[-2:], [{"web": "web upload", "api": "api publish"}[role], f"put back {role}"])
                if service == WEB and scenario != "upgrade":
                    self.assertNotIn(API, account.world["workers"])
                    self.assertEqual(json.dumps(account.world["databases"]), databases)
                # What stays in the journal: the entry this release opened or continued, with its recovery point.
                opened = account.open_entry()
                self.assertIsNotNone(opened)
                if entry:
                    self.assertEqual(opened, entry)
                elif scenario == "upgrade":
                    self.assertEqual((opened["db"], opened["web"], opened["api"]), (DB, "web-old", "api-old"))
                else:
                    self.assertEqual((opened["web"], opened["api"]), ("none", "none"))
                # Nothing more is written by a plain rerun, and a named resume replaces the restore deliberately.
                writes = list(account.world["writes"])
                code, output = account.release()
                self.assertNotEqual(code, 0)
                self.assertEqual(account.world["writes"], writes)
                code, output = account.release(CORE_API_RELEASE_RESUME=opened["run"])
                self.assertEqual(code, 0, output)
                self.assertIsNone(account.open_entry())
                self.assert_both_hosts(account)
                self.assertEqual(account.world["writes"].count("create database"), 1 if scenario != "upgrade" else 0)

    def test_a_put_back_that_does_not_verify_names_the_deployment_to_restore(self):
        for scenario, point, service in (("upgrade", "web handoff", WEB), ("upgrade", "api handoff", API),
                                         ("first launch", "web handoff", WEB)):
            role = "web" if service == WEB else "api"
            with self.subTest(scenario=scenario, service=service):
                account, env, _ = self.overlapped(scenario)
                code, output = account.release(DRIFT=f"{point}|redeployed|{service}", FAULT=f"put-back-{role}", **env)
                self.assertNotEqual(code, 0)
                self.assertIn("Cloudflare refused the put-back", output)
                self.assertIn(f"`wrangler versions deploy {service}-restored@100% --name {service}`", output)
                self.assertNotIn("Release verified", output)
                self.assertNotIn(f"put back {role}", account.world["writes"])
                self.assertRegex(account.world["workers"][service]["version"], rf"^{role}-\d+$")
                self.assertIsNotNone(account.open_entry())

    OVERLAPS = (("upgrade", "web handoff", WEB), ("upgrade", "api handoff", API),
                ("first launch", "web handoff", WEB), ("first launch", "api handoff", API),
                ("retry", "web handoff", WEB), ("retry", "api handoff", API))
    UNCLEAR = ("reorder", "tie", "duplicate", "missing", "undated", "unsplit")

    def test_unclear_history_after_an_upload_stops_the_release_without_another_write(self):
        """Records out of order, at the same time, listed twice, missing, undated or with a partial split leave the
        deployment the upload replaced unknown, with or without a restore just before the upload."""
        cases = [(scenario, point, service, kind) for scenario, point, service in self.OVERLAPS
                 for kind in self.UNCLEAR if kind != "missing" or scenario == "upgrade"]
        cases += [("upgrade", None, service, kind) for service in (WEB, API) for kind in self.UNCLEAR]
        for scenario, point, service, kind in cases:
            role = "web" if service == WEB else "api"
            with self.subTest(scenario=scenario, service=service, kind=kind, restored=bool(point)):
                account, env, entry = self.overlapped(scenario)
                if point:
                    env["DRIFT"] = f"{point}|redeployed|{service}"
                before = len(account.world["writes"])
                databases = json.dumps(account.world["databases"])
                code, output = account.release(TAMPER=f"upload|{kind}|{service}", **env)
                self.assertNotEqual(code, 0, output)
                self.assertNotIn("Release verified", output)
                self.assertIn(f"This release uploaded version {account.world['workers'][service]['version']} to "
                              f"{service} and cannot tell what that upload replaced", output)
                self.assertIn(f"`wrangler versions deploy <version-id>@<percentage>% ... --name {service}`", output)
                self.assertIn("the journal entry stays open", output)
                writes = account.world["writes"][before:]
                self.assertEqual(writes[-1], {"web": "web upload", "api": "api publish"}[role])
                self.assertNotIn(f"put back {role}", writes)
                # What serves: the release's own upload. A restore stays listed directly below it.
                listed = self.deployments(account, service)
                self.assertRegex(account.world["workers"][service]["version"], rf"^{role}-\d+$")
                if point:
                    self.assertEqual(listed[1]["versions"], [{"version_id": f"{service}-restored", "percentage": 100}])
                if service == WEB and scenario != "upgrade":
                    self.assertNotIn(API, account.world["workers"])
                    self.assertEqual(json.dumps(account.world["databases"]), databases)
                opened = account.open_entry()
                self.assertIsNotNone(opened)
                if entry:
                    self.assertEqual(opened, entry)
                code, output = account.release(CORE_API_RELEASE_RESUME=opened["run"])
                self.assertEqual(code, 0, output)
                self.assertIsNone(account.open_entry())

    def test_history_after_a_put_back_names_a_deployment_to_restore_only_when_it_is_complete(self):
        """A change just before or just after the put-back, or a refused put-back, read back from a complete list or
        from one that misses records, misses the upload or ties two dates. Only a complete list names a deployment,
        and nothing ever says that no restore is needed."""
        cases = [("upgrade", point, service, change, history) for _, point, service in self.OVERLAPS[:2]
                 for change in ("none", "before", "after", "refused")
                 for history in ("complete", "missing", "noupload", "tie")]
        cases += [(scenario, point, service, change, history) for scenario, point, service in self.OVERLAPS[2:]
                  for change, history in (("none", "complete"), ("before", "complete"), ("before", "missing"),
                                          ("refused", "tie"))]
        for scenario, point, service, change, history in cases:
            role = "web" if service == WEB else "api"
            with self.subTest(scenario=scenario, service=service, change=change, history=history):
                account, env, _ = self.overlapped(scenario)
                drift = f"{point}|redeployed|{service}"
                if change in ("before", "after"):
                    drift += f";{'put back' if change == 'before' else 'after put back'}|newer|{service}"
                if change == "refused":
                    env["FAULT"] = f"put-back-{role}"
                if history != "complete":
                    env["TAMPER"] = f"put back|{history}|{service}"
                code, output = account.release(DRIFT=drift, **env)
                self.assertNotEqual(code, 0, output)
                self.assertNotIn("Release verified", output)
                self.assertNotIn("nothing needs deploying", output)
                self.assertIn("Nothing more is written to either Worker and the journal entry stays open", output)
                self.assertIsNotNone(account.open_entry())
                # What serves, and the last write: the put-back, or the upload when Cloudflare refused it.
                version = account.world["workers"][service]["version"]
                if change == "refused":
                    self.assertEqual(account.world["writes"][-1], {"web": "web upload", "api": "api publish"}[role])
                    self.assertRegex(version, rf"^{role}-\d+$")
                else:
                    self.assertEqual(account.world["writes"][-1], f"put back {role}")
                    self.assertEqual(version, f"{service}-{'newer' if change == 'after' else 'restored'}")
                if scenario == "upgrade" or service == API:
                    self.assertRegex(output, r"This release applied its migrations to database [0-9a-f-]{36} before "
                                             "uploading the API. They stay, and the release writes nothing more to "
                                             "the database.")
                else:
                    self.assertNotIn("applied its migrations", output)
                named = re.findall(r"`wrangler versions deploy ([^<`][^`]*)`", output)
                if history != "complete":
                    self.assertIn("Do not redeploy or resume from this message", output)
                    self.assertIn("reconcile every deployment", output)
                    self.assertEqual(named, [])
                elif change == "none":
                    self.assertIn(f"The release put {service}-restored at 100% back as deployment", output)
                    self.assertEqual(named, [])
                elif change == "before":
                    self.assertIn("came after this release's upload and the put-back replaced it", output)
                    self.assertEqual(named, [f"{service}-newer@100% --name {service}"])
                elif change == "after":
                    self.assertIn("serves and is newer than this release's deployments, so leave it", output)
                    self.assertEqual(named, [])
                else:
                    self.assertIn("Cloudflare refused the put-back", output)
                    self.assertIn("The list shows the whole history since this release's last read", output)
                    self.assertEqual(named, [f"{service}-restored@100% --name {service}"])

    def test_a_split_restore_is_put_back_with_every_version_at_its_share(self):
        for scenario, point, service in self.OVERLAPS[:3]:
            role = "web" if service == WEB else "api"
            shares = [{"version_id": f"{service}-restored", "percentage": 10},
                      {"version_id": f"{service}-restored-b", "percentage": 90}]
            with self.subTest(scenario=scenario, service=service):
                account, env, _ = self.overlapped(scenario)
                code, output = account.release(DRIFT=f"{point}|split|{service}", **env)
                self.assertNotEqual(code, 0, output)
                self.assertIn(f"The release put {service}-restored at 10%, {service}-restored-b at 90% back", output)
                top, upload, replaced = self.deployments(account, service)[:3]
                self.assertEqual((sorted(top["versions"], key=str), replaced["versions"]), (shares, shares))
                self.assertRegex(upload["versions"][0]["version_id"], rf"^{role}-\d+$")
                self.assertIsNotNone(account.open_entry())
            with self.subTest(scenario=scenario, service=service, put_back="refused"):
                account, env, _ = self.overlapped(scenario)
                code, output = account.release(DRIFT=f"{point}|split|{service}", FAULT=f"put-back-{role}", **env)
                self.assertNotEqual(code, 0, output)
                self.assertIn(f"`wrangler versions deploy {service}-restored@10% {service}-restored-b@90% --name "
                              f"{service}`", output)
                self.assertNotIn("wrangler rollback", output)
                self.assertRegex(account.world["workers"][service]["version"], rf"^{role}-\d+$")
                self.assertIsNotNone(account.open_entry())

    def test_two_reads_that_disagree_about_the_same_deployment_name_no_restore_target(self):
        """The list read after the put-back records the upload or the restore it replaced differently than the read
        before it: shares swapped or dates moved. Shares listed in another order are the same deployment."""
        cases = [(scenario, point, service, outcome, kind)
                 for scenario, point, service in self.OVERLAPS[:2] for outcome in ("accepted", "refused")
                 for kind in ("complete", "reshuffled", "swapped", "redated")]
        cases += [(scenario, point, service, outcome, "swapped") for scenario, point, service in
                  (self.OVERLAPS[2], self.OVERLAPS[5]) for outcome in ("accepted", "refused")]
        for scenario, point, service, outcome, kind in cases:
            role = "web" if service == WEB else "api"
            shares = f"{service}-restored@10% {service}-restored-b@90% --name {service}"
            with self.subTest(scenario=scenario, service=service, outcome=outcome, kind=kind):
                account, env, _ = self.overlapped(scenario)
                if outcome == "refused":
                    env["FAULT"] = f"put-back-{role}"
                if kind != "complete":
                    env["TAMPER"] = f"put back|{kind}|{service}"
                code, output = account.release(DRIFT=f"{point}|split|{service}", **env)
                self.assertNotEqual(code, 0, output)
                self.assertNotIn("Release verified", output)
                self.assertIn("Nothing more is written to either Worker and the journal entry stays open", output)
                self.assertIsNotNone(account.open_entry())
                uploaded = {"web": "web upload", "api": "api publish"}[role]
                self.assertEqual(account.world["writes"][-1], f"put back {role}" if outcome == "accepted" else uploaded)
                named = re.findall(r"`wrangler versions deploy ([^<`][^`]*)`", output)
                if kind in ("swapped", "redated"):
                    self.assertIn("the two reads contradict each other", output)
                    self.assertIn("Do not redeploy or resume from this message", output)
                    self.assertNotIn("back as deployment", output)
                    self.assertEqual(named, [])
                elif outcome == "accepted":
                    self.assertIn(f"The release put {service}-restored at 10%, {service}-restored-b at 90% back as "
                                  "deployment", output)
                    self.assertEqual(named, [])
                else:
                    self.assertNotIn("Do not redeploy or resume", output)
                    self.assertEqual(named, [shares])

    def test_a_list_that_cannot_show_the_upload_on_top_stops_with_no_target(self):
        """A split or another version lands just after the upload, the list omits the upload under a stale split, or
        the read after a restore fails, breaks off, or lists a null deployment or a single share short of 100%. The
        release cannot tell what serves or what its upload replaced."""
        for scenario, point, service in self.OVERLAPS:
            role = "web" if service == WEB else "api"
            uploaded = {"web": "web upload", "api": "api publish"}[role]
            restored = {"DRIFT": f"{point}|redeployed|{service}"}
            shown = f"After the upload the {service} list shows "
            failed = (f"Reading the {service} deployments after the upload failed: Cloudflare GET "
                      f"workers/scripts/{service}/deployments ")
            unclear = f"{service} has no readable deployment history: it lists "
            cases = {"split after the upload": ({"DRIFT": f"after upload|split|{service}"}, shown),
                     "restore after the upload": ({"DRIFT": f"after upload|redeployed|{service}"}, shown),
                     "upload missing under a split": ({"DRIFT": f"{point}|split|{service}",
                                                       "TAMPER": f"upload|noupload|{service}"}, shown),
                     "read fails": (restored | {"FAULT": f"list-after-upload-{role}"}, failed + "returned HTTP 500"),
                     "read times out": (restored | {"BROKEN": f"upload|timeout|{service}"},
                                        failed + "timed out (TimeoutError) with the secret"),
                     "read cut short": (restored | {"BROKEN": f"upload|cut|{service}"},
                                        failed + "got a response cut short (IncompleteRead) with the secret"),
                     "no envelope": (restored | {"BROKEN": f"upload|envelope|{service}"},
                                     failed + "returned HTTP 200 without a readable response with the secret"),
                     "null deployment": (restored | {"BROKEN": f"upload|null|{service}"},
                                         unclear + "an entry that is not a deployment, so"),
                     "share short of 100%": (restored | {"BROKEN": f"upload|near|{service}"},
                                             unclear + f"deployment {service}@{role}-")}
            for kind, (fault, first) in cases.items():
                with self.subTest(scenario=scenario, service=service, kind=kind):
                    account, env, entry = self.overlapped(scenario)
                    databases = json.dumps(account.world["databases"])
                    code, output = account.release(**fault, **env)
                    self.assertNotEqual(code, 0, output)
                    message = output.strip().splitlines()[-1]
                    self.assertTrue(message.startswith(first), message)
                    if first == shown:
                        self.assertIn("first, where this release expected its own upload, version", message)
                    if first.startswith(unclear):
                        self.assertIn("so which deployment replaced which is unclear. This release uploaded", message)
                    for sentence in (f"This release uploaded version {role}-", f"to {service} and cannot tell what "
                                     "that upload replaced.", "Nothing more is written to either Worker and the "
                                     "journal entry stays open.", "Do not redeploy or resume from this message.",
                                     "reconcile every deployment", "Then resume or roll back as the runbook says."):
                        self.assertIn(sentence, message)
                    for absent in ("Finish that deployment", "Release verified", "back as deployment", "serves",
                                   "Traceback", "read timed out", "web-token", "api-token"):
                        self.assertNotIn(absent, output)
                    self.assertEqual(re.findall(r"`wrangler versions deploy ([^<`][^`]*)`", output), [])
                    self.assertEqual(account.world["writes"][-1], uploaded)
                    self.assertNotIn(f"put back {role}", account.world["writes"])
                    if service == WEB and scenario != "upgrade":
                        self.assertNotIn(API, account.world["workers"])
                        self.assertEqual(json.dumps(account.world["databases"]), databases)
                        self.assertIn("This release has", message)
                    else:
                        self.assertRegex(message, r"applied its migrations to database [0-9a-f-]{36} before uploading")
                    opened = account.open_entry()
                    self.assertIsNotNone(opened)
                    if entry:
                        self.assertEqual(opened, entry)
                    # A resume after reconciliation starts with the preflight. It refuses a split that really serves,
                    # but not one the list only showed above the upload it omitted.
                    writes = list(account.world["writes"])
                    code, output = account.release(CORE_API_RELEASE_RESUME=opened["run"])
                    if kind == "split after the upload":
                        self.assertNotEqual(code, 0)
                        self.assertIn(f"{service} is split between versions. Finish that deployment", output)
                        self.assertEqual(account.world["writes"], writes)
                    else:
                        self.assertEqual(code, 0, output)
                        self.assertIsNone(account.open_entry())

    def test_a_put_back_without_a_clear_answer_or_confirmation_names_no_target(self):
        """The put-back lands but its answer times out, breaks off or is unreadable, or the list read to confirm it
        fails, breaks off, or lists a null deployment or a single share short of 100%. The release cannot tell what
        serves, so it writes nothing more and asks for reconciliation."""
        put = "The put-back got no usable answer: Cloudflare POST workers/scripts/{}/deployments "
        read = ("The put-back did not verify. It cannot show what serves or what the put-back replaced, because the "
                "list is unreadable: ")
        get, listed = read + "Cloudflare GET workers/scripts/{}/deployments ", read + "{} has no readable deployment "
        kinds = {("post", "timeout"): put + "timed out (TimeoutError)",
                 ("post", "cut"): put + "got a response cut short (IncompleteRead)",
                 ("post", "envelope"): put + "returned HTTP 200 without a readable response",
                 ("put back", "500"): get + "returned HTTP 500",
                 ("put back", "timeout"): get + "timed out (TimeoutError)",
                 ("put back", "cut"): get + "got a response cut short (IncompleteRead)",
                 ("put back", "envelope"): get + "returned HTTP 200 without a readable response",
                 ("put back", "null"): listed + "history: it lists an entry that is not a deployment, so",
                 ("put back", "near"): listed + "history: it lists deployment {}@"}
        cases = [(scenario, point, service, kind) for scenario, point, service in self.OVERLAPS[:2] for kind in kinds]
        cases += [(scenario, point, service, kind) for scenario, point, service in self.OVERLAPS[2:]
                  for kind in (("post", "timeout"), ("put back", "timeout"), ("put back", "near"))]
        for scenario, point, service, (when, kind) in cases:
            role = "web" if service == WEB else "api"
            with self.subTest(scenario=scenario, service=service, when=when, kind=kind):
                account, env, entry = self.overlapped(scenario)
                databases = json.dumps(account.world["databases"])
                code, output = account.release(DRIFT=f"{point}|redeployed|{service}", BROKEN=f"{when}|{kind}|{service}",
                                               **env)
                self.assertNotEqual(code, 0, output)
                message = output.strip().splitlines()[-1]
                self.assertTrue(message.startswith(f"{service} changed after this release last read it"), message)
                self.assertIn(kinds[when, kind].format(service, service), message)
                if when == "post":
                    self.assertIn("because whether the put-back landed is unknown.", message)
                for sentence in ("Nothing more is written to either Worker and the journal entry stays open.",
                                 "Do not redeploy or resume from this message.", "reconcile every deployment",
                                 "Then resume or roll back as the runbook says."):
                    self.assertIn(sentence, message)
                for absent in ("Release verified", "back as deployment", "The list shows the whole history",
                               "Traceback", "read timed out", "web-token", "api-token"):
                    self.assertNotIn(absent, output)
                self.assertEqual(re.findall(r"`wrangler versions deploy ([^<`][^`]*)`", output), [])
                # The put-back landed and is the last write. The release wrote nothing after it.
                self.assertEqual(account.world["writes"][-1], f"put back {role}")
                self.assertEqual(account.world["writes"].count(f"put back {role}"), 1)
                self.assertEqual(account.world["workers"][service]["version"], f"{service}-restored")
                if service == WEB and scenario != "upgrade":
                    self.assertNotIn(API, account.world["workers"])
                    self.assertEqual(json.dumps(account.world["databases"]), databases)
                    self.assertIn("This release has", message)
                else:
                    self.assertRegex(message, r"applied its migrations to database [0-9a-f-]{36} before uploading")
                opened = account.open_entry()
                self.assertIsNotNone(opened)
                if entry:
                    self.assertEqual(opened, entry)
                code, output = account.release(CORE_API_RELEASE_RESUME=opened["run"])
                self.assertEqual(code, 0, output)
                self.assertIsNone(account.open_entry())

    def test_a_put_back_that_may_have_landed_claims_no_refusal_owner_or_target(self):
        """A server error, a timeout, an unreadable answer, a partial list or an answer without a deployment ID
        leaves open whether the put-back landed, whether or not it did and whether or not another change came just
        before or after it. Only a 4xx status refuses it, and only then may a complete list name what serves and what
        to restore."""
        upload = {"web": "web upload", "api": "api publish"}
        answers = ("500", "502", "503", "timeout", "envelope", "partial", "noid")
        cases = [(scenario, point, service, answer, landed, change) for scenario, point, service in self.OVERLAPS[:2]
                 for answer in answers for landed in (True, False) for change in ("none", "before", "after")
                 if (landed or (answer != "noid" and change != "after"))]
        cases += [(scenario, point, service, answer, landed, "before") for scenario, point, service in self.OVERLAPS[2:]
                  for answer, landed in (("500", True), ("500", False), ("partial", True))]
        cases += [(scenario, point, service, answer, False, change) for scenario, point, service in self.OVERLAPS[:2]
                  for answer in ("400", "409") for change in ("none", "before")]
        for scenario, point, service, answer, landed, change in cases:
            role = "web" if service == WEB else "api"
            with self.subTest(scenario=scenario, service=service, answer=answer, landed=landed, change=change):
                account, env, entry = self.overlapped(scenario)
                drift = f"{point}|redeployed|{service}"
                if change != "none":
                    drift += f";{'put back' if change == 'before' else 'after put back'}|newer|{service}"
                where = "post" if landed else "post unapplied"
                code, output = account.release(DRIFT=drift, BROKEN=f"{where}|{answer}|{service}", **env)
                self.assertNotEqual(code, 0, output)
                message = output.strip().splitlines()[-1]
                self.assertTrue(message.startswith(f"{service} changed after this release last read it"), message)
                for sentence in ("Nothing more is written to either Worker and the journal entry stays open.",):
                    self.assertIn(sentence, message)
                for absent in ("Release verified", "back as deployment", "Traceback", "web-token", "api-token"):
                    self.assertNotIn(absent, output)
                named = re.findall(r"`wrangler versions deploy ([^<`][^`]*)`", output)
                if answer.startswith("4"):
                    # A definitive refusal: nothing landed, and the complete list says what serves.
                    self.assertIn(f"Cloudflare refused the put-back: Cloudflare POST workers/scripts/{service}/"
                                  f"deployments returned HTTP {answer}", message)
                    self.assertIn("The list shows the whole history since this release's last read", message)
                    if change == "before":
                        self.assertIn(f"Deployment {service}@{service}-newer#", message)
                        self.assertIn("serves and is newer than this release's deployments, so leave it", message)
                        self.assertEqual(named, [])
                    else:
                        self.assertEqual(named, [f"{service}-restored@100% --name {service}"])
                else:
                    self.assertNotIn("refused", output)
                    self.assertIn("because whether the put-back landed is unknown." if answer != "noid" else
                                  "because Cloudflare did not say which deployment the put-back made.", message)
                    if answer != "noid":
                        self.assertIn(f"The put-back got no usable answer: Cloudflare POST workers/scripts/{service}/"
                                      "deployments ", message)
                    for sentence in ("Do not redeploy or resume from this message.", "reconcile every deployment",
                                     "Then resume or roll back as the runbook says."):
                        self.assertIn(sentence, message)
                    for absent in ("The list shows the whole history", "so leave it", "whoever made it agrees",
                                   "came after this release's upload"):
                        self.assertNotIn(absent, output)
                    self.assertEqual(named, [])
                # The last write: the put-back if it landed, otherwise the upload. Nothing after it.
                writes = account.world["writes"]
                self.assertEqual(writes.count(f"put back {role}"), int(landed))
                self.assertEqual(writes[-1], f"put back {role}" if landed else upload[role])
                serving = account.world["workers"][service]["version"]
                if change == "after":
                    self.assertEqual(serving, f"{service}-newer")
                elif landed:
                    self.assertEqual(serving, f"{service}-restored")
                elif change == "before":
                    self.assertEqual(serving, f"{service}-newer")
                else:
                    self.assertRegex(serving, rf"^{role}-\d+$")
                if scenario == "upgrade" or service == API:
                    self.assertRegex(message, r"This release applied its migrations to database [0-9a-f-]{36} before "
                                              "uploading the API. They stay, and the release writes nothing more to "
                                              "the database.")
                else:
                    self.assertIn("This release has", message)
                    self.assertNotIn("applied its migrations", message)
                opened = account.open_entry()
                self.assertIsNotNone(opened)
                if entry:
                    self.assertEqual(opened, entry)
                code, output = account.release(CORE_API_RELEASE_RESUME=opened["run"])
                self.assertEqual(code, 0, output)
                self.assertIsNone(account.open_entry())

    def test_a_put_back_keeps_later_writes_and_erasures_in_the_database(self):
        """Real migrations on a local SQLite file stand in for D1. The release and its put-back only add schema."""
        account = self.account(live=True)
        path = account.tree / "accounts.sqlite3"
        with sqlite3.connect(path) as db:
            for file in sorted((ROOT / "workers/api/migrations").glob("*.sql"))[:10]:
                db.executescript(file.read_text())
            db.executescript("INSERT INTO accounts VALUES ('kept', 'kept@example.test', 1);"
                             "INSERT INTO accounts VALUES ('erased', 'erased@example.test', 2);"
                             "DELETE FROM accounts WHERE sub = 'erased';")
        account.world["databases"][DB]["sqlite"] = str(path)
        # The restored API takes a member's write the moment it serves, after the release migrated the database.
        account.world["drift_sql"] = {DB: "INSERT INTO accounts VALUES ('later', 'later@example.test', 3);"}

        def members():
            with sqlite3.connect(path) as db:
                return sorted(row[0] for row in db.execute("SELECT sub FROM accounts"))

        code, output = account.release(DRIFT=f"api handoff|redeployed|{API}")
        self.assertNotEqual(code, 0)
        self.assertIn(f"This release applied its migrations to database {DB} before uploading the API. They stay, "
                      "and the release writes nothing more to the database.", output)
        self.assertEqual(account.world["workers"][API]["version"], f"{API}-restored")
        self.assertEqual(members(), ["kept", "later"])
        self.assertEqual(account.world["databases"][DB]["applied"], MIGRATION_COUNT)
        self.assertFalse([call for call in account.world["calls"] if "d1/" in call])
        with sqlite3.connect(path) as db:
            db.execute("INSERT INTO accounts VALUES ('after', 'after@example.test', 4)")
        account.world.pop("drift_sql")
        code, output = account.release(CORE_API_RELEASE_RESUME=account.open_entry()["run"])
        self.assertEqual(code, 0, output)
        self.assertEqual(members(), ["after", "kept", "later"])

    UNDO = (("hostnames", lambda world: world["domains"].clear()), ("API", lambda world: world["workers"].pop(API)),
            ("web", lambda world: world["workers"].pop(WEB)))

    def test_undoing_a_first_release_resumes_only_while_its_entry_is_open(self):
        """Nothing asks anyone to take production down, but it can happen by hand. A first release whose entry is open
        then resumes on its database when named, whatever is left. A closed one never resumes. Only reattaching its
        hostnames brings it back to an upgrade."""
        lost = {1: f"production has since lost {SITE}, {ACCOUNT}",
                2: f"production has since lost the API Worker, {SITE}, {ACCOUNT}", 3: "its Workers are gone"}
        for fault in ("attach-web", ""):
            for depth in (1, 2, 3):
                with self.subTest(outcome="unfinished" if fault else "closed", undo=depth):
                    account = self.account()
                    code, output = account.release(FAULT=fault)
                    self.assertEqual(bool(code), bool(fault), output)
                    (database,) = account.world["databases"]
                    path = account.tree / "accounts.sqlite3"
                    with sqlite3.connect(path) as db:
                        for file in sorted((ROOT / "workers/api/migrations").glob("*.sql")):
                            db.executescript(file.read_text())
                        db.executescript("INSERT INTO accounts VALUES ('kept', 'kept@example.test', 1);"
                                         "INSERT INTO accounts VALUES ('erased', 'erased@example.test', 2);"
                                         "DELETE FROM accounts WHERE sub = 'erased';"
                                         "INSERT INTO accounts VALUES ('later', 'later@example.test', 3);")
                    account.world["databases"][database]["sqlite"] = str(path)
                    entry = account.open_entry()
                    run = entry["run"] if entry else str(account.run)
                    for _, step in self.UNDO[:depth]:
                        step(account.world)
                    for settings in ({}, {"CORE_API_D1_ID": database}, {"CORE_API_RELEASE_RESUME": run},
                                     {"CORE_API_D1_ID": database, "CORE_API_RELEASE_RESUME": run}):
                        if fault and "CORE_API_RELEASE_RESUME" in settings:
                            continue
                        writes = list(account.world["writes"])
                        code, output = account.release(**settings)
                        message = output.strip().splitlines()[-1]
                        self.assertNotEqual(code, 0, output)
                        self.assertEqual(account.world["writes"], writes)
                        if fault:
                            self.assertIn(f"Run {run} opened a release", message)
                            self.assertIn(f"set CORE_API_RELEASE_RESUME to {run}", message)
                        else:
                            self.assertEqual(message, release.release_state.lost_after_release(lost[depth]))
                            self.assertNotIn("set CORE_API_D1_ID", output)
                            journal = json.loads(account.journal())
                            self.assertEqual((journal["released"], journal["releases"], journal["open"]),
                                             (True, [[database]], None))
                    if fault:
                        code, output = account.release(CORE_API_RELEASE_RESUME=run, CORE_API_D1_ID=database)
                        self.assertEqual(code, 0, output)
                        self.assertIsNone(account.open_entry())
                        self.assertEqual(account.world["workers"][API]["db"], database)
                    elif depth == 1:
                        account.world["domains"] = {SITE: WEB, ACCOUNT: API}
                        code, output = account.release()
                        self.assertEqual(code, 0, output)
                        self.assertEqual(account.world["writes"][-3:], [MIGRATE, "api publish", "web upload"])
                    self.assertEqual(list(account.world["databases"]), [database])
                    self.assertEqual(account.world["databases"][database]["applied"], MIGRATION_COUNT)
                    with sqlite3.connect(path) as db:
                        self.assertEqual(sorted(row[0] for row in db.execute("SELECT sub FROM accounts")),
                                         ["kept", "later"])

    def test_a_deployment_list_that_contradicts_its_order_stops_before_any_write(self):
        def listed(service, *dates):
            def change(world):
                current = world["workers"][service]["version"]
                world["workers"][service]["deployments"] = [
                    {"created_on": date, "versions": [{"version_id": f"older-{index}" if index else current,
                                                        "percentage": 100}]} for index, date in enumerate(dates)]
            return change

        for service in (WEB, API):
            for dates in (("2026-01-02T03:04:05Z", "2026-01-02T03:04:06Z"), ("2026-01-02T03:04:05Z", None),
                          (None, "2026-01-02T03:04:05Z"), ("2026-01-02T03:04:05Z", "2026-01-02T03:04:04")):
                with self.subTest(service=service, dates=dates, when="planning"):
                    self.refused(listed(service, *dates), "deployment", live=True)
                with self.subTest(service=service, dates=dates, when="publication"):
                    account = self.account(live=True)
                    code, output = account.release(between=listed(service, *dates))
                    self.assertNotEqual(code, 0)
                    self.assertIn("deployment", output)
                    self.assertEqual(account.world["writes"], [])

    @staticmethod
    def with_history(account, rows):
        """Both Workers with this many deployments, newest first. Only the newest runs what the release expects."""
        for service in (WEB, API):
            now = account.world["workers"][service]["version"]
            account.world["workers"][service]["deployments"] = [
                {"id": f"{service}-{index}", "created_on": f"2026-01-02T{23 - index // 3600:02}:"
                 f"{59 - index // 60 % 60:02}:{59 - index % 60:02}.123Z",
                 "versions": [{"version_id": f"older-{index}" if index else now, "percentage": 100}]}
                for index in range(rows)]

    def test_a_history_longer_than_a_page_is_read_to_its_end(self):
        """A Worker gains a deployment with every release, and Cloudflare answers with a page of them. The release
        reads every page, so a long history stops nothing, and an unclear one stops it on whatever page it is."""
        for rows in (11, 99, 100, 101, 200, 250):
            with self.subTest(rows=rows):
                account = self.account(live=True)
                self.with_history(account, rows)
                code, output = account.release()
                self.assertEqual(code, 0, output)
                planned = json.loads((account.tree / "release-plan.json").read_text())["live"]
                self.assertEqual((planned["web"], planned["api"]), ("web-old", "api-old"))
                self.assertEqual(account.world["writes"], UPGRADE_WRITES)
                self.assertEqual(len(self.deployments(account, API)), rows + 1)
        for service in (WEB, API):
            def twice(world):
                self.with_history(account, 250)
                world["workers"][service]["deployments"][240] = world["workers"][service]["deployments"][3]
            with self.subTest(service=service, unclear="on the third page"):
                account = self.account(live=True)
                twice(account.world)
                code, output = account.release()
                self.assertNotEqual(code, 0)
                self.assertIn(f"{service} has no readable deployment history: it lists deployment {service}-3 twice",
                              output)
                self.assertEqual((account.world["writes"], account.world["calls"]), ([], []))

    def test_pages_that_disagree_stop_before_any_write(self):
        """Every page the release reads has to agree on the whole list, the empty one after a full last page too."""
        for rows, page, info in ((100, 2, {"total_count": 300}), (100, 2, {"total_pages": 3}),
                                 (100, 2, {"cursor": "next"}), (100, 2, {"count": 7}), (250, 1, {"total_count": 100}),
                                 (250, 1, {"total_pages": 1}), (250, 2, {"page": 1}), (250, 3, {"total_count": 251}),
                                 (250, 3, {"cursors": {"after": "next"}})):
            with self.subTest(rows=rows, page=page, info=info):
                account = self.account(live=True)
                self.with_history(account, rows)
                account.world["result_info"] = {f"per_page=100&page={page}": info}
                code, output = account.release()
                self.assertNotEqual(code, 0, output)
                self.assertIn("returned part of a list", output)
                self.assertEqual((account.world["writes"], account.world["calls"]), ([], []))

    def test_an_incomplete_history_stops_before_the_next_write(self):
        """Each kind of deployment list that is not the whole history, or that nobody can tell is, at every read a
        release makes. The list is right in every other way, so only what result_info says can stop the release."""
        upgrade = [("planning", [], {}), ("publication", [], {}), ("after the migrations", [MIGRATE], {}),
                   *((f"after the {role} upload", UPGRADE_WRITES[:writes], {"BROKEN": f"upload|{{kind}}|{service}"})
                     for service, role, writes in ((API, "API", 2), (WEB, "web", 3))),
                   *((f"after the {role} put-back", UPGRADE_WRITES[:writes] + [f"put back {role.lower()}"],
                      {"BROKEN": f"put back|{{kind}}|{service}",
                       "DRIFT": f"{role.lower()} handoff|redeployed|{service}"})
                     for service, role, writes in ((API, "API", 2), (WEB, "web", 3)))]
        first = [("after the first web upload", ["web upload"], {"BROKEN": f"upload|{{kind}}|{WEB}"}),
                 ("after the first API upload", FIRST_WRITES[:4], {"BROKEN": f"upload|{{kind}}|{API}"})]
        for live, stage, writes, faults in [(True, *case) for case in upgrade] + [(False, *case) for case in first]:
            for kind, info in INCOMPLETE.items():
                with self.subTest(stage=stage, history=kind):
                    account = self.account(live=live)
                    env = {name: fault.format(kind=kind) for name, fault in faults.items()}
                    between = None
                    if stage == "planning":
                        account.world["result_info"] = {"/deployments": info}
                    elif stage == "publication":
                        def between(world, info=info):
                            world["result_info"] = {"/deployments": info}
                    elif stage == "after the migrations":
                        env["DRIFT"] = f"migrate|incomplete|{kind}"
                    code, output = account.release(between=between, **env)
                    self.assertNotEqual(code, 0, output)
                    self.assertIn("returned part of a list", output)
                    self.assertEqual(account.world["writes"], writes)
                    self.assertNotIn("Release verified", output)
                    self.assertEqual(re.findall(r"`wrangler versions deploy ([^<`][^`]*)`", output), [])
                    self.assertNotIn("Traceback", output)
                    entry = account.open_entry()
                    self.assertEqual(entry is None, stage == "planning")
                    if stage.startswith("after the") and "migrations" not in stage:
                        self.assertIn("Do not redeploy or resume from this message.", output)
                    if entry and kind == "more pages":
                        account.world.pop("result_info", None)
                        code, output = account.release(CORE_API_RELEASE_RESUME=entry["run"])
                        self.assertEqual(code, 0, output)
                        self.assertIsNone(account.open_entry())

    def test_a_list_that_says_more_rows_follow_stops_before_any_write(self):
        more = ({"cursor": "next"}, {"cursors": {"after": "next"}}, {"page": 1, "total_pages": 2},
                {"page": 1, "per_page": 20, "count": "rows", "total_count": 21}, {"total_pages": 2},
                {"page": 2, "total_pages": 2}, {"page": 2}, {"count": 7}, {"cursors": {"before": "last"}},
                {"count": True, "page": 1}, {"total_pages": "1"}, {"cursors": "next"}, "next", [])
        for live, key in ((False, "workers/routes"), (True, "workers/routes"), (False, "workers/domains"),
                          (True, "workers/domains"), (False, "dns_records")):
            for info in more:
                with self.subTest(live=live, key=key, info=info):
                    self.refused(lambda w: w.update(result_info={key: info}), "returned part of a list", live=live)
        for live in (False, True):
            with self.subTest(live=live, info="complete"):
                account = self.account(live=live)
                account.world["result_info"] = dict.fromkeys(
                    ("workers/routes", "workers/domains", "dns_records", "/deployments"),
                    {"page": 1, "per_page": 20, "count": "rows", "total_count": "rows", "total_pages": 1,
                     "cursor": ""})
                code, output = account.release()
                self.assertEqual(code, 0, output)
            with self.subTest(live=live, info="none"):
                account = self.account(live=live)
                account.world["result_info"] = {"/deployments": False}
                code, output = account.release()
                self.assertEqual(code, 0, output)

    def test_a_blank_version_counts_as_unreadable(self):
        for service in (WEB, API):
            with self.subTest(service=service):
                self.refused(lambda w: w["workers"][service].update(version=""), "no readable deployment", live=True)

    def test_a_first_release_ignores_other_workers_hostnames(self):
        account = self.account()
        account.world["domains"] = {"other.example.test": "another", f"www.{SITE}": "another"}
        code, output = account.release()
        self.assertEqual(code, 0, output)
        self.assertEqual(account.world["writes"], FIRST_WRITES)

    def test_success_needs_the_uploaded_versions_binding_and_hosts_after_the_smoke_checks(self):
        cases = [(True, "rollback", WEB), (True, "rollback", API), (False, "rollback", WEB),
                 (True, "unreadable", WEB), (True, "unreadable", API), (False, "unreadable", WEB),
                 (False, "unreadable", API), (True, "detach", SITE), (False, "detach", ACCOUNT),
                 (True, "rebind", OTHER), (False, "lookup", SITE)]
        for live, kind, name in cases:
            with self.subTest(live=live, kind=kind, name=name):
                account = self.account(live=live)
                if kind == "rebind":
                    account.world["databases"][OTHER] = {"name": "riaklo-core-accounts", "applied": MIGRATION_COUNT}
                code, output = account.release(DRIFT=f"web smoke|{kind}|{name}")
                self.assertNotEqual(code, 0, output)
                self.assertNotIn("Release verified", output)
                entry = account.open_entry()
                self.assertIsNotNone(entry)
                self.assertEqual((entry["web"], entry["api"]), ("web-old", "api-old") if live else ("none", "none"))

    def test_success_needs_wrangler_to_report_the_version_it_deployed(self):
        for live in (True, False):
            for fault in ("unreported-web", "unreported-api", "blank-web", "blank-api"):
                with self.subTest(live=live, fault=fault):
                    account = self.account(live=live)
                    code, output = account.release(FAULT=fault)
                    self.assertNotEqual(code, 0, output)
                    self.assertNotIn("Release verified", output)
                    self.assertIsNotNone(account.open_entry())

    def test_names_the_secret_that_cloudflare_rejects(self):
        for token, secret in (("web-token", "CLOUDFLARE_API_TOKEN"), ("api-token", "CORE_API_CLOUDFLARE_API_TOKEN")):
            with self.subTest(secret=secret):
                self.refused(lambda world: None, f"returned HTTP 401 with the secret {secret}", REJECTED=token)

    def test_an_unexpected_database_stops_the_release(self):
        nothing = lambda world: None
        self.refused(nothing, "CORE_API_D1_ID must be a D1 database ID", CORE_API_D1_ID="not-an-id")
        self.refused(nothing, "Database drift", live=True, CORE_API_D1_ID=OTHER)
        self.refused(lambda w: w["databases"].clear(), "is missing", live=True)
        self.refused(nothing, "is missing", CORE_API_D1_ID=DB)
        self.refused(lambda w: w["databases"].update({OTHER: {"name": "riaklo-core-accounts"}}),
                     "nothing identifies it")
        self.refused(lambda w: w["databases"][DB].update(name="other"), "is not named", live=True)
        self.refused(lambda w: w["databases"][DB].update(version="alpha"), "Time Travel", live=True)
        self.refused(lambda w: w["databases"].update({f"{n:032x}": {"name": f"riaklo-core-accounts-{n}"}
                                                      for n in range(100)}), "nothing identifies it")
        account = self.account(live=True)
        account.world.update(workers={}, domains={}, databases={})
        code, output = account.release()
        self.assertIn("A release succeeded before but its Workers are gone", output)
        self.assertEqual(account.world["writes"], [])

    @staticmethod
    def rewrite(account, *releases, unfinished=()):
        """Replaces the journal: one success per entry of releases after an opening entry for each database it lists,
        then open entries for the databases in unfinished."""
        pending, success = account.statuses[0], account.statuses[-1]
        opening = [dict(pending, description=f"db={db} web=web-0 api=api-0") for db in unfinished]
        rows = [row for dbs in releases for row in [dict(pending, description=f"db={db} web=web-0 api=api-0")
                                                    for db in dbs] + [success]]
        account.statuses = [dict(row, id=n) for n, row in enumerate(rows + opening, 1)]

    def test_after_a_release_only_its_database_continues(self):
        """docs/operations/03_release.md, Database: every successful release must have recorded the same one
        database, and the open entries at most that one. Otherwise, or with an API Worker bound to a replacement of
        the same name, every release and retry stops before a write, whatever CORE_API_D1_ID says."""
        def replace(world):
            world["databases"][OTHER] = {"name": "riaklo-core-accounts", "applied": 0, "version": "production"}
            world["workers"][API]["db"] = OTHER

        def only_other(world):
            replace(world)
            del world["databases"][DB]

        nothing = lambda world: None
        cases = [(replace, None, (), f"the last successful release used {DB}."),
                 (nothing, ([DB], []), (), "successful release 2 recorded no database."),
                 (only_other, ([], [OTHER]), (), "successful release 1 recorded no database; successful release 2"),
                 (nothing, ([DB, OTHER],), (), f"successful release 1 recorded {DB}, {OTHER}."),
                 (nothing, ([DB], [OTHER]), (), f"successful release 2 recorded {OTHER}."),
                 (nothing, ([DB],), (DB, OTHER), f"the unfinished release recorded {DB}, {OTHER}.")]
        for change, releases, unfinished, message in cases:
            for pin in ("", DB, OTHER):
                with self.subTest(message=message, pin=pin):
                    account = self.account(live=True)
                    change(account.world)
                    if releases:
                        self.rewrite(account, *releases, unfinished=unfinished)
                    for _ in range(2):
                        code, output = account.release(CORE_API_D1_ID=pin)
                        self.assertNotEqual(code, 0, output)
                        self.assertIn(message, output.strip().splitlines()[-1])
                        self.assertEqual((account.world["writes"], account.world["calls"]), ([], []))
                        if releases:
                            self.assertTrue(output.strip().endswith("Releasing again needs a reviewed code change."))
        account = self.account(live=True)
        replace(account.world)
        self.assertNotEqual(account.release()[0], 0)
        account.world["workers"][API]["db"] = DB
        for _ in range(2):
            code, output = account.release()
            self.assertEqual(code, 0, output)
        self.assertEqual(account.world["writes"], UPGRADE_WRITES * 2)
        self.assertEqual((account.world["workers"][API]["db"], account.world["databases"][OTHER]["applied"]), (DB, 0))
        self.assertEqual(json.loads(account.journal())["releases"], [[DB]] * 3)

    def test_a_change_between_planning_and_publishing_stops_before_any_write(self):
        def rebind(world):
            world["databases"][OTHER] = {"name": "riaklo-core-accounts", "applied": 10}
            world["workers"][API]["db"] = OTHER

        for change in (rebind, lambda w: w["workers"][WEB].update(version="web-hand-edit"),
                       lambda w: w["domains"].update({SITE: "someone-else"})):
            account = self.account(live=True)
            code, output = account.release(between=change)
            self.assertNotEqual(code, 0, output)
            self.assertEqual(account.world["writes"], [])

    def test_the_workflow_journals_before_publishing_and_closes_only_after(self):
        steps = (ROOT / ".github/workflows/deploy-production.yml").read_text()
        order = ["release-journal.cjs').read(", "release-deploy.sh build", "release-journal.cjs').open(",
                 "release-deploy.sh publish", "release-journal.cjs').remember(", "release-journal.cjs').close("]
        self.assertEqual(sorted(order, key=steps.index), order)

    def test_the_workflow_has_the_one_job_and_the_steps_that_the_inspection_reads(self):
        """GitHub Actions gives an attempt's steps by these names, as the account above does."""
        workflow = (ROOT / ".github/workflows/deploy-production.yml").read_text()
        self.assertEqual(re.findall(r"^  (\w+):$", workflow.split("\njobs:\n")[1], re.M), ["deploy_production"])
        for name, runs in (("Publish the release", "release-deploy.sh publish"),
                           ("Close the release and publish the deploy commit status", "release-journal.cjs').close(")):
            step = workflow.split(f"      - name: {name}\n")[1].split("      - name: ")[0]
            self.assertIn(runs, step)
            self.assertNotIn("if:", step)

    def test_inspection_sends_only_reads_and_names_every_blank_setting(self):
        inspect = ["python3", "-B", ".github/scripts/deploy_core_api.py", "--preflight"]
        account = self.account(live=True)
        code, output = account.command(inspect, RELEASE_JOURNAL=account.journal())
        self.assertEqual(code, 0, output)
        self.assertEqual((account.world["calls"], account.world["writes"]), ([], []))

        blank = dict.fromkeys(("CLOUDFLARE_API_TOKEN", "CORE_API_CLOUDFLARE_API_TOKEN", "CLOUDFLARE_ACCOUNT_ID",
                               "WEB_URL", "CF_WEB_ANALYTICS_TOKEN"), "")
        account = self.account()
        code, output = account.command(inspect, RELEASE_JOURNAL=account.journal(), **blank)
        self.assertNotEqual(code, 0)
        for name in blank:
            self.assertIn(name, output)
        self.assertEqual(account.world["reads"], [])


class InspectionJournalTest(unittest.TestCase):
    """The read-only inspection agrees with the production journal. Unknown history is never empty history, a
    resume is recovery, and only a pair that one completed release recorded clears consumers."""

    def account(self, **kwargs):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        return Account(directory.name, **kwargs)

    @staticmethod
    def journal_step(account, action, main="abc", fail="", limit=None, **env):
        """A github-script step of core-prod-inspect.yml against a fake GitHub holding the account's statuses and runs.
        limit caps the size of any file the step writes, in bytes. GITHUB_STEP_SUMMARY comes only from env."""
        def cap():
            signal.signal(signal.SIGXFSZ, signal.SIG_IGN)
            resource.setrlimit(resource.RLIMIT_FSIZE, (limit, limit))

        base = {key: value for key, value in os.environ.items() if key != "GITHUB_STEP_SUMMARY"}
        result = subprocess.run(["node", "-e", JOURNAL_STEP, str(ROOT / ".github/scripts/release-journal.cjs"), action,
                                 json.dumps(account.statuses), main, fail, json.dumps(account.actions())],
                                env=base | {"RUNNER_TEMP": str(account.tree)} | env, capture_output=True,
                                text=True, preexec_fn=cap if limit is not None else None)
        return result.returncode, result.stdout, result.stderr

    def inspect(self, account, journal=None, before_preflight=None, before_recheck=None, main="abc", fail="",
                summary_file=None, summary_limit=None, **env):
        """core-prod-inspect.yml after its inventory: read the journal, run the preflight, then recheck main and the
        journal and report. A failed step ends the job, as in Actions. summary_file replaces the last step's summary
        file, and ABSENT leaves it unset. summary_limit caps its size. Returns the job's code, its output and the
        summary the last step saved."""
        summary = account.tree / "step-summary.md"
        summary.unlink(missing_ok=True)
        if journal is None:
            code, out, err = self.journal_step(account, "read")
            self.assertEqual(code, 0, err)
            exported = {k: v for line in out.splitlines() for k, v in json.loads(line).items()}
        else:
            exported = {"RELEASE_JOURNAL": journal, "RELEASE_JOURNAL_LATEST": "0"}
        if before_preflight:
            before_preflight(account)
        before = (len(account.world["calls"]), len(account.world["writes"]), json.dumps(account.statuses))
        code, output = account.command(["python3", "-B", ".github/scripts/deploy_core_api.py", "--preflight"],
                                       GITHUB_STEP_SUMMARY=str(summary), **exported, **env)
        after = (len(account.world["calls"]), len(account.world["writes"]), json.dumps(account.statuses))
        self.assertEqual(after, before, "the inspection must only read")
        for premature in ("Inspection passed", "Consumer ready"):
            self.assertNotIn(premature, output, "the preflight must not report a result")
        self.assertFalse(summary.exists(), "the preflight must not write a summary")
        if code:
            return code, output
        if before_recheck:
            before_recheck(account)
        destination = {} if summary_file is ABSENT else {"GITHUB_STEP_SUMMARY": str(summary) if summary_file is None else summary_file}
        code, out, err = self.journal_step(account, "recheck", main, fail, summary_limit, **destination, **exported)
        saved = summary.read_text() if summary.exists() else ""
        for word in ("passed", "ready", "success", "yes"):
            self.assertNotIn(word, saved.lower(), "the summary holds no result, whole or cut")
        if code:
            self.assertEqual(out, "", "a failed last step prints no verdict")
        else:
            self.assertIn('"Recheck main and the release journal, then report"', saved)
            self.assertEqual(out.strip().splitlines()[-1:], [out.strip()], "the verdict is the step's one log line")
        self.last_summary = saved
        return code, output + out + err

    def passes(self, account, verdict, ready, **env):
        code, output = self.inspect(account, **env)
        self.assertEqual(code, 0, output)
        self.assertIn(f": {verdict}", output)
        self.assertIn(f"Consumer ready: {'yes' if ready else 'no'}", output)
        return output

    def stops(self, account, reason, journal=None, **env):
        code, output = self.inspect(account, journal, **env)
        self.assertNotEqual(code, 0, output)
        self.assertIn(reason, output)
        self.assertNotIn("Inspection passed", output)
        self.assertNotIn("Consumer ready", output)
        return output

    def takes_nothing_down(self, text):
        """The text asks for no removal, points at no time to restore the database to, and does not claim that a
        release never completed. Nothing read from the journal can show that."""
        self.assertNotRegex(text.replace("remove nothing", ""), r"(?i)\b(remove|delete|undo|detach|withdraw)\b")
        self.assertNotRegex(text, r"(?i)unfinished|did not finish|restore production|recovery point|from the time")

    @staticmethod
    def unwind(account):
        """What is left after someone removed the hostnames, then the API, then the web Worker by hand."""
        account.world["domains"] = {}
        account.world["workers"].pop(API, None)
        account.world["workers"].pop(WEB, None)

    def test_a_missing_or_unreadable_journal_is_never_empty_history(self):
        for journal in ("", "null", "not json", "{}", '{"released": false}', '{"released": "no", "open": null}',
                        '{"released": false, "open": {"db": "new"}}', '{"released": false, "open": "101"}',
                        '{"released": true, "open": null}', '{"released": false, "releases": [["x"]], "open": null}',
                        *(json.dumps({"released": True, "releases": [[DB]], "open": None, "completed": completed})
                          for completed in ([DB], [{"run": "6"}], [{"left": []}], [{"run": "6", "left": [["web"]]}],
                                            [{"run": "6", "left": {"web": "web-old"}}], "web-old"))):
            with self.subTest(journal=journal):
                account = self.account()
                self.stops(account, "readable release journal", journal)
                self.assertEqual(account.world["reads"], [])

    def test_a_real_first_release_does_not_clear_consumers(self):
        self.passes(self.account(), "first release", ready=False)

    def test_an_unfinished_launch_passes_only_as_its_named_resume(self):
        account = self.account()
        account.release(FAULT="migrate")
        entry = account.open_entry()
        self.assertNotEqual(entry["db"], "new")
        self.stops(account, f"set CORE_API_RELEASE_RESUME to {entry['run']}")
        self.stops(account, "the journal shows no close for it", CORE_API_RELEASE_RESUME="999")
        self.passes(account, f"resume of run {entry['run']}", ready=False, CORE_API_RELEASE_RESUME=entry["run"])

    def test_an_unfinished_launch_that_lost_its_database_identity_adopts_nothing(self):
        account = self.account()
        account.release(FAULT="migrate")
        account.statuses = account.statuses[:1]  # the runner was lost before the journal recorded the database
        entry = account.open_entry()
        self.assertEqual(entry["db"], "new")
        (database,) = account.world["databases"]
        self.stops(account, "nothing identifies it as this service's", CORE_API_RELEASE_RESUME=entry["run"])
        self.passes(account, f"resume of run {entry['run']}", ready=False, CORE_API_RELEASE_RESUME=entry["run"],
                    CORE_API_D1_ID=database)

    def test_a_partial_attachment_is_recovery_not_readiness(self):
        account = self.account()
        account.release(FAULT="attach-web")
        self.assertEqual(account.world["domains"], {ACCOUNT: API})
        entry = account.open_entry()
        self.stops(account, "the journal shows no close for it")
        self.passes(account, f"resume of run {entry['run']}", ready=False, CORE_API_RELEASE_RESUME=entry["run"])
        self.stops(account, "partly deployed", journal='{"released": false, "open": null}')

    def test_an_unwound_first_release_is_not_a_first_release(self):
        account = self.account()
        account.release(FAULT="attach-web")
        entry = account.open_entry()
        self.unwind(account)
        self.stops(account, "the journal shows no close for it", CORE_API_D1_ID=entry["db"])
        self.passes(account, f"resume of run {entry['run']}", ready=False, CORE_API_RELEASE_RESUME=entry["run"])

    def test_a_closed_release_whose_workers_are_gone_stops(self):
        """Taking a closed release down by hand stops the inspection at every step, before the database lookup. Only
        the pair the release left passes again."""
        for depth, lost in ((1, f"production has since lost {SITE}, {ACCOUNT}"),
                            (2, f"production has since lost the API Worker, {SITE}, {ACCOUNT}"),
                            (3, "its Workers are gone")):
            with self.subTest(undo=depth):
                account = self.account()
                code, output = account.release()
                self.assertEqual(code, 0, output)
                (database,) = account.world["databases"]
                account.world["domains"] = {}
                if depth > 1:
                    account.world["workers"].pop(API)
                if depth > 2:
                    account.world["workers"].pop(WEB)
                for settings in ({}, {"CORE_API_D1_ID": database}, {"CORE_API_RELEASE_RESUME": str(account.run)}):
                    self.stops(account, release.release_state.lost_after_release(lost), **settings)
                if depth == 1:
                    account.world["domains"] = {SITE: WEB, ACCOUNT: API}
                    self.passes(account, "upgrade release", ready=True)

    def test_only_a_healthy_upgrade_clears_consumers(self):
        self.passes(self.account(live=True), "upgrade release", ready=True)

    def test_a_replaced_database_clears_nothing(self):
        account = self.account(live=True)
        account.world["databases"][OTHER] = {"name": "riaklo-core-accounts", "applied": 0, "version": "production"}
        account.world["workers"][API]["db"] = OTHER
        self.stops(account, f"ACCOUNTS_DB is bound to {OTHER}, the last successful release used {DB}.")
        account.world["workers"][API]["db"] = DB
        open_entry = {"run": "7", "at": "2026-01-01T00:00:00Z", "db": DB, "dbs": [DB, OTHER], "web": "web-0",
                      "api": "api-0", "web_host": SITE, "api_host": ACCOUNT}
        for journal, reason in (({"released": True, "releases": [[DB], []], "open": None},
                                 "successful release 2 recorded no database"),
                                ({"released": True, "releases": [[DB, OTHER]], "open": None},
                                 f"successful release 1 recorded {DB}, {OTHER}"),
                                ({"released": True, "releases": [[DB]], "open": open_entry},
                                 f"the unfinished release recorded {DB}, {OTHER}"),
                                ({"released": True, "open": None}, "did not supply a readable release journal")):
            self.stops(account, reason, journal=json.dumps(journal), CORE_API_RELEASE_RESUME="7")
        self.passes(account, "upgrade release", ready=True)

    OPEN = ("resume of run {}. The journal shows no close for that release, which does not prove that it never "
            "completed, so remove nothing.")

    def test_no_end_of_a_first_release_takes_it_down(self):
        """A run can fail after it closed its entry, and a job summary is written before its release ends. So neither
        they nor an inspection give steps to take production down. An open entry resumes, and a closed first release
        is fixed forward."""
        cases = {"completed": ({}, "upgrade release"),
                 "failed at its last check": ({"FAULT": "web-smoke"}, self.OPEN),
                 "failed at its first write": ({"FAULT": "create"}, self.OPEN),
                 "failed before its web hostname": ({"FAULT": "attach-web"}, self.OPEN),
                 "closing never reached GitHub": ({"lost": ("close", "before")}, self.OPEN),
                 "closing lost its answer": ({"lost": ("close", "after")}, "upgrade release"),
                 "opening never reached GitHub": ({"lost": ("open", "before")}, "first release"),
                 "opening lost its answer": ({"lost": ("open", "after")}, self.OPEN)}
        for case, (faults, verdict) in cases.items():
            with self.subTest(first_release=case):
                account = self.account()
                summary = account.tree / "release-summary.md"

                def told(output, summary=summary):
                    text = output + summary.read_text()
                    self.takes_nothing_down(text)
                    self.assertIn("can still have completed it, so remove nothing", text)
                    self.assertIn("Inspect again", text)
                    self.assertIn('"Recovering" in docs/operations/03_release.md', text)

                code, output = account.release(GITHUB_STEP_SUMMARY=str(summary), **faults)
                self.assertEqual(bool(code), case != "completed", output)
                told(output)
                run = str(account.run)
                opened = account.open_entry()
                self.assertEqual(opened is not None, verdict == self.OPEN)
                if opened:
                    self.assertEqual(opened["run"], run)
                    self.takes_nothing_down(self.stops(account, "the journal shows no close for it"))
                self.takes_nothing_down(self.passes(account, verdict.format(run), ready=verdict == "upgrade release",
                                                    CORE_API_RELEASE_RESUME=run))
                self.stops(account, "readable release journal", journal="", CORE_API_RELEASE_RESUME=run)
                if verdict == "first release":
                    continue
                # The way on for both: an open entry resumes, and a closed release is fixed forward with an upgrade.
                summary.unlink()
                code, output = account.release(CORE_API_RELEASE_RESUME=run, GITHUB_STEP_SUMMARY=str(summary))
                self.assertEqual(code, 0, output)
                if opened:
                    told(output)
                self.passes(account, "upgrade release", ready=True, CORE_API_RELEASE_RESUME=run)

    def test_a_missing_close_takes_nothing_down(self):
        """GitHub can keep the status that closes a release and lose its answer, and a list can lack a status that
        GitHub keeps. An inspection of such a list reads exactly like one after a close that never happened, however
        often it reads. So it says the same for both, and what it says is safe for a release that completed."""
        for live in (False, True):
            said = {}
            for lost in ("before", "after"):
                account = self.account(live=live)
                code, output = account.release(lost=("close", lost))
                self.assertNotEqual(code, 0, output)
                run, whole = str(account.run), account.statuses
                cut = [status for status in whole if status["state"] == "pending" or run not in status["target_url"]]
                self.assertEqual(len(whole) - len(cut), int(lost == "after"))
                world = json.dumps([account.world[name] for name in ("workers", "domains", "databases")])
                for shown, first, last in (("omitted on both reads", cut, cut), ("omitted first", cut, whole),
                                           ("omitted last", whole, cut), ("complete", whole, whole)):
                    with self.subTest(live=live, lost=lost, close=shown):
                        account.statuses = first
                        env = {"CORE_API_RELEASE_RESUME": run,
                               "before_recheck": lambda account, last=last: setattr(account, "statuses", last)}
                        if lost == "before" or first is last is cut:
                            output = self.passes(account, self.OPEN.format(run), ready=False, **env)
                            self.takes_nothing_down(output)
                            self.assertEqual(said.setdefault("resume", output), output)
                        elif first is last:
                            self.passes(account, "upgrade release", ready=True, **env)
                        else:
                            self.takes_nothing_down(self.stops(account, "journal changed during the inspection", **env))
                with self.subTest(live=live, lost=lost, then="the resume"):
                    account.statuses = cut
                    self.takes_nothing_down(self.stops(account, "the journal shows no close for it"))
                    self.assertEqual(json.dumps([account.world[name] for name in ("workers", "domains", "databases")]),
                                     world)
                    before, summary = len(account.world["writes"]), account.tree / "release-summary.md"
                    code, output = account.release(CORE_API_RELEASE_RESUME=run, GITHUB_STEP_SUMMARY=str(summary))
                    self.assertEqual(code, 0, output)
                    self.takes_nothing_down(output + summary.read_text())
                    self.assertEqual(account.world["writes"][before:], UPGRADE_WRITES)
                    self.assertEqual(account.world["domains"], {SITE: WEB, ACCOUNT: API})
                    self.assertEqual(list(account.world["databases"]), list(json.loads(world)[2]))
                    resumed = account.statuses[len(cut):]
                    for statuses in (cut + resumed, whole + resumed):
                        account.statuses = statuses
                        self.passes(account, "upgrade release", ready=True)

    def test_an_older_missing_close_takes_nothing_down(self):
        """The list lacks the close of a completed first release, and a later upgrade failed. The oldest open entry
        is then the first release's, which names no earlier versions."""
        account = self.account()
        self.assertEqual(account.release()[0], 0)
        first, (database,) = str(account.run), account.world["databases"]
        self.assertNotEqual(account.release(FAULT="web-smoke")[0], 0)
        later, whole = str(account.run), account.statuses
        self.passes(account, self.OPEN.format(later), ready=False, CORE_API_RELEASE_RESUME=later)
        account.statuses = [status for status in whole if status["state"] == "pending"]
        self.takes_nothing_down(self.stops(account, f"Run {first} opened a release", CORE_API_RELEASE_RESUME=later))
        self.takes_nothing_down(self.passes(account, self.OPEN.format(first), ready=False,
                                            CORE_API_RELEASE_RESUME=first))
        summary = account.tree / "release-summary.md"
        code, output = account.release(CORE_API_RELEASE_RESUME=first, GITHUB_STEP_SUMMARY=str(summary))
        self.assertEqual(code, 0, output)
        self.takes_nothing_down(output + summary.read_text())
        self.assertEqual((list(account.world["databases"]), account.world["domains"]),
                         ([database], {SITE: WEB, ACCOUNT: API}))
        self.passes(account, "upgrade release", ready=True)

    def test_a_list_that_lacks_a_whole_release_takes_nothing_down(self):
        """A list can lack the status that opened a release too. What the release left then has no entry to explain
        it, down to one web Worker with no hostname."""
        for fault in ("create", "migrate", "api-publish", "attach-api", "api-smoke", "web-publish", "attach-web",
                      "web-smoke", ""):
            with self.subTest(first_release=fault or "completed"):
                account = self.account()
                account.release(FAULT=fault)
                run, whole, account.statuses = str(account.run), account.statuses, []
                left = json.dumps(account.world)
                if set(account.world["domains"]) == {SITE, ACCOUNT}:
                    self.takes_nothing_down(self.passes(account, "upgrade release", ready=False))
                else:
                    held = "nothing identifies it" if fault in ("migrate", "api-publish") else "so remove nothing"
                    self.takes_nothing_down(self.stops(account, held))
                    code, output = account.release()
                    self.assertNotEqual(code, 0, output)
                    self.assertIn(held, output)
                    self.takes_nothing_down(output)
                    self.assertEqual(account.statuses, [])
                for kept in ("workers", "domains", "databases"):
                    self.assertEqual(account.world[kept], json.loads(left)[kept])
                account.statuses = whole
                code, output = account.release(CORE_API_RELEASE_RESUME=run)
                self.assertEqual(code, 0, output)
                self.passes(account, "upgrade release", ready=True)

    def test_an_open_upgrade_takes_nothing_down(self):
        account = self.account(live=True)
        summary = account.tree / "release-summary.md"
        _, output = account.release(FAULT="web-smoke", GITHUB_STEP_SUMMARY=str(summary))
        self.takes_nothing_down(output + summary.read_text())
        self.assertIn("d1-restore.md with the last time the data is known to be good", summary.read_text())
        run = account.open_entry()["run"]
        self.passes(account, self.OPEN.format(run), ready=False, CORE_API_RELEASE_RESUME=run)
        # An entry that names no earlier versions after a completed release contradicts itself.
        for entry in account.statuses[-1:]:
            entry["description"] = f"db={DB} web=none api=none"
        self.takes_nothing_down(self.passes(account, self.OPEN.format(run), ready=False, CORE_API_RELEASE_RESUME=run))

    def named(self, text):
        """The rollback commands in a text, as (service, version) in order. The text has to ask for the runbook's check
        of the last attempt before them."""
        commands = [(service, version)
                    for version, service in re.findall(r"wrangler rollback (\S+) --name ([\w-]+)", text)]
        if commands:
            self.assertRegex(
                text, r'check that no [^.]*`Deploy production` run began [^.]*"Publish the release"\. Then run')
        return commands

    def follow(self, account, output):
        """The commands that are left after that check."""
        last = account.published_last()
        found = f"To go back from run {last['run']} attempt {last['attempt']} to "
        return self.named(output) if found in output else []

    def attempt(self, account, fault=""):
        """One release, or a resume when an entry is open. Returns what it wrote to its log and job summary."""
        summary = account.tree / "release-summary.md"
        summary.unlink(missing_ok=True)
        opened = account.open_entry()
        code, output = account.release(FAULT=fault, GITHUB_STEP_SUMMARY=str(summary),
                                       CORE_API_RELEASE_RESUME=opened["run"] if opened else "")
        self.assertEqual(bool(code), bool(fault), output)
        return output + summary.read_text()

    @staticmethod
    def pair(account):
        """What a rollback to the release that serves now names, the API first."""
        return [(service, account.world["workers"][service]["version"]) for service in (API, WEB)]

    def seen(self, account, **env):
        """An inspection of the account's journal as it lists it, told to resume whatever entry that shows."""
        opened = account.open_entry()
        return self.inspect(account, CORE_API_RELEASE_RESUME=opened["run"] if opened else "", **env)

    def test_only_an_inspection_names_what_to_roll_back_to(self):
        """An upgrade fails its API smoke check, so the old web and the failed API serve. The resume records that pair
        and completes. No text of either run may name it, or any other pair, to roll back to."""
        account = self.account(live=True)
        for fault in ("api-smoke", ""):
            self.assertEqual(self.named(self.attempt(account, fault)), [])
            if fault:
                failed = account.world["workers"][API]["version"]
                refusal = self.stops(account, "the journal shows no close for it")
                self.assertNotRegex(refusal, "web-old|api-old|" + failed)
        self.assertIn(f"web=web-old api={failed}", account.statuses[-2]["description"])
        whole = account.statuses
        for lacks in (None, 2, 3):
            with self.subTest(list_lacks=lacks):
                account.statuses = [status for at, status in enumerate(whole) if at != lacks]
                output = self.passes(account, "upgrade release", ready=True)
                self.assertEqual(self.named(output), [(API, "api-old"), (WEB, "web-old")])
                self.assertNotIn(failed, output)
        account.statuses = [*whole[:2], whole[4]]
        self.assertEqual(self.named(self.stops(account, "does not name one database for every release")), [])

    def test_an_upgrade_goes_back_to_the_completed_release_before_it(self):
        self.goes_back(["api-smoke"], ["web-smoke"], [""])

    def test_a_resumed_upgrade_goes_back_to_the_completed_release_before_it(self):
        self.goes_back(["api-smoke", "web-smoke"], ["api-publish", "migrate", "api-smoke", ""])

    def test_a_later_upgrade_goes_back_to_the_completed_release_before_it(self):
        self.goes_back(["", "api-smoke"], ["", "api-smoke", "web-smoke"])

    def test_a_resume_over_a_failed_web_version_fixes_forward(self):
        """A list that lacks the close of the attempt that uploaded web reads the same, so nothing shows whether that
        attempt completed."""
        self.goes_back(["web-smoke", "api-smoke"], ["api-smoke", "web-smoke", ""], ["", "web-smoke", "migrate"],
                       proven=False)

    def goes_back(self, *cases, proven=True):
        """Each step of a case is one attempt and its fault, and a blank one completes. Whatever one status the list
        lacks, the inspection names the last completed release before this one or names nothing."""
        for steps in cases:
            with self.subTest(attempts=steps):
                account = self.account(live=True)
                before = after = self.pair(account)
                for fault in steps:
                    if not account.open_entry():
                        before = after
                    self.attempt(account, fault)
                    after = self.pair(account)
                expected = before if proven else []
                whole = account.statuses
                for lacks in range(len(whole)):
                    account.statuses = whole[:lacks] + whole[lacks + 1:]
                    output = self.seen(account)[1]
                    self.assertIn(self.named(output), ([], expected), f"without {whole[lacks]}")
                account.statuses = whole
                code, output = self.seen(account)
                self.assertEqual((code, self.named(output)), (0, expected), output)
                self.assertIn(f"Last attempt to begin publishing: run {account.run} attempt 1.", output)
                if not proven:
                    self.fixes_forward(account, output)
                    continue
                replaced = after[1] != before[1]
                # Half a rollback names the same pair, and a whole one leaves nothing further to go back to.
                for service, version in before:
                    if account.world["workers"][service]["version"] != version:
                        self.assertEqual(self.named(self.seen(account)[1]), before)
                    serve(account.world, service, version, **kept(account.world["workers"][service]))
                code, output = self.seen(account)
                self.assertEqual((code, self.named(output)), (0, []), output)
                self.assertIn("both Workers already run", output)
                self.assertIn(f"Consumer ready: {'no' if account.open_entry() else 'yes'}", output)
                # The next attempt completes. It can go back to that release too, unless this one replaced web, because
                # then this one can have completed in between.
                self.attempt(account)
                self.assertEqual(self.named(self.passes(account, "upgrade release", ready=True)),
                                 [] if replaced else before)

    def fixes_forward(self, account, output):
        """The verdict says how to go on, and that ends in a pair that clears consumers and can be gone back to."""
        opened = account.open_entry()
        self.assertIn("Run no rollback", output)
        self.assertIn("fix forward: merge the fix and " + (
            f"resume run {opened['run']} by hand" if opened else "release it as the next upgrade"), output)
        self.attempt(account)
        self.passes(account, "upgrade release", ready=True)
        fixed = self.pair(account)
        self.attempt(account)
        self.assertEqual(self.named(self.passes(account, "upgrade release", ready=True)), fixed)

    def test_a_failed_migration_leaves_nothing_to_roll_back(self):
        account = self.account(live=True)
        self.attempt(account, "migrate")
        code, output = self.seen(account)
        self.assertEqual((code, self.named(output)), (0, []), output)
        self.assertIn("both Workers already run what run 100 attempt 1 left", output)

    def test_a_first_release_names_nothing_to_roll_back_to(self):
        for steps in (["api-smoke"], ["web-smoke"], [""], ["api-smoke", "web-smoke", ""]):
            with self.subTest(attempts=steps):
                account = self.account()
                for fault in steps:
                    self.assertEqual(self.named(self.attempt(account, fault)), [])
                code, output = self.seen(account)
                self.assertEqual((code, self.named(output)), (0, []), output)
                self.assertIn("Run no rollback", output)

    def test_a_rollback_without_proof_names_nothing(self):
        """The old pair stays deployed and recorded in every case, and one thing about it is missing or conflicts."""
        def linked(at, change):
            def edit(account):
                account.statuses[at]["target_url"] = change(account.statuses[at]["target_url"])
            return edit

        def hidden(*lacks):
            def edit(account):
                account.statuses = [status for at, status in enumerate(account.statuses) if at not in lacks]
            return edit

        def recorded(name):
            """The newest record names a version that never served."""
            def edit(account):
                row = account.statuses[3]
                field = "description" if row["state"] == "pending" else "target_url"
                row[field] = re.sub(rf"\b{name}=[^ &]+", f"{name}=elsewhere", row[field])
            return edit

        def deployed(account):
            for version in ("by-hand", "by-hand-again"):
                serve(account.world, API, version, **kept(account.world["workers"][API]))

        def gone(account):
            account.world["deployed"][WEB] = [
                row for row in account.world["deployed"][WEB] if row["versions"][0]["version_id"] != "web-old"]

        def earlier(account, link):
            """An older completed release of the same database whose close has this link."""
            rows = [account.statuses[0], dict(account.statuses[1], target_url=link), *account.statuses]
            account.statuses = [dict(row, id=n) for n, row in enumerate(rows)]

        def again(name, value):
            return lambda account: earlier(account, f"https://example.test/o/r/actions/runs/9?{name}={value}")

        def found(account):
            """The API that the resume found and recorded was left by another completed release."""
            again("api", account.statuses[3]["description"].split("api=")[1])(account)

        def repeated(account):
            earlier(account, account.statuses[1]["target_url"])

        def between(account):
            """Another web version served before the upgrade, and the journal shows no release that uploaded it."""
            rows = account.world["deployed"][WEB]
            at = next(n for n, row in enumerate(rows) if row["versions"][0]["version_id"] == "web-old")
            rows.insert(at, dict(rows[at], id="by hand", created_on="2026-03-01T00:00:00.500Z",
                                 versions=[{"version_id": "by-hand", "percentage": 100}]))

        # Statuses 0 and 1 are the completed release before, 2 opens the upgrade, and 3 closes it or resumes it.
        for steps, cases in (
                (["api-smoke", "web-smoke"], {
                    "it is not listed": hidden(0, 1), "it is listed twice": repeated,
                    "another completed release names its web": again("web", "web-old"),
                    "another completed release names its API": again("api", "api-old"),
                    "it records another database": linked(1, lambda url: url.replace(DB, OTHER)),
                    "it records no database": linked(1, lambda url: url.replace(f"db={DB}&", "")),
                    "a resume found another completed release's API": found,
                    "the resume found another web version": recorded("web"),
                    "the resume is not listed": hidden(3), "two changes by hand": deployed,
                    "another web version served in between": between,
                    "its web version left the deployment list": gone}),
                ([""], {
                    "its close is not listed": hidden(1), "it is listed twice": repeated,
                    "it records another database": linked(1, lambda url: url.replace(DB, OTHER)),
                    "this release's close names another API": recorded("api"),
                    "another web version served in between": between, "a change by hand": deployed,
                    "its web version left the deployment list": gone})):
            for name, change in cases.items():
                with self.subTest(attempts=steps, record=name):
                    account = self.account(live=True)
                    for fault in steps:
                        self.attempt(account, fault)
                    self.assertEqual(self.named(self.seen(account)[1]), [(API, "api-old"), (WEB, "web-old")])
                    change(account)
                    output = self.seen(account)[1]
                    self.assertEqual(self.named(output), [], output)
                    self.assertIn("Run no rollback", output)

    def test_a_release_the_list_lacks_is_never_skipped(self):
        """Two upgrades follow one another. The list lacks the first one's close and what the second one recorded, so
        going back would skip a completed release whose successor may have changed the schema."""
        account = self.account(live=True)
        self.attempt(account)
        self.attempt(account, "api-smoke")
        whole = account.statuses
        for lacks in ((3,), (3, 4)):
            with self.subTest(list_lacks=lacks):
                account.statuses = [status for at, status in enumerate(whole) if at not in lacks]
                output = self.passes(account, self.OPEN.format(account.open_entry()["run"]), ready=False,
                                     CORE_API_RELEASE_RESUME=account.open_entry()["run"])
                self.assertEqual(self.named(output), [])
                self.assertIn("Run no rollback", output)

    def test_a_completed_release_that_no_read_ever_listed_is_never_skipped(self):
        """An upgrade completes and GitHub keeps its close, but the list lacks it when the next release is planned and on
        every read after that. Going back to the release before that upgrade would skip it."""
        for steps in ([""], ["migrate"], ["api-smoke"], ["web-smoke"], ["api-smoke", ""], ["web-smoke", ""]):
            with self.subTest(next_release=steps):
                account = self.account(live=True)
                oldest = self.pair(account)
                self.attempt(account)
                skipped, close = self.pair(account), account.statuses.pop()
                for fault in steps:
                    self.attempt(account, fault)
                self.assertEqual(account.statuses[3]["description"], f"db={DB} web={skipped[1][1]} api={skipped[0][1]}")
                lacking = account.statuses
                code, output = self.seen(account)
                self.assertEqual((code, self.named(output)), (0, []), output)
                self.assertIn("fix forward: ", output)
                for lacks in range(len(lacking)):
                    account.statuses = lacking[:lacks] + lacking[lacks + 1:]
                    output = self.seen(account)[1]
                    self.assertEqual(self.named(output), [], f"without {lacking[lacks]}")
                # The list has the close again. Only that release came right before, unless a resume ran over a web
                # version whose own release nobody can place.
                account.statuses = [dict(row, id=n) for n, row in enumerate([*lacking[:3], close, *lacking[3:]])]
                output = self.seen(account)[1]
                self.assertEqual(self.named(output),
                                 [] if steps in (["migrate"], ["web-smoke", ""]) else skipped, output)
                # Someone goes back to the oldest release all the same. No inspection clears consumers over it.
                for statuses in (lacking, account.statuses):
                    account.statuses = statuses
                    for service, version in oldest:
                        serve(account.world, service, version, **kept(account.world["workers"][service]))
                    code, output = self.seen(account)
                    self.assertEqual((code, self.named(output)), (0, []), output)
                    self.assertIn("Consumer ready: no", output)

    def rerun(self, account, run, fault=""):
        """Another attempt of a run that ran before. It keeps the run's ID."""
        last, account.run = account.run, run - 1
        try:
            return self.attempt(account, fault)
        finally:
            account.run = last

    def refuses(self, account, reason):
        """The inspection names no version and clears no consumers, for this reason, and says how to go on."""
        code, output = self.seen(account)
        self.assertEqual((code, self.named(output)), (0, []), output)
        self.assertIn(f"Run no rollback: {reason}", output)
        self.assertIn("fix forward: merge the fix and ", output)
        self.assertIn("Consumer ready: no", output)
        return output

    def back_by_hand(self, account, pair):
        for service, version in pair:
            serve(account.world, service, version, **kept(account.world["workers"][service]))

    def test_a_rerun_the_list_lacks_stops_a_rollback_and_consumers(self):
        """A rerun of the completed upgrade has the run ID of the attempt that the list shows."""
        self.unlisted(101, 2)

    def test_a_rerun_of_an_older_run_the_list_lacks_stops_a_rollback_and_consumers(self):
        self.unlisted(100, 2)

    def test_a_new_run_the_list_lacks_stops_a_rollback_and_consumers(self):
        self.unlisted(102, 1)

    def unlisted(self, run, attempt):
        """An upgrade completes, this attempt then begins publishing, and the list lacks what it recorded."""
        reason = f'run {run} attempt {attempt} was the last to begin "Publish the release", and the newest journal'
        for fault in ("migrate", "api-smoke", ""):
            with self.subTest(fault=fault):
                account = self.account(live=True)
                oldest = self.pair(account)
                self.attempt(account)
                self.assertEqual(self.named(self.passes(account, "upgrade release", ready=True)), oldest)
                middle, listed = self.pair(account), list(account.statuses)
                self.rerun(account, run, fault)
                whole, account.statuses = account.statuses, listed
                output = self.refuses(account, reason)
                saved = json.dumps(account.world)
                # Someone goes back all the same, one Worker after the other. Nothing clears consumers over either.
                for step in (oldest[:1], oldest[1:]):
                    self.back_by_hand(account, step)
                    self.refuses(account, reason)
                account.world = json.loads(saved)
                # With its entries listed, that attempt is an open entry or a completed release like any other.
                account.statuses = whole
                code, shown = self.seen(account)
                self.assertEqual((code, self.follow(account, shown)), (0, [] if fault == "migrate" else middle), shown)
                self.assertEqual("Consumer ready: yes" in shown, not fault)
                account.statuses, account.run = listed, 102
                self.fixes_forward(account, output)

    def test_an_attempt_that_never_began_publishing_stops_nothing(self):
        """A merge that a release refuses, a run cancelled in the queue, one the job condition skips and one whose workflow
        file GitHub could not use change nothing, whether they are new or reruns."""
        def job(**values):
            return lambda tried: tried["jobs"][0].update(values)

        def skipped_job(**values):
            return lambda tried: (Account.never_started(tried, "skipped"), tried["jobs"][0].update(values))

        for run in (102, 101, 100):
            for case, end in (
                    ("refused", job()),
                    ("cancelled before it published", job(conclusion="cancelled")),
                    ("refused, and GitHub names no runner", job(runner_id=None, runner_name=None)),
                    ("cancelled in the queue", Account.never_started),
                    ("the job condition skips it", skipped_job(runner_id=None, runner_name=None)),
                    ("the workflow file is not usable", Account.startup_failure)):
                with self.subTest(run=run, case=case):
                    account = self.account(live=True)
                    before = self.pair(account)
                    self.attempt(account)
                    account.run = run
                    end(account.starts())
                    output = self.passes(account, "upgrade release", ready=True)
                    self.assertEqual(self.follow(account, output), before)
                    self.back_by_hand(account, before)
                    self.passes(account, "upgrade release", ready=True)

    def test_an_opened_attempt_that_never_began_publishing_is_not_the_last(self):
        """The upgrade's first attempt fails after its API upload. The next one opens the journal, its answer is lost and
        so it never publishes."""
        for run in (102, 101):
            with self.subTest(run=run):
                account = self.account(live=True)
                before = self.pair(account)
                self.attempt(account, "api-smoke")
                account.run = run - 1
                account.release(lost=("open", "after"), CORE_API_RELEASE_RESUME="101")
                output = self.passes(account, self.OPEN.format(101), ready=False, CORE_API_RELEASE_RESUME="101")
                self.assertIn("Last attempt to begin publishing: run 101 attempt 1.", output)
                self.assertEqual(self.follow(account, output), before)
                # GitHub Actions shows no publish step of an attempt that the journal lists later, so one source is wrong.
                Account.never_started(account.tried[-1])
                attempt = account.tried[-1]["attempt"]
                self.refuses(account, f"the journal lists run {run} attempt {attempt} after run 101 attempt 1")

    def test_a_change_by_hand_under_an_attempt_that_never_published_names_nothing(self):
        """The attempt opened the journal and stopped, so it uploaded nothing. An API by hand is not its upload."""
        for by_hand_first in (False, True):
            with self.subTest(by_hand_first=by_hand_first):
                account = self.account(live=True)

                def by_hand(account=account):
                    serve(account.world, API, "by-hand", **kept(account.world["workers"][API]))

                if by_hand_first:
                    by_hand()
                account.release(lost=("open", "after"))
                if not by_hand_first:
                    self.assertIn("both Workers already run what run 100 attempt 1 left", self.seen(account)[1])
                    by_hand()
                self.refuses(account, "no attempt began publishing after run 100 attempt 1, so something else changed")

    def test_fully_recorded_reruns_go_back_and_clear_consumers(self):
        """Every attempt is a rerun of the upgrade's run. The verdict names each by its own number."""
        account = self.account(live=True)
        oldest = self.pair(account)
        self.attempt(account, "api-smoke")
        for attempt, fault in ((2, "api-smoke"), (3, "")):
            self.rerun(account, 101, fault)
            code, output = self.seen(account)
            self.assertEqual((code, self.follow(account, output)), (0, oldest), output)
            self.assertIn(f"To go back from run 101 attempt {attempt} to run 100 attempt 1, ", output)
        middle = self.pair(account)
        self.rerun(account, 101)
        output = self.passes(account, "upgrade release", ready=True)
        self.assertIn("To go back from run 101 attempt 4 to run 101 attempt 3, ", output)
        self.assertEqual(self.follow(account, output), middle)
        self.back_by_hand(account, middle)
        output = self.passes(account, "upgrade release", ready=True)
        self.assertIn("both Workers already run what run 101 attempt 3 left", output)
        self.assertIn("Run 101 attempt 3 completed with these versions and this database.", output)
        # A rerun of the older release's run completes last. Its place in GitHub's list is still below run 101.
        self.rerun(account, 100)
        output = self.passes(account, "upgrade release", ready=True)
        self.assertIn("Last attempt to begin publishing: run 100 attempt 2.", output)

    def test_records_that_name_no_attempt_stop_a_rollback_and_consumers(self):
        """Entries from before the journal recorded attempts give only the run, which every rerun of it shares."""
        def older(account, *which):
            for at in which:
                row = account.statuses[at]
                row["target_url"] = re.sub(r"/attempts/\d+", "", row["target_url"])

        account = self.account(live=True)
        before = self.pair(account)
        self.attempt(account)
        older(account, 0, 1)
        output = self.passes(account, "upgrade release", ready=True)
        self.assertIn("To go back from run 101 attempt 1 to run 100 attempt unknown, ", output)
        self.assertEqual(self.follow(account, output), before)
        older(account, 2, 3)
        unnamed = 'run 101 attempt 1 was the last to begin "Publish the release", and the newest journal entries do not'
        self.fixes_forward(account, self.refuses(account, unnamed))
        account = self.account(live=True)
        self.attempt(account, "api-smoke")
        older(account, 2)
        self.fixes_forward(account, self.refuses(account, unnamed))

    def test_what_github_actions_does_not_settle_stops_a_rollback_and_consumers(self):
        def last(change):
            return lambda account: change(account.tried[-1])

        def step(**values):
            return last(lambda tried: Account.publishing(tried).update(values))

        def rerun_of_another_workflow_version(account):
            """A rerun keeps its run's workflow file, and an older one published in a step of another name."""
            account.run = 100
            Account.publishing(account.starts())["name"] = "Deploy production"

        def at_the_same_time(account):
            account.run = 102
            tried = account.starts("failure")
            Account.publishing(tried)["started_at"] = Account.publishing(account.tried[-2])["started_at"]

        unsettled, unread = "GitHub Actions does not show whether run ", "GitHub Actions could not be read (a run without "
        for case, change, reason in (
                ("no runs", lambda account: account.tried.clear(), "GitHub Actions shows no attempt that began"),
                ("not ended", last(lambda tried: tried.update(status="in_progress")),
                 "run 101 attempt 1 of `Deploy production` has not ended. Inspect again once it has"),
                ("the steps are gone", last(lambda tried: tried["jobs"][0].update(steps=[])), f"{unsettled}101 attempt 1"),
                ("the jobs are gone", last(lambda tried: tried["jobs"].clear()), f"{unsettled}101 attempt 1"),
                ("the step has no end", step(conclusion=None), f"{unsettled}101 attempt 1"),
                ("the step has no start", step(started_at=None), f"{unread}a readable time)"),
                ("the run has no date", last(lambda tried: tried.update(updated_at=None)), f"{unread}a readable time)"),
                ("another version of the workflow", rerun_of_another_workflow_version, f"{unsettled}100 attempt 2"),
                ("two at once", at_the_same_time, unsettled)):
            with self.subTest(case=case):
                account = self.account(live=True)
                before = self.pair(account)
                self.attempt(account)
                tried = json.dumps(account.tried)
                change(account)
                self.refuses(account, reason)
                self.back_by_hand(account, before)
                self.refuses(account, reason)
                account.tried = json.loads(tried)
                self.passes(account, "upgrade release", ready=True)
        # An attempt that GitHub Actions cannot place, but that ended before the last one began, settles nothing less.
        account = self.account(live=True)
        before = self.pair(account)
        Account.publishing(account.tried[0])["name"] = "Deploy production"
        self.attempt(account)
        self.assertEqual(self.follow(account, self.passes(account, "upgrade release", ready=True)), before)

    def test_only_proof_that_an_attempt_never_published_clears_it(self):
        """Run 102 migrates and stops, and the journal's list lacks its entry. Whatever GitHub Actions leaves out of that
        attempt's record, or contradicts in it, the inspection does not take the attempt for one that never published."""
        def job(*lacks, **values):
            def change(tried):
                tried["jobs"][0].update(values)
                for field in lacks:
                    del tried["jobs"][0][field]
            return change

        def steps(*lacks, then=None, **publish):
            """The job's steps without some, with another end of the one that publishes, and with one more after it."""
            def change(tried):
                job = tried["jobs"][0]
                Account.publishing(tried).update(publish)
                job["steps"] = [step for at, step in enumerate(job["steps"]) if at not in lacks]
                if then:
                    job["steps"].append(dict(job["steps"][0], name=then[0], conclusion=then[1]))
            return change

        def never_started(*lacks, **values):
            return lambda tried: (Account.never_started(tried), job(*lacks, **values)(tried))

        def twice(tried):
            tried["jobs"][0]["steps"] *= 2

        def two_jobs(tried):
            tried["jobs"].append(dict(tried["jobs"][0], id=9999, steps=[], conclusion="skipped"))

        def run(**values):
            return lambda tried: tried.update(values)

        def both(*changes):
            return lambda tried: [change(tried) for change in changes]

        plan = [{"name": "Plan the release and build", "conclusion": "success", "started_at": "2026-01-02T00:02:10Z"}]
        skipped = steps(conclusion="skipped")
        never_published = both(skipped, job(conclusion="cancelled"))
        runners = {"named": job(), "null": job(runner_id=None, runner_name=None), "zero": job(runner_id=0, runner_name=""),
                   "absent": job("runner_id", "runner_name")}
        cases = {
            "the publish step is missing": steps(2),
            "and the job was cancelled": both(steps(2), job(conclusion="cancelled")),
            "and the job was skipped": both(steps(2), job(conclusion="skipped")),
            "every step is missing": steps(0, 1, 2),
            "and the job was cancelled after it started": both(steps(0, 1, 2), job(conclusion="cancelled")),
            "the steps are not given": job("steps", conclusion="cancelled"),
            "the publish step is listed twice": twice,
            "skipped, but the job succeeded": both(skipped, job(conclusion="success")),
            "skipped, but no step before it failed": skipped,
            "skipped, but the job has no end": both(skipped, job(conclusion=None)),
            "skipped, but the job has not ended": both(never_published, job(status="in_progress")),
            "skipped, but only a later step failed": steps(conclusion="skipped", then=("Clean up", "failure")),
            "skipped, but the release closed": both(
                steps(conclusion="skipped", then=("Close the release and publish the deploy commit status", "success")),
                job(conclusion="cancelled")),
            "skipped, but there is another job": both(never_published, two_jobs),
            "never started, but a step ran": never_started(steps=plan),
            "never started, but without steps": never_started("steps"),
            "never started, but failed": never_started(conclusion="failure"),
            "never started, but succeeded": never_started(conclusion="success"),
            "never started, but later than it was created": never_started(started_at="2026-01-02T00:02:02Z"),
            "never started, but no start": never_started("started_at"),
            "never started, but no creation": never_started("created_at"),
            "never started, but neither time": never_started("started_at", "created_at"),
            "began after its job ended": steps(started_at="2026-01-02T00:02:45Z"),
            "its job ended before the run started": both(
                steps(started_at="2026-01-02T00:00:20Z"), job(completed_at="2026-01-02T00:00:40Z")),
        }
        checks = [(f"{case}, runner {runner}", both(change, known))
                  for case, change in cases.items() for runner, known in runners.items()
                  if runner in ("named", "null") or case in ("the publish step is missing", "every step is missing")]
        checks += [
            ("never started, but a runner has a number", never_started(runner_id=7)),
            ("never started, but a runner has a name", never_started(runner_name="GitHub Actions 7")),
            ("no job of a cancelled run", run(conclusion="cancelled", jobs=[])),
            ("no job of a failed run", run(conclusion="failure", jobs=[])),
            ("no job and no end of the run", run(jobs=[])),
            ("a job of a run that did not start", run(conclusion="startup_failure")),
            ("never started, but the run failed", both(never_started(), run(conclusion="failure"))),
            ("the run was updated before it started", run(updated_at="2026-01-02T00:01:15Z")),
            ("the run started before it was created", run(run_started_at="2026-01-02T00:00:00Z",
                                                          updated_at="2026-01-02T00:00:50Z")),
        ]
        account = self.account(live=True)
        before = self.pair(account)
        self.attempt(account)
        middle = self.pair(account)
        self.attempt(account, "api-publish")
        self.assertEqual(self.pair(account), middle)
        account.statuses.pop()
        world, tried = json.dumps(account.world), json.dumps(account.tried)
        reason = "GitHub Actions does not show whether run 102 attempt 1 was the last to begin"
        for case, change in checks:
            with self.subTest(case=case):
                account.tried = json.loads(tried)
                change(account.tried[-1])
                self.refuses(account, reason)
        # The lists themselves can be short. GitHub gives the number of rows that it has.
        for case, name in (("runs", "runs"), ("jobs of the attempt", "102 1")):
            with self.subTest(list_lacks_one_of_its=case):
                account.tried = json.loads(tried)
                whole = Account.actions(account)
                if name == "runs":
                    whole["runs"] = whole["runs"][1:]
                else:
                    whole["jobs"][name] = []
                with mock.patch.object(Account, "actions", lambda _, whole=whole, name=name: whole | {"unlisted": {name: 1}}):
                    output = self.refuses(account, "GitHub Actions could not be read (it listed ")
                    self.back_by_hand(account, before)
                    self.refuses(account, "GitHub Actions could not be read (it listed ")
                account.world = json.loads(world)
                self.assertIn("Inspect again", output)
        # Going back by hand clears nothing either. A fix released forward does.
        account.tried = json.loads(tried)
        steps(2)(account.tried[-1])
        runners["null"](account.tried[-1])
        self.back_by_hand(account, before)
        self.fixes_forward(account, self.refuses(account, reason))

    # How the inspection says that a record is not the one it asked for.
    STRANGE_JOB = "GitHub Actions could not be read (its job for run {} attempt {} does not name that run and attempt"
    STRANGE_RUN = "GitHub Actions could not be read (its record of run "

    def test_a_job_of_the_next_attempt_never_hides_a_migration(self):
        """Run 102 migrates and stops, its rerun is refused at planning, and the journal's list lacks what the first attempt
        recorded. GitHub Actions gives the rerun's job for both attempts, as it is or with some of its numbers changed, or a
        job that is older than the run."""
        account = self.account(live=True)
        before = self.pair(account)
        self.attempt(account)
        self.attempt(account, "api-publish")
        account.statuses.pop()
        account.starts()
        hidden = 'run 102 attempt 1 was the last to begin "Publish the release", and the newest journal'
        self.refuses(account, hidden)
        world, own = json.dumps(account.world), account.tried[-2]["jobs"]
        unsettled = "GitHub Actions does not show whether run 102 attempt 1 was the last to begin"
        renamed = {"run_attempt": 1, "id": 9999}
        for case, values, reason in (
                ("as it is", {}, self.STRANGE_JOB.format(102, 1)),
                ("under this attempt's number", {"run_attempt": 1}, self.STRANGE_JOB.format(102, 1)),
                ("under this attempt's number and another job's", renamed, unsettled),
                ("so, and created before the run", renamed | {
                    "created_at": "2026-01-02T00:00:01Z", "completed_at": "2026-01-02T00:02:40Z"}, unsettled),
                ("so, and ended before the run", renamed | {"completed_at": "2026-01-02T00:00:40Z"}, unsettled)):
            with self.subTest(case=case):
                account.tried[-2]["jobs"] = [account.tried[-1]["jobs"][0] | values]
                self.refuses(account, reason)
                self.back_by_hand(account, before)
                self.refuses(account, reason)
                account.world = json.loads(world)
                account.tried[-2]["jobs"] = own
                self.refuses(account, hidden)
        account.tried[-2]["jobs"] = account.tried[-1]["jobs"]
        self.fixes_forward(account, self.refuses(account, self.STRANGE_JOB.format(102, 1)))

    def test_a_job_of_the_attempt_before_never_hides_a_migration(self):
        """Run 102 is refused at planning or cancelled in the queue, its rerun migrates and stops, and the journal's list lacks
        what the rerun recorded. GitHub Actions gives the first attempt's job for the rerun, with the rerun's numbers."""
        for end in (lambda tried: None, Account.never_started):
            with self.subTest(never_started=end is Account.never_started):
                account = self.account(live=True)
                self.attempt(account)
                listed = list(account.statuses)
                account.run = 102
                end(account.starts())
                self.rerun(account, 102, "migrate")
                account.statuses = listed
                self.refuses(account, 'run 102 attempt 2 was the last to begin "Publish the release", and the newest')
                account.tried[-1]["jobs"] = [account.tried[-2]["jobs"][0] | {"run_attempt": 2, "id": 9999}]
                self.refuses(account, "GitHub Actions does not show whether run 102 attempt 2 was the last to begin")

    def test_a_record_counts_only_for_the_run_and_attempt_that_it_names(self):
        """Nothing is missing from the journal. An upgrade completes and its rerun is refused at planning or cancelled in the
        queue, so going back is right. Then one record does not name the run or the attempt that it was asked for."""
        def lacks(field):
            return lambda record: record.pop(field)

        def says(**values):
            return lambda record: record.update(values)

        job = {
            "no job ID": lacks("id"), "a null job ID": says(id=None), "the other attempt's job ID": says(id=9001),
            "no run": lacks("run_id"), "a null run": says(run_id=None), "another run": says(run_id=100),
            "a run as text": says(run_id="101"), "no attempt": lacks("run_attempt"), "a null attempt": says(run_attempt=None),
            "the attempt before": says(run_attempt=1), "the attempt after": says(run_attempt=3),
            "an attempt as text": says(run_attempt="2"), "no link to its run": lacks("run_url"),
            "a link to another run": says(run_url=f"{RUNS}/100"),
        }
        row = {
            "no run": {"id": None}, "a run as text": {"id": "101"}, "another run": {"id": 102},
            "a run that is listed": {"id": 100, "run_attempt": 1, "url": f"{RUNS}/100", "previous_attempt_url": None},
            "no attempt": {"run_attempt": None}, "attempt zero": {"run_attempt": 0, "previous_attempt_url": None}, "the attempt before": {"run_attempt": 1},
            "the attempt after": {"run_attempt": 3}, "an attempt as text": {"run_attempt": "2"},
            "no link": {"url": None}, "a link to another run": {"url": f"{RUNS}/100"},
            "no attempt before it": {"previous_attempt_url": None},
            "another run's attempt before it": {"previous_attempt_url": f"{RUNS}/100/attempts/1"},
            "no workflow": {"path": None}, "another workflow": {"path": ".github/workflows/ci.yml"},
        }
        for end, cases in ((lambda tried: None, [(2, case) for case in job] + [(1, "no run"), (1, "another run")]),
                           (Account.never_started, [(2, "no run"), (2, "no attempt"), (2, "the attempt before")])):
            account = self.account(live=True)
            before = self.pair(account)
            self.attempt(account)
            end(account.starts())
            self.assertEqual(self.named(self.passes(account, "upgrade release", ready=True)), before)
            whole = json.dumps(account.tried)
            for attempt, case in cases:
                with self.subTest(never_started=end is Account.never_started, job_of_attempt=attempt, names=case):
                    job[case](account.tried[attempt - 3]["jobs"][0])
                    # Attempts are read from the newest, so a job ID that both have is found at the older one.
                    found = 1 if case == "the other attempt's job ID" else attempt
                    self.refuses(account, self.STRANGE_JOB.format(101, found))
                    account.tried = json.loads(whole)
            for case, values in row.items() if end is not Account.never_started else ():
                with self.subTest(run_names=case):
                    account.tried[-1]["row"] = values
                    self.refuses(account, self.STRANGE_RUN)
                    account.tried = json.loads(whole)
            account.tried[-1]["row"] = {"path": ".github/workflows/deploy-production.yml@main"}
            self.assertEqual(self.follow(account, self.passes(account, "upgrade release", ready=True)), before)

    def test_a_record_of_another_attempt_in_one_of_the_two_reads_reports_nothing(self):
        account = self.account(live=True)
        self.attempt(account)
        account.starts()
        whole = json.dumps(account.tried)

        def mismatch(account):
            account.tried[-1]["jobs"][0]["run_attempt"] = 1

        def restored(account):
            account.tried = json.loads(whole)

        self.stops(account, "changed during the inspection", before_recheck=mismatch)
        self.stops(account, "changed during the inspection", before_recheck=restored)
        self.passes(account, "upgrade release", ready=True)

    def test_attempts_that_overlap_have_no_proven_order(self):
        """`Deploy production` runs one job at a time. An attempt that ended after the last one began contradicts that."""
        account = self.account(live=True)
        self.attempt(account)
        began = Account.publishing(account.tried[1])["started_at"]
        account.tried[0]["updated_at"] = account.tried[0]["jobs"][0]["completed_at"] = began
        self.fixes_forward(account, self.refuses(
            account, "GitHub Actions does not show whether run 101 attempt 1 was the last to begin"))

    def test_unreadable_github_actions_stop_only_the_rollback_and_consumers(self):
        """A release goes on without them. Once they are readable again, the inspection names what it did before."""
        account = self.account(live=True)
        self.attempt(account)
        middle = self.pair(account)
        with mock.patch.object(Account, "actions", lambda account: {"unreadable": "HTTP 403"}):
            reason = "GitHub Actions could not be read (HTTP 403). Inspect again."
            self.assertIn(": upgrade release.", self.refuses(account, reason))
            self.attempt(account, "api-smoke")
            self.refuses(account, reason)
        self.assertEqual(self.follow(account, self.seen(account)[1]), middle)

    def test_an_attempt_that_starts_during_the_inspection_reports_nothing(self):
        def starts(run, status):
            def hook(account):
                account.run = run
                account.starts("failure")["status"] = status
            return hook

        for run in (102, 101, 100):
            for status in ("in_progress", "completed"):
                with self.subTest(run=run, status=status):
                    account = self.account(live=True)
                    self.attempt(account)
                    self.stops(account, "changed during the inspection", before_recheck=starts(run, status))

    def test_a_release_that_went_back_is_never_skipped(self):
        """An upgrade completes and both Workers go back from it. That upgrade still completed right before the next
        release, so going back from the next one to the older release would skip it, whether the list has its close or not."""
        for steps in ([""], ["migrate"], ["api-smoke"], ["web-smoke"], ["api-smoke", ""]):
            for listed in (True, False):
                with self.subTest(next_release=steps, listed=listed):
                    account = self.account(live=True)
                    oldest = self.pair(account)
                    self.attempt(account)
                    if not listed:
                        account.statuses.pop()
                    self.assertEqual(self.named(self.seen(account)[1]), oldest)
                    for service, version in oldest:
                        serve(account.world, service, version, **kept(account.world["workers"][service]))
                    for fault in steps:
                        self.attempt(account, fault)
                    code, output = self.seen(account)
                    self.assertEqual((code, self.named(output)), (0, []), output)
                    self.assertIn("Run no rollback", output)
                    if steps[-1] == "":
                        self.fixes_forward(account, output)

    def test_a_half_rollback_of_an_unlisted_release_never_passes_for_a_failed_attempt(self):
        """The list lacks a completed upgrade's close. Someone puts back only its web version, and the next attempts fail
        before they upload. They found the older web version, as after a failed API smoke check."""
        account = self.account(live=True)
        self.attempt(account)
        account.statuses.pop()
        serve(account.world, WEB, "web-old", **kept(account.world["workers"][WEB]))
        for fault in ("migrate", "api-smoke"):
            self.attempt(account, fault)
            code, output = self.seen(account)
            self.assertEqual((code, self.named(output)), (0, []), output)

    def test_an_upgrade_over_an_older_api_put_back_by_hand_names_nothing(self):
        account = self.account(live=True)
        self.attempt(account, "api-smoke")
        failed = account.world["workers"][API]["version"]
        self.attempt(account)
        serve(account.world, API, failed, **kept(account.world["workers"][API]))
        self.attempt(account, "api-smoke")
        code, output = self.seen(account)
        self.assertEqual((code, self.named(output)), (0, []), output)
        self.assertIn("Run no rollback", output)

    def test_an_older_release_that_cannot_read_new_work_is_never_named(self):
        """An upgrade writes names to a new column and completes. The next release drops the old one, as the migration
        rule allows once that upgrade has completed. Every row stays, and the oldest release can no longer read them."""
        account = self.account(live=True)
        path = account.tree / "accounts.sqlite"
        account.world["databases"][DB].update(sqlite=str(path), applied=MIGRATION_COUNT)

        def ship(number, sql):
            (account.tree / f"workers/api/migrations/{number:04}_lab.sql").write_text(sql)

        def rows(sql):
            with sqlite3.connect(path) as db:
                return db.execute(sql).fetchall()

        oldest, newer = "SELECT id, name FROM members", "SELECT id, label FROM members"
        rows("CREATE TABLE members (id INTEGER PRIMARY KEY, name TEXT)")
        rows("INSERT INTO members (name) VALUES ('kept'), ('erased')")
        ship(9001, "ALTER TABLE members ADD COLUMN label TEXT; UPDATE members SET label = name;")
        self.attempt(account)
        self.assertEqual(rows(oldest), rows(newer))
        middle, close = self.pair(account), account.statuses.pop()
        rows("INSERT INTO members (label) VALUES ('new work')")
        rows("DELETE FROM members WHERE label = 'erased'")
        ship(9002, "ALTER TABLE members DROP COLUMN name;")
        self.attempt(account)
        with self.assertRaisesRegex(sqlite3.OperationalError, "no such column: name"):
            rows(oldest)
        code, output = self.seen(account)
        self.assertEqual((code, self.named(output)), (0, []), output)
        # With the close listed again, the release right before is named, and it reads every row but the erased one.
        account.statuses = [dict(row, id=n) for n, row in enumerate([*account.statuses[:3], close, *account.statuses[3:]])]
        self.assertEqual(self.named(self.passes(account, "upgrade release", ready=True)), middle)
        for service, version in middle:
            serve(account.world, service, version, **kept(account.world["workers"][service]))
        self.passes(account, "upgrade release", ready=True)
        self.assertEqual(rows(newer), [(1, "kept"), (3, "new work")])

    def test_a_split_or_a_drifted_database_stops_before_any_version_is_named(self):
        for reason, change in (
                ("is split between versions", lambda account: serve(
                    account.world, API, "api-old", split=[{"version_id": "api-old", "percentage": 50},
                                                          {"version_id": "by-hand", "percentage": 50}], db=DB)),
                ("Database drift", lambda account: account.world["workers"][API].update(db=OTHER))):
            for fault in ("", "api-smoke"):
                with self.subTest(reason=reason, fault=fault):
                    account = self.account(live=True)
                    self.attempt(account, fault)
                    change(account)
                    opened = account.open_entry()
                    self.assertEqual(self.named(self.stops(
                        account, reason, CORE_API_RELEASE_RESUME=opened["run"] if opened else "")), [])

    def test_only_a_pair_that_one_completed_release_left_clears_consumers(self):
        account = self.account()
        self.assertEqual(account.release()[0], 0)
        first = {service: account.world["workers"][service]["version"] for service in (WEB, API)}
        self.passes(account, "upgrade release", ready=True)
        account.world["history"] = {}  # the first release uploaded the web Worker twice
        self.assertEqual(account.release()[0], 0)
        second = {service: account.world["workers"][service]["version"] for service in (WEB, API)}
        self.assertFalse(set(first.values()) & set(second.values()))
        output = self.passes(account, "upgrade release", ready=True)
        self.assertIn(f"Run {account.run} attempt 1 completed with these versions and this database.", output)
        saved = json.dumps(account.world)
        for back in ((API,), (WEB,), (WEB, API), (API, WEB)):
            with self.subTest(rolled_back=back):
                account.world = json.loads(saved)
                account.roll_back(*back)
                live = second | {service: first[service] for service in back}
                output = self.passes(account, "upgrade release", ready=len(back) == 2)
                self.assertIn(f"Verified live revision: web {live[WEB]}, API {live[API]}", output)
                if len(back) == 1:
                    # Both releases it is made of are named, so the operator can see which pair to restore.
                    for run, pair in ((account.run - 1, first), (account.run, second)):
                        self.assertRegex(
                            output, f"run {run} attempt 1 completed with db [^ ]+, web {pair[WEB]}, api {pair[API]}")
                    # Releasing again stays possible and leaves a pair that clears consumers.
                    statuses, run, tried = list(account.statuses), account.run, list(account.tried)
                    code, output = account.release()
                    self.assertEqual(code, 0, output)
                    self.passes(account, "upgrade release", ready=True)
                    account.statuses, account.run, account.tried = statuses, run, tried

    def test_versions_of_an_interrupted_release_never_clear_consumers(self):
        for fault, half in (("web-publish", API), ("web-smoke", None)):
            with self.subTest(fault=fault):
                account = self.account(live=True)
                self.assertNotEqual(account.release(FAULT=fault)[0], 0)
                tried = account.world["workers"][API]["version"]
                run = account.open_entry()["run"]
                self.passes(account, f"resume of run {run}", ready=False, CORE_API_RELEASE_RESUME=run)
                if half:
                    account.roll_back(half)
                    self.passes(account, f"resume of run {run}", ready=False, CORE_API_RELEASE_RESUME=run)
                code, output = account.release(CORE_API_RELEASE_RESUME=run)
                self.assertEqual(code, 0, output)
                self.passes(account, "upgrade release", ready=True)
                # The attempt that failed uploaded an API that no completed release recorded.
                serve(account.world, API, tried, **kept(account.world["workers"][API]))
                self.assertIn("run ", self.passes(account, "upgrade release", ready=False))
                for service in (WEB, API):
                    serve(account.world, service, f"{service}-by-hand", **kept(account.world["workers"][service]))
                self.assertIn("no completed release recorded either version",
                              self.passes(account, "upgrade release", ready=False))

    def test_missing_or_ambiguous_records_of_a_completed_release_clear_nothing(self):
        """A completed release whose status names no versions, as every one before this rule, or that names them in a
        way that does not settle which belong together, still lets the next release go on."""
        link = "https://example.test/o/r/actions/runs/100"
        pair = f"db={DB}&web=web-old&api=api-old"
        for name, links in {
                "no versions": [link], "no link": [None], "an unreadable link": ["not a link"],
                "only the web version": [f"{link}?db={DB}&web=web-old"],
                "no database": [f"{link}?web=web-old&api=api-old"],
                "another database": [f"{link}?db={OTHER}&web=web-old&api=api-old"],
                "versions swapped": [f"{link}?db={DB}&web=api-old&api=web-old"],
                "two web versions": [f"{link}?{pair}&web=web-0"],
                "one web version twice": [f"{link}?{pair}&web=web-old"],
                "a field it never writes": [f"{link}?{pair}&note=restored"],
                "a later release with the same web version": [f"{link}?{pair}",
                                                              f"{link}?db={DB}&web=web-old&api=api-0"],
                "an earlier release with the same API version": [f"{link}?db={DB}&web=web-0&api=api-old",
                                                                 f"{link}?{pair}"],
                "a later release that names one of them": [f"{link}?{pair}", f"{link}?api=api-old"],
                "the same pair twice": [f"{link}?{pair}"] * 2}.items():
            with self.subTest(record=name):
                account = self.account(live=True)
                pending, success = account.statuses
                account.statuses = [dict(row, id=2 * n + at) for n, url in enumerate(links)
                                    for at, row in enumerate((pending, dict(success, target_url=url)), 1)]
                self.passes(account, "upgrade release", ready=False)
                code, output = account.release()
                self.assertEqual(code, 0, output)
                self.passes(account, "upgrade release", ready=True)
        # A later release that recorded nothing leaves unproven that the pair that runs came right before it.
        account = self.account(live=True)
        pending, success = account.statuses
        account.statuses = [pending, dict(success, id=2, target_url=f"{link}?{pair}"), dict(pending, id=3),
                            dict(success, id=4, target_url=link)]
        self.passes(account, "upgrade release", ready=False)

    def test_a_release_closes_only_with_the_versions_it_verified(self):
        account = self.account(live=True)
        code, output = account.release()
        self.assertEqual(code, 0, output)
        (done,) = json.loads(account.journal())["completed"][1:]
        live = {key: account.world["workers"][service]["version"] for key, service in (("web", WEB), ("api", API))}
        self.assertEqual((done["run"], dict(done["left"])), (str(account.run), {"db": DB, **live}))
        self.assertEqual(account.statuses[-1]["description"], "released abc")
        self.assertLessEqual(len(account.statuses[-1]["description"]), 140)
        (account.tree / "release-verified.json").unlink()
        account.record("open")
        with self.assertRaisesRegex(AssertionError, "(?s)close failed.*release-verified.json"):
            account.record("close")
        self.assertIsNotNone(account.open_entry())

    def test_a_change_during_the_inspection_never_clears_a_mixed_pair(self):
        """A rollback of either Worker at any read of the inspection. Only one after that Worker's last read goes
        unseen, as any change after the inspection does, so the runbook keeps production still until the switch."""
        account = self.account(live=True)
        self.assertEqual(account.release()[0], 0)
        saved, reads = json.dumps(account.world), len(account.world["reads"])
        self.passes(account, "upgrade release", ready=True)
        reads = len(account.world["reads"]) - reads
        for service, last in ((WEB, reads - 1), (API, reads)):
            seen = set()
            for at in range(1, last + 1):
                with self.subTest(service=service, read=at, reads=reads):
                    account.world = json.loads(saved)
                    code, output = self.inspect(account, DRIFT=f"read {at}|rollback|{service}")
                    self.assertTrue(account.world.get("drifted"))
                    self.assertNotIn("Consumer ready: yes", output)
                    if code:
                        self.assertIn("Production changed during the inspection", output)
                    else:
                        self.assertIn("Consumer ready: no", output)
                    seen.add(bool(code))
            self.assertEqual(seen, {True, False})
        for service in (WEB, API):
            with self.subTest(service=service, change="there and back"):
                account.world = json.loads(saved)
                self.stops(account, "Production changed during the inspection",
                           DRIFT=f"read {reads - 2}|there and back|{service}")
        with self.subTest(change="a hostname"):
            account.world = json.loads(saved)
            self.stops(account, "production has since lost", DRIFT=f"read {reads // 2 + 2}|detach|{SITE}")

    def test_an_incomplete_history_clears_nothing(self):
        for kind in INCOMPLETE:
            for at in (1, 5):
                with self.subTest(history=kind, read=at):
                    self.stops(self.account(live=True), "returned part of a list", DRIFT=f"read {at}|incomplete|{kind}")

    def test_an_open_entry_over_a_working_pair_clears_nothing(self):
        account = self.account(live=True)
        code, _ = account.release(FAULT="web-smoke")
        self.assertNotEqual(code, 0)
        self.assertEqual(account.world["domains"], {SITE: WEB, ACCOUNT: API})
        entry = account.open_entry()
        self.stops(account, "the journal shows no close for it")
        self.passes(account, f"resume of run {entry['run']}", ready=False, CORE_API_RELEASE_RESUME=entry["run"])

    def test_a_deployed_pair_without_a_closed_release_does_not_clear_consumers(self):
        account = self.account(live=True)
        account.statuses = []
        self.passes(account, "upgrade release", ready=False)

    def test_the_workflow_journal_read_feeds_the_inspection_and_a_failed_read_refuses(self):
        account = self.account()
        account.release(FAULT="attach-web")
        entry = account.open_entry()
        self.unwind(account)
        code, out, _ = self.journal_step(account, "read")
        self.assertEqual(code, 0)
        self.assertEqual(json.loads(json.loads(out.splitlines()[0])["RELEASE_JOURNAL"]),
                         json.loads(account.journal()) | {"publish": {"run": entry["run"], "attempt": "1"}})
        self.stops(account, "the journal shows no close for it", CORE_API_D1_ID=entry["db"])
        for main, fail, why in (("def", "", "main has moved"), ("abc", "HTTP 403", "HTTP 403")):
            with self.subTest(why=why):
                code, out, error = self.journal_step(account, "read", main, fail)
                self.assertNotEqual(code, 0)
                self.assertIn(why, error)
                self.assertEqual(out, "")
                self.stops(account, "readable release journal", "", CORE_API_D1_ID=entry["db"])

    def test_a_stable_healthy_pair_reports_its_verified_live_revision(self):
        output = self.passes(self.account(live=True), "upgrade release", ready=True)
        self.assertIn(f"Verified live revision: web web-old, API api-old, database {DB}.", output)

    def test_a_release_that_opens_during_the_inspection_reports_nothing(self):
        def open_and_fail(account):
            account.release(FAULT="web-publish")

        def in_flight(account):
            account.run += 1
            account.starts(None)["status"] = "in_progress"
            (account.tree / "release-plan.json").write_text(json.dumps({
                "journal": f"db={DB} web=web-old api=api-old", "hosts": {"web_host": SITE, "api_host": ACCOUNT}}))
            account.record("open")
            account.world["workers"][API]["version"] = "api-new"

        def open_and_close(account):
            code, output = account.release()
            self.assertEqual(code, 0, output)

        for name, hook in (("opens and fails", open_and_fail), ("in flight", in_flight),
                           ("opens and closes", open_and_close)):
            for point in ("before_preflight", "before_recheck"):
                with self.subTest(release=name, point=point):
                    self.stops(self.account(live=True), "changed during the inspection", **{point: hook})
        with self.subTest(release="first launch opens and closes"):
            self.stops(self.account(), "changed during the inspection", before_recheck=open_and_close)

    def test_a_moved_main_or_an_unfinished_recheck_reports_nothing(self):
        for main, fail, why in (("def", "", "main has moved"), ("abc", "HTTP 403 statuses", "HTTP 403"),
                                ("abc", "HTTP 502 on page 2", "HTTP 502")):
            with self.subTest(why=why):
                self.stops(self.account(live=True), why, main=main, fail=fail)

    def test_a_verdict_the_job_summary_cannot_keep_is_never_reported(self):
        self.passes(self.account(live=True), "upgrade release", ready=True)
        note = self.last_summary
        for label, destination, limit, error in (
                ("absent", ABSENT, None, "job summary is unavailable"), ("empty", "", None, "job summary is unavailable"),
                ("full device", "/dev/full", None, "ENOSPC"), ("missing folder", "/nonexistent/summary.md", None, "ENOENT"),
                *((f"cut at {size} bytes", None, size, "EFBIG") for size in (1, len(note) // 2, len(note) - 1))):
            with self.subTest(destination=label):
                code, output = self.inspect(self.account(live=True), summary_file=destination, summary_limit=limit)
                self.assertNotEqual(code, 0, output)
                self.assertIn(error, output)
                self.assertNotIn("Inspection passed", output)
                self.assertNotIn("Consumer ready", output)
                self.assertEqual(self.last_summary, note[:limit or 0], "only a cut pointer, never a result, is saved")

    def test_a_verdict_left_from_an_earlier_inspection_is_never_reported(self):
        account = self.account(live=True)
        (account.tree / "inspection-verdict").write_text("Inspection passed: upgrade release. Consumer ready: yes.\n")
        self.stops(account, "readable release journal", "{}")
        code, out, err = self.journal_step(account, "recheck", RELEASE_JOURNAL=account.journal(),
                                           RELEASE_JOURNAL_LATEST="1")
        self.assertNotEqual(code, 0)
        self.assertIn("no verdict to confirm", err)
        self.assertEqual(out, "")

    def test_the_inspection_workflow_reads_the_journal_with_read_only_permissions(self):
        steps = (ROOT / ".github/workflows/core-prod-inspect.yml").read_text()
        order = ["inspect_production.py", "release-journal.cjs').read(", "deploy_core_api.py --preflight",
                 "release-journal.cjs').recheck("]
        self.assertEqual(sorted(order, key=steps.index), order)
        recheck = steps[steps.rindex("- name:"):]
        self.assertNotIn("if:", recheck, "the verdict step must run only after every earlier step passed")
        self.assertIn("group: core-prod-inspect\n", steps)
        self.assertNotIn("group: riaklo-production", steps)
        self.assertIn("permissions:\n  contents: read\n  statuses: read\n\n", steps)
        self.assertNotIn("write", steps)
        self.assertIn("CORE_API_RELEASE_RESUME: ${{ vars.CORE_API_RELEASE_RESUME }}", steps)


if __name__ == "__main__":
    unittest.main()
