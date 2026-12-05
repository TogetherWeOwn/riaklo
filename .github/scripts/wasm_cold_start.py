"""Measure the shipped core API Worker's wasm size, cold start and warm CPU.

`local` runs the same request path against `wrangler dev --local` to prove the
harness (there is no platform startup time or CPU analytics locally). `hosted`
deploys one isolated workers.dev site with its own empty D1 database, then:

* records the raw and gzip -9 size of the built `index_bg.wasm`;
* deploys `--cold-runs` successive versions of the same Worker, each with a new
  `GIT_SHA` marker so every deploy is a new version, and records for each the
  platform-reported Worker Startup Time that Wrangler prints and the first
  request to the new version minus the median of the warm requests after it;
* sends sequential requests to the public discovery route, then runs a few
  synthetic member journeys (the /token route signs with ES256), and reads the
  Cloudflare Workers analytics CPU time quantiles for each phase.

The site is always deleted and then checked for absence. `compare` renders two
hosted reports as one before/after table. Synthetic data only.

Honest labels: Cloudflare's analytics API exposes only the p50 and p99 CPU time
quantiles, so no other CPU percentile is reported. Startup time is the
platform-reported figure from the Worker upload API as printed by Wrangler.
"""

import argparse
from contextlib import contextmanager
import gzip
import http.client
import json
import math
import os
from pathlib import Path
import re
import signal
import socket
import ssl
import statistics
import subprocess
import tempfile
import time
import urllib.error
import urllib.parse
import urllib.request
import uuid

from deploy_core_api import API, WRANGLER, cloudflare
from footprint import (
    insights, invocation_stats, journeys, note, seed_sql, signing_key, site_config,
)
from load_ceiling import RATE_LIMIT

KEY_PREFIX = "wasmsize"
USER_AGENT = "Core-WasmSize/1.0"
COLD_RUNS = 30
WARM_AFTER_COLD = 10
WARM_REQUESTS = 300
MEMBERS = 5
APP_REQUESTS = 3
REFRESHES = 1
# Analytics rows are bucketed by time. Phases are separated by more than a
# minute so each phase's query window holds only that phase's requests.
PHASE_GAP_S = 65
ROW_CAP = 5000
MAX_FAILED_RUNS = 5
MAX_FAILED_WARM_REQUESTS = 3
STARTUP_PATTERN = re.compile(r"Worker Startup Time:\s*(\d+(?:\.\d+)?)\s*ms")
UPLOAD_PATTERN = re.compile(r"Total Upload:\s*[0-9.,]+\s*[KMG]?i?B\s*/\s*gzip:\s*([0-9.,]+)\s*([KMG]?i?B)")
ANSI_PATTERN = re.compile(r"\x1b\[[0-9;?]*[ -/]*[@-~]")


def strip_ansi(text):
    return ANSI_PATTERN.sub("", text)


def percentile(values, q):
    """Linear interpolation between the closest ranks, q from 0 to 100."""
    data = sorted(values)
    if not data:
        raise ValueError("no values")
    rank = (len(data) - 1) * q / 100
    low, high = math.floor(rank), math.ceil(rank)
    return data[low] + (data[high] - data[low]) * (rank - low)


def stats(values):
    """Sample count, p50, p95, min and max, or None without samples."""
    values = [v for v in values if v is not None]
    if not values:
        return None
    return {
        "n": len(values), "p50": round(percentile(values, 50), 2), "p95": round(percentile(values, 95), 2),
        "min": round(min(values), 2), "max": round(max(values), 2),
    }


def parse_startup_ms(text):
    """The platform Worker Startup Time that `wrangler deploy` prints, or None.

    Wrangler 4 logs `Worker Startup Time: <n> ms` after the upload and logs
    nothing when the API returns no startup time, so a missing line is None.
    """
    found = STARTUP_PATTERN.findall(strip_ansi(text))
    return float(found[-1]) if found else None


