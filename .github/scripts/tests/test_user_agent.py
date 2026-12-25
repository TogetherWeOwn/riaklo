import argparse
import ast
import contextlib
from dataclasses import dataclass, field
import http.client
from http.server import BaseHTTPRequestHandler, HTTPServer
import importlib.util
import io
import json
import os
from pathlib import Path
import sys
import tempfile
import threading
import unittest
from unittest import mock
import urllib.error
import urllib.request
import urllib.response

ROOT = Path(__file__).resolve().parents[3]
SCRIPTS = ROOT / "scripts"
if str(SCRIPTS) not in sys.path:
    sys.path.insert(0, str(SCRIPTS))

import deploy_core_api
import footprint
import load_ceiling
import paid_smoke
import prove_mail_issuer
import smoke_weekly_readout
import test_site_sweep
import wasm_cold_start

URLLIB_CALLS = {"urlopen", "Request", "build_opener", "OpenerDirector", "urlretrieve"}


@dataclass
class Scope:
    consts: dict = field(default_factory=dict)
    ua_dicts: dict = field(default_factory=dict)
    openers: dict = field(default_factory=dict)
    named: set = field(default_factory=set)
    pending: dict = field(default_factory=dict)

    def copy(self, *, keep_pending=True):
        return Scope(
            dict(self.consts), dict(self.ua_dicts), dict(self.openers),
            set(self.named), dict(self.pending) if keep_pending else {},
        )

    def merge_branches(self, a, b, found):
        self.consts = {k: v for k, v in a.consts.items() if b.consts.get(k) == v}
        self.ua_dicts = {k: a.ua_dicts.get(k, False) and b.ua_dicts.get(k, False) for k in set(a.ua_dicts) | set(b.ua_dicts)}
        self.openers = {k: a.openers.get(k, False) and b.openers.get(k, False) for k in set(a.openers) | set(b.openers)}
        self.named = a.named & b.named
        self.pending = {}
        for k in set(a.pending) | set(b.pending):
            if k in a.pending and k in b.pending and a.pending[k] != b.pending[k]:
                found.append(a.pending[k])
                self.pending[k] = b.pending[k]
            else:
                self.pending[k] = a.pending.get(k, b.pending.get(k))


def dotted_name(node):
    parts = []
    while isinstance(node, ast.Attribute):
        parts.append(node.attr)
        node = node.value
    return ".".join(reversed([*parts, node.id])) if isinstance(node, ast.Name) else None


def is_valid_ua_str(value):
    stripped = value.strip()
    return bool(stripped) and not stripped.lower().startswith("python-urllib")


def resolve_str(node, consts):
    if isinstance(node, ast.Constant) and isinstance(node.value, str):
        return node.value
    return consts.get(node.id) if isinstance(node, ast.Name) else None


def is_ua_key(node, consts):
    key = resolve_str(node, consts)
    return key is not None and key.lower() == "user-agent"


def is_valid_ua_value(node, consts):
    if isinstance(node, ast.Constant):
        return isinstance(node.value, str) and is_valid_ua_str(node.value)
    if isinstance(node, ast.Name) and node.id in consts:
        return is_valid_ua_str(consts[node.id])
    return True


def dict_ua_state(node, scope):
    if isinstance(node, ast.Name):
        return True if scope.ua_dicts.get(node.id) else None
    if not isinstance(node, ast.Dict):
        return None
    state = None
    for key, value in zip(node.keys, node.values):
        if key is None:
            nested = dict_ua_state(value, scope)
            if nested is not None:
                state = nested
        elif is_ua_key(key, scope.consts):
            state = is_valid_ua_value(value, scope.consts)
    return state


def addheaders_has_valid_ua(node, consts):
    if not isinstance(node, (ast.List, ast.Tuple)):
        return False
    state = None
    for item in node.elts:
        if isinstance(item, (ast.Tuple, ast.List)) and len(item.elts) == 2 and is_ua_key(item.elts[0], consts):
            state = is_valid_ua_value(item.elts[1], consts)
    return state is True


def collect_imports(tree):
    modules, aliases = set(), {}
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                if alias.name == "urllib.request":
                    modules.add(alias.asname or "urllib.request")
                elif alias.name == "urllib":
                    modules.add(f"{alias.asname or 'urllib'}.request")
        elif isinstance(node, ast.ImportFrom):
            if node.module == "urllib":
                for alias in node.names:
                    if alias.name == "request":
                        modules.add(alias.asname or "request")
            elif node.module == "urllib.request":
                for alias in node.names:
                    if alias.name in URLLIB_CALLS:
                        aliases[alias.asname or alias.name] = alias.name
    return modules, aliases


