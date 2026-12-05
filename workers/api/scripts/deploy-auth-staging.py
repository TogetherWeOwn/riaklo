"""Deploy the isolated account Worker to its workers.dev staging hostname."""

import json
import os
from pathlib import Path
import re
import subprocess
import tempfile
import tomllib

WORKER_DIR = Path(__file__).resolve().parents[1]
WRANGLER = WORKER_DIR / "node_modules" / ".bin" / "wrangler"


def run(*args, capture=False, env=None):
    return subprocess.run(
        args, cwd=WORKER_DIR, check=True, text=True, capture_output=capture, env=env
    ).stdout


def required(name):
    value = os.environ.get(name)
    if not value:
        raise SystemExit(f"Set {name} for the isolated staging Worker.")
    return value


def main():
    clean = run("git", "status", "--porcelain", capture=True)
    if clean:
        raise SystemExit("Deploy staging from a clean checkout of the intended commit.")

    config = tomllib.loads((WORKER_DIR / "wrangler.auth-staging.toml").read_text())
    issuer = required("AUTH_ISSUER")
    if not re.fullmatch(rf"https://{re.escape(config['name'])}\.[a-z0-9-]+\.workers\.dev", issuer):
        raise SystemExit("AUTH_ISSUER must be this staging Worker's workers.dev origin.")

    database_id = required("AUTH_STAGING_D1_ID")
    if not re.fullmatch(r"[a-f\d]{8}-(?:[a-f\d]{4}-){3}[a-f\d]{12}", database_id) or not database_id.replace("-", "").strip("0"):
        raise SystemExit("AUTH_STAGING_D1_ID must identify the dedicated staging D1 database.")
    database = config["d1_databases"][0]
    database["database_id"] = database_id

    for key in ("AUTH_EMAIL_FROM", "AUTH_STAGING_RECIPIENT", "AUTH_TERMS_URL", "CF_RUM_TOKEN"):
        config["vars"][key] = required(key)
    config["vars"]["APP_NAME"] = tomllib.loads((WORKER_DIR / "wrangler.toml").read_text())["vars"]["APP_NAME"]
    config["vars"]["AUTH_ISSUER"] = issuer
    config["vars"]["OIDC_CLIENTS"] = json.dumps(json.loads(required("OIDC_CLIENTS")))
    config["vars"]["GIT_SHA"] = run("git", "rev-parse", "HEAD", capture=True).strip()
    config["send_email"][0]["allowed_sender_addresses"] = [config["vars"]["AUTH_EMAIL_FROM"]]
    config["send_email"][0]["allowed_destination_addresses"] = [config["vars"]["AUTH_STAGING_RECIPIENT"]]

    signing_key = required("OIDC_SIGNING_KEY")
    wrangler_env = os.environ.copy()
    wrangler_env.pop("OIDC_SIGNING_KEY")
    state = WORKER_DIR / ".wrangler"
    state.mkdir(exist_ok=True)
    with (
        tempfile.TemporaryDirectory(dir=state) as directory,
        tempfile.NamedTemporaryFile(
            mode="w", prefix=".auth-staging-", suffix=".json", dir=WORKER_DIR
        ) as config_file,
    ):
        json.dump(config, config_file)
        config_file.flush()
        secrets_file = Path(directory) / "worker-secrets.json"
        secrets_file.touch(mode=0o600)
        secrets_file.write_text(json.dumps({"OIDC_SIGNING_KEY": signing_key}))

        target = ("--config", config_file.name)
        databases = json.loads(
            run(WRANGLER, "d1", "list", "--json", *target, capture=True, env=wrangler_env)
        )
        if not any(
            actual.get("uuid") == database_id and actual.get("name") == database["database_name"]
            for actual in databases
        ):
            raise SystemExit("The remote D1 database must match the staging name and ID.")
        run(WRANGLER, "d1", "migrations", "apply", "ACCOUNTS_DB", "--remote", *target, env=wrangler_env)
        run(WRANGLER, "deploy", *target, "--secrets-file", str(secrets_file), env=wrangler_env)


if __name__ == "__main__":
    main()
