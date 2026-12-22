import ast
from pathlib import Path
import unittest

ROOT = Path(__file__).resolve().parents[3]
# These call only api.cloudflare.com and api.github.com, which accept Python's default User-Agent.
API_CLIENTS = {".github/scripts/test_site_sweep.py", "scripts/reapply-erasures.py"}


def anonymous_requests(source):
    """Lines that send a request from a function that sets no User-Agent."""
    found = []

    def visit(node, scope):
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
            scope = node
        if isinstance(node, ast.Call):
            name = getattr(node.func, "attr", getattr(node.func, "id", ""))
            if name in ("urlopen", "Request") and not any(
                isinstance(part, ast.Constant) and part.value == "User-Agent" for part in ast.walk(scope)
            ):
                found.append(node.lineno)
        for child in ast.iter_child_nodes(node):
            visit(child, scope)

    tree = ast.parse(source)
    visit(tree, tree)
    return found


class UserAgentTests(unittest.TestCase):
    def test_every_request_names_its_client(self):
        for folder in (".github/scripts", "scripts"):
            for path in sorted((ROOT / folder).glob("*.py")):
                name = path.relative_to(ROOT).as_posix()
                if name in API_CLIENTS:
                    continue
                with self.subTest(name):
                    self.assertEqual(anonymous_requests(path.read_text()), [],
                                     f"{name} sends Python's default User-Agent on these lines. Cloudflare answers it "
                                     "with 403 on workers.dev. Use smoke_request from deploy_core_api, or set a "
                                     "User-Agent header.")
