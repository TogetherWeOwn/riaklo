"""Exercise the weekly record on synthetic data with the local or the real Cloudflare scheduler."""

import argparse
from datetime import datetime, timedelta, timezone
import json
import os
from pathlib import Path
import re
import secrets
import socket
import subprocess
import tempfile
import time
import tomllib
import urllib.error
import urllib.request
import uuid

from check_observability import check as check_observability
from deploy_core_api import API, ROOT, WRANGLER, cloudflare, smoke

ASSETS = API / "weekly-readout"
MIGRATIONS = sorted((API / "migrations").glob("*.sql"))
READ_READOUT = "SELECT week, body, generated_at FROM weekly_readouts ORDER BY week"
READ_COUNTERS = "SELECT week, metric, dimension, count FROM weekly_counters ORDER BY week, metric, dimension"
USER_AGENT = "Core-API-Release/1.0"


def note(message):
    print(message, flush=True)
    if summary := os.environ.get("GITHUB_STEP_SUMMARY"):
        with open(summary, "a") as out:
            print(message, file=out)


def monday(moment):
    day = moment.astimezone(timezone.utc).date()
    return datetime.combine(day - timedelta(days=day.weekday()), datetime.min.time(), timezone.utc)


# The fixture is anchored to the clock so the scheduled handler's "previous week" is the seeded week.
CURRENT = monday(datetime.now(timezone.utc))
PREVIOUS = CURRENT - timedelta(days=7)
EMAILS = ("one@example.test", "two@example.test", "three@example.test", "later@example.test")
PREVIOUS_COUNTERS = (
    ("signin_succeeded", "", 90),
    ("signin_failed", "", 10),
    ("transfer_succeeded", "", 199),
    ("transfer_failed", "", 1),
    ("first_upload", "", 2),
    ("error_server", "/signin/confirm", 2),
    ("error_client", "/account/plan", 3),
    ("error_client", "/signin/confirm", 1),
    ("upgrade_started", "", 4),
    ("upgrade_completed", "", 1),
    ("support_received", "", 3),
    ("support_resolved", "le4h", 1),
    ("support_resolved", "le24h", 1),
)


def expected_previous(app):
    return f"""{app} weekly record, week of {PREVIOUS:%Y-%m-%d} (Monday to Sunday, UTC)
Aggregate counts only. No member identifiers.

Activation
  Accounts created: 3
  First uploads: 2

Sign-in
  Succeeded: 90 of 100 attempts (90.0%)

Transfers
  Succeeded: 199 of 200 attempts (99.5%)
  Beta gate (99% of at least 200 attempts): met

Errors by route (4xx excludes 404 and 429)
  /account/plan: 4xx 3, 5xx 0
  /signin/confirm: 4xx 1, 5xx 2

Upgrades
  Checkouts started: 4
  Completed: 1 (25.0% of started)

Support
  Reports received: 3
  Resolved: 2
    Resolved within 4 hours: 1
    Resolved 4 to 24 hours: 1
    Resolved 24 to 72 hours: 0
    Resolved after 72 hours: 0
"""


def seed_sql():
    start = int(PREVIOUS.timestamp())
    rows = [
        f"INSERT INTO accounts VALUES ('subject-{i}', '{email}', {start + 3600 * (i + 1) if i < 3 else int(CURRENT.timestamp()) + 60});"
        for i, email in enumerate(EMAILS)
    ]
    rows += [
        f"INSERT INTO weekly_counters VALUES ('{PREVIOUS:%Y-%m-%d}', '{metric}', '{dimension}', {count});"
        for metric, dimension, count in PREVIOUS_COUNTERS
    ]
    return "\n".join(rows)


def request(url, method="GET", token=None, body=None):
    headers = {"User-Agent": USER_AGENT}
    if token:
        headers["Authorization"] = f"Bearer {token}"
    data = None
    if body is not None:
        data = json.dumps(body).encode()
        headers["Content-Type"] = "application/json"
    req = urllib.request.Request(url, data=data, method=method, headers=headers)
    try:
        with urllib.request.urlopen(req, timeout=15) as response:
            return response.status, response.read().decode()
    except urllib.error.HTTPError as error:
        with error:
            return error.code, error.read().decode()


