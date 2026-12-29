from datetime import datetime, timedelta
import json
import os
import re
from pathlib import Path
import sqlite3
import sys
import tomllib
import urllib.parse

WEB, API = "riaklo-core-web", "riaklo-core-api"
# What result_info can say of a deployment list that does not hold the whole history, or that nobody can tell does.
INCOMPLETE = {
    "a later page": {"page": 2, "total_pages": 3},
    "more pages": {"page": 1, "per_page": 3, "count": "rows", "total_pages": 3},
    "another count": {"count": 99},
    "another total": {"page": 1, "count": "rows", "total_count": 99},
    "a cursor": {"cursor": "next"},
    "a cursor to more": {"cursors": {"after": "next"}},
    "a cursor back": {"cursors": {"before": "last"}},
    "a full page without a total": {"page": 1, "per_page": "rows", "count": "rows"},
    "a count that is no number": {"count": "2"},
    "an unreadable note": "next",
}


def load():
    return json.loads(Path(os.environ["WORLD"]).read_text())


def save(world):
    Path(os.environ["WORLD"]).write_text(json.dumps(world))


def write(world, what):
    world["writes"].append(what)
    world.setdefault("reads_at_write", []).append(len(world["reads"]))
    save(world)


def fail_if(fault):
    if os.environ.get("FAULT") == fault:
        sys.exit(f"synthetic failure: {fault}")


def deployments(world, service):
    """Cloudflare's list for a Worker, newest first. The first entry serves. Each deployment has its own ID, so a
    rollback to an earlier version is a new deployment."""
    worker = world["workers"][service]
    if worker.get("deployments"):
        return worker["deployments"]
    sequence = world.get("sequence_of", {}).get(service, 0)
    at = (datetime(2026, 3, 1) + timedelta(seconds=sequence)).isoformat() + "Z"
    return [{"id": f"{service}@{worker['version']}#{sequence}", "created_on": at,
             "versions": worker.get("split") or [{"version_id": worker["version"], "percentage": 100}]},
            *world.setdefault("deployed", {}).get(service, [])]


def kept(worker):
    return {key: value for key, value in worker.items() if key not in ("version", "deployments", "split")}


def serve(world, service, version, split=None, **fields):
    """A new deployment of version takes all traffic, or the shares in split, and the one it replaces moves down
    the list."""
    # A Worker that was deleted starts a new list.
    world.setdefault("deployed", {})[service] = deployments(world, service) if service in world["workers"] else []
    world["sequence"] = world.get("sequence", 0) + 1
    world.setdefault("sequence_of", {})[service] = world["sequence"]
    world["workers"][service] = {**fields, "version": version, **({"split": split} if split else {})}


def tampered(world, service, rows):
    """The list as a provider with unclear history would return it: TAMPER is when|kind|service, and when is the
    upload or the put-back the list follows."""
    when, kind, name = os.environ.get("TAMPER", "||").split("|")
    last = (world["writes"] or [""])[-1]
    if when == "put back" and world.get("put back tried") == service:
        last = f"put back {'web' if service == WEB else 'api'}"
    after = {"upload": ("web upload", "api publish"), "put back": ("put back web", "put back api")}.get(when, ())
    if name != service or last not in after or ("web" in last) != (service == WEB) or len(rows) < 2:
        return rows
    rows = [dict(row) for row in rows]
    if kind == "reorder":
        at = 1 if len(rows) > 2 else 0
        rows[at], rows[at + 1] = rows[at + 1], rows[at]
    elif kind == "tie":
        rows[1]["created_on"] = rows[0]["created_on"]
    elif kind == "duplicate":
        rows.append({**rows[1], "created_on": "2026-01-01T00:00:00Z"})
    elif kind == "missing":
        rows = rows[:1]
    elif kind == "noupload":
        rows = [row for row in rows if not re.fullmatch(r"(web|api)-\d+", row["versions"][0]["version_id"])]
    elif kind == "undated":
        rows[1].pop("created_on")
    elif kind == "swapped":
        for row in rows[1:]:
            if len(row["versions"]) == 2:
                row["versions"] = [dict(v, percentage=100-v["percentage"]) for v in row["versions"]]
    elif kind == "reshuffled":
        # The same shares listed in another order, which is the same deployment.
        for row in rows:
            row["versions"] = row["versions"][::-1]
    elif kind == "redated":
        for row in rows[1:]:
            row["created_on"] = (datetime.fromisoformat(row["created_on"]) - timedelta(seconds=0.5)).isoformat()
    elif kind == "unsplit":
        rows[1]["versions"] = [{**rows[1]["versions"][0], "percentage": 60}]
    return rows


