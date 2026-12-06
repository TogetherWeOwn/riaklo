"""Measure the shared core API's Cloudflare footprint on synthetic member journeys.

`local` runs the journeys against a local Worker to prove the harness. `hosted`
deploys one isolated workers.dev site with its own D1 database, runs the same
journeys, reads D1 query insights, then deletes the site. `compare` renders two
hosted reports as one before/after table. Synthetic data only.
"""

import argparse
import base64
import hashlib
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
import urllib.request
import uuid

from check_observability import check as check_observability
from deploy_core_api import API, ROOT, WRANGLER, cloudflare
from test_site_sweep import CF, http

CLIENT = "footprint-client"
REDIRECT = "https://fixture.example.test/callback"
JOURNEY = API / "tests/footprint-journey.mjs"
D1_WRITE_USD_PER_MILLION = 1.00
D1_READ_USD_PER_MILLION = 0.001
# One member-month for an active member: a daily app sign-in, three hours a
# day of app use at two requests a minute, and an access token lifetime from
# the issuer (five minutes at the time of writing).
MODEL = {"sign_ins": 30, "app_requests": 30 * 3 * 60 * 2, "refreshes": 30 * 3 * 12, "session_lists": 4}
# Statements are grouped into the journey step that runs them. The first
# matching pattern wins; session touches shared by several steps stay apart.
OPERATIONS = (
    ("setup", r"^(CREATE|ALTER|DROP|PRAGMA)\b|d1_migrations|^INSERT INTO (accounts|auth_sessions|session_details) .*VALUES"),
    ("account_session", r"FROM access_tokens t JOIN auth_sessions s|^SELECT delete_after FROM account_closure_windows"),
    ("token_refresh", r"refresh_tokens"),
    ("token_code", r"authorization_codes|INSERT INTO access_tokens"),
    ("sessions_list", r"SELECT d\.id|FROM auth_sessions s JOIN accounts"),
    ("session_touch", r"^INSERT INTO session_details"),
)
COUNT = {
    "account_session": "app_requests", "token_refresh": "refreshes", "token_code": "sign_ins",
    "sessions_list": "session_lists", "session_touch": "sign_ins",
}


def note(message):
    print(message, flush=True)
    if summary := os.environ.get("GITHUB_STEP_SUMMARY"):
        with open(summary, "a") as out:
            print(message, file=out)


def classify(query):
    text = " ".join(query.split())
    for name, pattern in OPERATIONS:
        if re.search(pattern, text):
            return name
    return "other"


def seed_sql(members):
    now = int(time.time())
    cookies, statements = [], []
    for index in range(members):
        sub, cookie = secrets.token_urlsafe(32), secrets.token_urlsafe(32)
        digest = base64.urlsafe_b64encode(hashlib.sha256(cookie.encode()).digest()).decode().rstrip("=")
        cookies.append(cookie)
        statements += [
            f"INSERT INTO accounts VALUES ('{sub}', 'member{index}@example.test', {now})",
            f"INSERT INTO auth_sessions VALUES ('{digest}', '{sub}', {now - 300}, {now + 7200})",
            f"INSERT INTO session_details VALUES ('{digest}', lower(hex(randomblob(16))), 'Synthetic browser', {now - 3600})",
        ]
    return cookies, ";\n".join(statements) + ";\n"


def signing_key():
    return subprocess.check_output(
        ["node", "-e", "const {generateKeyPairSync}=require('crypto');process.stdout.write(generateKeyPairSync('ec',{namedCurve:'prime256v1'}).privateKey.export({format:'jwk'}).d)"],
        text=True,
    )


def site_config(worker_dir, key, origin, sha):
    """The auth test site settings, bound to one worker build and its migrations."""
    config = tomllib.loads((API / "wrangler.auth-staging.toml").read_text())
    built = tomllib.loads((worker_dir / "wrangler.toml").read_text())
    name = f"ts-riaklo-{key}"
    if not re.fullmatch(r"ts-riaklo-[a-z0-9]{1,32}", name):
        raise RuntimeError("The site key must be one lowercase alphanumeric word")
    config["name"] = f"{name}-api"
    config["main"] = str((worker_dir / "build/index.js").resolve())
    config["compatibility_date"] = built["compatibility_date"]
    config["compatibility_flags"] = built["compatibility_flags"]
    config["observability"] = built["observability"]
    for unused in ("build", "send_email", "triggers"):
        config.pop(unused, None)
    database = config["d1_databases"][0]
    database["database_name"] = f"{name}-db"
    database["migrations_dir"] = str((worker_dir / "migrations").resolve())
    config["vars"].update(
        APP_NAME=built["vars"]["APP_NAME"], GIT_SHA=sha, AUTH_ISSUER=origin,
        OIDC_CLIENTS=json.dumps([{"id": CLIENT, "name": "Synthetic client", "redirect_uris": [REDIRECT], "allow_refresh": True}]),
    )
    if not config["workers_dev"] or config["routes"] or config["preview_urls"]:
        raise RuntimeError("The footprint site must use workers.dev only")
    check_observability("Footprint site", config["observability"])
    return config


