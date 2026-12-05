from pathlib import Path
import tempfile
import tomllib
import unittest

from release_preflight import CONFIGS, FLAGS, ROOT, check_production_flags


SHA = "a" * 40
RECORD = "mcp:00000000-0000-0000-0000-000000000001"


class ProductionFlagsTest(unittest.TestCase):
    def test_checked_in_production_defaults_are_off(self):
        for path in CONFIGS:
            with (ROOT / path).open("rb") as file:
                bindings = tomllib.load(file)["env"]["production"]["vars"]
            self.assertEqual(bindings["PAID_BILLING_ENABLED"], "false")
            self.assertEqual(bindings.get("REVISION_COMPACTION_ENABLED", "false"), "false")
            self.assertEqual(bindings.get("WEEKLY_RECORD_ENABLED", "false"), "false")
        check_production_flags(ROOT, SHA, "", {})

    def test_public_sign_up_and_indexing_stay_closed_in_production(self):
        with (ROOT / "workers/api/wrangler.toml").open("rb") as file:
            api = tomllib.load(file)["env"]["production"]["vars"]
        with (ROOT / "wrangler.toml").open("rb") as file:
            web = tomllib.load(file)["env"]["production"]["vars"]
        self.assertEqual(api["SIGNUP_OPEN"], "false")
        self.assertEqual(web["NOINDEX"], "true")

    def test_each_flag_needs_its_own_current_release_approval(self):
        for path in CONFIGS:
            for flag in FLAGS:
                with self.subTest(path=path, flag=flag), tempfile.TemporaryDirectory() as directory:
                    root = Path(directory)
                    for config in CONFIGS:
                        (root / config).parent.mkdir(parents=True, exist_ok=True)
                        (root / config).write_text(
                            '[env.production.vars]\n' + (f'{flag} = "true"\n' if config == path else "")
                        )
                    name = flag.removesuffix("_ENABLED") + "_RELEASE_APPROVAL"
                    other_flag = next(other for other in FLAGS if other != flag)
                    other_name = other_flag.removesuffix("_ENABLED") + "_RELEASE_APPROVAL"
                    for approvals in (
                        {},
                        {name: RECORD},
                        {name: f'{"b" * 40} {RECORD}'},
                        {name: f"{SHA} https://example.test/other-release"},
                        {other_name: f"{SHA} {RECORD}"},
                    ):
                        with self.assertRaisesRegex(ValueError, flag):
                            check_production_flags(root, SHA, RECORD, approvals)
                    check_production_flags(root, SHA, RECORD, {name: f"{SHA} {RECORD}"})

    def test_invalid_flag_values_are_rejected(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            (root / CONFIGS[0]).write_text('[env.production.vars]\nPAID_BILLING_ENABLED = true\n')
            with self.assertRaisesRegex(ValueError, "PAID_BILLING_ENABLED"):
                check_production_flags(root, SHA, RECORD, {})
