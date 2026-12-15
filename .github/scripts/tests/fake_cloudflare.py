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
    found = lambda result: (200, {"result": result})
    if path.startswith("workers/scripts/"):
        worker = world["workers"].get(path.split("/")[2])
        if not worker:
            return 404, {}
        if path.endswith("/settings"):
            return found({"bindings": [{"type": "d1", "name": "ACCOUNTS_DB", "id": worker["db"]}]})
        return found({"deployments": [{"versions": [{"version_id": worker["version"], "percentage": 100}]}]})
    if path == "workers/domains":
        owner = world["domains"].get(query["hostname"])
        return found([{"hostname": query["hostname"], "service": owner}] if owner else [])
    if path == "zones":
        return found([{"id": "zone"}] if world["zones"] and query["name"].count(".") == 1 else [])
    if path == "zones/zone/dns_records":
        return found([{"type": kind} for kind in world["dns"].get(query["name"], [])])
    if path == "zones/zone/workers/routes":
        return found(world["routes"])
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
    fail_if("api-smoke")


def npm(args):
    if args != ["run", "build"]:
        world = load()
        if "--domain" in args:
            fail_if("web-publish")
            host = args[args.index("--domain") + 1]
            world["domains"][host] = WEB
            world["dns"].pop(host, None)  # Wrangler replaces the record without asking.
        world["workers"][WEB] = {"version": f"web-{len(world['writes'])}"}
        write(world, "web publish" if "--domain" in args else "web target")


def wrangler(args):
    config = json.loads(Path(args[args.index("--config") + 1]).read_text())
    database_id = config["d1_databases"][0]["database_id"]
    world = load()
    if args[0] == "d1":
        total = len(list(Path(config["d1_databases"][0]["migrations_dir"]).glob("*.sql")))
        applied = 11 if os.environ.get("FAULT") == "migrate" else total
        world["databases"][database_id]["applied"] = applied
        write(world, f"migrate to {applied}")
        fail_if("migrate")
    else:
        fail_if("api-publish")
        if config["services"][0]["service"] not in world["workers"]:
            sys.exit("service binding target does not exist")
        world["workers"][API] = {"version": f"api-{len(world['writes'])}", "db": database_id}
        world["domains"][config["routes"][0]["pattern"]] = API
        write(world, "api publish")


def main():
    name, args = Path(sys.argv[1]).name, sys.argv[2:]
    if name == "python3":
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
