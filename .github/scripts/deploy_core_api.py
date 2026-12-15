"""Deploy the built core API to production."""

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

from release_preflight import check_production_flags, legal_mode, release_vars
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


def config_for(sha):
    root = tomllib.loads((API / "wrangler.toml").read_text())
    settings = root.pop("env")["production"]
    root.pop("build")
    app = root["vars"]["APP_NAME"]
    config = root | settings
    config["vars"].update(APP_NAME=app, GIT_SHA=sha)
    if config["preview_urls"] or config["workers_dev"]:
        raise RuntimeError("The core API production config must keep previews and workers.dev off")
    if config["routes"] and production_host(config) is None:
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


def find_database(name):
    """The production database's ID, or None when the account has none by this name. Reads only."""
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
    if not matches:
        return None
    database_id = str(uuid.UUID(matches[0]["uuid"]))
    note(f"Found production D1 database {name} ({database_id}). Set CORE_API_D1_ID to this ID.")
    return database_id


def production_database_id(name):
    if database_id := find_database(name):
        return database_id
    _, created = cloudflare("POST", "d1/database", {"name": name}, statuses=(200, 201))
    database_id = str(uuid.UUID(created["uuid"]))
    note(f"Created production D1 database {name} ({database_id}). Set CORE_API_D1_ID to this ID.")
    return database_id


def require_production_workflow(env, sha):
    ref = env.get("GITHUB_REF", "")
    if (ref != "refs/heads/main"
            or env.get("GITHUB_SHA") != sha
            or env.get("GITHUB_WORKFLOW_REF") !=
            f"{env.get('GITHUB_REPOSITORY')}/.github/workflows/deploy-production.yml@{ref}"):
        raise RuntimeError("Deploy production through the deploy-production workflow")


def record_rollback_point(name):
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


def missing_settings(env):
    """Every production secret and variable the release needs that is blank or malformed."""
    missing = []
    if not env.get("CLOUDFLARE_API_TOKEN"):
        missing.append("secret CLOUDFLARE_API_TOKEN is blank")
    if not (env.get("CORE_API_CLOUDFLARE_API_TOKEN") or env.get("CLOUDFLARE_API_TOKEN")):
        missing.append("secret CORE_API_CLOUDFLARE_API_TOKEN is blank")
    if not env.get("CLOUDFLARE_ACCOUNT_ID"):
        missing.append("variable CLOUDFLARE_ACCOUNT_ID is blank")
    url = env.get("WEB_URL", "")
    if not (url.startswith("https://") and HOSTNAME.fullmatch(url.removeprefix("https://"))) \
            or url.endswith(".workers.dev"):
        missing.append("variable WEB_URL must be the public https origin of the web Worker")
    if not re.fullmatch(r"[0-9a-fA-F]{32}", env.get("CF_WEB_ANALYTICS_TOKEN", "")):
        missing.append("variable CF_WEB_ANALYTICS_TOKEN must be the 32 character Web Analytics site token")
    return missing


def preflight(sha):
    """Check everything a release needs before it builds or changes anything. Sends only reads."""
    env = dict(os.environ)
    if missing := missing_settings(env):
        raise SystemExit("The production environment is not ready:\n" + "\n".join(f"- {item}" for item in missing))
    check_production_flags(ROOT, sha, env.get("RELEASE_RECORD", ""), release_vars())
    legal_mode(ROOT)
    config = config_for(sha)
    web = tomllib.loads((ROOT / "wrangler.toml").read_text())["env"]["production"]["name"]
    name = config["d1_databases"][0]["database_name"]
    secret = "CLOUDFLARE_API_TOKEN"
    try:
        record_rollback_point(web)
        if env.get("CORE_API_CLOUDFLARE_API_TOKEN"):
            secret = "CORE_API_CLOUDFLARE_API_TOKEN"
            os.environ["CLOUDFLARE_API_TOKEN"] = env[secret]
        if not find_database(name):
            note(f"Production D1 database {name} does not exist yet. The release creates it.")
        record_rollback_point(config["name"])
    except RuntimeError as error:
        raise SystemExit(f"The preflight failed while reading with the production secret {secret}. {error}") from None
    finally:
        os.environ["CLOUDFLARE_API_TOKEN"] = env["CLOUDFLARE_API_TOKEN"]
    migrations = sorted((API / config["d1_databases"][0]["migrations_dir"]).glob("*.sql"))
    note(f"Release preflight passed at {sha}. {len(migrations)} migration files, "
         f"the last is {migrations[-1].name}. Nothing was changed.")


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


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--dry-run", action="store_true", help="Validate the Worker bundle and config offline")
    parser.add_argument("--preflight", action="store_true", help="Check release prerequisites with reads only")
    args = parser.parse_args()
    sha = subprocess.check_output(["git", "rev-parse", "HEAD"], cwd=ROOT, text=True).strip()
    if args.preflight:
        preflight(sha)
        return
    check_production_flags(ROOT, sha, os.environ.get("RELEASE_RECORD", ""), release_vars())
    config = config_for(sha)
    if not (API / config["main"]).is_file():
        raise RuntimeError("The built API Worker is missing")
    (API / ".wrangler").mkdir(exist_ok=True)
    if args.dry_run:
        deploy(config, config["d1_databases"][0]["database_id"], dry_run=True)
        return
    if not list((API / config["d1_databases"][0]["migrations_dir"]).glob("*.sql")):
        raise RuntimeError("The API D1 migration files are missing")
    require_production_workflow(os.environ, sha)
    database_id = production_database_id(config["d1_databases"][0]["database_name"])
    record_rollback_point(config["name"])
    deploy(config, database_id)
    if host := production_host(config):
        # A new Custom Domain waits for its certificate, so allow five minutes.
        smoke(f"https://{host}", sha, attempts=60)


if __name__ == "__main__":
    main()
