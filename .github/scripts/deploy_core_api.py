"""Deploy the built core API to the protected release target or its test site."""

import argparse
import base64
import json
import os
from pathlib import Path
import re
import secrets
import subprocess
import tempfile
import time
import tomllib
import urllib.error
import urllib.parse
import urllib.request
import uuid

from release_preflight import check_production_flags
from test_site_sweep import CF, http


ROOT = Path(__file__).resolve().parents[2]
API = ROOT / "workers/api"
WRANGLER = API / "node_modules/.bin/wrangler"


def cloudflare(method, path, body=None, *, statuses=(200,)):
    account = os.environ["CLOUDFLARE_ACCOUNT_ID"]
    token = os.environ["CLOUDFLARE_API_TOKEN"]
    status, envelope = http(method, f"{CF}/accounts/{account}/{path}", token, body)
    if status not in statuses:
        raise RuntimeError(f"Cloudflare {method} {path} returned HTTP {status}")
    return status, envelope.get("result")


def config_for(target, sha):
    root = tomllib.loads((API / "wrangler.toml").read_text())
    settings = root.pop("env")[target]
    root.pop("build")
    app = root["vars"]["APP_NAME"]
    config = root | settings
    config["vars"].update(APP_NAME=app, GIT_SHA=sha)
    if config["preview_urls"] or config["workers_dev"] != (target == "test"):
        raise RuntimeError("The core API release config must keep previews off and workers.dev for the test site only")
    if target == "test" and config["routes"]:
        raise RuntimeError("The core API test site must not declare routes")
    if target == "production" and config["routes"] and production_host(config) is None:
        raise RuntimeError("Production may declare only one exact Custom Domain hostname route")
    auth = config["vars"]["AUTH_ENABLED"]
    if auth not in ("false", "true"):
        raise RuntimeError('AUTH_ENABLED must be "false" or "true"')
    if auth == "true":
        if target != "production":
            raise RuntimeError("Only the production release enables account sign-in")
        check_live_auth(config)
    if config["vars"].get("SIGNUP_OPEN", "false") != "false":
        raise RuntimeError("Public sign-up stays closed until the public launch gate")
    if config["vars"]["MAIL_OIDC_ENABLED"] != "false":
        raise RuntimeError("Mail sign-in requires the live launch release")
    if config["vars"]["ACCOUNT_CLOSURE_REQUESTS_ENABLED"] != "false":
        raise RuntimeError("Member-initiated account closure requires the live launch release")
    return config


HOSTNAME = re.compile(r"(?:[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?\.)+[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?")


def production_host(config):
    """Return the one Custom Domain hostname, or None when the routes are anything else."""
    routes = config["routes"]
    if len(routes) != 1 or set(routes[0]) != {"pattern", "custom_domain"} or routes[0]["custom_domain"] is not True:
        return None
    host = routes[0]["pattern"]
    return host if HOSTNAME.fullmatch(host) and not host.endswith(".workers.dev") else None


EMAIL = re.compile(r"[^@\s,;]+@[a-z0-9](?:[a-z0-9.-]*[a-z0-9])?\.[a-z]{2,}", re.I)
P256_ORDER = 0xFFFFFFFF00000000FFFFFFFFFFFFFFFFBCE6FAADA7179E84F3B9CAC2FC632551