def verify_http(base, ingest, read, app):
    events = f"{base}/weekly/v1/events"
    readout = f"{base}/weekly/v1/readout"

    def post(body, token=ingest):
        return request(events, "POST", token, body)[0]

    assert request(events, "POST", None, {"metric": "first_upload"})[0] == 401
    assert post({"metric": "first_upload"}, "x" * 48) == 401
    assert post({"metric": "first_upload"}, read) == 401
    assert request(events)[0] == 404
    for body in (
        {"metric": "signin_succeeded"},
        {"metric": "error_server", "dimension": "/signin"},
        {"metric": "first_upload", "dimension": EMAILS[0]},
        {"metric": "support_resolved", "dimension": "le5h"},
        {"metric": "support_resolved"},
        {"metric": "first_upload", "member": "subject-0"},
        {"metric": "nope"},
        {},
    ):
        assert post(body) == 400, body
    for body in (
        {"metric": "first_upload"},
        {"metric": "transfer_succeeded"},
        {"metric": "transfer_succeeded"},
        {"metric": "transfer_succeeded"},
        {"metric": "transfer_failed"},
        {"metric": "support_received"},
        {"metric": "support_resolved", "dimension": "le24h"},
    ):
        assert post(body) == 204, body

    assert request(readout)[0] == 401
    assert request(readout, token=ingest)[0] == 401
    assert request(f"{readout}?week=2026-12-01", token=read)[0] == 400
    status, live = request(f"{readout}?week={CURRENT:%Y-%m-%d}", token=read)
    assert status == 200, status
    for line in (
        "First uploads: 1",
        "Succeeded: 3 of 4 attempts (75.0%)",
        "Reports received: 1",
        "Resolved 4 to 24 hours: 1",
    ):
        assert line in live, line
    assert live.startswith(f"{app} weekly record, week of {CURRENT:%Y-%m-%d}")
    return live


def verify_stored(readouts, counters, read, base, app):
    assert len(readouts) == 1, readouts
    row = readouts[0]
    assert row["week"] == f"{PREVIOUS:%Y-%m-%d}", row["week"]
    assert row["body"] == expected_previous(app), row["body"]
    status, body = request(f"{base}/weekly/v1/readout?week={row['week']}", token=read)
    assert (status, body) == (200, row["body"])
    assert request(f"{base}/weekly/v1/readout", token=read) == (200, row["body"])
    current = {
        (c["metric"], c["dimension"]): c["count"] for c in counters if c["week"] == f"{CURRENT:%Y-%m-%d}"
    }
    # Rejected, unauthorized and not-found requests left no counters behind.
    assert current == {
        ("first_upload", ""): 1,
        ("transfer_succeeded", ""): 3,
        ("transfer_failed", ""): 1,
        ("support_received", ""): 1,
        ("support_resolved", "le24h"): 1,
    }, current


def verify_no_identifiers(everything, *secrets_):
    text = json.dumps(everything)
    for value in (*EMAILS, "subject-", "@", *secrets_):
        assert value not in text, "A counter table holds an identifier"


def wrangler(config_path, *args, **kwargs):
    return subprocess.run([WRANGLER, *args, "--config", config_path], cwd=API, check=True, **kwargs)


def seed(config_path, workdir, *target):
    files = [str(path) for path in MIGRATIONS]
    seed_file = workdir / "seed.sql"
    seed_file.write_text(seed_sql())
    for path in (*files, str(seed_file)):
        wrangler(config_path, "d1", "execute", "ACCOUNTS_DB", *target, "--file", path)


def tables(query):
    return {name: query(sql) for name, sql in (
        ("readouts", READ_READOUT),
        ("counters", READ_COUNTERS),
        ("once", "SELECT key, week, metric, dimension FROM weekly_once"),
    )}


def local(config_path, workdir, ingest, read, app):
    storage = ["--persist-to", workdir / "state"]
    seed(config_path, workdir, "--local", *storage)

    def query(sql):
        result = wrangler(
            config_path, "d1", "execute", "ACCOUNTS_DB", "--local", *storage,
            "--command", sql, "--json", capture_output=True, text=True,
        )
        return json.loads(result.stdout)[0]["results"]

    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        port = sock.getsockname()[1]
    base = f"http://127.0.0.1:{port}"
    with (workdir / "local.log").open("w+") as log:
        proc = subprocess.Popen(
            [WRANGLER, "dev", "--local", "--ip", "127.0.0.1", "--port", str(port),
             "--test-scheduled", "--config", config_path, *storage],
            cwd=API, stdout=log, stderr=subprocess.STDOUT,
        )
        try:
            subprocess.run(
                ["node", ROOT / "scripts/wait-for-worker.mjs", f"{base}/health", str(proc.pid)],
                check=True,
            )
            verify_http(base, ingest, read, app)
            tick = f"{base}/cdn-cgi/local/scheduled?cron=*+*+*+*+*"
            with urllib.request.urlopen(tick, timeout=15) as response:
                response.read()
            first = tables(query)
            verify_stored(first["readouts"], first["counters"], read, base, app)
            with urllib.request.urlopen(tick, timeout=15) as response:
                response.read()
            if tables(query) != first:
                raise RuntimeError("Retry changed the stored weekly readout or counters")
            verify_no_identifiers(first, ingest, read)
            note(first["readouts"][0]["body"])
        except Exception:
            log.seek(0)
            print(log.read())
            raise
        finally:
            proc.terminate()
            proc.wait(timeout=10)


