"""Find the shared core API's performance ceiling with concurrent synthetic members.

`local` runs a short load against a local Worker to prove the harness (billing
reads are off there: billing test routes only serve workers.dev test hosts).
`hosted` deploys one isolated workers.dev site with its own D1 database, signs a
pool of synthetic members in, runs `--concurrency` virtual members against core
auth and billing reads for `--duration` seconds, reads D1 query insights and
Workers analytics, then deletes the site. `compare` renders hosted reports as one
before/after table. Synthetic data only.

The cloud D1 cap is 5,000 written rows per database, so the pool is small and
each pool member is shared by several virtual members: a pool of 100 members
serves 1,000 concurrent virtual members at about 10 per member. Per-member rate
limits are raised on the test site only, so one load generator address does not
look like thousands of members from one address.
"""
import argparse
from contextlib import contextmanager
import json
import os
from pathlib import Path
import re
import secrets
import socket
import subprocess
import tempfile
import time
import uuid

from deploy_core_api import API, ROOT, cloudflare
from footprint import (
    CLIENT, REDIRECT, classify, discovery_ready, insights, invocation_stats, note,
    seed_sql, signing_key, site_config, wrangler,
)

JOURNEY = API / "tests/load-journey.mjs"
CATALOG = ROOT / "crates/core/tests/fixtures/billing-test-mode.json"
ROW_CAP = 5000
# D1 counts one written row per index touched, so these are deliberately high:
# a seeded member writes about 10 rows and a code-grant sign-in about 17.
SEED_ROWS = 11
SIGN_IN_ROWS = 28
MAX_POOL = 100
RATE_LIMIT = 1_000_000
# Access tokens last five minutes and this run does not refresh them.
MAX_DURATION = 200


