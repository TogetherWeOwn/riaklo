"""Core and Stripe fixtures for the cross-repo paid smoke (see docs/billing-test-mode.md)."""

import base64
import hashlib
import json
import os
from pathlib import Path
import re
import secrets
import subprocess
import time
import tomllib
from urllib.error import HTTPError, URLError
from urllib.parse import urlencode, urlsplit
from urllib.request import HTTPRedirectHandler, Request, build_opener


ROOT = Path(__file__).resolve().parents[1]
API = ROOT / "workers/api"
STRIPE_VERSION = "2025-02-24.acacia"


class NoRedirect(HTTPRedirectHandler):
    def redirect_request(self, *args, **kwargs):
        return None


OPENER = build_opener(NoRedirect())


def http(label, url, *, method="GET", token=None, body=None, headers=None, expected=(200,)):
    request = Request(url, method=method, data=body, headers={"User-Agent": "SuitePaidSmoke/1.0", **(headers or {})})
    if token:
        request.add_header("Authorization", f"Bearer {token}")
    try:
        response = OPENER.open(request, timeout=30)
    except HTTPError as error:
        response = error
    except (URLError, TimeoutError):
        raise RuntimeError(f"{label}: transport failure, request ID unavailable") from None
    with response:
        request_id = next((response.headers[name] for name in ("x-request-id", "request-id", "cf-ray")
                           if name in response.headers), "unavailable")
        if response.status not in expected:
            raise RuntimeError(f"{label}: HTTP {response.status}, request ID {request_id}")
        return response.read(), request_id


def check(condition, label, request_id):
    if not condition:
        raise RuntimeError(f"{label}, request ID {request_id}")


def read_json(raw, label, request_id):
    try:
        return json.loads(raw)
    except ValueError:
        raise RuntimeError(f"{label}: invalid JSON, request ID {request_id}") from None


def run_build(directory, *args):
    env = {key: value for key, value in os.environ.items() if key not in
           {"STRIPE_TEST_SECRET_KEY", "CLOUDFLARE_API_TOKEN"}}
    subprocess.run(args, cwd=directory, env=env, check=True)


def revision(root):
    git = ("git", "-C", str(root))
    if subprocess.check_output((*git, "status", "--porcelain"), text=True).strip():
        raise ValueError(f"Commit the checkout before running the smoke: {root.name}")
    return subprocess.check_output((*git, "rev-parse", "HEAD"), text=True).strip()


