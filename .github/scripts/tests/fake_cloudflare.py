"""A synthetic account for the release rehearsal: the Cloudflare API and every tool the release runs.

The real release scripts run unchanged. Their reads and writes land in the JSON file at $WORLD.
"""

import json
import os
from pathlib import Path
import sys
import tomllib
import urllib.parse

WEB, API = "riaklo-core-web", "riaklo-core-api"


def load():
    return json.loads(Path(os.environ["WORLD"]).read_text())


def save(world):
    Path(os.environ["WORLD"]).write_text(json.dumps(world))


def write(world, what):
    world["writes"].append(what)
    save(world)


def fail_if(fault):
    if os.environ.get("FAULT") == fault:
        sys.exit(f"synthetic failure: {fault}")


def drift(point, host=None):
    """One competing change, made the first time the release reaches a point. DRIFT is "point|kind|host"."""
    wanted, kind, name = os.environ.get("DRIFT", "||").split("|")
    if point != wanted or host not in (None, name):
        return
    world = load()
    if world.get("drifted"):
        return
    world["drifted"] = True
    if kind == "owner":
        world["domains"][name] = "someone-else"
    elif kind == "detach":
        world["domains"].pop(name, None)
    elif kind == "dns":
        world["dns"][name] = ["CNAME"]
    elif kind == "route":
        world["routes"].append({"pattern": f"https://{name}/docs/*", "script": "someone-else"})
    elif kind == "routed":  # A route on another name to one of the release's Workers: "service@host".
        service, host = name.split("@")
        world["routes"].append({"pattern": f"https://{host}/*", "script": service})
    elif kind == "attached":  # Someone else attaches a hostname to one of the release's Workers.
        service, host = name.split("@")
        world["domains"][host] = service
    elif kind in ("redeployed", "restored"):  # Someone else deploys a working version: "service[@host]".
        service, _, host = name.partition("@")
        world["workers"][service] = {**world["workers"].get(service, {}), "version": f"{service}-restored"}
        world["unreadable"] = [other for other in world["unreadable"] if other != service]
        if kind == "restored":  # And attaches its hostname.
            world["domains"][host] = service
    elif kind == "lookup":
        world["lookups_fail"] = True
    elif kind == "unreadable":  # Its deployment reads 404 while everything else about it stays.
        world["unreadable"].append(name)
    elif kind == "rollback":  # Someone else restores the version before the latest upload.
        world["workers"][name]["version"] = world["history"][name][-1]
    elif kind == "rebind":
        world["workers"][API]["db"] = name
    save(world)


def uploaded(world, service, version, **fields):
    """A Worker upload, as Cloudflare keeps it and as Wrangler reports it in WRANGLER_OUTPUT_FILE_PATH."""
    if old := world["workers"].get(service, {}).get("version"):
        world["history"].setdefault(service, []).append(old)
    world["workers"][service] = {"version": version, **fields}
    output = os.environ.get("WRANGLER_OUTPUT_FILE_PATH")
    role = "web" if service == WEB else "api"
    if output and os.environ.get("FAULT") != f"unreported-{role}":
        reported = "" if os.environ.get("FAULT") == f"blank-{role}" else version
        with open(output, "a") as out:
            print(json.dumps({"type": "deploy", "version": 1, "worker_name": service, "version_id": reported}),
                  file=out)


def write_domain(host, service, replace_origin, replace_dns):
    """Cloudflare's answer to a hostname request. It replaces only what the request allows."""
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
    """The zone a route belongs to: the last two labels of its host."""
    host = pattern.lower().removeprefix("https://").removeprefix("http://").split("/")[0].lstrip("*.")
    return ".".join(host.split(".")[-2:])


def http(method, url, token, body=None, ctype=None):
    world = load()
    parts = urllib.parse.urlsplit(url)
    path = parts.path.split("/client/v4/")[1]
    query = dict(urllib.parse.parse_qsl(parts.query))
    path = path.removeprefix("accounts/account/")
    world["reads" if method == "GET" else "calls"].append(f"{method} {path} {token}")
    save(world)
    if token == os.environ.get("REJECTED"):
        return 401, {}
    # result_info as Cloudflare pages a list, for every request whose URL holds a key of world["result_info"].
    # A count of "rows" is the number of rows returned.
    info = next((info for key, info in world.get("result_info", {}).items() if key in url), None)

    def found(result):
        if not info:
            return 200, {"result": result}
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
        # Newest first, as Cloudflare documents, unless a test lists them itself.
        return found({"deployments": worker.get("deployments") or [
            {"versions": [{"version_id": worker["version"], "percentage": 100}]}]})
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
            drift("publish routes read")  # Seen from the next read on.
        return response
    if method == "POST" and path == "d1/database":
        fail_if("create")
        database_id = "cccccccc-2222-4333-8444-555555555555"
        world["databases"][database_id] = {"name": body["name"], "applied": 0}
        write(world, "create database")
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
        drift("web handoff")  # Inside Wrangler, after the release's last read and before the upload.
        world = load()
        if world["api_published"]:  # Not the binding target, which goes up before the API.
            fail_if("web-publish")
        uploaded(world, WEB, f"web-{len(world['writes'])}")
        write(world, "web upload")
        drift("web upload")
        # Wrangler in CI replaces whatever holds a hostname it is given.
        if "--domain" in args:
            write_domain(args[args.index("--domain") + 1], WEB, True, True)


def wrangler(args):
    config = json.loads(Path(args[args.index("--config") + 1]).read_text())
    database_id = config["d1_databases"][0]["database_id"]
    world = load()
    if args[0] == "d1":
        total = len(list(Path(config["d1_databases"][0]["migrations_dir"]).glob("*.sql")))
        applied = 11 if os.environ.get("FAULT") == "migrate" else total
        world["databases"][database_id]["applied"] = applied
        write(world, f"migrate to {applied}")
        drift("migrate")
        fail_if("migrate")
    else:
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
            except RuntimeError as error:  # What the script's own entry point does.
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
