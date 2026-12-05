"""Exercise the synthetic report with either the local or real Cloudflare scheduler."""

import argparse
from datetime import datetime, timezone
import json
import math
import os
from pathlib import Path
import re
import socket
import subprocess
import tempfile
import time
import tomllib
import urllib.error
import urllib.request
import uuid

from deploy_core_api import API, ROOT, WRANGLER, cloudflare, smoke
from check_observability import check as check_observability

ASSETS = API / "cost-report"
READ_REPORT = "SELECT request_id, summary, report_json FROM cost_reports ORDER BY week_start"


def note(message):
    print(message, flush=True)
    if summary := os.environ.get("GITHUB_STEP_SUMMARY"):
        with open(summary, "a") as out:
            print(message, file=out)


def validate(rows):
    if len(rows) != 1:
        raise RuntimeError("Expected one immutable weekly report")
    row = rows[0]
    report = json.loads(row["report_json"])
    fleet = report["weekly"]
    bundle = report["plans"]["bundle"]
    drive = report["plans"]["drive"]
    expected = {
        "stored_gb": 38_000,
        "downloaded_gb": 63_000,
        "worker_requests": 3_500_000,
        "worker_cpu_ms": 56_000_000,
        "d1_rows_read": 70_000_000,
        "d1_rows_written": 16_800_000,
        "kv_reads": 3_500_000,
        "kv_writes": 385_000,
        "kv_deletes": 700,
        "kv_lists": 1_400,
        "logs_gb": 84,
    }
    if (
        report["week_start"] != "2026-11-30"
        or report["through_exclusive"] != "2026-12-07"
        or report["projection_month_start"] != "2026-12-01"
        or fleet["active_members"] != 180
        or fleet["usage"] != expected
        or not math.isclose(fleet["infra_usd"], 465.17674193548387, abs_tol=1e-8)
        or abs(fleet["usage_per_active_member"]["stored_gb"] - 38_000 / 180) > 1e-8
        or report["catalog_payg_microusd_per_gb_month"] != 50_000
        or bundle["catalog_monthly_cents"] != 1_200
        or drive["catalog_monthly_cents"] != 600
        or not fleet["investigate"]
        or not bundle["weekly"]["investigate"]
        or not bundle["projected_over_ceiling"]
        or drive["projected_over_ceiling"]
        or not re.fullmatch(r"[a-f0-9]{32}", row["request_id"])
        or row["request_id"] not in row["summary"]
    ):
        raise RuntimeError("Stored report did not match synthetic expectations")
    return row


def wrangler(config_path, *args, **kwargs):
    return subprocess.run(
        [WRANGLER, *args, "--config", config_path], cwd=API, check=True, **kwargs
    )


def seed(config_path, *target):
    for filename in ("schema.sql", "synthetic-seed.sql"):
        wrangler(config_path, "d1", "execute", "COST_REPORT_DB", *target, "--file", ASSETS / filename)
    expected_usage = json.loads((ASSETS / "synthetic-cloudflare.json").read_text())["data"][0]
    # The scheduled handler fills Sunday from the same provider fixture.
    # Leave the weekend's capture missing to verify that the simulated Tuesday repairs it.
    seed_days = """WITH RECURSIVE days(day) AS (
        SELECT '2026-11-30'
        UNION ALL
        SELECT date(day, '+1 day') FROM days WHERE day < '2026-12-04'
    )
    INSERT INTO cost_report_cloudflare_days (day, usage_json)
    SELECT day, '%s' FROM days""" % json.dumps(expected_usage, separators=(",", ":"))
    wrangler(config_path, "d1", "execute", "COST_REPORT_DB", *target, "--command", seed_days)


def local(config_path, workdir):
    storage = ["--persist-to", workdir / "state"]
    seed(config_path, "--local", *storage)

    def reports():
        result = wrangler(
            config_path, "d1", "execute", "COST_REPORT_DB", "--local", *storage,
            "--command", READ_REPORT, "--json", capture_output=True, text=True,
        )
        return json.loads(result.stdout)[0]["results"]

    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        port = sock.getsockname()[1]
    with (workdir / "local.log").open("w+") as log:
        proc = subprocess.Popen(
            [WRANGLER, "dev", "--local", "--ip", "127.0.0.1", "--port", str(port),
             "--test-scheduled", "--config", config_path, *storage],
            cwd=API, stdout=log, stderr=subprocess.STDOUT,
        )
        try:
            url = f"http://127.0.0.1:{port}/cdn-cgi/local/scheduled?cron=*+*+*+*+*"
            subprocess.run(
                ["node", ROOT / "scripts/wait-for-worker.mjs", f"http://127.0.0.1:{port}/health", str(proc.pid)],
                check=True,
            )
            with urllib.request.urlopen(url, timeout=5) as response:
                response.read()
            first = validate(reports())
            with urllib.request.urlopen(url, timeout=5) as response:
                response.read()
            if validate(reports()) != first:
                raise RuntimeError("Retry changed the stored weekly report")
            note(first["summary"])
        except Exception:
            log.seek(0)
            print(log.read())
            raise
        finally:
            proc.terminate()
            proc.wait(timeout=10)


def hosted(config, config_path, sha):
    name = config["name"]
    database = config["d1_databases"][0]
    if not re.fullmatch(r"ts-[a-z0-9]+-[a-z0-9]+-cron", name):
        raise RuntimeError("Expected an isolated cron test Worker")
    if database["database_name"] != name.removesuffix("-cron") + "-db":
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
    url = f"https://{name}.{subdomain}.workers.dev"
    try:
        database["database_id"] = database_id
        config_path.write_text(json.dumps(config))
        seed(config_path, "--remote")
        wrangler(config_path, "deploy", "--no-bundle")
        smoke(url, sha)
        deadline = time.monotonic() + 17 * 60
        while time.monotonic() < deadline:
            _, result = cloudflare("POST", f"{db_path}/query", {"sql": READ_REPORT})
            if rows := result[0]["results"]:
                row = validate(rows)
                note(f"Scheduled workers.dev smoke passed at {url} for {sha}.")
                note(row["summary"])
                break
            time.sleep(15)
        else:
            raise RuntimeError("The Cloudflare cron did not store a report within 17 minutes")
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
        raise RuntimeError("The cost report smoke must use workers.dev only")
    if config["vars"]["COST_REPORT_MODE"] != "synthetic":
        raise RuntimeError("The test site requires synthetic inputs")
    config["main"] = str((ASSETS / config["main"]).resolve())
    config["compatibility_date"] = base["compatibility_date"]
    config["compatibility_flags"] = base["compatibility_flags"]
    config["observability"] = base["observability"]
    check_observability("Cost report smoke Worker", config["observability"])
    config["vars"].update(APP_NAME=base["vars"]["APP_NAME"], GIT_SHA=sha)
    with tempfile.TemporaryDirectory(prefix="cost-report-smoke-") as directory:
        workdir = Path(directory)
        config_path = workdir / "wrangler.json"
        config_path.write_text(json.dumps(config))
        if args.target == "local":
            local(config_path, workdir)
        else:
            hosted(config, config_path, sha)


if __name__ == "__main__":
    main()
