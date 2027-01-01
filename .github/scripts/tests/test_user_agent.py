import argparse
import ast
import contextlib
import http.client
from http.server import BaseHTTPRequestHandler, HTTPServer
import importlib.util
import io
import json
import os
from pathlib import Path
import shutil
import ssl
import subprocess
import sys
import tempfile
import threading
import unittest
from unittest import mock
import urllib.error
import urllib.parse
import urllib.request
import urllib.response

ROOT = Path(__file__).resolve().parents[3]
SCRIPTS = ROOT / "scripts"
if str(SCRIPTS) not in sys.path:
    sys.path.append(str(SCRIPTS))

import deploy_core_api
import footprint
import http_client
import inspect_production
import load_ceiling
import paid_smoke
import prove_mail_issuer
import smoke_cost_report
import smoke_weekly_readout
import test_site_sweep
import wasm_cold_start

ALLOWED_HTTP_FILES = {
    ".github/scripts/http_client.py",
    ".github/scripts/tests/test_user_agent.py",
}
FORBIDDEN_TOP = {"requests", "httpx"}
FORBIDDEN_SUBMODULES = {
    "urllib": {"request"},
    "http": {"client"},
}
FORBIDDEN_IMPORTS = FORBIDDEN_TOP | {
    f"{pkg}.{sub}" for pkg, subs in FORBIDDEN_SUBMODULES.items() for sub in subs
}


def _is_forbidden_module_name(name, *, include_bare_package=False):
    if name in FORBIDDEN_IMPORTS:
        return True
    if any(name.startswith(f"{mod}.") for mod in FORBIDDEN_IMPORTS):
        return True
    # Scripts take public names from http_client. Its module object also holds the raw client.
    return include_bare_package and (name in FORBIDDEN_SUBMODULES or name == "http_client")


def _dotted_name(node):
    parts = []
    while isinstance(node, ast.Attribute):
        parts.append(node.attr)
        node = node.value
    return ".".join(reversed([*parts, node.id])) if isinstance(node, ast.Name) else None


def _string_arg(call):
    if call.args:
        node = call.args[0]
    else:
        node = next((kw.value for kw in call.keywords if kw.arg == "name"), None)
    if node is None:
        return None
    if isinstance(node, ast.Constant) and isinstance(node.value, str):
        return node.value
    return False


def forbidden_http_uses(source):
    """Lines that reach urllib.request, http.client, requests, httpx, or http_client internals."""
    tree = ast.parse(source)
    parents = {}
    for parent in ast.walk(tree):
        for child in ast.iter_child_nodes(parent):
            parents[child] = parent

    found = []
    imported_packages = set()
    dynamic_importers = {"__import__", "import_module"}
    sys_aliases = {"sys"}
    sys_modules_aliases = set()

    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                name = alias.name
                bound = alias.asname or name.split(".", 1)[0]
                if _is_forbidden_module_name(name, include_bare_package=True):
                    found.append(node.lineno)
                elif name.split(".", 1)[0] in FORBIDDEN_SUBMODULES and alias.asname is None:
                    imported_packages.add(name.split(".", 1)[0])
                if name == "sys":
                    sys_aliases.add(bound)
        elif isinstance(node, ast.ImportFrom) and node.level == 0 and node.module:
            module = node.module
            if _is_forbidden_module_name(module):
                found.append(node.lineno)
            elif module in FORBIDDEN_SUBMODULES:
                for alias in node.names:
                    if alias.name == "*" or alias.name in FORBIDDEN_SUBMODULES[module]:
                        found.append(node.lineno)
            elif module in ("importlib", "builtins"):
                for alias in node.names:
                    if alias.name in ("import_module", "__import__"):
                        dynamic_importers.add(alias.asname or alias.name)
            elif module == "sys":
                for alias in node.names:
                    if alias.name == "modules":
                        sys_modules_aliases.add(alias.asname or alias.name)
            elif module == "http_client":
                for alias in node.names:
                    if alias.name == "*" or alias.name.startswith("_"):
                        found.append(node.lineno)

    for node in ast.walk(tree):
        if isinstance(node, ast.Attribute):
            base = node.value
            base_name = base.id if isinstance(base, ast.Name) else base.attr if isinstance(base, ast.Attribute) else None
            if base_name in FORBIDDEN_SUBMODULES and node.attr in FORBIDDEN_SUBMODULES[base_name]:
                found.append(node.lineno)
            elif isinstance(base, ast.Name) and base.id == "http_client" and node.attr.startswith("_"):
                found.append(node.lineno)
        elif isinstance(node, ast.Name) and isinstance(node.ctx, ast.Load) and node.id in imported_packages:
            parent = parents.get(node)
            if not (isinstance(parent, ast.Attribute) and parent.value is node and parent.attr not in FORBIDDEN_SUBMODULES[node.id]):
                found.append(node.lineno)
        elif isinstance(node, ast.Call):
            fn = node.func
            is_dynamic = (
                (isinstance(fn, ast.Name) and fn.id in dynamic_importers)
                or (isinstance(fn, ast.Attribute) and fn.attr in ("__import__", "import_module"))
            )
            if is_dynamic:
                target = _string_arg(node)
                if target is False or (isinstance(target, str) and _is_forbidden_module_name(target, include_bare_package=True)):
                    found.append(node.lineno)
            else:
                dotted = _dotted_name(fn)
                if dotted and (
                    dotted in {f"{alias}.modules.get" for alias in sys_aliases}
                    or dotted in {f"{alias}.get" for alias in sys_modules_aliases}
                ):
                    target = _string_arg(node)
                    if target is False or (isinstance(target, str) and _is_forbidden_module_name(target, include_bare_package=True)):
                        found.append(node.lineno)
        elif isinstance(node, ast.Subscript):
            dotted = _dotted_name(node.value)
            if dotted and (
                dotted in {f"{alias}.modules" for alias in sys_aliases}
                or dotted in sys_modules_aliases
            ):
                slc = node.slice
                if not (isinstance(slc, ast.Constant) and isinstance(slc.value, str)):
                    found.append(node.lineno)
                elif _is_forbidden_module_name(slc.value, include_bare_package=True):
                    found.append(node.lineno)

    return sorted(set(found))