def check_live_auth(config):
    """Refuse to enable sign-in unless the issuer, terms, mail sender and clients agree."""
    host = production_host(config)
    values = config["vars"]
    if host is None or values.get("AUTH_ISSUER") != f"https://{host}":
        raise RuntimeError("AUTH_ISSUER must be the https origin of the production Custom Domain")
    terms = urllib.parse.urlsplit(values.get("AUTH_TERMS_URL", ""))
    if (terms.scheme != "https" or terms.path != "/legal/terms" or terms.query or terms.fragment
            or terms.username or terms.password or not terms.hostname or terms.hostname.endswith(".workers.dev")):
        raise RuntimeError("AUTH_TERMS_URL must be the public https /legal/terms page")
    sender = values.get("AUTH_EMAIL_FROM", "")
    if not EMAIL.fullmatch(sender):
        raise RuntimeError("AUTH_EMAIL_FROM must be an email address")
    bindings = [item for item in config.get("send_email", []) if item.get("name") == "AUTH_EMAIL"]
    if len(bindings) != 1 or bindings[0].get("allowed_sender_addresses") != [sender] \
            or "allowed_destination_addresses" in bindings[0]:
        raise RuntimeError("Production needs one AUTH_EMAIL binding pinned to the sender and open to members")
    clients = json.loads(values.get("OIDC_CLIENTS", "[]"))
    ids = [client.get("id") for client in clients]
    if not clients or len(set(ids)) != len(ids) or not all(isinstance(item, str) and item for item in ids):
        raise RuntimeError("OIDC_CLIENTS must register at least one client with a unique ID")
    if values.get("SIGNUP_OPEN", "false") != "false" or values.get("AUTH_STAGING_RECIPIENT"):
        raise RuntimeError("Sign-in opens to invited addresses only")


def set_rum_token(config, *, dry_run):
    """The issuer renders the same public Web Analytics beacon as the web Worker."""
    token = os.environ.get("CF_WEB_ANALYTICS_TOKEN", "") or ("0" * 32 if dry_run else "")
    if not re.fullmatch(r"[0-9a-fA-F]{32}", token):
        raise RuntimeError("Set the production CF_WEB_ANALYTICS_TOKEN variable before enabling sign-in")
    config["vars"]["CF_RUM_TOKEN"] = token


def invite_allowlist():
    """Return the validated invite list from the environment, or None when unset."""
    raw = os.environ.get("AUTH_INVITE_ALLOWLIST", "").strip()
    if not raw:
        return None
    entries = [entry for entry in re.split(r"[,\s]+", raw) if entry]
    if not 1 <= len(entries) <= 50 or not all(EMAIL.fullmatch(entry) for entry in entries):
        raise RuntimeError("AUTH_INVITE_ALLOWLIST must hold 1 to 50 valid email addresses")
    return ",".join(entries)


def signing_key():
    """A random P-256 private scalar as unpadded base64url, the issuer's OIDC_SIGNING_KEY format."""
    scalar = secrets.randbelow(P256_ORDER - 1) + 1
    return base64.urlsafe_b64encode(scalar.to_bytes(32, "big")).rstrip(b"=").decode()


def ensure_secrets(name):
    """Create the signing key once, and refresh the invite allowlist from the environment."""
    _, existing = cloudflare("GET", f"workers/scripts/{name}/secrets")
    present = {item.get("name") for item in existing or []}
    wanted = {}
    if "OIDC_SIGNING_KEY" not in present:
        wanted["OIDC_SIGNING_KEY"] = signing_key()
    if (allowlist := invite_allowlist()) is not None:
        wanted["AUTH_INVITE_ALLOWLIST"] = allowlist
    elif "AUTH_INVITE_ALLOWLIST" not in present:
        note("No invite allowlist is set: nobody can sign in until AUTH_INVITE_ALLOWLIST is provided.")
    for key, value in wanted.items():
        cloudflare("PUT", f"workers/scripts/{name}/secrets", {"name": key, "text": value, "type": "secret_text"})
    note(f"Worker secrets in place for {name}: {', '.join(sorted(present | set(wanted)))}.")


def smoke_auth(url):
    """Prove the issuer loaded its settings: discovery, one signing key and the sign-in page."""
    for path, check in (
        ("/.well-known/openid-configuration", lambda body: body.get("issuer") == url),
        ("/jwks.json", lambda body: len(body.get("keys", [])) == 1),
    ):
        with smoke_request(f"{url}{path}") as response:
            if response.status != 200 or not check(json.load(response)):
                raise RuntimeError(f"{url}{path} did not return the expected issuer document")
    with smoke_request(f"{url}/signin") as response:
        if response.status != 200:
            raise RuntimeError(f"{url}/signin did not load")
    note(f"Issuer smoke passed at {url}: discovery, one signing key and the sign-in page.")