class Site:
    def __init__(self, directory, lane, cleanup):
        self.directory = directory
        self.lane = lane
        self.prefix = f"ts-riaklo-{lane}"
        self.cleanup = cleanup
        self.token = os.environ["CLOUDFLARE_API_TOKEN"]
        self.account = os.environ["CLOUDFLARE_ACCOUNT_ID"]
        self.beacon = os.environ["CF_WEB_ANALYTICS_TOKEN"]
        if not re.fullmatch(r"[a-fA-F0-9]{32}", self.beacon):
            raise ValueError("Set CF_WEB_ANALYTICS_TOKEN to the shared staging beacon token")
        self.subdomain = self.cf("GET", "workers/subdomain")["subdomain"]
        if not re.fullmatch(r"[a-z0-9-]+", self.subdomain):
            raise ValueError("The staging account needs a workers.dev subdomain")

    def cf(self, method, path, body=None, expected=(200, 201)):
        raw, request_id = http(f"Cloudflare {method} {path.split('/')[0]}",
                               f"https://api.cloudflare.com/client/v4/accounts/{self.account}/{path}",
                               method=method, token=self.token, body=None if body is None else json.dumps(body).encode(),
                               headers={"Content-Type": "application/json"}, expected=expected)
        if expected == (404,) or not raw:
            return None
        result = read_json(raw, "Cloudflare", request_id)
        check(result.get("success") is True, f"Cloudflare {method} failed", request_id)
        data = result["result"]
        if path.endswith("/query"):
            check(data and data[0].get("success") is True, "Cloudflare D1 statement failed", request_id)
        return data

    def name(self, role):
        return f"{self.prefix}-{role}"

    def origin(self, role):
        return f"https://{self.name(role)}.{self.subdomain}.workers.dev"

    def delete(self, path, read_back):
        self.cf("DELETE", path, expected=(200, 204))
        self.cf("GET", read_back, expected=(404,))
        print(f"Deleted and verified absent: {path.split('?')[0]}", flush=True)

    def database(self, role, binding):
        db = self.cf("POST", "d1/database", {"name": self.name(role)})
        path = f"d1/database/{db['uuid']}"
        self.cleanup.callback(self.delete, path, path)
        binding.update(database_name=db["name"], database_id=db["uuid"])
        return f"{path}/query"

    def wrangler(self, *args):
        # Do not expose the Stripe credential to the deploy/build subprocess environment.
        env = {key: value for key, value in os.environ.items() if key != "STRIPE_TEST_SECRET_KEY"}
        subprocess.run([ROOT / "node_modules/.bin/wrangler", *args], cwd=ROOT, env=env, check=True)

    def deploy(self, role, config, bindings, *, migrate=None, wasm=False, public=True):
        worker = f"workers/scripts/{self.name(role)}"
        self.cf("GET", f"{worker}/settings", expected=(404,))
        config.update(name=self.name(role), workers_dev=public, routes=[], preview_urls=False)
        config_path = self.directory / f"{role}.json"
        config_path.write_text(json.dumps(config))
        if migrate:
            self.wrangler("d1", "migrations", "apply", migrate, "--remote", "--config", config_path)
        secret_path = self.directory / f"{role}.secrets.json"
        self.cleanup.callback(self.delete, f"{worker}?force=true", f"{worker}/settings")
        args = ["deploy", "--config", config_path]
        if bindings:
            secret_path.write_text(json.dumps(bindings))
            args.extend(("--secrets-file", secret_path))
        if wasm:
            args.append("--no-bundle")
        try:
            self.wrangler(*args)
        finally:
            secret_path.unlink(missing_ok=True)

    def health(self, role, sha, *, rust_api=False):
        origin = self.origin(role)
        for attempt in range(20):
            try:
                raw, request_id = http(f"{role} health", f"{origin}/health")
                result = read_json(raw, f"{role} health", request_id)
                ready = (result.get("sha") == sha and result.get("ok") is True) if rust_api else (
                    result.get("revision") == sha and result.get("status") == "ok")
                check(ready, f"{role} did not serve the expected revision", request_id)
                print(f"{role} health {sha} ({request_id})", flush=True)
                return
            except RuntimeError:
                if attempt == 19:
                    raise
                time.sleep(2)


