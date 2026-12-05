import os
import unittest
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
        config = release.config_for("production", SHA)
        self.assertIsNotNone(release.production_host(config))
        self.assertFalse(config["workers_dev"])
        self.assertFalse(config["preview_urls"])
        self.assertEqual(config["vars"]["AUTH_ENABLED"], "false")
        self.assertEqual(config["vars"]["SIGNUP_OPEN"], "false")

    def test_test_site_stays_on_workers_dev_without_routes(self):
        config = release.config_for("test", SHA)
        self.assertTrue(config["workers_dev"])
        self.assertEqual(config["routes"], [])


def live_config(**overrides):
    config = {
        "routes": [{"pattern": "account.example.test", "custom_domain": True}],
        "vars": {
            "AUTH_ISSUER": "https://account.example.test",
            "AUTH_TERMS_URL": "https://example.test/legal/terms",
            "AUTH_EMAIL_FROM": "signin@mail.example.test",
            "OIDC_CLIENTS": '[{"id":"drive","name":"Drive","redirect_uris":["https://drive.example.test/auth/callback"]}]',
            "SIGNUP_OPEN": "false",
        },
        "send_email": [{"name": "AUTH_EMAIL", "allowed_sender_addresses": ["signin@mail.example.test"]}],
    }
    for key, value in overrides.items():
        if key in config["vars"]:
            config["vars"][key] = value
        else:
            config[key] = value
    return config


class LiveAuthTest(unittest.TestCase):
    def test_accepts_a_consistent_issuer_profile(self):
        release.check_live_auth(live_config())

    def test_rejects_each_inconsistent_profile(self):
        for label, change in {
            "issuer is not the custom domain": {"AUTH_ISSUER": "https://other.example.test"},
            "issuer has a path": {"AUTH_ISSUER": "https://account.example.test/x"},
            "terms on workers.dev": {"AUTH_TERMS_URL": "https://x.example.workers.dev/legal/terms"},
            "terms on the wrong path": {"AUTH_TERMS_URL": "https://example.test/terms"},
            "terms over http": {"AUTH_TERMS_URL": "http://example.test/legal/terms"},
            "bad sender": {"AUTH_EMAIL_FROM": "not-an-address"},
            "no clients": {"OIDC_CLIENTS": "[]"},
            "duplicate clients": {"OIDC_CLIENTS": '[{"id":"a"},{"id":"a"}]'},
            "public sign-up": {"SIGNUP_OPEN": "true"},
            "no mail binding": {"send_email": []},
            "binding for another sender": {"send_email": [{"name": "AUTH_EMAIL", "allowed_sender_addresses": ["x@example.test"]}]},
            "binding pinned to destinations": {"send_email": [{"name": "AUTH_EMAIL", "allowed_sender_addresses": ["signin@mail.example.test"], "allowed_destination_addresses": ["a@example.test"]}]},
        }.items():
            with self.subTest(label):
                with self.assertRaises(RuntimeError):
                    release.check_live_auth(live_config(**change))

    def test_staging_recipient_is_refused_in_production(self):
        config = live_config()
        config["vars"]["AUTH_STAGING_RECIPIENT"] = "a@example.test"
        with self.assertRaises(RuntimeError):
            release.check_live_auth(config)

    def test_the_web_beacon_token_must_be_32_hex(self):
        config = {"vars": {}}
        with mock.patch.dict(os.environ, {"CF_WEB_ANALYTICS_TOKEN": "not-a-token"}):
            with self.assertRaises(RuntimeError):
                release.set_rum_token(config, dry_run=False)
        with mock.patch.dict(os.environ, {"CF_WEB_ANALYTICS_TOKEN": "ab" * 16}):
            release.set_rum_token(config, dry_run=False)
        self.assertEqual(config["vars"]["CF_RUM_TOKEN"], "ab" * 16)
        with mock.patch.dict(os.environ, {"CF_WEB_ANALYTICS_TOKEN": ""}):
            release.set_rum_token(config, dry_run=True)
            with self.assertRaises(RuntimeError):
                release.set_rum_token(config, dry_run=False)


class SecretsTest(unittest.TestCase):
    def test_signing_key_is_a_valid_p256_scalar_in_issuer_format(self):
        for _ in range(50):
            key = release.signing_key()
            self.assertRegex(key, r"^[A-Za-z0-9_-]{43}$")
            scalar = int.from_bytes(release.base64.urlsafe_b64decode(key + "="), "big")
            self.assertTrue(0 < scalar < release.P256_ORDER)

    def test_allowlist_validation(self):
        with mock.patch.dict(os.environ, {"AUTH_INVITE_ALLOWLIST": " a@example.test, b@example.test\nc@example.test "}):
            self.assertEqual(release.invite_allowlist(), "a@example.test,b@example.test,c@example.test")
        with mock.patch.dict(os.environ, {"AUTH_INVITE_ALLOWLIST": ""}):
            self.assertIsNone(release.invite_allowlist())
        for bad in ("nobody", "a@example.test, nope", ",".join(f"u{n}@example.test" for n in range(51))):
            with self.subTest(bad=bad), mock.patch.dict(os.environ, {"AUTH_INVITE_ALLOWLIST": bad}):
                with self.assertRaises(RuntimeError):
                    release.invite_allowlist()

    def run_secrets(self, present, allowlist):
        calls = []

        def fake(method, path, body=None, *, statuses=(200,)):
            calls.append((method, path, body))
            return 200, [{"name": name} for name in present] if method == "GET" else {}

        env = {"AUTH_INVITE_ALLOWLIST": allowlist, "GITHUB_STEP_SUMMARY": os.devnull}
        with mock.patch.object(release, "cloudflare", fake), mock.patch.dict(os.environ, env):
            release.ensure_secrets("worker")
        return [(path, body["name"]) for method, path, body in calls if method == "PUT"]

    def test_creates_the_signing_key_once_and_keeps_it_afterwards(self):
        first = self.run_secrets([], "a@example.test")
        self.assertEqual({name for _, name in first}, {"OIDC_SIGNING_KEY", "AUTH_INVITE_ALLOWLIST"})
        later = self.run_secrets(["OIDC_SIGNING_KEY", "AUTH_INVITE_ALLOWLIST"], "a@example.test")
        self.assertEqual({name for _, name in later}, {"AUTH_INVITE_ALLOWLIST"})
        untouched = self.run_secrets(["OIDC_SIGNING_KEY", "AUTH_INVITE_ALLOWLIST"], "")
        self.assertEqual(untouched, [])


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
