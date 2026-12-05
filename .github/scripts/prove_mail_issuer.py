"""Exercise the candidate Mail issuer on its own synthetic Workers.dev site."""

import argparse
import json
import os
from pathlib import Path
import re
import secrets
import subprocess
import tempfile
import time
import tomllib
import urllib.request
import uuid

from deploy_core_api import API, WRANGLER, cloudflare


def run(*args, **kwargs):
    return subprocess.run(args, cwd=API, check=True, text=True, **kwargs).stdout


def write_json(path, body):
    path.touch(mode=0o600)
    path.write_text(json.dumps(body))


def wait_for_issuer(issuer, *, mail_enabled):
    request = urllib.request.Request(
        issuer + "/.well-known/openid-configuration",
        headers={"User-Agent": "Mail-Issuer-Staging-Proof/1.0"},
    )
    deadline = time.monotonic() + 120
    while time.monotonic() < deadline:
        try:
            with urllib.request.urlopen(request, timeout=5) as response:
                discovery = json.load(response)
                enabled = discovery.get("backchannel_logout_session_supported") is True
                if discovery.get("issuer") == issuer and enabled == mail_enabled:
                    return
        except (OSError, ValueError):
            pass
        time.sleep(2)
    raise RuntimeError("The issuer did not advertise the expected Mail flag state")