def planned_rows(pool, duration):
    """Upper bound on D1 rows written: seeds, sign-ins, five-minute session touches."""
    touches = pool * (duration // 300 + 1)
    return pool * (SEED_ROWS + SIGN_IN_ROWS) + touches + 300


def load_config(worker_dir, key, origin, sha):
    """The core auth test site plus billing test routes and test-site rate limits."""
    config = site_config(worker_dir, key, origin, sha)
    config["vars"].update(
        BILLING_TEST_ENABLED="true", PAID_BILLING_ENABLED="true",
        BILLING_CATALOG=CATALOG.read_text(),
    )
    required = config.setdefault("secrets", {}).setdefault("required", [])
    for name in ("STRIPE_TEST_SECRET_KEY", "STRIPE_WEBHOOK_SECRET"):
        if name not in required:
            required.append(name)
    for limiter in config.get("ratelimits", []):
        limiter["simple"]["limit"] = RATE_LIMIT
    return config


def run_load(origin, cookies, args, directory, env=None):
    config = directory / "load.json"
    config.write_text(json.dumps({
        "origin": origin, "client": CLIENT, "redirect": REDIRECT, "cookies": cookies,
        "concurrency": args.concurrency, "durationS": args.duration, "thinkMs": args.think_ms,
        "billing": not args.no_billing,
    }))
    out = subprocess.run(["node", JOURNEY, config], capture_output=True, text=True, env=env)
    if out.returncode:
        raise RuntimeError(f"The load run failed: {out.stderr[-1500:]}")
    return json.loads(out.stdout)


def rank_queries(rows, limit=10):
    """D1 statements ranked by rows read plus written, setup statements left out."""
    ranked = []
    for row in rows:
        if classify(row["query"]) == "setup":
            continue
        read, written = int(row.get("totalRowsRead", 0)), int(row.get("totalRowsWritten", 0))
        ranked.append({
            "query": " ".join(row["query"].split())[:240], "runs": int(row.get("numberOfTimesRun", 0)),
            "rows_read": read, "rows_written": written,
        })
    return sorted(ranked, key=lambda r: r["rows_read"] + 10 * r["rows_written"], reverse=True)[:limit]


@contextmanager
def hosted_site(args):
    """One workers.dev Worker and D1 database, always deleted on exit."""
    planned = planned_rows(args.pool, args.duration)
    if not 1 <= args.pool <= MAX_POOL or not 10 <= args.duration <= MAX_DURATION or planned > ROW_CAP:
        raise SystemExit(f"Plan of about {planned} D1 rows is outside the {ROW_CAP}-row test cap")
    worker_dir = Path(args.worker_dir).resolve()
    sha = subprocess.check_output(["git", "rev-parse", "HEAD"], cwd=worker_dir, text=True).strip()
    _, host = cloudflare("GET", "workers/subdomain")
    subdomain = host.get("subdomain", "")
    if not re.fullmatch(r"[a-z0-9-]+", subdomain):
        raise RuntimeError("Cloudflare account has no workers.dev subdomain")
    name = f"ts-riaklo-{args.key}-api"
    origin = f"https://{name}.{subdomain}.workers.dev"
    config = load_config(worker_dir, args.key, origin, sha)
    database = config["d1_databases"][0]
    script = f"workers/scripts/{name}"
    if cloudflare("GET", f"{script}/settings", statuses=(200, 404))[0] != 404:
        raise RuntimeError("The load test Worker name is already in use")
    _, created = cloudflare("POST", "d1/database", {"name": database["database_name"]}, statuses=(200, 201))
    database_id = str(uuid.UUID(created["uuid"]))
    db_path = f"d1/database/{database_id}"
    try:
        with tempfile.TemporaryDirectory(prefix="load-ceiling-") as directory:
            directory = Path(directory)
            database["database_id"] = database_id
            config_path = directory / "wrangler.json"
            config_path.write_text(json.dumps(config))
            cookies, sql = seed_sql(args.pool)
            (directory / "seed.sql").write_text(sql)
            secrets_file = directory / "secrets.json"
            secrets_file.touch(mode=0o600)
            secrets_file.write_text(json.dumps({
                "OIDC_SIGNING_KEY": signing_key(),
                "STRIPE_TEST_SECRET_KEY": f"sk_test_{secrets.token_hex(24)}",
                "STRIPE_WEBHOOK_SECRET": f"whsec_{secrets.token_hex(24)}",
            }))
            wrangler(worker_dir, config_path, "d1", "migrations", "apply", "ACCOUNTS_DB", "--remote")
            wrangler(worker_dir, config_path, "d1", "execute", "ACCOUNTS_DB", "--remote", "--file", directory / "seed.sql")
            wrangler(worker_dir, config_path, "deploy", "--no-bundle", "--secrets-file", secrets_file)
            for _ in range(24):
                if discovery_ready(origin):
                    break
                time.sleep(5)
            else:
                raise RuntimeError("The load test site did not publish its discovery document")
            yield {
                "name": name, "sha": sha, "origin": origin, "cookies": cookies, "directory": directory,
                "worker_dir": worker_dir, "config_path": config_path, "database": database["database_name"],
            }
    finally:
        try:
            cloudflare("DELETE", script, statuses=(200, 204, 404))
        finally:
            cloudflare("DELETE", db_path, statuses=(200, 204, 404))
        cloudflare("GET", f"{script}/settings", statuses=(404,))
        cloudflare("GET", db_path, statuses=(404,))
        note(f"Deleted the {args.label} load test Worker and D1 database.")


def hosted(args):
    report = {"label": args.label, "pool": args.pool, "concurrency": args.concurrency,
              "duration_s": args.duration, "think_ms": args.think_ms}
    with hosted_site(args) as site:
        report["sha"] = site["sha"]
        started = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(time.time() - 60))
        report["load"] = run_load(site["origin"], site["cookies"], args, site["directory"])
        ended = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(time.time() + 60))
        rows = insights(site["worker_dir"], site["config_path"], site["database"], time.monotonic() + 15 * 60)
        written = sum(int(row["totalRowsWritten"]) for row in rows)
        read = sum(int(row["totalRowsRead"]) for row in rows)
        # Per-request figures leave migration and seed statements out.
        steady = [row for row in rows if classify(row["query"]) != "setup"]
        requests = max(report["load"]["requests"], 1)
        report["d1"] = {
            "rows_written_total": written, "rows_read_total": read,
            "rows_read_per_request": round(sum(int(row["totalRowsRead"]) for row in steady) / requests, 2),
            "rows_written_per_request": round(sum(int(row["totalRowsWritten"]) for row in steady) / requests, 3),
            "top_queries": rank_queries(rows),
        }
        if written > ROW_CAP:
            raise RuntimeError(f"The site wrote {written} D1 rows, above the {ROW_CAP}-row test cap")
        report["workers"] = invocation_stats(site["name"], started, ended)
    Path(args.out).write_text(json.dumps(report, indent=2))
    note(f"Measured {args.label}: {json.dumps(summary(report), sort_keys=True)}")
    # 4xx under load means a broken run (expired token, auth or limit fault), so its
    # latencies would look faster, not slower. Fail it after the report is saved.
    if report["load"]["client_errors"]:
        raise SystemExit(f"{args.label}: {report['load']['client_errors']} requests returned 4xx; the run is not comparable")