def note(message):
    print(message, flush=True)
    if summary := os.environ.get("GITHUB_STEP_SUMMARY"):
        with open(summary, "a") as out:
            print(message, file=out)


def production_database_id(name):
    """Use the configured production D1 database, or find or create it by name."""
    configured = os.environ.get("CORE_API_D1_ID", "")
    if configured:
        database_id = str(uuid.UUID(configured))
        _, database = cloudflare("GET", f"d1/database/{database_id}")
        if database.get("name") != name:
            raise RuntimeError("The production D1 database name does not match the deployment config")
        return database_id
    _, listing = cloudflare("GET", f"d1/database?name={urllib.parse.quote(name)}&per_page=100")
    if len(listing) >= 100:
        raise RuntimeError("Too many D1 databases match the production name to pick one safely")
    matches = [row for row in listing if row.get("name") == name]
    if len(matches) > 1:
        raise RuntimeError("More than one production D1 database has the configured name")
    if matches:
        database_id = str(uuid.UUID(matches[0]["uuid"]))
        note(f"Found production D1 database {name} ({database_id}). Set CORE_API_D1_ID to this ID.")
    else:
        _, created = cloudflare("POST", "d1/database", {"name": name}, statuses=(200, 201))
        database_id = str(uuid.UUID(created["uuid"]))
        note(f"Created production D1 database {name} ({database_id}). Set CORE_API_D1_ID to this ID.")
    return database_id


def record_rollback_point(name):
    """Print the live Worker deployment so a bad release can be rolled back."""
    status, deployments = cloudflare("GET", f"workers/scripts/{name}/deployments", statuses=(200, 404))
    if status == 404:
        note(f"No earlier {name} deployment exists. Rollback is to remove its Custom Domain and delete the Worker.")
        return
    versions = [
        f"{version.get('version_id')} {version.get('percentage')}%"
        for item in (deployments or {}).get("deployments", [])[:1]
        for version in item.get("versions", [])
    ]
    note(f"Rollback point for {name}: {', '.join(versions) or 'unknown'}. Run wrangler rollback to restore it.")


def deploy(config, database_id, *, dry_run=False):
    database = config["d1_databases"][0]
    database["database_id"] = str(uuid.UUID(database_id))
    with tempfile.NamedTemporaryFile(mode="w", dir=API / ".wrangler", suffix=".json") as file:
        # Wrangler resolves its entry point and migrations relative to the config.
        config["main"] = str(API / config["main"])
        database["migrations_dir"] = str(API / database["migrations_dir"])
        json.dump(config, file)
        file.flush()
        args = ["--config", file.name]
        if dry_run:
            args.append("--dry-run")
        else:
            subprocess.run(
                [WRANGLER, "d1", "migrations", "apply", database["binding"], "--remote", *args],
                cwd=API, check=True,
            )
        subprocess.run([WRANGLER, "deploy", "--no-bundle", *args], cwd=API, check=True)


def smoke_request(url):
    request = urllib.request.Request(url, headers={"User-Agent": "Core-API-Release/1.0"})
    return urllib.request.urlopen(request, timeout=10)