def wrangler(worker_dir, config_path, *args, **kwargs):
    kwargs.setdefault("check", True)
    return subprocess.run(
        [WRANGLER, *args, "--config", config_path], cwd=worker_dir, **kwargs
    )


def journeys(origin, cookies, args, directory, env=None):
    config = directory / "journey.json"
    config.write_text(json.dumps({
        "origin": origin, "client": CLIENT, "redirect": REDIRECT, "cookies": cookies,
        "appRequests": args.app_requests, "refreshes": args.refreshes, "paceMs": args.pace_ms,
    }))
    started = time.time()
    out = subprocess.run(["node", JOURNEY, config], capture_output=True, text=True, env=env)
    if out.returncode:
        raise RuntimeError(f"The synthetic journeys failed: {out.stderr[-1500:]}")
    return json.loads(out.stdout), time.time() - started


def local(args):
    worker_dir = Path(args.worker_dir).resolve()
    with tempfile.TemporaryDirectory(prefix="footprint-local-") as directory:
        directory = Path(directory)
        with socket.socket() as sock:
            sock.bind(("127.0.0.1", 0))
            port = sock.getsockname()[1]
        origin = f"https://localhost:{port}"
        config = site_config(worker_dir, args.key, origin, "local")
        config["d1_databases"][0]["database_id"] = str(uuid.uuid4())
        config_path = directory / "wrangler.json"
        config_path.write_text(json.dumps(config))
        persist = ["--persist-to", directory / "state"]
        wrangler(worker_dir, config_path, "d1", "migrations", "apply", "ACCOUNTS_DB", "--local", *persist)
        cookies, sql = seed_sql(args.members)
        (directory / "seed.sql").write_text(sql)
        wrangler(worker_dir, config_path, "d1", "execute", "ACCOUNTS_DB", "--local", *persist, "--file", directory / "seed.sql")
        env_file = directory / "fixture.env"
        env_file.write_text(f"OIDC_SIGNING_KEY={signing_key()}\n")
        env = {**os.environ, "NODE_TLS_REJECT_UNAUTHORIZED": "0", "WRANGLER_SEND_METRICS": "false"}
        with (directory / "local.log").open("w+") as log:
            proc = subprocess.Popen(
                [WRANGLER, "dev", "--local", "--config", config_path, "--local-protocol", "https",
                 "--ip", "127.0.0.1", "--port", str(port), *persist, "--env-file", env_file,
                 "--show-interactive-dev-session=false"],
                cwd=worker_dir, stdout=log, stderr=subprocess.STDOUT, env=env,
            )
            try:
                subprocess.run(
                    ["node", ROOT / "scripts/wait-for-worker.mjs", f"{origin}/.well-known/openid-configuration", str(proc.pid)],
                    check=True, env=env,
                )
                counts, seconds = journeys(origin, cookies, args, directory, env)
                note(f"Local footprint journeys passed in {seconds:.0f}s: {json.dumps(counts, sort_keys=True)}")
            except Exception:
                log.seek(0)
                print(log.read()[-6000:])
                raise
            finally:
                proc.terminate()
                proc.wait(timeout=10)


def insights(worker_dir, config_path, database, deadline):
    """Top D1 queries for the site, once the analytics stop changing."""
    previous = None
    while True:
        result = wrangler(
            worker_dir, config_path, "d1", "insights", database, "--time-period", "3h",
            "--sort-by", "writes", "--limit", "200", "--json", capture_output=True, text=True,
        )
        rows = json.loads(result.stdout)
        total = sum(int(row.get("totalRowsRead", 0)) + int(row.get("totalRowsWritten", 0)) + int(row.get("numberOfTimesRun", 0)) for row in rows)
        if rows and total == previous:
            return rows
        if time.monotonic() > deadline:
            note("D1 insights were still changing at the deadline; using the latest reading.")
            return rows
        previous = total
        time.sleep(90)


