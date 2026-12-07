"""Deploy the built core API to the protected release target or its test site."""

import argparse
import json
import os
from pathlib import Path
import re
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
    if config["vars"]["AUTH_ENABLED"] != "false":
        raise RuntimeError("Account sign-in requires the live launch release")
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
    if args.dry_run:
        deploy(config, config["d1_databases"][0]["database_id"], dry_run=True)
        return
    if not list((API / config["d1_databases"][0]["migrations_dir"]).glob("*.sql")):
        raise RuntimeError("The API D1 migration files are missing")
    if target == "test":
        deploy_test(config, sha)
        return
    # The release workflow runs from main (scheduled or dispatched) or from a pushed
    # suite-core stable tag, and checks out RELEASE_SHA: the commit the latest
    # nightly shipped.
    ref = os.environ.get("GITHUB_REF", "")
    if ((ref != "refs/heads/main" and not re.fullmatch(r"refs/tags/suite-core-v\d+\.\d+\.\d+", ref))
            or os.environ.get("RELEASE_SHA") != sha
            or os.environ.get("GITHUB_WORKFLOW_REF") !=
            f"{os.environ.get('GITHUB_REPOSITORY')}/.github/workflows/release.yml@{ref}"):
        raise RuntimeError("Deploy production through the protected release workflow")
    database_id = production_database_id(config["d1_databases"][0]["database_name"])
    record_rollback_point(config["name"])
    deploy(config, database_id)
    if host := production_host(config):
        # A new Custom Domain waits for its certificate, so allow five minutes.
        smoke(f"https://{host}", sha, attempts=60)


if __name__ == "__main__":
    main()