def smoke(url, sha, attempts=12):
    for attempt in range(attempts):
        try:
            with smoke_request(f"{url}/health") as response:
                body = json.load(response)
                if body.get("ok") is True and body.get("sha") == sha:
                    break
        except (OSError, ValueError):
            pass
        time.sleep(5)
    else:
        raise RuntimeError(f"{url}/health did not report the expected commit SHA")
    for attempt in range(12):
        try:
            smoke_request(f"{url}/missing").close()
        except urllib.error.HTTPError as error:
            with error:
                request_id = error.headers.get("X-Request-ID", "")
                body = error.read()
            if (error.code == 404 and re.fullmatch(r"[a-f0-9]{32}", request_id)
                    and f"Request ID {request_id}".encode() in body):
                message = f"Core API smoke passed at {url}/health at {sha}. 404 request ID {request_id}."
                print(message, flush=True)
                if summary := os.environ.get("GITHUB_STEP_SUMMARY"):
                    with open(summary, "a") as out:
                        print(message, file=out)
                return
            # A different edge can still be waiting for the workers.dev route.
            if error.code == 404 and body.strip() == b"error code: 1042" and attempt < 11:
                time.sleep(5)
                continue
        break
    raise RuntimeError(f"{url} error response did not expose a matching request ID")


def deploy_test(config, sha):
    name = config["name"]
    database = config["d1_databases"][0]
    site = re.fullmatch(r"(ts-[a-z0-9]+-[a-z0-9]+)-api", name)
    if not site or database["database_name"] != f"{site[1]}-db":
        raise RuntimeError("The test Worker and D1 database must share an isolated test-site key")
    _, host = cloudflare("GET", "workers/subdomain")
    subdomain = host.get("subdomain", "")
    if not re.fullmatch(r"[a-z0-9-]+", subdomain):
        raise RuntimeError("The Cloudflare account needs a workers.dev subdomain")
    script = f"workers/scripts/{name}"
    status, _ = cloudflare("GET", f"{script}/settings", statuses=(200, 404))
    if status != 404:
        raise RuntimeError("The test Worker name is already in use")
    database_id = None
    try:
        _, created = cloudflare("POST", "d1/database", {"name": database["database_name"]}, statuses=(200, 201))
        database_id = str(uuid.UUID(created["uuid"]))
        deploy(config, database_id)
        smoke(f"https://{name}.{subdomain}.workers.dev", sha)
    finally:
        if database_id is not None:
            try:
                cloudflare("DELETE", script, statuses=(200, 204, 404))
            finally:
                cloudflare("DELETE", f"d1/database/{database_id}", statuses=(200, 204, 404))
    print(f"Removed the test Worker and its D1 database ({site[1]}).", flush=True)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("target", choices=("test", "production"))
    parser.add_argument("--dry-run", action="store_true", help="Validate the Worker bundle and config offline")
    args = parser.parse_args()
    target = args.target
    sha = subprocess.check_output(["git", "rev-parse", "HEAD"], cwd=ROOT, text=True).strip()
    if target == "production":
        check_production_flags(ROOT, sha, os.environ.get("RELEASE_RECORD", ""), os.environ)
    config = config_for(target, sha)
    if not (API / config["main"]).is_file():
        raise RuntimeError("The built API Worker is missing")
    (API / ".wrangler").mkdir(exist_ok=True)
    if config["vars"]["AUTH_ENABLED"] == "true":
        set_rum_token(config, dry_run=args.dry_run)
    if args.dry_run:
        deploy(config, config["d1_databases"][0]["database_id"], dry_run=True)
        return
    if not list((API / config["d1_databases"][0]["migrations_dir"]).glob("*.sql")):
        raise RuntimeError("The API D1 migration files are missing")
    if target == "test":
        deploy_test(config, sha)
        return
    if os.environ.get("GITHUB_REF") != "refs/heads/main" or os.environ.get("GITHUB_SHA") != sha:
        raise RuntimeError("Deploy production through the main-branch release workflow")
    database_id = production_database_id(config["d1_databases"][0]["database_name"])
    record_rollback_point(config["name"])
    deploy(config, database_id)
    if host := production_host(config):
        if config["vars"]["AUTH_ENABLED"] == "true":
            ensure_secrets(config["name"])
        # A new Custom Domain waits for its certificate, so allow five minutes.
        smoke(f"https://{host}", sha, attempts=60)
        if config["vars"]["AUTH_ENABLED"] == "true":
            smoke_auth(f"https://{host}")


if __name__ == "__main__":
    main()