def parse_upload_gzip_kib(text):
    """The gzip size Wrangler reports for the upload, in KiB, or None."""
    found = UPLOAD_PATTERN.findall(strip_ansi(text))
    if not found:
        return None
    number, unit = found[-1]
    scale = {"B": 1 / 1024, "KiB": 1, "MiB": 1024, "GiB": 1024 * 1024}.get(unit)
    try:
        return None if scale is None else round(float(number.replace(",", "")) * scale, 2)
    except ValueError:
        return None


def wasm_sizes(path):
    """Raw bytes and deterministic gzip -9 bytes (mtime 0) of a built module."""
    data = Path(path).read_bytes()
    if not data:
        raise RuntimeError(f"{path} is empty")
    return {"raw_bytes": len(data), "gzip9_bytes": len(gzip.compress(data, compresslevel=9, mtime=0))}


def planned_rows(members, refreshes):
    """Upper bound on D1 rows written: about 3 seed rows, 14 code-grant rows and
    15 per refresh for each member, plus the migrations (the footprint test's plan)."""
    return members * (3 + 14 + 15 * refreshes) + 200


def wasm_site_config(worker_dir, key, origin, sha, marker=None):
    """The auth test site for one build: workers.dev only, observability on."""
    if not re.fullmatch(KEY_PREFIX + r"[a-z0-9]{1,24}", key):
        raise RuntimeError(f"The site key must be {KEY_PREFIX} followed by lowercase letters or digits")
    config = site_config(worker_dir, key, origin, sha)
    if marker is not None:
        config["vars"]["GIT_SHA"] = marker
    for limiter in config.get("ratelimits", []):
        limiter["simple"]["limit"] = RATE_LIMIT
    if (config.get("workers_dev") is not True or config.get("preview_urls") is not False
            or config.get("routes") != [] or "route" in config or "custom_domain" in json.dumps(config)):
        raise RuntimeError("The wasm size site must use workers.dev only")
    return config


def http_get(url, context=None, timeout=20):
    """One request on a fresh connection: (status or None, body text, seconds)."""
    request = urllib.request.Request(url, headers={"User-Agent": USER_AGENT, "Cache-Control": "no-cache"})
    started = time.perf_counter()
    try:
        with urllib.request.urlopen(request, timeout=timeout, context=context) as response:
            status, body = response.status, response.read(65536)
    except urllib.error.HTTPError as error:
        status, body = error.code, error.read(65536)
    except (OSError, ValueError, http.client.HTTPException):
        return None, "", time.perf_counter() - started
    return status, body.decode(errors="replace"), time.perf_counter() - started


def serves_marker(status, body, marker):
    """True when /health answers from the version deployed with this marker."""
    if status != 200:
        return False
    try:
        return json.loads(body).get("sha") == marker
    except (ValueError, AttributeError):
        return False


def first_request_after_deploy(origin, marker, *, timeout=90, interval=0.5, context=None,
                               fetch=http_get, sleep=time.sleep, clock=time.monotonic):
    """Seconds taken by the first request answered by the new version, or None.

    The previous version can answer for a few seconds after a deploy, so poll
    /health until it echoes the new marker. The answer that does is the first
    request the new version served, and only its time is returned.
    """
    deadline = clock() + timeout
    while True:
        status, body, seconds = fetch(f"{origin}/health", context)
        if serves_marker(status, body, marker):
            return seconds
        if clock() >= deadline:
            return None
        sleep(interval)


