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
    if config["routes"] or config["preview_urls"] or config["workers_dev"] != (target == "test"):
        raise RuntimeError("The core API release config must keep all custom routes and previews off")
    if config["vars"]["AUTH_ENABLED"] != "false":
        raise RuntimeError("Account sign-in requires the live launch release")
    if config["vars"].get("SIGNUP_OPEN", "false") != "false":
        raise RuntimeError("Public sign-up stays closed until the public launch gate")
    if config["vars"]["MAIL_OIDC_ENABLED"] != "false":
        raise RuntimeError("Mail sign-in requires the live launch release")
    if config["vars"]["ACCOUNT_CLOSURE_REQUESTS_ENABLED"] != "false":
        raise RuntimeError("Member-initiated account closure requires the live launch release")
    return config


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


def smoke(url, sha):
    for attempt in range(12):
        try:
            with smoke_request(f"{url}/health") as response:
                body = json.load(response)
                if body.get("ok") is True and body.get("sha") == sha:
                    break
        except (OSError, ValueError):
            pass
        time.sleep(5)
    else:
        raise RuntimeError("Test-site /health did not report the expected commit SHA")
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
    raise RuntimeError("Test-site error response did not expose a matching request ID")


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
    if os.environ.get("GITHUB_REF") != "refs/heads/main" or os.environ.get("GITHUB_SHA") != sha:
        raise RuntimeError("Deploy production through the main-branch release workflow")
    database_id = str(uuid.UUID(os.environ["CORE_API_D1_ID"]))
    _, database = cloudflare("GET", f"d1/database/{database_id}")
    if database.get("name") != config["d1_databases"][0]["database_name"]:
        raise RuntimeError("The production D1 database name does not match the deployment config")
    deploy(config, database_id)


if __name__ == "__main__":
    main()
