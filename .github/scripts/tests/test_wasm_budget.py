import contextlib
import gzip
import io
import json
import os
from pathlib import Path
import shutil
import subprocess
import tempfile
import unittest
from unittest import mock

import wasm_budget

SCRIPTS = Path(wasm_budget.__file__).resolve().parent
PATH = "workers/api/build/index_bg.wasm"


def wasm_of_gzip_size(target):
    """A wasm-looking blob whose gzip -9 size is exactly `target` bytes."""
    header = b"\x00asm\x01\x00\x00\x00"
    state, noise = 12345, bytearray()
    while len(noise) < target + 100:
        state = (state * 1103515245 + 12345) & 0x7FFFFFFF
        noise.append((state >> 16) & 0xFF)
    # Pseudo-random bytes barely compress, so the size grows with every byte.
    for length in range(max(0, target - 80), len(noise)):
        data = header + bytes(noise[:length])
        size = len(gzip.compress(data, compresslevel=9, mtime=0))
        if size == target:
            return data
        if size > target:
            break
    raise AssertionError(f"No fixture with a gzip size of {target}")


class WasmBudgetTests(unittest.TestCase):
    def setUp(self):
        self.root = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, self.root, ignore_errors=True)
        (self.root / ".github").mkdir()
        (self.root / "workers/api/build").mkdir(parents=True)
        self.summary = self.root / "summary.md"
        self.summary_env = mock.patch.dict(os.environ, {"GITHUB_STEP_SUMMARY": str(self.summary)})
        self.summary_env.start()
        self.addCleanup(self.summary_env.stop)

    def write_budget(self, **overrides):
        document = {"tolerance_percent": 5, "artifacts": {"core-api": {"path": PATH, "gzip_bytes": 1000}}}
        document.update(overrides)
        (self.root / ".github/wasm-budget.json").write_text(json.dumps(document))

    def write_wasm(self, size):
        data = wasm_of_gzip_size(size)
        (self.root / PATH).write_bytes(data)
        self.assertEqual(wasm_budget.gzip_size(self.root / PATH, "core-api"), size)

    def run_cli(self, *args):
        out, err = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            try:
                code = wasm_budget.main([*args, "--root", str(self.root)])
            except SystemExit as exit_:
                code = exit_.code
        return code, out.getvalue(), err.getvalue()

    def test_passes_at_budget(self):
        self.write_budget()
        self.write_wasm(1000)
        code, out, _ = self.run_cli("check")
        self.assertEqual(code, 0)
        self.assertIn("| core-api | 1,000 | 1,000 | +0.000% | 1,050 | ok |", out)

    def test_passes_at_exactly_five_percent_and_fails_one_byte_over(self):
        self.write_budget()
        self.write_wasm(1050)
        self.assertEqual(self.run_cli("check")[0], 0)
        self.write_wasm(1051)
        code, out, err = self.run_cli("check")
        self.assertEqual(code, 1)
        self.assertIn("FAIL", out)
        self.assertIn("core-api", err)
        self.assertIn("python3 -B .github/scripts/wasm_budget.py update", err)

    def test_limit_uses_integer_math_for_fractional_percent_bytes(self):
        # 5% of 1001 is 50.05, so 1051 passes and 1052 fails.
        self.write_budget(artifacts={"core-api": {"path": PATH, "gzip_bytes": 1001}})
        self.write_wasm(1051)
        self.assertEqual(self.run_cli("check")[0], 0)
        self.write_wasm(1052)
        self.assertEqual(self.run_cli("check")[0], 1)

    def test_zero_tolerance_fails_on_one_byte(self):
        self.write_budget(tolerance_percent=0)
        self.write_wasm(1000)
        self.assertEqual(self.run_cli("check")[0], 0)
        self.write_wasm(1001)
        self.assertEqual(self.run_cli("check")[0], 1)

    def test_shrink_hint_does_not_fail(self):
        self.write_budget()
        self.write_wasm(900)
        code, out, _ = self.run_cli("check")
        self.assertEqual(code, 0)
        self.assertIn("below budget", out)
        self.assertIn("python3 -B .github/scripts/wasm_budget.py update", out)
        # Exactly 5% below is still inside the tolerance and prints no hint.
        self.write_wasm(950)
        code, out, _ = self.run_cli("check")
        self.assertEqual(code, 0)
        self.assertNotIn("below budget", out)

    def test_missing_artifact_fails_closed(self):
        self.write_budget()
        code, _, err = self.run_cli("check")
        self.assertEqual(code, 2)
        self.assertIn("core-api", err)
        self.assertIn(PATH, err)

    def test_empty_artifact_fails_closed(self):
        self.write_budget()
        (self.root / PATH).write_bytes(b"")
        code, _, err = self.run_cli("check")
        self.assertEqual(code, 2)
        self.assertIn("core-api", err)
        self.assertIn("empty", err)

    def test_artifact_that_is_not_wasm_fails_closed(self):
        self.write_budget()
        (self.root / PATH).write_bytes(b"<html>error page</html>")
        self.assertEqual(self.run_cli("check")[0], 2)

    def test_missing_artifact_beats_an_over_budget_one(self):
        self.write_budget(artifacts={
            "core-api": {"path": PATH, "gzip_bytes": 1000},
            "other": {"path": "workers/other.wasm", "gzip_bytes": 1000},
        })
        self.write_wasm(2000)
        code, out, err = self.run_cli("check")
        self.assertEqual(code, 2)
        self.assertIn("other", err)
        self.assertIn("core-api", err)
        self.assertIn("| core-api |", out)

    def test_malformed_budgets_fail_closed(self):
        self.write_wasm(1000)
        cases = {
            "not json": "{",
            "empty file": "",
            "list": "[]",
            "unknown top key": json.dumps({"tolerance_percent": 5, "artifacts": {}, "extra": 1}),
            "missing tolerance": json.dumps({"artifacts": {"core-api": {"path": PATH, "gzip_bytes": 1000}}}),
            "no artifacts": json.dumps({"tolerance_percent": 5, "artifacts": {}}),
            "unknown artifact key": json.dumps({"tolerance_percent": 5, "artifacts": {
                "core-api": {"path": PATH, "gzip_bytes": 1000, "note": "x"}}}),
            "missing path": json.dumps({"tolerance_percent": 5, "artifacts": {"core-api": {"gzip_bytes": 1000}}}),
            "zero budget": json.dumps({"tolerance_percent": 5, "artifacts": {"core-api": {"path": PATH, "gzip_bytes": 0}}}),
            "negative budget": json.dumps({"tolerance_percent": 5, "artifacts": {"core-api": {"path": PATH, "gzip_bytes": -1}}}),
            "float budget": json.dumps({"tolerance_percent": 5, "artifacts": {"core-api": {"path": PATH, "gzip_bytes": 1000.5}}}),
            "bool budget": json.dumps({"tolerance_percent": 5, "artifacts": {"core-api": {"path": PATH, "gzip_bytes": True}}}),
            "string budget": json.dumps({"tolerance_percent": 5, "artifacts": {"core-api": {"path": PATH, "gzip_bytes": "1000"}}}),
            "absolute path": json.dumps({"tolerance_percent": 5, "artifacts": {"core-api": {"path": "/etc/passwd", "gzip_bytes": 1000}}}),
            "parent path": json.dumps({"tolerance_percent": 5, "artifacts": {"core-api": {"path": "../x.wasm", "gzip_bytes": 1000}}}),
            "bad name": json.dumps({"tolerance_percent": 5, "artifacts": {"Core|API": {"path": PATH, "gzip_bytes": 1000}}}),
            "duplicate key": '{"tolerance_percent": 5, "tolerance_percent": 50, "artifacts": {"core-api": {"path": "%s", "gzip_bytes": 1000}}}' % PATH,
        }
        for label, text in cases.items():
            with self.subTest(label):
                (self.root / ".github/wasm-budget.json").write_text(text)
                self.assertEqual(self.run_cli("check")[0], 2)
        with self.subTest("missing budget file"):
            (self.root / ".github/wasm-budget.json").unlink()
            self.assertEqual(self.run_cli("check")[0], 2)

    def test_wrong_tolerance_fails_closed(self):
        self.write_wasm(1000)
        for tolerance in (-1, 51, 100, 5.5, "5", True, None):
            with self.subTest(tolerance=tolerance):
                self.write_budget(tolerance_percent=tolerance)
                self.assertEqual(self.run_cli("check")[0], 2)
        for tolerance in (0, 50):
            with self.subTest(tolerance=tolerance):
                self.write_budget(tolerance_percent=tolerance)
                self.assertEqual(self.run_cli("check")[0], 0)

    def test_artifact_override_measures_that_file(self):
        self.write_budget()
        other = self.root / "elsewhere.wasm"
        other.write_bytes(wasm_of_gzip_size(1100))
        self.assertEqual(self.run_cli("check", "--artifact", f"core-api={other}")[0], 1)
        self.assertEqual(self.run_cli("--artifact", f"core-api={other}")[0], 1)
        self.assertEqual(self.run_cli("check", "--artifact", f"nope={other}")[0], 2)

    def test_summary_file_gets_the_table(self):
        self.write_budget()
        self.write_wasm(1051)
        self.run_cli("check")
        text = self.summary.read_text()
        self.assertIn("| Artifact | Budget | Actual | Delta | Limit | Status |", text)
        self.assertIn("| core-api | 1,000 | 1,051 | +5.100% | 1,050 | FAIL |", text)

    def test_no_summary_when_variable_is_unset(self):
        self.write_budget()
        self.write_wasm(1000)
        with mock.patch.dict(os.environ):
            os.environ.pop("GITHUB_STEP_SUMMARY")
            self.assertEqual(self.run_cli("check")[0], 0)
        self.assertFalse(self.summary.exists())

    def test_update_rewrites_the_budget_and_round_trips(self):
        self.write_budget()
        self.write_wasm(1234)
        before = (self.root / ".github/wasm-budget.json").read_text()
        code, out, _ = self.run_cli("update")
        self.assertEqual(code, 0)
        self.assertIn("1,000 -> 1,234", out)
        self.assertNotEqual((self.root / ".github/wasm-budget.json").read_text(), before)
        tolerance, artifacts = wasm_budget.load_budget(self.root / ".github/wasm-budget.json")
        self.assertEqual(tolerance, 5)
        self.assertEqual(artifacts, {"core-api": {"path": PATH, "gzip_bytes": 1234}})
        self.assertEqual(self.run_cli("check")[0], 0)
        self.assertIn("| core-api | 1,234 | 1,234 | +0.000% |", self.run_cli("check")[1])

    def test_update_keeps_the_declared_path_when_measuring_an_override(self):
        self.write_budget()
        other = self.root / "elsewhere.wasm"
        other.write_bytes(wasm_of_gzip_size(777))
        self.assertEqual(self.run_cli("update", "--artifact", f"core-api={other}")[0], 0)
        _, artifacts = wasm_budget.load_budget(self.root / ".github/wasm-budget.json")
        self.assertEqual(artifacts["core-api"], {"path": PATH, "gzip_bytes": 777})

    def test_update_does_not_write_when_the_artifact_is_missing(self):
        self.write_budget()
        before = (self.root / ".github/wasm-budget.json").read_text()
        self.assertEqual(self.run_cli("update")[0], 2)
        self.assertEqual((self.root / ".github/wasm-budget.json").read_text(), before)

    def test_check_never_rewrites_the_budget(self):
        self.write_budget()
        self.write_wasm(900)
        before = (self.root / ".github/wasm-budget.json").read_text()
        self.run_cli("check")
        self.assertEqual((self.root / ".github/wasm-budget.json").read_text(), before)

    def test_size_is_deterministic(self):
        self.write_budget()
        data = wasm_of_gzip_size(1000)
        first, second = self.root / "a.wasm", self.root / "b.wasm"
        first.write_bytes(data)
        second.write_bytes(data)
        self.assertEqual(wasm_budget.gzip_size(first, "a"), wasm_budget.gzip_size(second, "b"))
        self.assertEqual(wasm_budget.gzip_size(first, "a"), wasm_budget.gzip_size(first, "a"))
        self.assertEqual(wasm_budget.gzip_size(first, "a"), len(gzip.compress(data, compresslevel=9, mtime=0)))

    def test_committed_budget_file_is_valid(self):
        tolerance, artifacts = wasm_budget.load_budget(wasm_budget.ROOT / wasm_budget.BUDGET)
        self.assertEqual(tolerance, 5)
        self.assertIn("core-api", artifacts)