def cold_run(origin, marker, warm_after, *, context=None, fetch=http_get, **poll):
    """The first request time to a new version and the warm median after it, in ms."""
    first = first_request_after_deploy(origin, marker, context=context, fetch=fetch, **poll)
    if first is None:
        return {"first_ms": None, "warm_median_ms": None, "cold_extra_ms": None}
    warm = []
    for _ in range(warm_after):
        status, body, seconds = fetch(f"{origin}/health", context)
        if serves_marker(status, body, marker):
            warm.append(seconds)
    median = statistics.median(warm) if len(warm) >= max(3, warm_after // 2) else None
    return {
        "first_ms": round(first * 1000, 2),
        "warm_median_ms": None if median is None else round(median * 1000, 2),
        "cold_extra_ms": None if median is None else round(max(0.0, first - median) * 1000, 2),
    }


def summarize_cold(runs):
    return {
        "startup_ms": stats([run.get("startup_ms") for run in runs]),
        "first_request_ms": stats([run.get("first_ms") for run in runs]),
        "cold_extra_ms": stats([run.get("cold_extra_ms") for run in runs]),
    }


def sequential_requests(origin, path, count, context=None, fetch=http_get):
    """Sequential GETs of one route: counts and client wall time quantiles in ms."""
    seconds, failures = [], 0
    for _ in range(count):
        status, _, elapsed = fetch(f"{origin}{path}", context)
        if status == 200:
            seconds.append(elapsed * 1000)
        else:
            failures += 1
    return {"path": path, "requests": count, "failures": failures, "client_wall_ms": stats(seconds)}


def settle_stats(name, start, end, expected, *, deadline_s=600, interval=30, fetch=invocation_stats,
                 sleep=time.sleep, clock=time.monotonic):
    """Cloudflare's Workers analytics for a window, once the request count is
    complete and two readings in a row agree. Bounded: at the deadline the last
    reading is returned with settled false."""
    deadline = clock() + deadline_s
    previous, reading = None, {"unavailable": "no reading taken"}
    while True:
        reading = fetch(name, start, end)
        complete = "unavailable" not in reading and reading.get("requests", 0) >= math.ceil(expected * 0.95)
        if complete and reading == previous:
            return {**reading, "expected_requests": expected, "settled": True}
        previous = reading
        if clock() >= deadline:
            return {**reading, "expected_requests": expected, "settled": False}
        sleep(interval)


def utc(seconds):
    return time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(seconds))


def window(started, ended):
    """Query window: the first minute bucket holding the phase to just after it."""
    return utc(started - started % 60), utc(ended + 1)


def report_problems(report):
    """Reasons the report is incomplete. A report with problems fails the run."""
    problems = []
    if report.get("error"):
        problems.append(f"run failed: {report['error']}")
    cold = report.get("cold") or {}
    startup = (cold.get("summary") or {}).get("startup_ms")
    wanted = math.ceil(0.8 * cold.get("requested", COLD_RUNS))
    if not startup:
        problems.append("Worker Startup Time could not be read from any deploy")
    elif startup["n"] < wanted:
        problems.append(f"Worker Startup Time was read for only {startup['n']} of {cold.get('requested')} deploys")
    for phase in ("warm_discovery", "warm_journey"):
        cpu = (report.get(phase) or {}).get("cpu") or {}
        if "unavailable" in cpu or not cpu.get("settled"):
            problems.append(f"{phase} CPU analytics were not settled")
    return problems


# ---- hosted site ---------------------------------------------------------

def confirm_gone(path, *, attempts=6, wait=5, sleep=time.sleep):
    for attempt in range(attempts):
        status, _ = cloudflare("GET", path, statuses=(200, 404))
        if status != 200:
            return
        if attempt + 1 < attempts:
            sleep(wait)
    raise RuntimeError(f"{path} still exists after deletion")


def delete_resource(path, *, attempts=3, wait=5, sleep=time.sleep):
    for attempt in range(attempts):
        try:
            cloudflare("DELETE", path, statuses=(200, 204, 404))
            return
        except RuntimeError:
            if attempt + 1 == attempts:
                raise
            sleep(wait)