class Stripe:
    def __init__(self, cleanup):
        self.key = os.environ["STRIPE_TEST_SECRET_KEY"]
        if not re.fullmatch(r"(?:sk|rk)_test_[a-zA-Z0-9]+", self.key):
            raise ValueError("A Stripe sandbox key is required")
        self.cleanup = cleanup
        self.session = None

    def call(self, method, path, fields=()):
        raw, request_id = http(f"Stripe {method} {path.split('/')[1]}", f"https://api.stripe.com/v1{path}",
                               method=method, token=self.key, body=urlencode(fields).encode() if fields else None,
                               headers={"Stripe-Version": STRIPE_VERSION,
                                        "Content-Type": "application/x-www-form-urlencoded"})
        result = read_json(raw, "Stripe", request_id)
        check(result.get("livemode") is not True, "Stripe returned a live object", request_id)
        return result, request_id

    def webhook(self, issuer, *, dunning=False):
        events = ("checkout.session.completed", "customer.subscription.created", "customer.subscription.updated",
                  "customer.subscription.deleted", "customer.subscription.paused", "customer.subscription.resumed")
        if dunning:
            events += ("invoice.payment_failed", "invoice.paid")
        fields = [("url", f"{issuer}/billing/webhook"), ("api_version", STRIPE_VERSION),
                  ("description", f"Paid smoke {urlsplit(issuer).hostname.split('.')[0]}")]
        fields.extend(("enabled_events[]", event) for event in events)
        endpoint, _ = self.call("POST", "/webhook_endpoints", fields)
        self.cleanup.callback(self.remove_webhook, endpoint["id"])
        return endpoint["secret"]

    def remove_webhook(self, endpoint):
        result, request_id = self.call("DELETE", f"/webhook_endpoints/{endpoint}")
        check(result.get("deleted") is True, "Stripe did not delete the webhook", request_id)
        print(f"Deleted Stripe test webhook ({request_id})", flush=True)

    def pay(self, checkout, issuer, email, checkout_request_id):
        parsed = urlsplit(checkout)
        session_id = parsed.path.rsplit("/", 1)[-1]
        check(parsed.scheme == "https" and parsed.netloc == "checkout.stripe.com"
              and re.fullmatch(r"cs_test_[a-zA-Z0-9]+", session_id),
              "Worker did not return a Stripe test Checkout", checkout_request_id)
        self.session = session_id
        session, request_id = self.call("GET", f"/checkout/sessions/{session_id}")
        check(session.get("success_url") == issuer + "/?billing=success" and session.get("status") == "open"
              and session.get("mode") == "subscription" and session.get("livemode") is False,
              "Checkout is not an open synthetic subscription for this issuer", request_id)
        # Pay this existing session using the Stripe CLI's checkout.session.completed fixture flow.
        payment_page = f"/payment_pages/{session_id}"
        self.call("GET", payment_page)
        method, _ = self.call("POST", "/payment_methods", {
            "type": "card", "card[token]": "tok_visa", "billing_details[email]": email,
            "billing_details[name]": "Synthetic Paid Smoke", "billing_details[address][line1]": "123 Test St",
            "billing_details[address][postal_code]": "10001", "billing_details[address][city]": "New York",
            "billing_details[address][state]": "NY", "billing_details[address][country]": "US",
        })
        _, request_id = self.call("POST", payment_page + "/confirm", {
            "payment_method": method["id"], "expected_amount": session["amount_total"],
        })
        print(f"Stripe accepted test Checkout confirmation ({request_id})", flush=True)

    def receipt(self, cents, email):
        session, request_id = self.call("GET", f"/checkout/sessions/{self.session}")
        check(session["status"] == "complete" and session["payment_status"] == "paid"
              and session["currency"] == "usd" and session["amount_total"] == cents
              and session["customer_details"]["email"] == email and session["invoice"],
              "Checkout payment did not match the synthetic offer", request_id)
        invoice, request_id = self.call("GET", f"/invoices/{session['invoice']}?expand[]=payment_intent.latest_charge")
        charge = (invoice.get("payment_intent") or {}).get("latest_charge") or {}
        receipt = urlsplit(charge.get("receipt_url") or "")
        check(invoice["status"] == "paid" and invoice["customer"] == session["customer"]
              and invoice["subscription"] == session["subscription"] and invoice["currency"] == "usd"
              and invoice["amount_paid"] == cents and charge.get("paid") is True
              and charge.get("amount") == cents and charge.get("currency") == "usd"
              and receipt.scheme == "https" and receipt.netloc == "pay.stripe.com" and receipt.path.startswith("/receipts/"),
              "Paid Stripe invoice or receipt did not match Checkout", request_id)
        http("Stripe hosted receipt", receipt.geturl())
        print(f"Paid USD invoice and hosted receipt verified for {cents} cents ({request_id})", flush=True)
        return session["subscription"]

    def cancel(self, subscription):
        result, request_id = self.call("DELETE", f"/subscriptions/{subscription}")
        check(result["status"] == "canceled", "Stripe did not cancel the test subscription", request_id)
        print(f"Canceled Stripe test subscription ({request_id})", flush=True)

    def clean_checkout(self, session_id, issuer):
        check(re.fullmatch(r"cs_test_[a-zA-Z0-9]+", session_id), "Unexpected sandbox session ID", "unavailable")
        path = f"/checkout/sessions/{session_id}"
        session, request_id = self.call("GET", f"{path}?expand[]=subscription")
        check(session.get("success_url") == issuer + "/?billing=success",
              "Checkout belongs to a different issuer", request_id)
        if session["status"] == "open":
            self.call("POST", f"{path}/expire")
        subscription = session["subscription"]
        if subscription and subscription["status"] != "canceled":
            self.cancel(subscription["id"])
        if session["customer"]:
            result, request_id = self.call("DELETE", f"/customers/{session['customer']}")
            check(result.get("deleted") is True, "Stripe did not delete the synthetic customer", request_id)
            print(f"Deleted Stripe test customer ({request_id})", flush=True)
        print(f"Cleaned up the Stripe test Checkout ({request_id})", flush=True)