def local(args):
    from footprint import WRANGLER
    worker_dir = Path(args.worker_dir).resolve()
    with tempfile.TemporaryDirectory(prefix="load-ceiling-local-") as directory:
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
        cookies, sql = seed_sql(args.pool)
        (directory / "seed.sql").write_text(sql)
        wrangler(worker_dir, config_path, "d1", "execute", "ACCOUNTS_DB", "--local", *persist, "--file", directory / "seed.sql")
        env_file = directory / "fixture.env"
        env_file.write_text(f"OIDC_SIGNING_KEY={signing_key()}\n")
        env = {**os.environ, "NODE_TLS_REJECT_UNAUTHORIZED": "0", "WRANGLER_SEND_METRICS": "false"}
        args.no_billing = True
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
                result = run_load(origin, cookies, args, directory, env)
                note(f"Local load passed: {json.dumps(summary({'load': result}), sort_keys=True)}")
                Path(args.out).write_text(json.dumps({"label": args.label, "load": result}, indent=2))
            except Exception:
                log.seek(0)
                print(log.read()[-6000:])
                raise
            finally:
                proc.terminate()
                proc.wait(timeout=10)


def summary(report):
    load = report["load"]
    workers = report.get("workers", {})
    d1 = report.get("d1", {})
    return {
        "requests": load["requests"], "rps": load["requests_per_second"], "server_errors": load["server_errors"],
        "client_errors": load["client_errors"],
        "p50_ms": load["p50_ms"], "p95_ms": load["p95_ms"], "p99_ms": load["p99_ms"],
        "cpu_p50_ms": cpu_ms(workers.get("cpu_time_p50_us")), "cpu_p99_ms": cpu_ms(workers.get("cpu_time_p99_us")),
        "d1_rows_read": d1.get("rows_read_total"), "d1_rows_written": d1.get("rows_written_total"),
    }


def cpu_ms(microseconds):
    return None if microseconds is None else round(microseconds / 1000, 2)


def fmt(value):
    return "n/a" if value is None else str(value)


def compare(args):
    """One table: each report is a row, plus the per-route latency and top D1 statements."""
    reports = [json.loads(Path(path).read_text()) for path in args.reports]
    keys = ["requests", "rps", "server_errors", "client_errors", "p50_ms", "p95_ms", "p99_ms", "cpu_p50_ms", "cpu_p99_ms",
            "d1_rows_read", "d1_rows_written"]
    lines = ["| Run | Concurrency | " + " | ".join(keys) + " |", "|---|---|" + "---|" * len(keys)]
    for report in reports:
        values = summary(report)
        lines.append(f"| {report['label']} | {report['concurrency']} | " + " | ".join(fmt(values[k]) for k in keys) + " |")
    for report in reports:
        lines += ["", f"### {report['label']} per route", "", "| Route | Requests | p50 | p95 | p99 | Statuses |", "|---|---|---|---|---|---|"]
        for route, row in sorted(report["load"]["routes"].items()):
            lines.append(f"| {route} | {row['requests']} | {row['p50_ms']} | {row['p95_ms']} | {row['p99_ms']} | {json.dumps(row['statuses'])} |")
        lines += ["", f"### {report['label']} top D1 statements", "", "| Runs | Rows read | Rows written | Statement |", "|---|---|---|---|"]
        for query in report.get("d1", {}).get("top_queries", []):
            lines.append(f"| {query['runs']} | {query['rows_read']} | {query['rows_written']} | `{query['query'][:160].replace('|', '/')}` |")
    note("\n".join(lines))


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    sub = parser.add_subparsers(dest="command", required=True)
    for command, handler in (("local", local), ("hosted", hosted)):
        p = sub.add_parser(command)
        p.set_defaults(handler=handler)
        p.add_argument("--worker-dir", default=str(API), help="workers/api directory of the build to measure")
        p.add_argument("--key", required=command == "hosted", default="loadceilinglocal")
        p.add_argument("--label", default="run")
        p.add_argument("--pool", type=int, default=100, help="distinct synthetic members seeded and signed in")
        p.add_argument("--concurrency", type=int, default=200, help="concurrent virtual members")
        p.add_argument("--duration", type=int, default=120, help="seconds of load")
        p.add_argument("--think-ms", type=int, default=2000, help="mean pause between one virtual member's requests")
        p.add_argument("--no-billing", action="store_true")
        p.add_argument("--out", default="load.json")
    c = sub.add_parser("compare")
    c.set_defaults(handler=compare)
    c.add_argument("reports", nargs="+")
    args = parser.parse_args()
    args.handler(args)


if __name__ == "__main__":
    main()