def wait_for_cron(database_id):
    endpoint = f"d1/database/{database_id}/query"
    marker = secrets.token_hex(32)
    cloudflare("POST", endpoint, {
        "sql": "INSERT INTO signin_flows (token_hash, expires_at) VALUES (?, 0)",
        "params": [marker],
    })
    # Cloudflare can take up to 15 minutes to propagate a new schedule.
    deadline = time.monotonic() + 16 * 60
    while time.monotonic() < deadline:
        _, statements = cloudflare("POST", endpoint, {
            "sql": "SELECT 1 FROM signin_flows WHERE token_hash = ?",
            "params": [marker],
        })
        if not statements[0]["results"]:
            print("Observed the scheduled Worker prune the expired synthetic flow.", flush=True)
            return
        time.sleep(10)
    raise RuntimeError("The scheduled Worker did not prune the expired synthetic flow")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("lane", help="A lowercase, hyphen-free row slug or pr<N>")
    lane = parser.parse_args().lane
    if not re.fullmatch(r"[a-z0-9]{1,32}", lane):
        parser.error("lane must be 1–32 lowercase letters or digits")
    for name in ("CLOUDFLARE_API_TOKEN", "CLOUDFLARE_ACCOUNT_ID", "CF_RUM_TOKEN"):
        if not os.environ.get(name):
            parser.error(f"set {name} for the isolated staging account")
    if not re.fullmatch(r"[0-9a-fA-F]{32}", os.environ["CF_RUM_TOKEN"]):
        parser.error("CF_RUM_TOKEN must be the suite's shared staging Web Analytics token")
    if run("git", "status", "--porcelain", capture_output=True).strip():
        parser.error("run from a clean checkout of the candidate commit")
    sha = run("git", "rev-parse", "HEAD", capture_output=True).strip()
    core = tomllib.loads((API / "wrangler.auth-staging.toml").read_text())
    prefix = core["name"].removesuffix("-coreauth-api")
    site = f"{prefix}-{lane}"
    api_name, mail_name, db_name = (f"{site}-{role}" for role in ("api", "mail", "db"))
    _, host = cloudflare("GET", "workers/subdomain")
    subdomain = host.get("subdomain", "")
    if not re.fullmatch(r"[a-z0-9-]+", subdomain):
        raise RuntimeError("The staging account needs a workers.dev subdomain")
    issuer = f"https://{api_name}.{subdomain}.workers.dev"
    client = f"https://{mail_name}.{subdomain}.workers.dev"
    for name in (api_name, mail_name):
        status, _ = cloudflare("GET", f"workers/scripts/{name}/settings", statuses=(200, 404))
        if status != 404:
            raise RuntimeError(f"The test Worker name is already in use ({name})")

    core.pop("build")
    core.pop("send_email")  # The test seeds a synthetic, flow-bound verification link.
    core.pop("secrets")
    core.update(name=api_name, main=str(API / core["main"]), workers_dev=True, routes=[], preview_urls=False)
    core["triggers"] = {"crons": ["* * * * *"]}
    core["vars"].update(
        APP_NAME=tomllib.loads((API / "wrangler.toml").read_text())["vars"]["APP_NAME"],
        AUTH_ISSUER=issuer, CF_RUM_TOKEN=os.environ["CF_RUM_TOKEN"], GIT_SHA=sha, MAIL_OIDC_ENABLED="false",
        OIDC_CLIENTS=json.dumps([
            {"id": app, "name": name, "redirect_uris": [f"{client}/callback"]}
            for app, name in (("mail", "Mail"), ("legacy", "Legacy"))
        ]),
    )
    db = core["d1_databases"][0]
    db.update(database_name=db_name, migrations_dir=str(API / db["migrations_dir"]))
    relying_party = {key: core[key] for key in ("compatibility_date", "workers_dev", "routes", "preview_urls", "observability")}
    relying_party.update(
        name=mail_name, main=str(API / "tests/mail-client.mjs"), vars={"ISSUER": issuer},
        services=[{"binding": "ACCOUNT", "service": api_name}],
        durable_objects={"bindings": [{"name": "SESSIONS", "class_name": "MailSessionFixture"}]},
        migrations=[{"tag": "v1", "new_sqlite_classes": ["MailSessionFixture"]}],
    )

    run("worker-build", "--release", ".", "--locked")
    signing_key = run("node", "--input-type=module", "-e", """
        import { generateKeyPairSync } from 'node:crypto';
        const { privateKey } = generateKeyPairSync('ec', { namedCurve: 'prime256v1' });
        process.stdout.write(privateKey.export({ format: 'jwk' }).d);
    """, capture_output=True).strip()
    test_key, updater_key = secrets.token_urlsafe(32), secrets.token_urlsafe(32)
    _, created = cloudflare("POST", "d1/database", {"name": db_name}, statuses=(200, 201))
    db["database_id"] = str(uuid.UUID(created["uuid"]))
    try:
        with tempfile.TemporaryDirectory() as temporary:
            directory = Path(temporary)
            core_config, mail_config = directory / "core.json", directory / "mail.json"
            core_secrets, mail_secrets = directory / "core-secrets.json", directory / "mail-secrets.json"
            write_json(core_config, core)
            write_json(mail_config, relying_party)
            write_json(core_secrets, {"OIDC_SIGNING_KEY": signing_key, "ACCOUNT_EMAIL_UPDATER_KEY": updater_key})
            write_json(mail_secrets, {"TEST_KEY": test_key})
            run(WRANGLER, "d1", "migrations", "apply", "ACCOUNTS_DB", "--remote", "--config", core_config)
            # Create the issuer first because the receiver binds back to it for session checks.
            core_deploy = (WRANGLER, "deploy", "--no-bundle", "--config", core_config, "--secrets-file", core_secrets)
            run(*core_deploy)
            wait_for_issuer(issuer, mail_enabled=False)
            run(WRANGLER, "deploy", "--config", mail_config, "--secrets-file", mail_secrets)
            core["vars"]["MAIL_OIDC_ENABLED"] = "true"
            core["services"] = [{"binding": "MAIL_LOGOUT", "service": mail_name}]
            write_json(core_config, core)
            run(*core_deploy)
            wait_for_issuer(issuer, mail_enabled=True)
            wait_for_cron(db["database_id"])
            run("node", "--test", "tests/mail-issuer.test.mjs", env=os.environ | {
                "MAIL_TEST_ISSUER": issuer, "MAIL_TEST_CLIENT": client, "MAIL_TEST_SHA": sha,
                "MAIL_TEST_CONFIG": str(core_config), "MAIL_TEST_KEY": test_key,
                "MAIL_TEST_UPDATER_KEY": updater_key,
            })
            print(f"Mail issuer proof passed on {issuer} for {sha}.", flush=True)
    finally:
        try:
            cloudflare("DELETE", f"workers/scripts/{mail_name}?force=true", statuses=(200, 204, 404))
        finally:
            try:
                cloudflare("DELETE", f"workers/scripts/{api_name}?force=true", statuses=(200, 204, 404))
            finally:
                cloudflare("DELETE", f"d1/database/{db['database_id']}", statuses=(200, 204, 404))
    print(f"Removed the synthetic test site {site}.", flush=True)


if __name__ == "__main__":
    main()