@contextmanager
def hosted_site(args, sleep=time.sleep):
    """One workers.dev Worker and D1 database. A name already in use is refused
    before anything is created; what this run creates is always deleted on exit
    and then checked for absence."""
    members = args.members
    planned = planned_rows(members, REFRESHES)
    if not 1 <= members <= 10 or planned > 1000 or not 1 <= args.cold_runs <= 40 or not 10 <= args.warm_requests <= 500:
        raise SystemExit(f"Plan of about {planned} D1 rows or the run counts are outside the test limits")
    worker_dir = Path(args.worker_dir).resolve()
    wasm_path = worker_dir / "build/index_bg.wasm"
    if not wasm_path.is_file():
        raise SystemExit(f"{wasm_path} is missing; build the Worker first")
    sha = subprocess.check_output(["git", "rev-parse", "HEAD"], cwd=worker_dir, text=True).strip()
    _, host = cloudflare("GET", "workers/subdomain")
    subdomain = (host or {}).get("subdomain", "")
    if not re.fullmatch(r"[a-z0-9-]+", subdomain):
        raise RuntimeError("Cloudflare account has no workers.dev subdomain")
    config = wasm_site_config(worker_dir, args.key, "https://placeholder.invalid", sha)
    name = config["name"]
    origin = f"https://{name}.{subdomain}.workers.dev"
    config = wasm_site_config(worker_dir, args.key, origin, sha)
    database = config["d1_databases"][0]
    script = f"workers/scripts/{name}"
    if cloudflare("GET", f"{script}/settings", statuses=(200, 404))[0] != 404:
        raise RuntimeError("The wasm size Worker name is already in use")
    _, existing = cloudflare("GET", f"d1/database?name={urllib.parse.quote(database['database_name'])}")
    if any(row.get("name") == database["database_name"] for row in existing or []):
        raise RuntimeError("The wasm size D1 database name is already in use")
    db_path = None
    try:
        _, created = cloudflare("POST", "d1/database", {"name": database["database_name"]}, statuses=(200, 201))
        database_id = str(uuid.UUID(created["uuid"]))
        db_path = f"d1/database/{database_id}"
        with tempfile.TemporaryDirectory(prefix="wasm-size-") as directory:
            directory = Path(directory)
            database["database_id"] = database_id
            config_path = directory / "wrangler.json"
            config_path.write_text(json.dumps(config))
            cookies, sql = seed_sql(members)
            (directory / "seed.sql").write_text(sql)
            secrets_file = directory / "secrets.json"
            secrets_file.touch(mode=0o600)
            secrets_file.write_text(json.dumps({"OIDC_SIGNING_KEY": signing_key()}))
            run_wrangler(worker_dir, config_path, "d1", "migrations", "apply", "ACCOUNTS_DB", "--remote")
            run_wrangler(worker_dir, config_path, "d1", "execute", "ACCOUNTS_DB", "--remote", "--file", directory / "seed.sql")
            yield {
                "name": name, "sha": sha, "origin": origin, "cookies": cookies, "directory": directory,
                "worker_dir": worker_dir, "config": config, "config_path": config_path,
                "secrets_file": secrets_file, "database": database["database_name"], "wasm_path": wasm_path,
            }
    finally:
        # A cancelled job sends SIGINT and then SIGTERM a few seconds later. Cleanup must
        # finish, so ignore both from here on.
        for number in (signal.SIGINT, signal.SIGTERM):
            try:
                signal.signal(number, signal.SIG_IGN)
            except ValueError:  # not the main thread
                pass
        problems = []
        for path in (script, db_path):
            if path:
                try:
                    delete_resource(path, sleep=sleep)
                except Exception as error:  # keep deleting the rest, report at the end
                    problems.append(f"could not delete {path}: {error}")
        for path in (script + "/settings", db_path):
            if path:
                try:
                    confirm_gone(path, sleep=sleep)
                except Exception as error:
                    problems.append(str(error))
        if problems:
            raise RuntimeError("; ".join(problems))
        note(f"Deleted the {args.label} wasm size Worker and D1 database.")


def run_wrangler(worker_dir, config_path, *wrangler_args, **kwargs):
    kwargs.setdefault("check", True)
    return subprocess.run([WRANGLER, *wrangler_args, "--config", config_path], cwd=worker_dir, **kwargs)