def invocation_stats(script, start, end):
    query = """query($account: String!, $script: String!, $start: Time!, $end: Time!) {
      viewer { accounts(filter: {accountTag: $account}) {
        workersInvocationsAdaptive(limit: 10, filter: {scriptName: $script, datetime_geq: $start, datetime_leq: $end}) {
          sum { requests subrequests errors } quantiles { cpuTimeP50 cpuTimeP99 }
        } } } }"""
    status, body = http("POST", f"{CF}/graphql", os.environ["CLOUDFLARE_API_TOKEN"], {
        "query": query,
        "variables": {"account": os.environ["CLOUDFLARE_ACCOUNT_ID"], "script": script, "start": start, "end": end},
    })
    try:
        groups = body["data"]["viewer"]["accounts"][0]["workersInvocationsAdaptive"]
        return {"requests": sum(g["sum"]["requests"] for g in groups),
                "subrequests": sum(g["sum"]["subrequests"] for g in groups),
                "errors": sum(g["sum"]["errors"] for g in groups),
                "cpu_time_p50_us": max((g["quantiles"]["cpuTimeP50"] for g in groups), default=None),
                "cpu_time_p99_us": max((g["quantiles"]["cpuTimeP99"] for g in groups), default=None)}
    except (KeyError, TypeError, IndexError):
        return {"unavailable": f"GraphQL HTTP {status}"}


def summarize(rows, args):
    operations = {}
    for row in rows:
        group = operations.setdefault(classify(row["query"]), {"executions": 0, "rows_read": 0, "rows_written": 0, "queries": []})
        read, written, count = int(row["totalRowsRead"]), int(row["totalRowsWritten"]), int(row["numberOfTimesRun"])
        group["executions"] += count
        group["rows_read"] += read
        group["rows_written"] += written
        group["queries"].append({"query": " ".join(row["query"].split())[:160], "executions": count, "rows_read": read, "rows_written": written})
    units = {
        "sign_ins": args.members, "app_requests": args.members * args.app_requests * (args.refreshes + 1),
        "refreshes": args.members * args.refreshes, "session_lists": args.members,
    }
    for name, group in operations.items():
        divisor = units.get(COUNT.get(name, ""))
        if divisor:
            group["rows_read_per_step"] = group["rows_read"] / divisor
            group["rows_written_per_step"] = group["rows_written"] / divisor
    return operations, units


def projection(operations):
    read = written = 0.0
    for name, group in operations.items():
        if name in COUNT and "rows_read_per_step" in group:
            read += group["rows_read_per_step"] * MODEL[COUNT[name]]
            written += group["rows_written_per_step"] * MODEL[COUNT[name]]
    return {"rows_read": read, "rows_written": written,
            "usd": read * D1_READ_USD_PER_MILLION / 1e6 + written * D1_WRITE_USD_PER_MILLION / 1e6}


def discovery_ready(origin):
    """Probe the public discovery document without sending any credential."""
    try:
        with urllib.request.urlopen(f"{origin}/.well-known/openid-configuration", timeout=15) as response:
            return response.status == 200 and json.load(response).get("issuer") == origin
    except (OSError, ValueError):
        return False