def anonymous_requests(source):
    """Lines where urllib.request builds or sends a request without a valid User-Agent."""
    tree = ast.parse(source)
    modules, aliases = collect_imports(tree)
    found = []

    def urllib_symbol(func):
        if isinstance(func, ast.Name):
            return aliases.get(func.id)
        if isinstance(func, ast.Attribute) and func.attr in URLLIB_CALLS and dotted_name(func.value) in modules:
            return func.attr
        return None

    def call_arg(call, index, keyword):
        for kw in call.keywords:
            if kw.arg == keyword:
                return kw.value
        return call.args[index] if len(call.args) > index else None

    def request_has_ua(call, scope):
        headers = call_arg(call, 2, "headers")
        return headers is not None and dict_ua_state(headers, scope) is True

    def is_named_request(arg, scope):
        return (isinstance(arg, ast.Name) and arg.id in scope.named) or (
            isinstance(arg, ast.Call) and urllib_symbol(arg.func) == "Request" and request_has_ua(arg, scope)
        )

    def check_children(node, scope, skip=None):
        for child in ast.iter_child_nodes(node):
            if child is not skip:
                check_expr(child, scope)

    def check_expr(node, scope):
        if node is None or isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
            return
        if isinstance(node, ast.Call):
            symbol = urllib_symbol(node.func)
            if symbol == "urlretrieve" or (symbol == "Request" and not request_has_ua(node, scope)):
                found.append(node.lineno)
            elif symbol == "urlopen":
                arg = call_arg(node, 0, "url")
                if not is_named_request(arg, scope):
                    found.append(node.lineno)
                if isinstance(arg, ast.Call) and urllib_symbol(arg.func) == "Request":
                    check_children(arg, scope)
                    check_children(node, scope, skip=arg)
                    return
            elif isinstance(node.func, ast.Attribute):
                attr, recv = node.func.attr, node.func.value
                is_opener = (isinstance(recv, ast.Name) and recv.id in scope.openers) or (
                    isinstance(recv, ast.Call) and urllib_symbol(recv.func) in ("build_opener", "OpenerDirector")
                )
                if attr == "open" and is_opener:
                    arg = call_arg(node, 0, "fullurl")
                    if not ((isinstance(recv, ast.Name) and scope.openers.get(recv.id, False)) or is_named_request(arg, scope)):
                        found.append(node.lineno)
                    if isinstance(arg, ast.Call) and urllib_symbol(arg.func) == "Request":
                        check_children(arg, scope)
                        check_children(node, scope, skip=arg)
                        return
                elif isinstance(recv, ast.Name) and attr in ("add_header", "add_unredirected_header") and len(node.args) >= 2:
                    if is_ua_key(node.args[0], scope.consts):
                        if is_valid_ua_value(node.args[1], scope.consts):
                            scope.named.add(recv.id)
                            scope.pending.pop(recv.id, None)
                        else:
                            scope.named.discard(recv.id)
                            scope.pending.setdefault(recv.id, node.lineno)
                elif isinstance(recv, ast.Name) and attr == "remove_header" and node.args and is_ua_key(node.args[0], scope.consts):
                    scope.named.discard(recv.id)
                elif isinstance(recv, ast.Name) and attr == "setdefault" and len(node.args) >= 2 and is_ua_key(node.args[0], scope.consts):
                    if not scope.ua_dicts.get(recv.id):
                        scope.ua_dicts[recv.id] = is_valid_ua_value(node.args[1], scope.consts)
        check_children(node, scope)

    def assign(target, value, scope):
        if isinstance(target, ast.Name):
            name = target.id
            scope.consts.pop(name, None)
            scope.named.discard(name)
            scope.pending.pop(name, None)
            scope.openers.pop(name, None)
            scope.ua_dicts.pop(name, None)
            if isinstance(value, ast.Constant) and isinstance(value.value, str):
                scope.consts[name] = value.value
            elif isinstance(value, ast.Call) and urllib_symbol(value.func) == "Request":
                if request_has_ua(value, scope):
                    scope.named.add(name)
                else:
                    scope.pending[name] = value.lineno
                check_children(value, scope)
                return
            elif isinstance(value, ast.Call) and urllib_symbol(value.func) in ("build_opener", "OpenerDirector"):
                scope.openers[name] = False
                check_children(value, scope)
                return
            elif isinstance(value, ast.Dict):
                scope.ua_dicts[name] = dict_ua_state(value, scope) is True
            elif isinstance(value, ast.Name):
                if value.id in scope.consts:
                    scope.consts[name] = scope.consts[value.id]
                if value.id in scope.named:
                    scope.named.add(name)
                if value.id in scope.openers:
                    scope.openers[name] = scope.openers[value.id]
                if value.id in scope.ua_dicts:
                    scope.ua_dicts[name] = scope.ua_dicts[value.id]
        elif isinstance(target, ast.Attribute) and target.attr == "addheaders" and isinstance(target.value, ast.Name):
            if target.value.id in scope.openers:
                scope.openers[target.value.id] = addheaders_has_valid_ua(value, scope.consts)
        elif isinstance(target, ast.Subscript) and isinstance(target.value, ast.Name) and is_ua_key(target.slice, scope.consts):
            scope.ua_dicts[target.value.id] = is_valid_ua_value(value, scope.consts)
        check_expr(value, scope)

    def walk(stmts, scope):
        for stmt in stmts:
            if isinstance(stmt, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
                sub = scope.copy(keep_pending=False)
                walk(stmt.body, sub)
                found.extend(sub.pending.values())
            elif isinstance(stmt, ast.Assign):
                if len(stmt.targets) == 1:
                    assign(stmt.targets[0], stmt.value, scope)
                else:
                    check_expr(stmt.value, scope)
            elif isinstance(stmt, ast.AnnAssign) and stmt.value is not None:
                assign(stmt.target, stmt.value, scope)
            elif isinstance(stmt, ast.Delete):
                for target in stmt.targets:
                    if isinstance(target, ast.Subscript) and isinstance(target.value, ast.Name) and is_ua_key(target.slice, scope.consts):
                        scope.ua_dicts[target.value.id] = False
            elif isinstance(stmt, ast.If):
                check_expr(stmt.test, scope)
                branch, orelse = scope.copy(), scope.copy()
                walk(stmt.body, branch)
                walk(stmt.orelse, orelse)
                scope.merge_branches(branch, orelse, found)
            elif isinstance(stmt, (ast.For, ast.AsyncFor, ast.While)):
                check_expr(getattr(stmt, "iter", getattr(stmt, "test", None)), scope)
                walk(stmt.body, scope)
                walk(stmt.orelse, scope)
            elif isinstance(stmt, (ast.With, ast.AsyncWith)):
                for item in stmt.items:
                    check_expr(item.context_expr, scope)
                walk(stmt.body, scope)
            elif isinstance(stmt, ast.Try):
                walk(stmt.body, scope)
                for handler in stmt.handlers:
                    walk(handler.body, scope)
                walk(stmt.orelse, scope)
                walk(stmt.finalbody, scope)
            else:
                check_expr(stmt, scope)

    top = Scope()
    walk(tree.body, top)
    found.extend(top.pending.values())
    return sorted(set(found))


class RecordingHTTPSHandler(urllib.request.HTTPSHandler):
    def __init__(self, recorded):
        super().__init__()
        self.recorded = recorded
        self.db_exists = False

    def https_open(self, req):
        url = req.full_url
        ua = req.get_header("User-agent")
        self.recorded.append((req.get_method(), url, ua))
        headers = http.client.HTTPMessage()
        headers["Content-Type"] = "application/json"
        if not ua or not is_valid_ua_str(ua):
            response = urllib.response.addinfourl(io.BytesIO(b"error code: 1010"), headers, url, code=403)
            response.msg = "Forbidden"
            return response
        if url.endswith("/workers/subdomain"):
            payload, code = {"success": True, "result": {"subdomain": "acct"}}, 200
        elif url.endswith("/settings"):
            payload, code = {"success": False, "result": None}, 404
        elif req.get_method() == "POST" and url.endswith("/d1/database"):
            self.db_exists = True
            payload, code = {"success": True, "result": {"uuid": "11111111-2222-4333-8444-555555555555"}}, 201
        elif req.get_method() == "DELETE" and "/workers/scripts/" in url:
            payload, code = {"success": True, "result": None}, 200
        elif req.get_method() == "DELETE" and "/d1/database/" in url:
            self.db_exists = False
            payload, code = {"success": True, "result": None}, 200
        elif req.get_method() == "GET" and "/d1/database/" in url:
            code = 200 if self.db_exists else 404
            payload = {"success": code == 200, "result": None}
        elif url.endswith("/graphql"):
            payload, code = {
                "data": {"viewer": {"accounts": [{"workersInvocationsAdaptive": [{
                    "sum": {"requests": 1, "subrequests": 0, "errors": 0},
                    "quantiles": {"cpuTimeP50": 500, "cpuTimeP99": 900},
                }]}]}}
            }, 200
        elif url.endswith("/.well-known/openid-configuration"):
            origin = url.removesuffix("/.well-known/openid-configuration")
            payload, code = {"issuer": origin, "backchannel_logout_session_supported": True}, 200
        else:
            raise AssertionError(f"Unexpected offline HTTPS request: {req.get_method()} {url}")
        response = urllib.response.addinfourl(io.BytesIO(json.dumps(payload).encode()), headers, url, code=code)
        response.msg = "OK" if code < 400 else "Not Found"
        return response


class UserAgentTests(unittest.TestCase):
    def test_every_request_names_its_client(self):
        for folder in (".github/scripts", "scripts"):
            for path in sorted((ROOT / folder).glob("*.py")):
                name = path.relative_to(ROOT).as_posix()
                with self.subTest(name):
                    self.assertEqual(
                        anonymous_requests(path.read_text()),
                        [],
                        f"{name} sends Python's default User-Agent on these lines. Cloudflare answers it "
                        "with 403 on workers.dev. Use smoke_request from deploy_core_api, or set a "
                        "non-default User-Agent header.",
                    )

    def test_anonymous_requests_catches_regressions_and_allows_valid_headers(self):
        must_catch = {
            "bare urlopen": "import urllib.request\ndef f(url):\n    return urllib.request.urlopen(url)\n",
            "unconfigured opener bare url": "from urllib.request import build_opener\nOPENER = build_opener()\ndef f(url):\n    return OPENER.open(url)\n",
            "second bare urlopen in same function": "import urllib.request\ndef f(url):\n    req = urllib.request.Request(url, headers={'User-Agent': 'App/1.0'})\n    urllib.request.urlopen(req)\n    return urllib.request.urlopen(url)\n",
            "literal User-Agent decoy with bare urlopen": "import urllib.request\ndef f(url):\n    label = 'User-Agent'\n    return urllib.request.urlopen(url)\n",
            "explicit Python-urllib value": "import urllib.request\ndef f(url):\n    req = urllib.request.Request(url, headers={'User-Agent': 'Python-urllib/3.12'})\n    return urllib.request.urlopen(req)\n",
            "blank User-Agent value": "import urllib.request\ndef f(url):\n    req = urllib.request.Request(url, headers={'User-Agent': ''})\n    return urllib.request.urlopen(req)\n",
            "aliased urlopen": "from urllib.request import urlopen as fetch\ndef f(url):\n    return fetch(url)\n",
            "urlretrieve": "import urllib.request\ndef f(url, path):\n    return urllib.request.urlretrieve(url, path)\n",
            "removed User-Agent header": "import urllib.request\ndef f(url):\n    req = urllib.request.Request(url, headers={'User-Agent': 'App/1.0'})\n    req.remove_header('User-Agent')\n    return urllib.request.urlopen(req)\n",
            "branch missing User-Agent": "import urllib.request\ndef f(url, flag):\n    if flag:\n        req = urllib.request.Request(url)\n    else:\n        req = urllib.request.Request(url, headers={'User-Agent': 'App/1.0'})\n    return urllib.request.urlopen(req)\n",
        }
        for label, source in must_catch.items():
            with self.subTest(catch=label):
                self.assertNotEqual(anonymous_requests(source), [], label)

        must_allow = {
            "lowercase user-agent header": "import urllib.request\ndef f(url):\n    req = urllib.request.Request(url, headers={'user-agent': 'App/1.0'})\n    return urllib.request.urlopen(req)\n",
            "module constant header name": "import urllib.request\nUA_HEADER = 'User-Agent'\ndef f(url):\n    req = urllib.request.Request(url, headers={UA_HEADER: 'App/1.0'})\n    return urllib.request.urlopen(req)\n",
            "add_header after Request": "import urllib.request\ndef f(url):\n    req = urllib.request.Request(url)\n    req.add_header('User-Agent', 'App/1.0')\n    return urllib.request.urlopen(req)\n",
            "configured opener bare url": "from urllib.request import build_opener\nOPENER = build_opener()\nOPENER.addheaders = [('User-Agent', 'App/1.0')]\ndef f(url):\n    return OPENER.open(url)\n",
        }
        for label, source in must_allow.items():
            with self.subTest(allow=label):
                self.assertEqual(anonymous_requests(source), [], label)


class HostedDiscoveryTransportTests(unittest.TestCase):
    ENV = {"CLOUDFLARE_ACCOUNT_ID": "a" * 32, "CLOUDFLARE_API_TOKEN": "synthetic-token"}

    @contextlib.contextmanager
    def offline_https(self):
        recorded = []
        opener = urllib.request.build_opener(RecordingHTTPSHandler(recorded))
        previous = urllib.request._opener
        urllib.request.install_opener(opener)
        try:
            yield recorded
        finally:
            urllib.request.install_opener(previous)

    def test_footprint_hosted_requests_retain_explicit_user_agent(self):
        with self.offline_https() as recorded, tempfile.TemporaryDirectory() as tmp:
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
        expected_url = "https://ts-riaklo-verifyfp-api.acct.workers.dev/.well-known/openid-configuration"
        self.assertEqual([(u, ua) for _, u, ua in recorded if u == expected_url], [(expected_url, "Core-API-Release/1.0")])
        self.assertTrue(recorded and all(ua and is_valid_ua_str(ua) for _, _, ua in recorded))

    def test_load_ceiling_hosted_site_requests_retain_explicit_user_agent(self):
        with self.offline_https() as recorded, tempfile.TemporaryDirectory() as tmp:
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
        expected_url = "https://ts-riaklo-verifylc-api.acct.workers.dev/.well-known/openid-configuration"
        self.assertEqual([(u, ua) for _, u, ua in recorded if u == expected_url], [(expected_url, "Core-API-Release/1.0")])
        self.assertTrue(recorded and all(ua and is_valid_ua_str(ua) for _, _, ua in recorded))

    def test_hosted_discovery_fails_when_probe_reverts_to_python_default(self):
        def anonymous_discovery(origin):
            try:
                with urllib.request.urlopen(f"{origin}/.well-known/openid-configuration", timeout=5) as response:
                    return response.status == 200
            except OSError:
                return False

        with self.offline_https() as recorded, tempfile.TemporaryDirectory() as tmp:
            args = argparse.Namespace(
                worker_dir=str(deploy_core_api.API), key="verifylcbad", label="test",
                pool=1, concurrency=1, duration=10, think_ms=100, no_billing=True, out=str(Path(tmp) / "lc.json"),
            )
            with (
                mock.patch.dict(os.environ, self.ENV),
                mock.patch.object(load_ceiling, "discovery_ready", anonymous_discovery),
                mock.patch.object(load_ceiling, "wrangler"),
                mock.patch.object(load_ceiling, "signing_key", return_value="k"),
                mock.patch.object(load_ceiling.subprocess, "check_output", return_value="a" * 40),
                mock.patch.object(load_ceiling, "note"),
                mock.patch.object(load_ceiling.time, "sleep"),
                self.assertRaisesRegex(RuntimeError, "discovery document"),
            ):
                with load_ceiling.hosted_site(args):
                    pass
        expected_url = "https://ts-riaklo-verifylcbad-api.acct.workers.dev/.well-known/openid-configuration"
        discovery = [ua for _, u, ua in recorded if u == expected_url]
        self.assertTrue(discovery and all(ua.startswith("Python-urllib/") for ua in discovery))


class WireUserAgentTests(unittest.TestCase):
    def setUp(self):
        self.recorded = []
        recorded = self.recorded

        class StrictEdgeHandler(BaseHTTPRequestHandler):
            def handle_request(self):
                ua = self.headers.get("User-Agent")
                recorded.append((self.command, self.path, ua))
                if not ua or not is_valid_ua_str(ua):
                    body = b"error code: 1010"
                    self.send_response(403)
                    self.send_header("Content-Length", str(len(body)))
                    self.end_headers()
                    self.wfile.write(body)
                    return
                origin = f"http://127.0.0.1:{self.server.server_port}"
                if self.path == "/missing":
                    rid = "a" * 32
                    body = f"Not found. Request ID {rid}".encode()
                    self.send_response(404)
                    self.send_header("X-Request-ID", rid)
                    self.send_header("Content-Length", str(len(body)))
                    self.end_headers()
                    self.wfile.write(body)
                    return
                payload = {
                    "/.well-known/openid-configuration": {"issuer": origin, "backchannel_logout_session_supported": True},
                    "/health": {"ok": True, "sha": "a" * 40},
                    "/d1/query": {"success": True, "result": [{"success": True, "results": [{"ok": 1}]}]},
                }.get(self.path, {"ok": True})
                body = json.dumps(payload).encode()
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("X-Request-ID", "b" * 32)
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

            def do_GET(self):
                self.handle_request()

            def do_POST(self):
                length = int(self.headers.get("Content-Length", "0"))
                if length:
                    self.rfile.read(length)
                self.handle_request()

            def log_message(self, *args):
                pass

        self.server = HTTPServer(("127.0.0.1", 0), StrictEdgeHandler)
        self.origin = f"http://127.0.0.1:{self.server.server_port}"
        threading.Thread(target=self.server.serve_forever, daemon=True).start()
        self.addCleanup(self.server.server_close)
        self.addCleanup(self.server.shutdown)

    def test_strict_edge_rejects_python_default_user_agent(self):
        with self.assertRaises(urllib.error.HTTPError) as ctx:
            urllib.request.urlopen(f"{self.origin}/.well-known/openid-configuration", timeout=5)
        ctx.exception.close()
        self.assertEqual(ctx.exception.code, 403)
        self.assertTrue(self.recorded[-1][2].startswith("Python-urllib/"))

    def test_footprint_and_load_ceiling_discovery_ready_send_explicit_user_agent(self):
        self.assertTrue(footprint.discovery_ready(self.origin))
        self.assertTrue(load_ceiling.discovery_ready(self.origin))
        self.assertEqual(self.recorded, [("GET", "/.well-known/openid-configuration", "Core-API-Release/1.0")] * 2)

    def test_deploy_core_api_and_mail_issuer_send_explicit_user_agent(self):
        with contextlib.redirect_stdout(io.StringIO()), mock.patch.object(deploy_core_api.time, "sleep"):
            deploy_core_api.smoke(self.origin, "a" * 40, attempts=1)
        prove_mail_issuer.wait_for_issuer(self.origin, mail_enabled=True)
        self.assertEqual(
            self.recorded,
            [
                ("GET", "/health", "Core-API-Release/1.0"),
                ("GET", "/missing", "Core-API-Release/1.0"),
                ("GET", "/.well-known/openid-configuration", "Mail-Issuer-Staging-Proof/1.0"),
            ],
        )

    def test_paid_smoke_http_and_opener_never_send_python_default(self):
        paid_smoke.http("health", f"{self.origin}/health")
        paid_smoke.http("blank", f"{self.origin}/health", headers={"User-Agent": ""})
        paid_smoke.http("default", f"{self.origin}/health", headers={"user-agent": "Python-urllib/3.12"})
        with paid_smoke.OPENER.open(f"{self.origin}/health", timeout=5) as response:
            self.assertEqual(response.status, 200)
        self.assertEqual(self.recorded, [("GET", "/health", "SuitePaidSmoke/1.0")] * 4)

    def test_other_python_http_clients_send_explicit_user_agent(self):
        self.assertEqual(smoke_weekly_readout.request(f"{self.origin}/health")[0], 200)
        self.assertEqual(wasm_cold_start.http_get(f"{self.origin}/health")[0], 200)
        self.assertEqual(test_site_sweep.http("GET", f"{self.origin}/health", "synthetic-token")[0], 200)
        spec = importlib.util.spec_from_file_location("reapply_erasures", SCRIPTS / "reapply-erasures.py")
        recovery = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(recovery)
        with mock.patch.dict(os.environ, {"CLOUDFLARE_ACCOUNT_ID": "a" * 32, "CLOUDFLARE_API_TOKEN": "synthetic-token"}):
            db = recovery.D1("00000000-0000-4000-8000-000000000000")
            db.url = f"{self.origin}/d1/query"
            self.assertEqual(db.query("SELECT 1"), [{"ok": 1}])
        self.assertEqual(len(self.recorded), 4)
        self.assertTrue(all(ua and is_valid_ua_str(ua) for _, _, ua in self.recorded))


if __name__ == "__main__":
    unittest.main()