@unittest.skipUnless(shutil.which("git") and shutil.which("bash"), "needs git and bash")
class ChangedAreasTests(unittest.TestCase):
    """Anything that changes the shipped wasm must select the Worker sign-in job."""

    def areas(self, *paths):
        repo = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, repo, ignore_errors=True)
        env = {**os.environ, "GIT_CONFIG_GLOBAL": os.devnull, "GIT_CONFIG_SYSTEM": os.devnull}

        def git(*args):
            subprocess.run(
                ["git", "-c", "user.name=t", "-c", "user.email=t@example.test", "-c", "commit.gpgsign=false", *args],
                cwd=repo, env=env, check=True, capture_output=True,
            )

        git("init", "-q")
        (repo / "seed").write_text("seed")
        git("add", "-A")
        git("commit", "-qm", "base")
        for path in paths:
            target = repo / path
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_text("changed")
        git("add", "-A")
        git("commit", "-qm", "change")
        result = subprocess.run(
            ["bash", str(SCRIPTS / "ci_changed_areas.sh"), "HEAD^1", "HEAD"],
            cwd=repo, env=env, check=True, capture_output=True, text=True,
        )
        return dict(line.split("=") for line in result.stdout.split())

    def test_every_path_that_changes_the_wasm_selects_workers(self):
        for path in (
            "Cargo.toml",
            "Cargo.lock",
            "rust-toolchain.toml",
            "crates/core/src/lib.rs",
            "crates/kofra-s3/src/lib.rs",
            "crates/kofra-s3/Cargo.toml",
            "workers/api/src/lib.rs",
            "workers/api/Cargo.toml",
            ".github/wasm-budget.json",
            ".github/scripts/wasm_budget.py",
            ".github/scripts/tests/test_wasm_budget.py",
        ):
            with self.subTest(path):
                self.assertEqual(self.areas(path)["workers"], "true")

    def test_docs_only_changes_select_nothing(self):
        self.assertEqual(set(self.areas("docs/notes.md").values()), {"false"})


if __name__ == "__main__":
    unittest.main()