def paged(rows, query, said=None):
    """Cloudflare's answer to a deployment list request: the rows of the page it asks for, ten unless it asks for more,
    and what result_info says of them. said replaces that, and False leaves it out. The word "rows" in it is this
    page's number of rows.
    https://developers.cloudflare.com/api/resources/workers/subresources/scripts/subresources/deployments/methods/list/"""
    page, size = int(query.get("page", 1)), int(query.get("per_page", 10))
    shown = rows[(page - 1) * size:page * size]
    info = {"page": page, "per_page": size, "count": len(shown), "total_count": len(rows),
            "total_pages": -(-len(rows) // size)}
    if isinstance(said, dict):
        info = {key: len(shown) if value == "rows" else value for key, value in said.items()}
    elif said is not None:
        info = said or None
    return 200, {"result": {"deployments": shown}, "result_info": info}


def broken(world, service, when):
    """BROKEN is when|kind|service: the first answer at when, the list read after the upload or after the put-back or
    the put-back itself, fails. It returns the HTTP status kind names, times out, is cut short, is no envelope, is a
    partial list, one INCOMPLETE names or has no deployment ID, or its first deployment is null or a share short of
    100%. At post the put-back lands before its answer breaks, and at post unapplied it never lands."""
    point, kind, name = os.environ.get("BROKEN", "||").split("|")
    if (point, name) != (when, service) or world.get("broken"):
        return None
    world["broken"] = True
    save(world)
    if kind == "timeout":
        raise TimeoutError("read timed out")
    if kind == "cut":
        from http_client import IncompleteRead  # the copy that the script under test loaded
        raise IncompleteRead(b"{}", 10)
    if kind.isdigit() or kind == "envelope":
        return (int(kind), {}) if kind.isdigit() else (200, ["not an envelope"])
    if kind == "noid":
        return 200, {"result": None}
    if kind == "partial":
        return 200, {"result": [], "result_info": {"count": 0, "total_count": 1}}
    if kind in INCOMPLETE:
        return paged(deployments(world, service), {}, INCOMPLETE[kind])
    rows = [dict(row) for row in deployments(world, service)]
    if kind == "null":
        rows[0] = None
    else:
        first, *rest = rows[0]["versions"]
        rows[0]["versions"] = [dict(first, percentage=first["percentage"] - 1e-10), *rest]
    return 200, {"result": rows[0] if when == "post" else {"deployments": rows}}


def apply_sql(world, database_id, sql):
    if path := world["databases"].get(database_id, {}).get("sqlite"):
        with sqlite3.connect(path) as db:
            db.executescript(sql)


def drift(point, host=None):
    """DRIFT is point|kind|name, or several separated by ';'. Each happens once, at the first time its point is
    reached."""
    for spec in os.environ.get("DRIFT", "||").split(";"):
        wanted, kind, name = spec.split("|")
        if point == wanted and host in (None, name):
            change(spec, kind, name)


def change(spec, kind, name):
    world = load()
    if spec in world.setdefault("drifts", []):
        return
    world["drifts"].append(spec)
    world["drifted"] = True
    if kind == "owner":
        world["domains"][name] = "someone-else"
    elif kind == "detach":
        world["domains"].pop(name, None)
    elif kind == "dns":
        world["dns"][name] = ["CNAME"]
    elif kind == "route":
        world["routes"].append({"pattern": f"https://{name}/docs/*", "script": "someone-else"})
    elif kind == "routed":
        service, host = name.split("@")
        world["routes"].append({"pattern": f"https://{host}/*", "script": service})
    elif kind == "attached":
        service, host = name.split("@")
        world["domains"][host] = service
    elif kind in ("redeployed", "restored", "split", "newer"):
        service, _, host = name.partition("@")
        fields = kept(world["workers"].get(service, {}))
        if kind == "split":
            # A restore that sends a tenth of traffic to one version and the rest to another.
            serve(world, service, f"{service}-restored-b", split=[
                {"version_id": f"{service}-restored", "percentage": 10},
                {"version_id": f"{service}-restored-b", "percentage": 90}], **fields)
        else:
            serve(world, service, f"{service}-{'newer' if kind == 'newer' else 'restored'}", **fields)
        world["unreadable"] = [other for other in world["unreadable"] if other != service]
        if kind == "restored":
            world["domains"][host] = service
    elif kind == "lookup":
        world["lookups_fail"] = True
    elif kind == "unreadable":
        world["unreadable"].append(name)
    elif kind in ("rollback", "there and back"):
        now = world["workers"][name]
        serve(world, name, world["history"][name][-1], **kept(now))
        if kind == "there and back":
            serve(world, name, now["version"], **kept(now))
    elif kind == "incomplete":
        world["result_info"] = {"/deployments": INCOMPLETE[name]}
    elif kind == "rebind":
        world["workers"][API]["db"] = name
    # Traffic the changed Worker serves at once, such as a member's write to the accounts database.
    for database_id, sql in world.get("drift_sql", {}).items():
        apply_sql(world, database_id, sql)
    save(world)


def uploaded(world, service, version, **fields):
    if old := world["workers"].get(service, {}).get("version"):
        world["history"].setdefault(service, []).append(old)
    serve(world, service, version, **fields)
    output = os.environ.get("WRANGLER_OUTPUT_FILE_PATH")
    role = "web" if service == WEB else "api"
    if output and os.environ.get("FAULT") != f"unreported-{role}":
        reported = "" if os.environ.get("FAULT") == f"blank-{role}" else version
        with open(output, "a") as out:
            print(json.dumps({"type": "deploy", "version": 1, "worker_name": service, "version_id": reported}),
                  file=out)


def write_domain(host, service, replace_origin, replace_dns):
    drift("domain write", host)
    world = load()
    taken = world["domains"].get(host) not in (None, service)
    if (taken and not replace_origin) or (world["dns"].get(host) and not replace_dns):
        return 409, {}
    world["domains"][host] = service
    world["dns"].pop(host, None)
    write(world, f"attach {'web' if service == WEB else 'api'}")
    return 200, {"result": None}


def zone_of(pattern):
    host = pattern.lower().removeprefix("https://").removeprefix("http://").split("/")[0].lstrip("*.")
    return ".".join(host.split(".")[-2:])


READS = []


def http(method, url, token, body=None, ctype=None):
    if "--preflight" in sys.argv:
        READS.append(url)
        drift(f"read {len(READS)}")
    world = load()
    parts = urllib.parse.urlsplit(url)
    path = parts.path.split("/client/v4/")[1]
    query = dict(urllib.parse.parse_qsl(parts.query))
    path = path.removeprefix("accounts/account/")
    world["reads" if method == "GET" else "calls"].append(f"{method} {path} {token}")
    save(world)
    if token == os.environ.get("REJECTED"):
        return 401, {}
    info = next((info for key, info in world.get("result_info", {}).items() if key in url), None)

    def found(result):
        if not isinstance(info, dict):
            return 200, {"result": result, "result_info": info}
        rows = len(result) if isinstance(result, list) else None
        return 200, {"result": result, "result_info": {key: rows if value == "rows" else value
                                                       for key, value in info.items()}}

    if method == "PUT" and path.endswith("/domains/records"):
        service = path.split("/")[2]
        fail_if(f"attach-{'web' if service == WEB else 'api'}")
        (origin,) = body["origins"]
        return write_domain(origin["hostname"], service, body["override_existing_origin"],
                            body["override_existing_dns_record"])
    if path.startswith("workers/scripts/"):
        service = path.split("/")[2]
        worker = world["workers"].get(service)
        if not worker or (path.endswith("/deployments") and service in world["unreadable"]):
            return 404, {}
        if path.endswith("/settings"):
            return found({"bindings": [{"type": "d1", "name": "ACCOUNTS_DB", "id": worker["db"]}]})
        if method == "POST" and path.endswith("/deployments"):
            # What `wrangler versions deploy` sends: a new deployment of versions that already exist.
            world["put back tried"] = service
            save(world)
            if os.environ.get("FAULT") == f"put-back-{'web' if service == WEB else 'api'}":
                return 400, {}
            drift("put back")
            world = load()
            if answer := broken(world, service, "post unapplied"):
                return answer
            known = {row["version_id"] for deployment in deployments(world, service) for row in deployment["versions"]}
            rows = body["versions"]
            if any(row["version_id"] not in known for row in rows) or sum(row["percentage"] for row in rows) != 100:
                return 400, {}
            top = max(rows, key=lambda row: row["percentage"])["version_id"]
            serve(world, service, top, split=rows if len(rows) > 1 else None, **kept(world["workers"][service]))
            write(world, f"put back {'web' if service == WEB else 'api'}")
            return broken(world, service, "post") or (200, {"result": deployments(world, service)[0]})
        if (world["writes"] or [""])[-1].startswith("put back"):
            drift("after put back")
            world = load()
        if world.get("put back tried") == service and (answer := broken(world, service, "put back")):
            return answer
        if (world["writes"] or [""])[-1] == {WEB: "web upload", API: "api publish"}[service]:
            # The first read of a Worker's list after its upload: a change can land first, or the read can fail.
            if os.environ.get("FAULT") == f"list-after-upload-{'web' if service == WEB else 'api'}":
                return 500, {}
            drift("after upload", service)
            world = load()
            if answer := broken(world, service, "upload"):
                return answer
        return paged(tampered(world, service, deployments(world, service)), query, info)
    if path == "workers/domains":
        if world.get("lookups_fail"):
            return 503, {}
        rows = [{"hostname": host, "service": owner} for host, owner in world["domains"].items()]
        return found([row for row in rows if all(row[key] == value for key, value in query.items())])
    if path == "zones":
        return found([{"id": query["name"]}] if world["zones"] and query["name"].count(".") == 1 else [])
    if path.startswith("zones/") and path.endswith("/dns_records"):
        return found([{"type": kind} for kind in world["dns"].get(query["name"], [])])
    if path.startswith("zones/") and path.endswith("/workers/routes"):
        response = found([route for route in world["routes"] if zone_of(route["pattern"]) == path.split("/")[1]])
        if "--publish" in sys.argv:
            drift("publish routes read")
        return response
    if method == "POST" and path == "d1/database":
        fail_if("create")
        # A create can time out before or after it lands. The release sees the same answer either way.
        if os.environ.get("FAULT") == "create-timeout":
            raise TimeoutError("read timed out")
        database_id = "cccccccc-2222-4333-8444-555555555555"
        if database_id in world["databases"]:
            database_id = f"cccccccc-2222-4333-8444-{len(world['databases']):012d}"
        world["databases"][database_id] = {"name": body["name"], "applied": 0}
        write(world, "create database")
        if os.environ.get("FAULT") == "create-unanswered":
            raise TimeoutError("read timed out")
        return found({"uuid": database_id})
    if path == "d1/database":
        return found([{"uuid": key, "name": row["name"]} for key, row in world["databases"].items()])
    row = world["databases"].get(path.rsplit("/", 1)[1])
    return found({"version": "production", **row}) if row else (404, {})


def api_smoke(url, sha, attempts=12):
    drift("api smoke")
    fail_if("api-smoke")


def npm(args):
    if args != ["run", "build"]:
        drift("web handoff")
        world = load()
        if world["api_published"]:
            fail_if("web-publish")
        uploaded(world, WEB, f"web-{len(world['writes'])}")
        write(world, "web upload")
        drift("web upload")
        # Wrangler without a TTY replaces whatever holds a hostname it is given.
        if "--domain" in args:
            write_domain(args[args.index("--domain") + 1], WEB, True, True)


def wrangler(args):
    config = json.loads(Path(args[args.index("--config") + 1]).read_text())
    database_id = config["d1_databases"][0]["database_id"]
    world = load()
    if args[0] == "d1":
        files = sorted(Path(config["d1_databases"][0]["migrations_dir"]).glob("*.sql"))
        applied = 11 if os.environ.get("FAULT") == "migrate" else len(files)
        for file in files[world["databases"][database_id]["applied"]:applied]:
            apply_sql(world, database_id, file.read_text())
        world["databases"][database_id]["applied"] = applied
        write(world, f"migrate to {applied}")
        drift("migrate")
        fail_if("migrate")
    else:
        drift("api handoff")
        world = load()
        fail_if("api-publish")
        if config["services"][0]["service"] not in world["workers"]:
            sys.exit("service binding target does not exist")
        uploaded(world, API, f"api-{len(world['writes'])}", db=database_id)
        world["api_published"] = True
        write(world, "api publish")
        for route in config.get("routes", []):
            write_domain(route["pattern"], API, True, True)


def main():
    name, args = Path(sys.argv[1]).name, sys.argv[2:]
    if name == "node" and args == ["scripts/check-support-dns.mjs"]:
        drift("support check")
    elif name == "python3":
        script = next((arg for arg in args if arg.endswith(".py")), "")
        if script.endswith("deploy_core_api.py"):
            sys.path.insert(0, str(Path(script).resolve().parent))
            import deploy_core_api as release
            release.http, release.smoke = http, api_smoke
            sys.argv = args[args.index(script):]
            try:
                release.main()
            except RuntimeError as error:
                sys.exit(str(error))
        elif script.endswith("smoke-web.py"):
            fail_if("web-smoke")
            drift("web smoke")
        else:
            os.execv(sys.executable, [sys.executable, *args])
    elif name == "worker-build":
        Path("build").mkdir(exist_ok=True)
        Path("build/index.js").touch()
        Path("build/index_bg.wasm").write_bytes(b"\0asm\1\0\0\0")
    elif name == "npm":
        npm(args)
    elif name == "wrangler":
        wrangler(args)


if __name__ == "__main__":
    main()
