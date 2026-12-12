import tomllib
import unittest
from pathlib import Path

DENY = Path(__file__).resolve().parents[3] / "deny.toml"


class SupplyChainExceptionTest(unittest.TestCase):
    def test_every_exception_says_why(self):
        policy = tomllib.loads(DENY.read_text())
        for section, key in (("advisories", "ignore"), ("bans", "skip"), ("bans", "skip-tree")):
            for entry in policy.get(section, {}).get(key, []):
                with self.subTest(table=f"{section}.{key}", entry=entry):
                    self.assertIsInstance(entry, dict, "write the exception as a table with a reason")
                    self.assertTrue(str(entry.get("reason", "")).strip(), "the exception needs a reason")
