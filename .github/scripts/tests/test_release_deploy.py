import os
from pathlib import Path
import shutil
import subprocess
import tempfile
import tomllib
import unittest

ROOT = Path(__file__).resolve().parents[3]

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
    return tomllib.loads((ROOT / path).read_text())["env"]["production"]


class ReleaseOrderTest(unittest.TestCase):
    def release(self, preflight_exit=0):
        with tempfile.TemporaryDirectory() as directory:
            tree = Path(directory)
            for folder in ("scripts", ".github/scripts", "workers/api", "bin", "account"):
                (tree / folder).mkdir(parents=True)
            shutil.copy(ROOT / "scripts/release-deploy.sh", tree / "scripts")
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