def deploy_version(site, marker):
    """Deploy the built Worker as a new version tagged with the marker and
    return Wrangler's combined output (without ANSI colour)."""
    site["config"]["vars"]["GIT_SHA"] = marker
    site["config_path"].write_text(json.dumps(site["config"]))
    env = {**os.environ, "NO_COLOR": "1", "FORCE_COLOR": "0", "WRANGLER_SEND_METRICS": "false"}
    result = subprocess.run(
        [WRANGLER, "deploy", "--no-bundle", "--config", site["config_path"], "--secrets-file", site["secrets_file"]],
        cwd=site["worker_dir"], capture_output=True, text=True, env=env, timeout=300,
    )
    output = strip_ansi(result.stdout + "\n" + result.stderr)
    if result.returncode:
        raise RuntimeError(f"wrangler deploy failed ({result.returncode}): {output[-1200:]}")
    return output


def measure_site(site, report, args, context=None):
    """All hosted phases. The report is filled in as each phase completes."""
    origin = site["origin"]
    report["wasm"] = wasm_sizes(site["wasm_path"])
    # A first deploy creates the Worker and its workers.dev name, which can take
    # a while to resolve, so it is not one of the measured runs.
    deploy_version(site, f"{site['sha'][:12]}.prime")
    if first_request_after_deploy(origin, f"{site['sha'][:12]}.prime", timeout=240, interval=5, context=context) is None:
        raise RuntimeError("The wasm size site did not serve its first version")
    cold = report["cold"] = {"requested": args.cold_runs, "runs": []}
    failures = 0
    for index in range(1, args.cold_runs + 1):
        marker = f"{site['sha'][:12]}.cold{index:02d}"
        entry = {"run": index}
        try:
            output = deploy_version(site, marker)
            entry["startup_ms"] = parse_startup_ms(output)
            if index == 1:
                report["wasm"]["upload_gzip_kib"] = parse_upload_gzip_kib(output)
            entry.update(cold_run(origin, marker, WARM_AFTER_COLD, context=context))
        except (RuntimeError, subprocess.SubprocessError) as error:
            entry["error"] = str(error)[-300:]
            failures += 1
            if failures > MAX_FAILED_RUNS:
                cold["runs"].append(entry)
                cold["summary"] = summarize_cold(cold["runs"])
                raise RuntimeError(f"More than {MAX_FAILED_RUNS} cold start runs failed")
        cold["runs"].append(entry)
    cold["summary"] = summarize_cold(cold["runs"])
    note(f"{args.label}: {args.cold_runs} deploys, startup {cold['summary']['startup_ms']}, cold extra {cold['summary']['cold_extra_ms']}")

    time.sleep(PHASE_GAP_S)
    disc_start = time.time()
    discovery = report["warm_discovery"] = sequential_requests(origin, "/.well-known/openid-configuration", args.warm_requests, context)
    disc_end = time.time()
    if discovery["failures"] > MAX_FAILED_WARM_REQUESTS:
        raise RuntimeError(f"{discovery['failures']} of {args.warm_requests} discovery requests failed")
    time.sleep(PHASE_GAP_S)
    journey_args = argparse.Namespace(app_requests=APP_REQUESTS, refreshes=REFRESHES, pace_ms=0)
    journey_start = time.time()
    counts, seconds = journeys(origin, site["cookies"], journey_args, site["directory"])
    journey_end = time.time()
    journey_requests = sum(counts.values())
    report["warm_journey"] = {"members": args.members, "requests": journey_requests, "seconds": round(seconds, 1), "counts": counts}
    report["warm_discovery"]["cpu"] = settle_stats(site["name"], *window(disc_start, disc_end), args.warm_requests)
    report["warm_journey"]["cpu"] = settle_stats(site["name"], *window(journey_start, journey_end), journey_requests)
    try:
        rows = insights(site["worker_dir"], site["config_path"], site["database"], time.monotonic() + 8 * 60)
        report["d1_rows_written_total"] = sum(int(row["totalRowsWritten"]) for row in rows)
    except (subprocess.SubprocessError, ValueError, KeyError, OSError) as error:
        report["d1_rows_written_total"] = None
        report["d1_rows_note"] = f"D1 insights unavailable: {str(error)[-120:]}"
    written = report["d1_rows_written_total"]
    if written is not None and written > ROW_CAP:
        raise RuntimeError(f"The site wrote {written} D1 rows, above the {ROW_CAP}-row test cap")