def hosted(config, config_path, workdir, sha, ingest, read, app):
    name = config["name"]
    database = config["d1_databases"][0]
    if not re.fullmatch(r"ts-[a-z0-9]+-[a-z0-9]+-api", name):
        raise RuntimeError("Expected an isolated API test Worker")
    if database["database_name"] != name.removesuffix("-api") + "-db":
        raise RuntimeError("Expected a database isolated to the same test site")
    _, host = cloudflare("GET", "workers/subdomain")
    subdomain = host.get("subdomain", "")
    if not re.fullmatch(r"[a-z0-9-]+", subdomain):
        raise RuntimeError("Cloudflare account has no workers.dev subdomain")
    script = f"workers/scripts/{name}"
    status, _ = cloudflare("GET", f"{script}/settings", statuses=(200, 404))
    if status != 404:
        raise RuntimeError("The test Worker name is already in use")

    _, created = cloudflare("POST", "d1/database", {"name": database["database_name"]}, statuses=(200, 201))
    database_id = str(uuid.UUID(created["uuid"]))
    db_path = f"d1/database/{database_id}"
    base = f"https://{name}.{subdomain}.workers.dev"

    def query(sql):
        _, result = cloudflare("POST", f"{db_path}/query", {"sql": sql})
        return result[0]["results"]

    try:
        database["database_id"] = database_id
        config_path.write_text(json.dumps(config))
        seed(config_path, workdir, "--remote")
        wrangler(config_path, "deploy", "--no-bundle")
        smoke(base, sha)
        verify_http(base, ingest, read, app)
        deadline = time.monotonic() + 17 * 60
        while time.monotonic() < deadline:
            if query(READ_READOUT):
                break
            time.sleep(15)
        else:
            raise RuntimeError("The Cloudflare cron did not store a readout within 17 minutes")
        snapshot = tables(query)
        verify_stored(snapshot["readouts"], snapshot["counters"], read, base, app)
        # Later cron ticks must leave the frozen readout alone.
        time.sleep(70)
        again = tables(query)
        if again["readouts"] != snapshot["readouts"]:
            raise RuntimeError("A later cron tick changed the stored weekly readout")
        verify_no_identifiers(again, ingest, read)
        note(f"Weekly record workers.dev smoke passed at {base} for {sha}.")
        note(snapshot["readouts"][0]["body"])
    finally:
        try:
            cloudflare("DELETE", script, statuses=(200, 204, 404))
        finally:
            cloudflare("DELETE", db_path, statuses=(200, 204, 404))
        cloudflare("GET", f"{script}/settings", statuses=(404,))
        cloudflare("GET", db_path, statuses=(404,))
        note(f"Verified the test Worker and D1 database were deleted at {datetime.now(timezone.utc):%H:%M UTC}.")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("target", choices=("local", "hosted"))
    args = parser.parse_args()
    base = tomllib.loads((API / "wrangler.toml").read_text())
    sha = subprocess.check_output(["git", "rev-parse", "HEAD"], cwd=ROOT, text=True).strip()
    config = tomllib.loads((ASSETS / "wrangler.test.toml").read_text())
    if not config["workers_dev"] or config["routes"] or config["preview_urls"]:
        raise RuntimeError("The weekly record smoke must use workers.dev only")
    config["main"] = str((ASSETS / config["main"]).resolve())
    config["d1_databases"][0]["migrations_dir"] = str((ASSETS / config["d1_databases"][0]["migrations_dir"]).resolve())
    config["compatibility_date"] = base["compatibility_date"]
    config["compatibility_flags"] = base["compatibility_flags"]
    config["observability"] = base["observability"]
    check_observability("Weekly record smoke Worker", config["observability"])
    app = base["vars"]["APP_NAME"]
    ingest, read = secrets.token_hex(24), secrets.token_hex(24)
    config["vars"].update(
        APP_NAME=app, GIT_SHA=sha, WEEKLY_INGEST_TOKEN=ingest, WEEKLY_READOUT_TOKEN=read
    )
    with tempfile.TemporaryDirectory(prefix="weekly-readout-smoke-") as directory:
        workdir = Path(directory)
        config_path = workdir / "wrangler.json"
        config_path.write_text(json.dumps(config))
        if args.target == "local":
            local(config_path, workdir, ingest, read, app)
        else:
            hosted(config, config_path, workdir, sha, ingest, read, app)


if __name__ == "__main__":
    main()