def hosted(args):
    # Keep the plan inside the 5,000-row cap before any resource exists: about
    # 3 seed rows, 14 code-grant rows and 15 per refresh for each member.
    planned = args.members * (3 + 14 + 15 * args.refreshes) + 200
    if not 1 <= args.members <= 40 or planned > 5000:
        raise SystemExit(f"Plan of about {planned} D1 rows is outside the 5,000-row test cap")
    worker_dir = Path(args.worker_dir).resolve()
    sha = subprocess.check_output(["git", "rev-parse", "HEAD"], cwd=worker_dir, text=True).strip()
    _, host = cloudflare("GET", "workers/subdomain")
    subdomain = host.get("subdomain", "")
    if not re.fullmatch(r"[a-z0-9-]+", subdomain):
        raise RuntimeError("Cloudflare account has no workers.dev subdomain")
    name = f"ts-riaklo-{args.key}-api"
    origin = f"https://{name}.{subdomain}.workers.dev"
    config = site_config(worker_dir, args.key, origin, sha)
    database = config["d1_databases"][0]
    script = f"workers/scripts/{name}"
    if cloudflare("GET", f"{script}/settings", statuses=(200, 404))[0] != 404:
        raise RuntimeError("The footprint Worker name is already in use")
    _, created = cloudflare("POST", "d1/database", {"name": database["database_name"]}, statuses=(200, 201))
    database_id = str(uuid.UUID(created["uuid"]))
    db_path = f"d1/database/{database_id}"
    report = {"label": args.label, "sha": sha, "members": args.members,
              "app_requests": args.app_requests, "refreshes": args.refreshes}
    try:
        with tempfile.TemporaryDirectory(prefix="footprint-") as directory:
            directory = Path(directory)
            database["database_id"] = database_id
            config_path = directory / "wrangler.json"
            config_path.write_text(json.dumps(config))
            cookies, sql = seed_sql(args.members)
            (directory / "seed.sql").write_text(sql)
            secrets_file = directory / "secrets.json"
            secrets_file.touch(mode=0o600)
            secrets_file.write_text(json.dumps({"OIDC_SIGNING_KEY": signing_key()}))
            wrangler(worker_dir, config_path, "d1", "migrations", "apply", "ACCOUNTS_DB", "--remote")
            wrangler(worker_dir, config_path, "d1", "execute", "ACCOUNTS_DB", "--remote", "--file", directory / "seed.sql")
            wrangler(worker_dir, config_path, "deploy", "--no-bundle", "--secrets-file", secrets_file)
            for _ in range(24):
                if discovery_ready(origin):
                    break
                time.sleep(5)
            else:
                raise RuntimeError("The footprint site did not publish its discovery document")
            started = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(time.time() - 60))
            counts, seconds = journeys(origin, cookies, args, directory)
            ended = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(time.time() + 60))
            report["journey_requests"] = counts
            report["journey_seconds"] = round(seconds)
            rows = insights(worker_dir, config_path, database["database_name"], time.monotonic() + 15 * 60)
            report["d1_queries"] = [row for row in rows if classify(row["query"]) != "setup"]
            report["operations"], report["step_counts"] = summarize(rows, args)
            report["member_month"] = projection(report["operations"])
            written = sum(int(row["totalRowsWritten"]) for row in rows)
            report["d1_rows_written_total"] = written
            if written > 5000:
                raise RuntimeError(f"The site wrote {written} D1 rows, above the 5,000-row test cap")
            report["workers"] = invocation_stats(name, started, ended)
    finally:
        try:
            cloudflare("DELETE", script, statuses=(200, 204, 404))
        finally:
            cloudflare("DELETE", db_path, statuses=(200, 204, 404))
        cloudflare("GET", f"{script}/settings", statuses=(404,))
        cloudflare("GET", db_path, statuses=(404,))
        note(f"Deleted the {args.label} footprint Worker and D1 database.")
    Path(args.out).write_text(json.dumps(report, indent=2))
    note(f"Measured {args.label} at {sha}: {report['member_month']}")


def compare(args):
    before, after = (json.loads(Path(path).read_text()) for path in (args.before, args.after))
    lines = [
        f"### Core footprint, {before['members']} synthetic members "
        f"(app requests per sign-in {before['app_requests']}, refreshes {before['refreshes']})",
        "", f"Before `{before['sha'][:9]}`, after `{after['sha'][:9]}`. Cloudflare D1 insights on isolated workers.dev sites.", "",
        "| Step | Rows read before | after | Rows written before | after |", "| --- | ---: | ---: | ---: | ---: |",
    ]
    for name in sorted(set(before["operations"]) | set(after["operations"])):
        old, new = before["operations"].get(name, {}), after["operations"].get(name, {})
        lines.append(f"| {name} | {old.get('rows_read', 0)} | {new.get('rows_read', 0)} | {old.get('rows_written', 0)} | {new.get('rows_written', 0)} |")
    lines += ["", "Per active member-month (model: " + json.dumps(MODEL) + "):", "",
              "| | Rows read | Rows written | D1 USD |", "| --- | ---: | ---: | ---: |"]
    for label, report in (("before", before), ("after", after)):
        month = report["member_month"]
        lines.append(f"| {label} | {month['rows_read']:.0f} | {month['rows_written']:.0f} | {month['usd']:.5f} |")
    lines += ["", "Workers (requests, subrequests, CPU p50/p99 microseconds):", ""]
    for label, report in (("before", before), ("after", after)):
        lines.append(f"- {label}: {json.dumps(report.get('workers'))}")
    note("\n".join(lines))


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    sub = parser.add_subparsers(dest="command", required=True)
    for command in ("local", "hosted"):
        p = sub.add_parser(command)
        p.add_argument("--worker-dir", default=str(API), help="workers/api directory of the build to measure")
        p.add_argument("--key", required=command == "hosted", default="footprintlocal")
        p.add_argument("--label", default="run")
        p.add_argument("--members", type=int, default=20)
        p.add_argument("--app-requests", type=int, default=5)
        p.add_argument("--refreshes", type=int, default=2)
        p.add_argument("--pace-ms", type=int, default=1100)
        p.add_argument("--out", default="footprint.json")
    c = sub.add_parser("compare")
    c.add_argument("before")
    c.add_argument("after")
    args = parser.parse_args()
    {"local": local, "hosted": hosted, "compare": compare}[args.command](args)


if __name__ == "__main__":
    main()
