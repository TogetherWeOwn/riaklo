from pathlib import Path
import tempfile
import tomllib
import unittest

from release_preflight import CONFIGS, FLAGS, ROOT, check_legal_alignment, check_production_flags, legal_mode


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


class LegalModeTest(unittest.TestCase):
    def tree(self, directory, *, draft=None, signup="false", signup_url=None):
        root = Path(directory)
        (root / "workers/api").mkdir(parents=True)
        web = "[env.production.vars]\n" + (f'LEGAL_DRAFT = "{draft}"\n' if draft is not None else "")
        web += f'ACCOUNT_SIGNUP_URL = "{signup_url}"\n' if signup_url else ""
        (root / "wrangler.toml").write_text(web)
        (root / "workers/api/wrangler.toml").write_text(f'[env.production.vars]\nSIGNUP_OPEN = "{signup}"\n')
        return root

    def test_checked_in_profile_serves_draft_pages_while_sign_up_is_closed(self):
        self.assertEqual(legal_mode(ROOT), "draft")

    def test_draft_pages_need_closed_public_sign_up(self):
        with tempfile.TemporaryDirectory() as directory:
            self.assertEqual(legal_mode(self.tree(directory, draft="true")), "draft")
        for kwargs in ({"signup": "true"}, {"signup_url": "https://account.example.test/signin"}):
            with self.subTest(kwargs=kwargs), tempfile.TemporaryDirectory() as directory:
                with self.assertRaisesRegex(ValueError, "public sign-up is closed"):
                    legal_mode(self.tree(directory, draft="true", **kwargs))

    def test_final_documents_are_required_without_the_draft_flag(self):
        for draft in (None, "false"):
            with self.subTest(draft=draft), tempfile.TemporaryDirectory() as directory:
                self.assertEqual(legal_mode(self.tree(directory, draft=draft)), "final")
                self.assertEqual(legal_mode(self.tree(directory + "/open", draft=draft, signup="true")), "final")

    def test_issuer_and_web_profiles_agree_on_draft_documents(self):
        check_legal_alignment(ROOT)
        with tempfile.TemporaryDirectory() as directory:
            root = self.tree(directory, draft="true")
            with self.assertRaisesRegex(ValueError, "must match"):
                check_legal_alignment(root)
            (root / "workers/api/wrangler.toml").write_text('[env.production.vars]\nLEGAL_DRAFT = "true"\n')
            check_legal_alignment(root)

    def test_deploy_script_stops_when_the_gate_refuses(self):
        # A failing command inside [[ ]] does not stop `set -e`; only an assignment does.
        script = (ROOT / "scripts/deploy-web.sh").read_text()
        self.assertIn('legal_mode="$(python3 -B .github/scripts/release_preflight.py legal-mode)"', script)
        self.assertNotIn('[[ "$(python3', script)
        self.assertIn('--var "LEGAL_DRAFT:false"', script)
        self.assertIn('--var "LEGAL_DRAFT:true"', script)

    def test_rejects_an_unknown_draft_value(self):
        with tempfile.TemporaryDirectory() as directory:
            with self.assertRaises(ValueError):
                legal_mode(self.tree(directory, draft="maybe"))