def b64digest(secret):
    return base64.urlsafe_b64encode(hashlib.sha256(secret.encode()).digest()).decode().rstrip("=")


class Core:
    def __init__(self, site, stripe, sha, *, launched_apps=None, metering=False, suite=False, dunning=False):
        self.origin = site.origin("core")
        self.email = f"smoke-{secrets.token_hex(8)}@example.test"
        self.tokens = [secrets.token_urlsafe(32), secrets.token_urlsafe(32)]
        config = tomllib.loads((API / "wrangler.billing-staging.toml").read_text())
        for field in ("build", "secrets"):
            config.pop(field)
        config["main"] = str(API / config["main"])
        catalog = json.loads((ROOT / "crates/core/tests/fixtures/billing-test-mode.json").read_text())
        if launched_apps is not None:
            catalog["launched_apps"] = launched_apps
        config["vars"].update(
            APP_NAME=tomllib.loads((API / "wrangler.toml").read_text())["vars"]["APP_NAME"],
            AUTH_ISSUER=self.origin, GIT_SHA=sha, CF_RUM_TOKEN=site.beacon,
            BILLING_CATALOG=json.dumps(catalog),
        )
        db = config["d1_databases"][0]
        db["migrations_dir"] = str(API / db["migrations_dir"])
        self.query = site.database("coredb", db)
        signing_key = subprocess.check_output(["node", "--input-type=module", "-e", """
            import { generateKeyPairSync } from 'node:crypto';
            const { privateKey } = generateKeyPairSync('ec', { namedCurve: 'prime256v1' });
            process.stdout.write(privateKey.export({ format: 'jwk' }).d);
        """], text=True)
        self.webhook_secret = stripe.webhook(self.origin, dunning=dunning)
        bindings = {"OIDC_SIGNING_KEY": signing_key, "STRIPE_TEST_SECRET_KEY": stripe.key,
                    "STRIPE_WEBHOOK_SECRET": self.webhook_secret}
        if dunning:
            config["vars"]["BILLING_DUNNING_ENABLED"] = "true"
            # Dunning acts only on cycles last touched after this moment. The journey
            # backdates its cycle by up to 22 days, so the site is switched on well before.
            config["vars"]["BILLING_DUNNING_ENABLED_AT"] = str(int(time.time()) - 60 * 86_400)
        if metering:
            self.writer = secrets.token_urlsafe(32)
            config["vars"]["BILLING_METERING_TEST_ENABLED"] = "true"
            bindings["BILLING_METERING_WRITER_SECRET"] = self.writer
        if suite:
            shell = tomllib.loads((ROOT / "wrangler.toml").read_text())
            shell.pop("env")
            shell["main"] = str(ROOT / shell["main"])
            shell["assets"]["directory"] = str(ROOT / shell["assets"]["directory"])
            site.deploy("shell", shell, {}, public=False)
            config["services"] = [{"binding": "ACCOUNT_SHELL", "service": site.name("shell"),
                                   "entrypoint": "SessionPage"}]
            config["vars"]["SUITE_NAV_ENABLED"] = "true"
            config["vars"]["SUITE_APP_LINKS"] = json.dumps({
                app: {"launch": f"https://{app}.example.test/", "export": f"https://{app}.example.test/export"}
                for app in catalog["launched_apps"]
            })
        site.deploy("core", config, bindings, migrate="ACCOUNTS_DB", wasm=True)
        site.health("core", sha, rust_api=True)
        def clean_checkouts():
            result = site.cf("POST", self.query, {"sql": "SELECT stripe_session FROM billing_checkouts "
                                                     "WHERE stripe_session IS NOT NULL"})
            for row in result[0]["results"]:
                stripe.clean_checkout(row["stripe_session"], self.origin)

        site.cleanup.callback(clean_checkouts)
        now = int(time.time())
        self.subject = secrets.token_urlsafe(32)
        self.session = secrets.token_urlsafe(32)
        for index, token in enumerate(self.tokens):
            sub = self.subject if index == 0 else secrets.token_urlsafe(32)
            session_hash = b64digest(self.session if index == 0 else secrets.token_urlsafe(32))
            email = self.email if index == 0 else f"guest-{sub}@example.test"
            for table, params in (
                ("accounts", [sub, email, now]),
                ("auth_sessions", [session_hash, sub, now, now + 1800]),
                ("access_tokens", [b64digest(token), session_hash, now + 1800]),
            ):
                placeholders = ",".join("?" for _ in params)
                site.cf("POST", self.query, {"sql": f"INSERT INTO {table} VALUES ({placeholders})", "params": params})
        offer, request_id = self.billing("/billing/v1/offers")
        drive = next((item for item in offer["offers"] if item["plan"] == "drive"), None)
        check(offer["currency"] == "usd" and drive, "Drive USD offer missing", request_id)
        self.cents = drive["monthly_cents"]
        self.bytes = drive["included_storage_bytes"]
        check(self.cents > 0 and self.bytes > 0, "Drive offer has no charge or allowance", request_id)
        self.account = None

    def billing(self, path, **kwargs):
        raw, request_id = http(f"Core {path}", self.origin + path, token=self.tokens[0], **kwargs)
        return read_json(raw, f"Core {path}", request_id), request_id

    def expect_entitlement(self, state):
        paid = state == "paid"
        plans = apps = ["drive"] if paid else []
        self.expect_plans(plans, apps, self.bytes if paid else 0,
                          [] if state == "unpaid" else ["drive"], state, attempts=1 if state == "unpaid" else 31)

    def expect_plans(self, plans, apps, included_bytes, exports, label, *, attempts=31):
        for attempt in range(attempts):
            view, request_id = self.billing("/billing/v1/entitlements")
            if self.account is None:
                self.account = view.get("account_id")
            check(self.account and view.get("account_id") == self.account, "Core account changed", request_id)
            if (view.get("active_plans") == plans
                    and view.get("bundle_active") is ("bundle" in plans)
                    and view.get("apps") == apps
                    and view.get("included_storage_bytes") == included_bytes
                    and view.get("export_apps") == exports):
                print(f"Core {label} entitlement verified ({request_id})", flush=True)
                return
            if attempt == attempts - 1:
                raise RuntimeError(f"Core {label} entitlement missing, request ID {request_id}")
            time.sleep(2)

    def verify_bad_webhook(self):
        raw, request_id = http("Core unsigned webhook", self.origin + "/billing/webhook", method="POST",
                               body=b"{}", headers={"Content-Type": "application/json"}, expected=(400,))
        result = read_json(raw, "Core webhook", request_id)
        check(result.get("error") == "invalid_signature" and result.get("request_id") == request_id,
              "Unsigned webhook error did not contain its request ID", request_id)
        print(f"Core rejected an unsigned Stripe webhook ({request_id})", flush=True)