def terminate(signum, frame):
    # A cancelled job gets SIGINT, then SIGTERM; raising lets the cleanup in hosted_site run.
    raise KeyboardInterrupt(f"signal {signum}")


def hosted(args):
    signal.signal(signal.SIGTERM, terminate)
    signal.signal(signal.SIGINT, terminate)
    report = {"label": args.label, "key": args.key, "members": args.members,
              "planned_d1_rows": planned_rows(args.members, REFRESHES), "warm_requests": args.warm_requests}
    try:
        with hosted_site(args) as site:
            report["sha"] = site["sha"]
            measure_site(site, report, args)
    except BaseException as error:
        report["error"] = f"{type(error).__name__}: {str(error)[-300:]}"
        Path(args.out).write_text(json.dumps(report, indent=2))
        raise
    problems = report_problems(report)
    if problems:
        report["error"] = "; ".join(problems)
    Path(args.out).write_text(json.dumps(report, indent=2))
    note(f"Measured {args.label} at {report['sha']}: wasm {report['wasm']}")
    if problems:
        raise SystemExit(f"{args.label}: incomplete measurement: " + "; ".join(problems))


# ---- local smoke ---------------------------------------------------------

def stop(proc):
    if proc.poll() is None:
        os.killpg(proc.pid, signal.SIGTERM)
        try:
            proc.wait(timeout=10)
        except subprocess.TimeoutExpired:
            os.killpg(proc.pid, signal.SIGKILL)
            proc.wait(timeout=10)