SKIP_DIRS = {".git", "node_modules", "target", ".wrangler", ".svelte-kit", "__pycache__", ".venv", "dist"}


def tracked_python_files():
    result = subprocess.run(["git", "ls-files", "-z", "--", "*.py"], cwd=ROOT, capture_output=True)
    if result.returncode == 0:
        return sorted(path for path in result.stdout.decode().split("\0") if path)
    found = []
    for root, dirs, files in os.walk(ROOT):
        dirs[:] = sorted(d for d in dirs if d not in SKIP_DIRS)
        for name in files:
            if name.endswith(".py"):
                found.append((Path(root) / name).relative_to(ROOT).as_posix())
    return sorted(found)


def load_script_module(module_name, relative_path):
    spec = importlib.util.spec_from_file_location(module_name, ROOT / relative_path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


class RecordingHTTPSHandler(urllib.request.HTTPSHandler):
    def __init__(self, recorded, responder, *, context=None):
        super().__init__(context=context)
        self.recorded = recorded
        self.responder = responder

    def https_open(self, req):
        headers = {k.lower(): v for k, v in req.header_items()}
        entry = {
            "method": req.get_method(),
            "url": req.full_url,
            "data": req.data,
            "headers": headers,
            "user_agent": headers.get("user-agent"),
            "timeout": req.timeout,
            "context": self._context,
        }
        self.recorded.append(entry)
        ua = entry["user_agent"]
        response_headers = http.client.HTTPMessage()
        if not http_client.is_valid_user_agent(ua):
            response_headers["Content-Type"] = "text/plain"
            response = urllib.response.addinfourl(io.BytesIO(b"error code: 1010"), response_headers, req.full_url, code=403)
            response.msg = "Forbidden"
            return response
        code, body, extra_headers = self.responder(entry)
        for k, v in extra_headers.items():
            response_headers[k] = v
        if isinstance(body, (dict, list)):
            raw = json.dumps(body).encode()
            if "Content-Type" not in response_headers:
                response_headers["Content-Type"] = "application/json"
        elif isinstance(body, str):
            raw = body.encode()
        else:
            raw = body
        response = urllib.response.addinfourl(io.BytesIO(raw), response_headers, req.full_url, code=code)
        response.msg = "OK" if code < 400 else "Error"
        return response


@contextlib.contextmanager
def recording_https(responder):
    recorded = []

    def fake_opener_for(*, context, follow_redirects):
        handlers = [RecordingHTTPSHandler(recorded, responder, context=context)]
        if not follow_redirects:
            handlers.append(http_client._NoRedirect())
        opener = urllib.request.build_opener(*handlers)
        opener.addheaders = []
        return opener

    with mock.patch.object(http_client, "_opener_for", side_effect=fake_opener_for):
        yield recorded


@contextlib.contextmanager
def strict_loopback_server():
    recorded = []

    class StrictEdgeHandler(BaseHTTPRequestHandler):
        def handle_request(self, body=b""):
            headers = {k.lower(): v for k, v in self.headers.items()}
            ua = headers.get("user-agent")
            recorded.append({
                "method": self.command,
                "path": self.path,
                "headers": headers,
                "user_agent": ua,
                "body": body,
            })
            if not http_client.is_valid_user_agent(ua):
                payload = b"error code: 1010"
                self.send_response(403)
                self.send_header("Content-Length", str(len(payload)))
                self.end_headers()
                self.wfile.write(payload)
                return
            origin = f"http://127.0.0.1:{self.server.server_port}"
            if self.path == "/redirect":
                payload = b"moved"
                self.send_response(302)
                self.send_header("Location", f"{origin}/final")
                self.send_header("X-Request-ID", "c" * 32)
                self.send_header("Content-Length", str(len(payload)))
                self.end_headers()
                self.wfile.write(payload)
                return
            if self.path == "/missing":
                rid = "a" * 32
                payload = f"Not found. Request ID {rid}".encode()
                self.send_response(404)
                self.send_header("X-Request-ID", rid)
                self.send_header("Content-Length", str(len(payload)))
                self.end_headers()
                self.wfile.write(payload)
                return
            if self.path == "/echo":
                payload = json.dumps({"method": self.command, "body": body.decode(), "headers": headers}).encode()
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("X-Request-ID", "d" * 32)
                self.send_header("Content-Length", str(len(payload)))
                self.end_headers()
                self.wfile.write(payload)
                return
            if self.path == "/text-400":
                payload = b"bad input"
                self.send_response(400)
                self.send_header("Content-Type", "text/plain")
                self.send_header("Content-Length", str(len(payload)))
                self.end_headers()
                self.wfile.write(payload)
                return
            response_body = {
                "/.well-known/openid-configuration": {"issuer": origin, "backchannel_logout_session_supported": True},
                "/health": {"ok": True, "sha": "a" * 40},
                "/final": {"ok": True, "redirected": True},
                "/d1/query": {"success": True, "result": [{"success": True, "results": [{"ok": 1}]}]},
            }.get(self.path, {"ok": True})
            payload = json.dumps(response_body).encode()
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("X-Request-ID", "b" * 32)
            self.send_header("Content-Length", str(len(payload)))
            self.end_headers()
            self.wfile.write(payload)

        def do_GET(self):
            self.handle_request()

        def do_POST(self):
            length = int(self.headers.get("Content-Length", "0"))
            self.handle_request(self.rfile.read(length) if length else b"")

        def do_PUT(self):
            length = int(self.headers.get("Content-Length", "0"))
            self.handle_request(self.rfile.read(length) if length else b"")

        def log_message(self, *args):
            pass

    server = HTTPServer(("127.0.0.1", 0), StrictEdgeHandler)
    origin = f"http://127.0.0.1:{server.server_port}"
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        yield origin, recorded
    finally:
        server.shutdown()
        server.server_close()


class StaticHttpGuardTests(unittest.TestCase):
    def test_scripts_import_names_from_the_client_and_never_the_module(self):
        for binding in (
            "import http_client",
            "import http_client as hc",
            "import importlib\nhc = importlib.import_module('http_client')",
            "import sys\nhc = sys.modules['http_client']",
        ):
            with self.subTest(binding=binding):
                name = "http_client" if binding == "import http_client" else "hc"
                source = f"{binding}\nclient = {name}\nclient._urllib_request.urlopen(url)"
                self.assertEqual(forbidden_http_uses(source), [len(binding.splitlines())])
        self.assertEqual(forbidden_http_uses("from http_client import HTTPException, open_url\nopen_url(url)"), [])

    def test_parsing_needs_an_import_that_loads_the_parser(self):
        # A bare "import urllib" does not load urllib.parse, so the call after it can crash.
        self.assertEqual(forbidden_http_uses("import urllib\nurllib.parse.quote(value)"), [1])
        self.assertEqual(forbidden_http_uses("import urllib.parse\nurllib.parse.quote(value)"), [])

    def test_no_other_tracked_python_file_reaches_raw_http_clients(self):
        files = tracked_python_files()
        self.assertIn(".github/scripts/http_client.py", files)
        for rel in files:
            if rel in ALLOWED_HTTP_FILES:
                continue
            with self.subTest(rel):
                self.assertEqual(
                    forbidden_http_uses((ROOT / rel).read_text()),
                    [],
                    f"{rel} reaches urllib.request, http.client, requests, httpx, or http_client internals. "
                    "Send HTTP requests with `from http_client import open_url`, so every client sets an explicit "
                    "non-default User-Agent. To parse URLs, use `import urllib.parse`, not `import urllib`.",
                )

    def test_guard_catches_all_six_review_misses_and_each_gets_403_offline(self):
        smoke_cost_mutated = (
            "import urllib.error\n"
            + (ROOT / ".github/scripts/smoke_cost_report.py").read_text()
            + "\ndef _bad_probe(url):\n    return urllib.request.urlopen(url, timeout=5)\n"
        )
        self.assertNotEqual(forbidden_http_uses(smoke_cost_mutated), [])
        misses = {
            "1. bare urllib.request.urlopen via import urllib.error": (
                "import urllib.error\n"
                "def call(url):\n"
                "    return urllib.request.urlopen(url, timeout=5)\n"
            ),
            "2. star import from urllib.request": (
                "from urllib.request import *\n"
                "def call(url):\n"
                "    return urlopen(url, timeout=5)\n"
            ),
            "3. opener built below function": (
                "from urllib.request import build_opener\n"
                "def call(url):\n"
                "    return OPENER.open(url, timeout=5)\n"
                "OPENER = build_opener()\n"
            ),
            "4. opener kept on an attribute": (
                "from urllib.request import build_opener\n"
                "class Client:\n"
                "    def __init__(self):\n"
                "        self.opener = build_opener()\n"
                "    def call(self, url):\n"
                "        return self.opener.open(url, timeout=5)\n"
                "def call(url):\n"
                "    return Client().call(url)\n"
            ),
            "5. opener passed as an argument": (
                "from urllib.request import build_opener\n"
                "def send(opener, url):\n"
                "    return opener.open(url, timeout=5)\n"
                "def call(url):\n"
                "    return send(build_opener(), url)\n"
            ),
            "6. configured opener sending Request with blank User-Agent": (
                "from urllib.request import Request, build_opener\n"
                "OPENER = build_opener()\n"
                "OPENER.addheaders = [('User-Agent', 'App/1.0')]\n"
                "def call(url):\n"
                "    return OPENER.open(Request(url, headers={'User-Agent': ''}), timeout=5)\n"
            ),
        }
        with strict_loopback_server() as (origin, recorded):
            for label, source in misses.items():
                with self.subTest(case=label):
                    self.assertNotEqual(forbidden_http_uses(source), [], label)
                    namespace = {}
                    exec(compile(source, "<miss>", "exec"), namespace)
                    with self.assertRaises(urllib.error.HTTPError) as ctx:
                        namespace["call"](f"{origin}/health")
                    ctx.exception.close()
                    self.assertEqual(ctx.exception.code, 403, label)
                    self.assertFalse(http_client.is_valid_user_agent(recorded[-1]["user_agent"]), label)

    def test_guard_catches_confirmed_cases_and_alternate_import_forms(self):
        confirmed_403 = {
            "blank unpacked over good": (
                "from urllib.request import Request, urlopen\n"
                "GOOD = {'User-Agent': 'App/1.0'}\n"
                "BAD = {'User-Agent': ''}\n"
                "def call(url):\n"
                "    return urlopen(Request(url, headers={**GOOD, **BAD}), timeout=5)\n"
            ),
            "setdefault over blank": (
                "from urllib.request import Request, urlopen\n"
                "def call(url):\n"
                "    h = {'user-agent': ''}\n"
                "    h.setdefault('user-agent', 'App/1.0')\n"
                "    return urlopen(Request(url, headers=h), timeout=5)\n"
            ),
            "header removal through alias": (
                "from urllib.request import Request, urlopen\n"
                "def call(url):\n"
                "    req = Request(url, headers={'user-agent': 'App/1.0'})\n"
                "    alias = req\n"
                "    alias.remove_header('User-agent')\n"
                "    return urlopen(req, timeout=5)\n"
            ),
            "header blanking through dict alias": (
                "from urllib.request import Request, urlopen\n"
                "def call(url):\n"
                "    h = {'User-Agent': 'App/1.0'}\n"
                "    alias = h\n"
                "    alias['User-Agent'] = ''\n"
                "    return urlopen(Request(url, headers=h), timeout=5)\n"
            ),
            "loop body that never runs": (
                "from urllib.request import Request, urlopen\n"
                "def call(url):\n"
                "    req = Request(url)\n"
                "    for _ in ():\n"
                "        req.add_header('User-Agent', 'App/1.0')\n"
                "    return urlopen(req, timeout=5)\n"
            ),
            "try body whose except restores header": (
                "from urllib.request import Request, urlopen\n"
                "def call(url):\n"
                "    req = Request(url)\n"
                "    try:\n"
                "        pass\n"
                "    except OSError:\n"
                "        req.add_header('User-Agent', 'App/1.0')\n"
                "    return urlopen(req, timeout=5)\n"
            ),
            "two addheaders entries where first wins": (
                "from urllib.request import build_opener\n"
                "OPENER = build_opener()\n"
                "OPENER.addheaders = [('User-Agent', 'Python-urllib/3.11'), ('User-Agent', 'App/1.0')]\n"
                "def call(url):\n"
                "    return OPENER.open(url, timeout=5)\n"
            ),
        }
        with strict_loopback_server() as (origin, recorded):
            for label, source in confirmed_403.items():
                with self.subTest(confirmed=label):
                    self.assertNotEqual(forbidden_http_uses(source), [], label)
                    namespace = {}
                    exec(compile(source, "<confirmed>", "exec"), namespace)
                    with self.assertRaises(urllib.error.HTTPError) as ctx:
                        namespace["call"](f"{origin}/health")
                    ctx.exception.close()
                    self.assertEqual(ctx.exception.code, 403, label)
                    self.assertFalse(http_client.is_valid_user_agent(recorded[-1]["user_agent"]), label)

        bypass = {
            "bare import urllib": "import urllib\ndef f(u): return urllib.request.urlopen(u)\n",
            "from urllib import request": "from urllib import request as r\ndef f(u): return r.urlopen(u)\n",
            "from urllib import star": "from urllib import *\ndef f(u): return request.urlopen(u)\n",
            "escaped urllib package alias": "import urllib.error\ndef f(u):\n    pkg = urllib\n    return pkg.request.urlopen(u)\n",
            "getattr on urllib": "import urllib.parse\ndef f(u): return getattr(urllib, 'request').urlopen(u)\n",
            "import http.client": "import http.client\ndef f(): return http.client.HTTPSConnection('example.test')\n",
            "from http.client import": "from http.client import HTTPSConnection\n",
            "from http import client": "from http import client\n",
            "from http import star": "from http import *\n",
            "bare import http": "import http\n",
            "http.client via http.server import": "import http.server\ndef f(): return http.client.HTTPSConnection('example.test')\n",
            "import requests": "import requests\ndef f(u): return requests.get(u)\n",
            "from requests.api import get": "from requests.api import get\n",
            "import httpx": "import httpx\ndef f(u): return httpx.get(u)\n",
            "from httpx import Client": "from httpx import Client\n",
            "importlib.import_module": "import importlib\ndef f(u): return importlib.import_module('urllib.request').urlopen(u)\n",
            "aliased import_module": "from importlib import import_module as im\ndef f(u): return im('httpx').get(u)\n",
            "builtin __import__": "def f(u): return __import__('requests').get(u)\n",
            "aliased builtins __import__": "from builtins import __import__ as imp\ndef f(u): return imp('urllib.request')\n",
            "dynamic __import__": "def f(m): return __import__(m)\n",
            "sys.modules subscript": "import sys\ndef f(u): return sys.modules['urllib.request'].urlopen(u)\n",
            "sys.modules.get": "import sys\ndef f(u): return sys.modules.get('http.client')\n",
            "http_client private import": "from http_client import _urllib_request\n",
            "http_client private attr": "import http_client\ndef f(u): return http_client._urllib_request.urlopen(u)\n",
        }
        for label, source in bypass.items():
            with self.subTest(case=label):
                self.assertNotEqual(forbidden_http_uses(source), [], label)

    def test_guard_catches_historical_regression_patterns(self):
        historical = {
            "b484472~1 smoke-web.py": (
                "from urllib.error import HTTPError, URLError\n"
                "from urllib.request import Request, urlopen\n"
                "def check_page(url):\n"
                "    return urlopen(Request(url, headers={'Accept': 'text/html'}), timeout=5)\n"
            ),
            "f36c61e~1 prove_mail_issuer.py": (
                "import urllib.request\n"
                "def wait_for_issuer(issuer):\n"
                "    return urllib.request.urlopen(issuer + '/.well-known/openid-configuration', timeout=5)\n"
            ),
            "d73f07c~1 paid_smoke.py": (
                "from urllib.request import HTTPRedirectHandler, Request, build_opener\n"
                "OPENER = build_opener()\n"
                "def http(url, headers=None):\n"
                "    return OPENER.open(Request(url, headers=headers or {}), timeout=30)\n"
            ),
            "c7b0452~1 footprint.py": (
                "import urllib.request\n"
                "def discovery_ready(origin):\n"
                "    return urllib.request.urlopen(f'{origin}/.well-known/openid-configuration', timeout=15)\n"
            ),
            "6e93b5d stripe-test-catalog.py": (
                "from http.client import HTTPSConnection\n"
                "def stripe(path):\n"
                "    return HTTPSConnection('api.stripe.com', timeout=20)\n"
            ),
        }
        for label, source in historical.items():
            with self.subTest(case=label):
                self.assertNotEqual(forbidden_http_uses(source), [], label)

    def test_guard_stays_quiet_on_valid_clients(self):
        valid = {
            "shared open_url caller": (
                "from http_client import open_url\n"
                "def fetch(url):\n"
                "    return open_url(url, user_agent='App/1.0', timeout=10)\n"
            ),
            "smoke_request caller": (
                "from deploy_core_api import smoke_request\n"
                "def ready(origin):\n"
                "    return smoke_request(f'{origin}/health')\n"
            ),
            "urllib parse and error only": (
                "import urllib.error\n"
                "import urllib.parse\n"
                "def encode(x):\n"
                "    try:\n"
                "        return urllib.parse.quote(x)\n"
                "    except urllib.error.HTTPError:\n"
                "        return ''\n"
            ),
            "local http.server and custom http helper": (
                "from http.server import BaseHTTPRequestHandler, HTTPServer\n"
                "requests = 100\n"
                "def http(url):\n"
                "    return url, requests\n"
            ),
            "curl subprocess client": (
                "import subprocess\n"
                "from urllib.parse import urlencode\n"
                "def fetch(url):\n"
                "    return subprocess.run(['curl', '--silent', url], check=True)\n"
            ),
        }
        for label, source in valid.items():
            with self.subTest(case=label):
                self.assertEqual(forbidden_http_uses(source), [], label)


class SharedHttpClientContractTests(unittest.TestCase):
    def test_strict_edge_rejects_raw_python_default_user_agent(self):
        with strict_loopback_server() as (origin, recorded):
            with self.assertRaises(urllib.error.HTTPError) as ctx:
                urllib.request.urlopen(f"{origin}/.well-known/openid-configuration", timeout=5)
            ctx.exception.close()
            self.assertEqual(ctx.exception.code, 403)
            self.assertTrue(recorded[-1]["user_agent"].startswith("Python-urllib/"))

    def test_open_url_rejects_blank_default_and_overridden_identities_before_sending(self):
        with strict_loopback_server() as (origin, recorded):
            url = f"{origin}/health"
            for bad_ua in ("", "   ", None, 123, "Python-urllib/3.12", "python-urllib", "App/1.0\r\nX-Test: 1"):
                with self.subTest(user_agent=bad_ua):
                    with self.assertRaises(ValueError):
                        http_client.open_url(url, user_agent=bad_ua)

            good = {"User-Agent": "App/1.0"}
            bad = {"User-Agent": ""}
            setdefault_blank = {"user-agent": ""}
            setdefault_blank.setdefault("user-agent", "App/1.0")
            aliased_blank = {"User-Agent": "App/1.0"}
            alias = aliased_blank
            alias["User-Agent"] = ""
            loop_ua = ""
            for _ in ():
                loop_ua = "App/1.0"
            try_headers = {"User-Agent": ""}
            try:
                pass
            except OSError:
                try_headers["User-Agent"] = "App/1.0"

            bad_header_cases = {
                "blank override": {"User-Agent": ""},
                "whitespace override": {"user-agent": "  \t "},
                "default override": {"USER-AGENT": "Python-urllib/3.12"},
                "mixed-case second blank": {"User-Agent": "App/1.0", "user-agent": ""},
                "mixed-case first blank": {"user-agent": "", "User-Agent": "App/1.0"},
                "unpacked blank over good": {**good, **bad},
                "setdefault over blank": setdefault_blank,
                "blanked via alias": aliased_blank,
                "try without except": try_headers,
            }
            for label, headers in bad_header_cases.items():
                with self.subTest(headers=label):
                    with self.assertRaises(ValueError):
                        http_client.open_url(url, user_agent="Fallback/1.0", headers=headers)

            with self.assertRaises(ValueError):
                http_client.open_url(url, user_agent=loop_ua)
            with self.assertRaises(TypeError):
                http_client.open_url(urllib.request.Request(url), user_agent="App/1.0")
            self.assertEqual(recorded, [])

            removed = {"User-Agent": "App/1.0"}
            removed_alias = removed
            del removed_alias["User-Agent"]
            with http_client.open_url(url, user_agent="Fallback/1.0", headers=removed) as response:
                self.assertEqual(response.status, 200)
            self.assertEqual(recorded[-1]["user_agent"], "Fallback/1.0")

    def test_open_url_preserves_custom_ua_redirects_timeout_and_tls_context(self):
        with strict_loopback_server() as (origin, recorded):
            with http_client.open_url(f"{origin}/health", user_agent="Base/1.0", headers={"User-Agent": "Custom/2.0"}) as r:
                self.assertEqual(r.status, 200)
            self.assertEqual(recorded[-1]["user_agent"], "Custom/2.0")

            recorded.clear()
            with http_client.open_url(f"{origin}/redirect", user_agent="RedirectClient/1.0", follow_redirects=True) as r:
                self.assertEqual(r.status, 200)
                self.assertEqual(json.load(r), {"ok": True, "redirected": True})
            self.assertEqual([(item["path"], item["user_agent"]) for item in recorded], [
                ("/redirect", "RedirectClient/1.0"),
                ("/final", "RedirectClient/1.0"),
            ])

            recorded.clear()
            with self.assertRaises(urllib.error.HTTPError) as ctx:
                http_client.open_url(f"{origin}/redirect", user_agent="NoRedirectClient/1.0", follow_redirects=False)
            with ctx.exception:
                self.assertEqual(ctx.exception.code, 302)
                self.assertEqual(ctx.exception.headers["Location"], f"{origin}/final")
            self.assertEqual([(item["path"], item["user_agent"]) for item in recorded], [("/redirect", "NoRedirectClient/1.0")])

        custom_context = ssl.create_default_context()
        with recording_https(lambda entry: (200, {"ok": True}, {})) as recorded:
            with http_client.open_url(
                "https://example.test/check",
                user_agent="TlsClient/1.0",
                timeout=17,
                context=custom_context,
            ) as response:
                self.assertEqual(response.status, 200)
        self.assertEqual(len(recorded), 1)
        self.assertIs(recorded[0]["context"], custom_context)
        self.assertEqual(recorded[0]["timeout"], 17)
        self.assertEqual(recorded[0]["user_agent"], "TlsClient/1.0")
        self.assertIs(
            http_client._opener_for(context=None, follow_redirects=True),
            http_client._opener_for(context=None, follow_redirects=True),
        )
        self.assertIs(
            http_client._opener_for(context=None, follow_redirects=False),
            http_client._opener_for(context=None, follow_redirects=False),
        )
        self.assertIsNot(
            http_client._opener_for(context=None, follow_redirects=True),
            http_client._opener_for(context=None, follow_redirects=False),
        )


class MovedScriptsOfflineParityTests(unittest.TestCase):
    ENV = {"CLOUDFLARE_ACCOUNT_ID": "a" * 32, "CLOUDFLARE_API_TOKEN": "synthetic-token"}

    def _hosted_responder(self):
        state = {"db_exists": False}

        def respond(entry):
            url = entry["url"]
            method = entry["method"]
            if url.endswith("/workers/subdomain"):
                return 200, {"success": True, "result": {"subdomain": "acct"}}, {}
            if url.endswith("/settings"):
                return 404, {"success": False, "result": None}, {}
            if method == "POST" and url.endswith("/d1/database"):
                state["db_exists"] = True
                return 201, {"success": True, "result": {"uuid": "11111111-2222-4333-8444-555555555555"}}, {}
            if method == "DELETE" and "/workers/scripts/" in url:
                return 200, {"success": True, "result": None}, {}
            if method == "DELETE" and "/d1/database/" in url:
                state["db_exists"] = False
                return 200, {"success": True, "result": None}, {}
            if method == "GET" and "/d1/database/" in url:
                code = 200 if state["db_exists"] else 404
                return code, {"success": code == 200, "result": None}, {}
            if url.endswith("/graphql"):
                return 200, {
                    "data": {"viewer": {"accounts": [{"workersInvocationsAdaptive": [{
                        "sum": {"requests": 1, "subrequests": 0, "errors": 0},
                        "quantiles": {"cpuTimeP50": 500, "cpuTimeP99": 900},
                    }]}]}}
                }, {}
            if url.endswith("/.well-known/openid-configuration"):
                origin = url.removesuffix("/.well-known/openid-configuration")
                return 200, {"issuer": origin, "backchannel_logout_session_supported": True}, {}
            raise AssertionError(f"Unexpected offline HTTPS request: {method} {url}")

        return respond

    def test_footprint_hosted_offline_transport_parity(self):
        with recording_https(self._hosted_responder()) as recorded, tempfile.TemporaryDirectory() as tmp:
            args = argparse.Namespace(
                worker_dir=str(deploy_core_api.API), key="verifyfp", label="test",
                members=1, app_requests=1, refreshes=0, pace_ms=0, out=str(Path(tmp) / "fp.json"),
            )
            with (
                mock.patch.dict(os.environ, self.ENV),
                mock.patch.object(footprint, "wrangler"),
                mock.patch.object(footprint, "signing_key", return_value="k"),
                mock.patch.object(footprint.subprocess, "check_output", return_value="a" * 40),
                mock.patch.object(footprint, "journeys", return_value=({}, 0.1)),
                mock.patch.object(footprint, "insights", return_value=[]),
                mock.patch.object(footprint, "note"),
                mock.patch.object(footprint.time, "sleep"),
            ):
                footprint.hosted(args)
        discovery_url = "https://ts-riaklo-verifyfp-api.acct.workers.dev/.well-known/openid-configuration"
        self.assertEqual(
            [(r["method"], r["url"], r["user_agent"], r["timeout"]) for r in recorded if r["url"] == discovery_url],
            [("GET", discovery_url, "Core-API-Release/1.0", 10)],
        )
        cf_requests = [r for r in recorded if r["url"].startswith(test_site_sweep.CF)]
        self.assertTrue(cf_requests)
        for req in cf_requests:
            self.assertEqual(req["user_agent"], "Riaklo-Test-Site-Sweep/1.0")
            self.assertEqual(req["headers"]["authorization"], "Bearer synthetic-token")
            self.assertEqual(req["timeout"], 60)

    def test_load_ceiling_hosted_site_offline_transport_parity(self):
        with recording_https(self._hosted_responder()) as recorded, tempfile.TemporaryDirectory() as tmp:
            args = argparse.Namespace(
                worker_dir=str(deploy_core_api.API), key="verifylc", label="test",
                pool=1, concurrency=1, duration=10, think_ms=100, no_billing=True, out=str(Path(tmp) / "lc.json"),
            )
            with (
                mock.patch.dict(os.environ, self.ENV),
                mock.patch.object(load_ceiling, "wrangler"),
                mock.patch.object(load_ceiling, "signing_key", return_value="k"),
                mock.patch.object(load_ceiling.subprocess, "check_output", return_value="a" * 40),
                mock.patch.object(load_ceiling, "note"),
                mock.patch.object(load_ceiling.time, "sleep"),
            ):
                with load_ceiling.hosted_site(args) as site:
                    self.assertEqual(site["origin"], "https://ts-riaklo-verifylc-api.acct.workers.dev")
        discovery_url = "https://ts-riaklo-verifylc-api.acct.workers.dev/.well-known/openid-configuration"
        self.assertEqual(
            [(r["method"], r["url"], r["user_agent"], r["timeout"]) for r in recorded if r["url"] == discovery_url],
            [("GET", discovery_url, "Core-API-Release/1.0", 10)],
        )
        self.assertTrue(all(http_client.is_valid_user_agent(r["user_agent"]) for r in recorded))

    def test_deploy_core_api_prove_mail_issuer_and_smoke_cost_report_parity(self):
        self.assertIs(smoke_cost_report.smoke_request, deploy_core_api.smoke_request)
        with strict_loopback_server() as (origin, recorded):
            with contextlib.redirect_stdout(io.StringIO()), mock.patch.object(deploy_core_api.time, "sleep"):
                deploy_core_api.smoke(origin, "a" * 40, attempts=1)
            prove_mail_issuer.wait_for_issuer(origin, mail_enabled=True)
            self.assertTrue(footprint.discovery_ready(origin))
            self.assertTrue(load_ceiling.discovery_ready(origin))
        self.assertEqual(
            [(r["method"], r["path"], r["user_agent"]) for r in recorded],
            [
                ("GET", "/health", "Core-API-Release/1.0"),
                ("GET", "/missing", "Core-API-Release/1.0"),
                ("GET", "/.well-known/openid-configuration", "Mail-Issuer-Staging-Proof/1.0"),
                ("GET", "/.well-known/openid-configuration", "Core-API-Release/1.0"),
                ("GET", "/.well-known/openid-configuration", "Core-API-Release/1.0"),
            ],
        )

    def test_smoke_weekly_readout_test_site_sweep_inspect_and_wasm_cold_start_parity(self):
        with strict_loopback_server() as (origin, recorded):
            status, body = smoke_weekly_readout.request(f"{origin}/echo", method="POST", token="tok", body={"metric": "x"})
            self.assertEqual(status, 200)
            echoed = json.loads(body)
            self.assertEqual(echoed["method"], "POST")
            self.assertEqual(json.loads(echoed["body"]), {"metric": "x"})
            self.assertEqual(echoed["headers"]["authorization"], "Bearer tok")
            self.assertEqual(echoed["headers"]["content-type"], "application/json")
            self.assertEqual(echoed["headers"]["user-agent"], "Core-API-Release/1.0")
            self.assertEqual(smoke_weekly_readout.request(f"{origin}/text-400"), (400, "bad input"))

            status, parsed = test_site_sweep.http("PUT", f"{origin}/echo", "cf-tok", b'{"seen":"now"}', "text/plain")
            self.assertEqual(status, 200)
            self.assertEqual(parsed["method"], "PUT")
            self.assertEqual(parsed["body"], '{"seen":"now"}')
            self.assertEqual(parsed["headers"]["authorization"], "Bearer cf-tok")
            self.assertEqual(parsed["headers"]["content-type"], "text/plain")
            self.assertEqual(parsed["headers"]["user-agent"], "Riaklo-Test-Site-Sweep/1.0")
            self.assertEqual(test_site_sweep.http("GET", f"{origin}/text-400", "cf-tok"), (400, {"raw": "bad input"}))

            with mock.patch.object(inspect_production, "CF", origin):
                status, result, errors, info = inspect_production.get("prod-tok", "health")
            self.assertEqual((status, result, errors, info), (200, None, None, None))
            self.assertEqual(recorded[-1]["headers"]["authorization"], "Bearer prod-tok")
            self.assertEqual(recorded[-1]["user_agent"], "Riaklo-Test-Site-Sweep/1.0")

            status, text, _ = wasm_cold_start.http_get(f"{origin}/echo", timeout=12)
            self.assertEqual(status, 200)
            echoed = json.loads(text)
            self.assertEqual(echoed["headers"]["user-agent"], "Core-WasmSize/1.0")
            self.assertEqual(echoed["headers"]["cache-control"], "no-cache")
            self.assertEqual(wasm_cold_start.http_get(f"{origin}/text-400")[0], 400)
            with mock.patch.object(wasm_cold_start, "open_url", side_effect=http_client.HTTPException("bad line")):
                self.assertEqual(wasm_cold_start.http_get(f"{origin}/health")[:2], (None, ""))

        tls_ctx = ssl.create_default_context()
        with recording_https(lambda entry: (200, {"ok": True}, {})) as recorded:
            status, _, _ = wasm_cold_start.http_get("https://ts-riaklo-wasmsize.acct.workers.dev/health", context=tls_ctx, timeout=9)
        self.assertEqual(status, 200)
        self.assertIs(recorded[0]["context"], tls_ctx)
        self.assertEqual(recorded[0]["timeout"], 9)
        self.assertEqual(recorded[0]["headers"]["cache-control"], "no-cache")
        self.assertEqual(recorded[0]["user_agent"], "Core-WasmSize/1.0")

    def test_paid_smoke_http_parity_and_no_redirect(self):
        with strict_loopback_server() as (origin, recorded):
            raw, rid = paid_smoke.http(
                "echo",
                f"{origin}/echo",
                method="POST",
                token="secret-tok",
                body=b"k=v",
                headers={"Content-Type": "application/x-www-form-urlencoded", "Stripe-Version": paid_smoke.STRIPE_VERSION},
            )
            self.assertEqual(rid, "d" * 32)
            echoed = json.loads(raw)
            self.assertEqual(echoed["method"], "POST")
            self.assertEqual(echoed["body"], "k=v")
            self.assertEqual(echoed["headers"]["authorization"], "Bearer secret-tok")
            self.assertEqual(echoed["headers"]["stripe-version"], paid_smoke.STRIPE_VERSION)
            self.assertEqual(echoed["headers"]["content-type"], "application/x-www-form-urlencoded")
            self.assertEqual(echoed["headers"]["user-agent"], "SuitePaidSmoke/1.0")

            raw, rid = paid_smoke.http("redirect", f"{origin}/redirect", expected=(302,))
            self.assertEqual((raw, rid), (b"moved", "c" * 32))
            self.assertEqual(recorded[-1]["path"], "/redirect")

            raw, _ = paid_smoke.http("custom ua", f"{origin}/echo", headers={"User-Agent": "CustomPaid/2.0"})
            self.assertEqual(json.loads(raw)["headers"]["user-agent"], "CustomPaid/2.0")

            with self.assertRaises(ValueError):
                paid_smoke.http("blank", f"{origin}/health", headers={"User-Agent": ""})
            with self.assertRaises(ValueError):
                paid_smoke.http("default", f"{origin}/health", headers={"user-agent": "Python-urllib/3.12"})
            with self.assertRaisesRegex(RuntimeError, "HTTP 404"):
                paid_smoke.http("missing", f"{origin}/missing")
            with mock.patch.object(paid_smoke, "open_url", side_effect=urllib.error.URLError("offline")):
                with self.assertRaisesRegex(RuntimeError, "transport failure, request ID unavailable"):
                    paid_smoke.http("down", f"{origin}/health")

    def test_reapply_erasures_and_stripe_test_catalog_parity(self):
        recovery = load_script_module("reapply_erasures_parity", "scripts/reapply-erasures.py")
        with strict_loopback_server() as (origin, recorded):
            with mock.patch.dict(os.environ, self.ENV):
                db = recovery.D1("00000000-0000-4000-8000-000000000000")
                db.url = f"{origin}/d1/query"
                self.assertEqual(db.query("SELECT ?", 7), [{"ok": 1}])
        self.assertEqual(recorded[-1]["method"], "POST")
        self.assertEqual(recorded[-1]["user_agent"], "Riaklo-Erasure-Recovery/1.0")
        self.assertEqual(recorded[-1]["headers"]["authorization"], "Bearer synthetic-token")
        self.assertEqual(recorded[-1]["headers"]["content-type"], "application/json")
        self.assertEqual(json.loads(recorded[-1]["body"]), {"sql": "SELECT ?", "params": [7]})

        catalog = load_script_module("stripe_test_catalog_parity", "scripts/stripe-test-catalog.py")
        responses = iter([
            (200, {"data": [{"id": "price_1"}], "has_more": False}, {}),
            (200, {"id": "price_created"}, {}),
            (302, b"", {"Location": "https://api.stripe.com/v1/other"}),
            (400, {"error": {"message": "bad"}}, {}),
        ])
        with recording_https(lambda entry: next(responses)) as recorded:
            got = catalog.stripe("sk_test_123", "prices?lookup_keys%5B%5D=k")
            self.assertEqual(got, {"data": [{"id": "price_1"}], "has_more": False})
            created = catalog.stripe("sk_test_123", "prices", {"lookup_key": "suite_catalog_v2_drive", "currency": "usd"})
            self.assertEqual(created, {"id": "price_created"})
            with self.assertRaises(SystemExit) as redirect_ctx:
                catalog.stripe("sk_test_123", "prices")
            self.assertEqual(str(redirect_ctx.exception), "Stripe sandbox request failed (HTTP 302).")
            with self.assertRaises(SystemExit) as error_ctx:
                catalog.stripe("sk_test_123", "prices")
            self.assertEqual(str(error_ctx.exception), "Stripe sandbox request failed (HTTP 400).")

        self.assertEqual(len(recorded), 4)
        self.assertEqual(recorded[0]["method"], "GET")
        self.assertEqual(recorded[0]["url"], "https://api.stripe.com/v1/prices?lookup_keys%5B%5D=k")
        self.assertIsNone(recorded[0]["data"])
        self.assertEqual(recorded[0]["headers"]["authorization"], "Bearer sk_test_123")
        self.assertEqual(recorded[0]["headers"]["stripe-version"], catalog.STRIPE_VERSION)
        self.assertEqual(recorded[0]["user_agent"], "Riaklo-Stripe-Test-Catalog/1.0")
        self.assertEqual(recorded[0]["timeout"], 20)
        self.assertNotIn("content-type", recorded[0]["headers"])
        self.assertEqual(recorded[1]["method"], "POST")
        self.assertEqual(recorded[1]["data"], urllib.parse.urlencode({"lookup_key": "suite_catalog_v2_drive", "currency": "usd"}).encode())
        self.assertEqual(recorded[1]["headers"]["content-type"], "application/x-www-form-urlencoded")
        self.assertEqual(recorded[1]["headers"]["idempotency-key"], "suite_catalog_v2_drive")
        self.assertEqual(recorded[1]["user_agent"], "Riaklo-Stripe-Test-Catalog/1.0")


class ScriptStartupPathTests(unittest.TestCase):
    def test_each_script_prefers_repository_client(self):
        shared = ROOT / ".github/scripts"
        probe = (
            "import inspect, runpy, sys\n"
            "script = runpy.run_path(sys.argv[1])\n"
            "print(inspect.getfile(script['open_url']))\n"
        )
        with tempfile.TemporaryDirectory() as tmp:
            (Path(tmp) / "http_client.py").write_text("def open_url(): pass\n")
            for name in ("paid_smoke.py", "reapply-erasures.py", "stripe-test-catalog.py"):
                for path in (tmp, os.pathsep.join((tmp, str(shared)))):
                    with self.subTest(script=name, pythonpath=path):
                        result = subprocess.run(
                            [sys.executable, "-B", "-c", probe, str(SCRIPTS / name)],
                            cwd=tmp, env={"PYTHONPATH": path}, capture_output=True, text=True,
                        )
                        self.assertEqual(result.returncode, 0, result.stderr)
                        self.assertEqual(Path(result.stdout.strip()).resolve(), shared / "http_client.py")

    def test_scripts_start_without_pythonpath_including_sparse_checkout(self):
        clean_env = {k: v for k, v in os.environ.items() if k != "PYTHONPATH"}
        with tempfile.TemporaryDirectory() as tmp:
            sparse = Path(tmp) / ".github/scripts"
            shutil.copytree(ROOT / ".github/scripts", sparse, ignore=shutil.ignore_patterns("__pycache__"))
            for cmd, cwd in (
                ([sys.executable, "-B", str(sparse / "test_site_sweep.py"), "--help"], tmp),
                ([sys.executable, "-B", "inspect_production.py", "--help"], str(sparse)),
                ([sys.executable, "-B", str(ROOT / ".github/scripts/deploy_core_api.py"), "--help"], tmp),
                ([sys.executable, "-B", str(ROOT / ".github/scripts/footprint.py"), "--help"], tmp),
                ([sys.executable, "-B", str(ROOT / ".github/scripts/load_ceiling.py"), "--help"], tmp),
                ([sys.executable, "-B", str(ROOT / ".github/scripts/prove_mail_issuer.py"), "--help"], tmp),
                ([sys.executable, "-B", str(ROOT / ".github/scripts/smoke_cost_report.py"), "--help"], tmp),
                ([sys.executable, "-B", str(ROOT / ".github/scripts/smoke_weekly_readout.py"), "--help"], tmp),
                ([sys.executable, "-B", str(ROOT / ".github/scripts/wasm_cold_start.py"), "--help"], tmp),
                ([sys.executable, "-B", str(ROOT / "scripts/reapply-erasures.py"), "--help"], tmp),
                ([sys.executable, "-B", str(ROOT / "scripts/stripe-test-catalog.py"), "--help"], tmp),
                ([sys.executable, "-B", str(ROOT / "scripts/dunning-journey.py"), "--help"], tmp),
                ([sys.executable, "-B", str(ROOT / "scripts/smoke-billing-catalog.py"), "--help"], tmp),
            ):
                with self.subTest(cmd=Path(cmd[-2]).name):
                    result = subprocess.run(cmd, cwd=cwd, env=clean_env, capture_output=True, text=True)
                    self.assertEqual(result.returncode, 0, result.stderr)


if __name__ == "__main__":
    unittest.main()