def local(args):
    worker_dir = Path(args.worker_dir).resolve()
    context = ssl.create_default_context()
    context.check_hostname = False
    context.verify_mode = ssl.CERT_NONE
    with tempfile.TemporaryDirectory(prefix="wasm-size-local-") as directory:
        directory = Path(directory)
        with socket.socket() as sock:
            sock.bind(("127.0.0.1", 0))
            port = sock.getsockname()[1]
        origin = f"https://localhost:{port}"
        config = wasm_site_config(worker_dir, args.key, origin, "local")
        config["d1_databases"][0]["database_id"] = str(uuid.uuid4())
        config_path = directory / "wrangler.json"
        persist = ["--persist-to", directory / "state"]
        config_path.write_text(json.dumps(config))
        run_wrangler(worker_dir, config_path, "d1", "migrations", "apply", "ACCOUNTS_DB", "--local", *persist)
        cookies, sql = seed_sql(args.members)
        (directory / "seed.sql").write_text(sql)
        run_wrangler(worker_dir, config_path, "d1", "execute", "ACCOUNTS_DB", "--local", *persist, "--file", directory / "seed.sql")
        env_file = directory / "fixture.env"
        env_file.write_text(f"OIDC_SIGNING_KEY={signing_key()}\n")
        env = {**os.environ, "NODE_TLS_REJECT_UNAUTHORIZED": "0", "WRANGLER_SEND_METRICS": "false", "NO_COLOR": "1"}
        wasm = worker_dir / "build/index_bg.wasm"
        report = {"label": args.label, "sha": "local", "mode": "local", "members": args.members,
                  "warm_requests": args.warm_requests, "wasm": wasm_sizes(wasm)}
        cold = report["cold"] = {"requested": args.cold_runs, "runs": []}
        proc = None
        log = (directory / "local.log").open("w+")
        try:
            for index in range(1, args.cold_runs + 1):
                marker = f"local.cold{index:02d}"
                config["vars"]["GIT_SHA"] = marker
                config_path.write_text(json.dumps(config))
                if proc:
                    stop(proc)
                proc = subprocess.Popen(
                    [WRANGLER, "dev", "--local", "--config", config_path, "--local-protocol", "https",
                     "--ip", "127.0.0.1", "--port", str(port), *persist, "--env-file", env_file,
                     "--show-interactive-dev-session=false"],
                    cwd=worker_dir, stdout=log, stderr=subprocess.STDOUT, env=env, start_new_session=True,
                )
                entry = {"run": index, "startup_ms": None}
                entry.update(cold_run(origin, marker, WARM_AFTER_COLD, context=context, timeout=90))
                cold["runs"].append(entry)
            cold["summary"] = summarize_cold(cold["runs"])
            discovery = report["warm_discovery"] = sequential_requests(origin, "/.well-known/openid-configuration", args.warm_requests, context)
            report["warm_discovery"]["cpu"] = {"unavailable": "local mode has no Cloudflare analytics"}
            journey_args = argparse.Namespace(app_requests=APP_REQUESTS, refreshes=REFRESHES, pace_ms=0)
            counts, seconds = journeys(origin, cookies, journey_args, directory, env)
            report["warm_journey"] = {"members": args.members, "requests": sum(counts.values()), "seconds": round(seconds, 1),
                                      "counts": counts, "cpu": {"unavailable": "local mode has no Cloudflare analytics"}}
            if discovery["failures"] or cold["summary"]["first_request_ms"] is None:
                raise RuntimeError(f"Local run was incomplete: {discovery['failures']} discovery failures")
        except Exception:
            log.seek(0)
            print(log.read()[-6000:])
            raise
        finally:
            if proc:
                stop(proc)
            log.close()
    Path(args.out).write_text(json.dumps(report, indent=2))
    note(f"Local wasm size harness passed: {json.dumps(report['cold']['summary'])} journey {report['warm_journey']['counts']}")


# ---- compare -------------------------------------------------------------

def fmt(value, digits=2):
    if value is None:
        return "n/a"
    return f"{value:,.0f}" if digits == 0 else f"{value:,.{digits}f}"


def delta(old, new, digits=2):
    if old is None or new is None:
        return "n/a"
    change = new - old
    percent = "n/a" if not old else f"{change / old * 100:+.1f}%"
    return f"{change:+,.{digits}f} ({percent})"


def pick(report, *path):
    for step in path:
        if not isinstance(report, dict) or step not in report:
            return None
        report = report[step]
    return report


def render(before, after):
    """One before/after markdown table with deltas."""
    rows = []

    def add(label, path, digits=2, count=None):
        old, new = pick(before, *path), pick(after, *path)
        text = [label, fmt(old, digits), fmt(new, digits), delta(old, new, digits)]
        if count:
            counts = []
            for report in (before, after):
                n = pick(report, *count)
                counts.append("n/a" if n is None else str(n))
            text[0] += f" (n={counts[0]} / {counts[1]})"
        rows.append("| " + " | ".join(text) + " |")

    add("wasm raw bytes", ("wasm", "raw_bytes"), 0)
    add("wasm gzip -9 bytes", ("wasm", "gzip9_bytes"), 0)
    add("Wrangler Total Upload gzip KiB (all uploaded modules)", ("wasm", "upload_gzip_kib"))
    for label, key in (("Worker Startup Time, platform-reported, ms", "startup_ms"),
                       ("First request after deploy minus warm median, ms (client wall, includes network)", "cold_extra_ms")):
        add(f"{label} p50", ("cold", "summary", key, "p50"), 2, ("cold", "summary", key, "n"))
        add(f"{label} p95", ("cold", "summary", key, "p95"), 2, ("cold", "summary", key, "n"))
    for label, phase in (("Warm CPU, discovery route", "warm_discovery"), ("Warm CPU, member journey routes", "warm_journey")):
        for quantile, key in (("p50", "cpu_time_p50_us"), ("p99", "cpu_time_p99_us")):
            old, new = (pick(r, phase, "cpu", key) for r in (before, after))
            old, new = (None if v is None else v / 1000 for v in (old, new))
            rows.append(f"| {label} {quantile}, ms (Cloudflare analytics) | {fmt(old, 3)} | {fmt(new, 3)} | {delta(old, new, 3)} |")
    add("D1 rows written (cap 5,000)", ("d1_rows_written_total",), 0)
    lines = [
        "### Core API wasm size, cold start and warm CPU",
        "",
        f"Before `{str(before.get('sha', 'unknown'))[:9]}`, after `{str(after.get('sha', 'unknown'))[:9]}`. "
        "Isolated workers.dev sites with their own D1 databases, deleted after the run.",
        "",
        "| Metric | Before | After | Change |", "| --- | ---: | ---: | ---: |", *rows, "",
        "Notes: gzip size is `gzip -9` with mtime 0 of the built `index_bg.wasm`. Startup time is the "
        "figure Wrangler prints from the Worker upload API for each of the deploys, one new version per deploy. "
        "The first-request figure is the client-measured time of the first request answered by the new version "
        "minus the median of the warm requests that follow it (clamped at 0), a secondary figure. "
        "CPU time is Cloudflare's `cpuTimeP50` and `cpuTimeP99` (the analytics API exposes only these quantiles) "
        "for sequential discovery requests and for a few synthetic member journeys, each in its own time window; "
        "the journey p99 is over a small sample.",
    ]
    for label, report in (("before", before), ("after", after)):
        for phase in ("warm_discovery", "warm_journey"):
            cpu = pick(report, phase, "cpu") or {}
            if "unavailable" in cpu:
                lines.append(f"- {label} {phase} CPU analytics unavailable: {cpu['unavailable']}")
            elif cpu and not cpu.get("settled"):
                lines.append(f"- {label} {phase} CPU analytics had not settled at the deadline "
                             f"({cpu.get('requests')} of {cpu.get('expected_requests')} requests counted).")
            elif cpu and cpu.get("requests", 0) > 1.5 * cpu.get("expected_requests", 0):
                lines.append(f"- {label} {phase} CPU window counted {cpu['requests']} requests for "
                             f"{cpu['expected_requests']} sent, so it may include other traffic.")
        if not pick(report, "cold", "summary", "startup_ms"):
            lines.append(f"- {label}: Worker Startup Time could not be read from any deploy (failed closed).")
        if report.get("error"):
            lines.append(f"- {label}: incomplete run: {report['error']}")
    return "\n".join(lines)


def compare(args):
    before, after = (json.loads(Path(path).read_text()) for path in (args.before, args.after))
    text = render(before, after)
    if args.out:
        Path(args.out).write_text(text + "\n")
    note(text)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    sub = parser.add_subparsers(dest="command", required=True)
    for command in ("local", "hosted"):
        p = sub.add_parser(command)
        p.add_argument("--worker-dir", default=str(API), help="workers/api directory of the build to measure")
        p.add_argument("--key", required=command == "hosted", default=KEY_PREFIX + "local")
        p.add_argument("--label", default="run")
        p.add_argument("--cold-runs", type=int, default=COLD_RUNS)
        p.add_argument("--warm-requests", type=int, default=WARM_REQUESTS)
        p.add_argument("--members", type=int, default=MEMBERS)
        p.add_argument("--out", default="wasm-size.json")
    c = sub.add_parser("compare")
    c.add_argument("before")
    c.add_argument("after")
    c.add_argument("--out", help="also write the markdown table to this file")
    args = parser.parse_args()
    {"local": local, "hosted": hosted, "compare": compare}[args.command](args)


if __name__ == "__main__":
    main()
