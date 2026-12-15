"""What production holds now, and whether a release may write to it. Sends only GETs."""

from dataclasses import dataclass
from datetime import datetime
from fnmatch import fnmatch
import urllib.parse
import uuid


@dataclass(frozen=True)
class Target:
    """One public Worker: its name, its only hostname and the secret that publishes it."""
    service: str
    host: str
    secret: str


@dataclass(frozen=True)
class Live:
    web: str | None  # deployed version; None when the Worker does not exist
    api: str | None
    web_attached: bool  # the hostname already routes to this Worker
    api_attached: bool
    database: str | None  # verified D1 ID; None only when the release may create it


def stop(message):
    raise SystemExit(message)


def deployed_version(read, target):
    """The version that takes all traffic, or None when the deployment reads as missing.

    Cloudflare lists the deployment that takes traffic first, so later pages do not matter. A list whose
    dates say otherwise stops the release. A missing deployment does not show that nothing routes to the
    Worker. attachments() checks that.
    https://developers.cloudflare.com/api/resources/workers/subresources/scripts/subresources/deployments/methods/list/
    """
    status, result = read(target.secret, f"workers/scripts/{target.service}/deployments", statuses=(200, 404))
    if status == 404:
        return None
    if not (deployments := (result or {}).get("deployments")):
        stop(f"{target.service} has no readable deployment.")
    if len(deployments) > 1 and not newest_first(deployments):
        stop(f"{target.service} lists a deployment newer than the first, or one without a comparable date, so "
             "the version that takes traffic is unclear.")
    versions = deployments[0]["versions"]
    if len(versions) != 1 or versions[0]["percentage"] != 100:
        stop(f"{target.service} is split between versions. Finish that deployment before releasing.")
    if not isinstance(version := versions[0].get("version_id"), str) or not version.strip():
        stop(f"{target.service} has no readable deployment: its version ID is blank.")
    return version


def newest_first(deployments):
    try:
        dates = [datetime.fromisoformat(row["created_on"]) for row in deployments]
        return all(dates[0] >= date for date in dates)
    except (KeyError, TypeError, ValueError):
        return False


def bound_database(read, api):
    """The D1 ID that the deployed API Worker's ACCOUNTS_DB binding points at."""
    _, settings = read(api.secret, f"workers/scripts/{api.service}/settings")
    for binding in settings["bindings"]:
        if binding.get("type") == "d1" and binding.get("name") == "ACCOUNTS_DB":
            if database_id := binding.get("database_id") or binding.get("id"):
                return str(uuid.UUID(database_id))
    stop(f"{api.service} is deployed without a readable ACCOUNTS_DB binding.")


def database(read, secret, name, bound, pinned, recorded):
    """The one database this release may use, identified by ID and never adopted by name."""
    sources = {"ACCOUNTS_DB is bound to": bound, "CORE_API_D1_ID is": pinned,
               "the unfinished release used": recorded}
    known = {source: str(uuid.UUID(value)) for source, value in sources.items() if value}
    if len(set(known.values())) > 1:
        stop("Database drift: " + ", ".join(f"{source} {value}" for source, value in known.items()) + ".")
    if expected := next(iter(known.values()), None):
        status, found = read(secret, f"d1/database/{expected}", statuses=(200, 404))
        if status == 404:
            stop(f"The expected database {expected} is missing. Nothing will be created in its place.")
        if found.get("name") != name:
            stop(f"Database drift: {expected} is not named {name}.")
        if found.get("version") != "production":
            stop(f"Database {expected} does not report Time Travel storage, so it has no recovery point.")
        return expected
    _, listing = read(secret, f"d1/database?name={urllib.parse.quote(name)}&per_page=100")
    if len(listing) >= 100 or any(row.get("name") == name for row in listing):
        stop(f"A database named {name} already exists but nothing identifies it as this service's. "
             "Check it, then set CORE_API_D1_ID to its ID.")
    return None


def route_covers(pattern, host):
    """Whether a zone route can take any request for the host, whatever its scheme or path.

    https://developers.cloudflare.com/workers/configuration/routing/routes/#matching-behavior
    """
    pattern = pattern.lower().removeprefix("https://").removeprefix("http://")
    return fnmatch(host.lower(), pattern.split("/")[0])


def zone_of(read, target):
    labels = target.host.split(".")
    for name in (".".join(labels[i:]) for i in range(len(labels) - 1)):
        _, zones = read(target.secret, f"zones?name={urllib.parse.quote(name)}")
        if zones:
            return zones[0]["id"]
    stop(f"No zone for {target.host} is readable, so its routing cannot be verified.")


def attachments(read, targets, unreachable):
    """Whether each hostname routes to its own Worker, from every route, Custom Domain and record read now.

    Stops when publishing would take a hostname from anything else, and when anything routes to a Worker
    in `unreachable`: one that had no readable deployment, until the release attaches its hostname. Every
    route in the zones of both hostnames counts, because a route in either can reach either Worker.
    """
    def reaches(names, service):
        if names:
            stop(f"{', '.join(names)} routes to {service}, which had no readable deployment when this "
                 "release was planned.")

    zones = {target: zone_of(read, target) for target in targets}
    secrets = {}  # One read per zone, with the secret of the first hostname in it.
    for target, zone in zones.items():
        secrets.setdefault(zone, target.secret)
    routes = [route for zone, secret in secrets.items() for route in read(secret, f"zones/{zone}/workers/routes")[1]]
    for route in routes:
        for target in targets:
            if route_covers(route["pattern"], target.host) and route.get("script") != target.service:
                stop(f"The route {route['pattern']} would intercept {target.host}.")
    held = {}
    for target in targets:
        host = urllib.parse.quote(target.host)
        _, domains = read(target.secret, f"workers/domains?hostname={host}")
        owners = {row["service"] for row in domains if row["hostname"] == target.host}
        if owners - {target.service}:
            stop(f"{target.host} belongs to Worker {', '.join(sorted(owners))}, not {target.service}.")
        if not owners:
            _, records = read(target.secret, f"zones/{zones[target]}/dns_records?name={host}&per_page=100")
            if kinds := sorted({row["type"] for row in records} & {"A", "AAAA", "CNAME"}):
                stop(f"{target.host} has a {', '.join(kinds)} record that publishing would replace.")
        held[target] = bool(owners)
    for target in unreachable:
        reaches(sorted(route["pattern"] for route in routes if route.get("script") == target.service),
                target.service)
        reaches([target.host] if held[target] else [], target.service)
        _, domains = read(target.secret, f"workers/domains?service={urllib.parse.quote(target.service)}")
        reaches(sorted(row["hostname"] for row in domains if row["service"] == target.service), target.service)
    return held


def observe(read, web, api, database_name, pinned, recorded):
    """Both Workers, both hostnames and the database. Stops when the reads disagree."""
    versions = {target: deployed_version(read, target) for target in (web, api)}
    held = attachments(read, (web, api), [target for target in (web, api) if versions[target] is None])
    bound = bound_database(read, api) if versions[api] else None
    return Live(
        web=versions[web],
        api=versions[api],
        web_attached=held[web],
        api_attached=held[api],
        database=database(read, api.secret, database_name, bound, pinned, recorded),
    )


def decide(live, journal, resume, hosts):
    """'first', 'upgrade' or 'resume'. Anything else stops the release before it writes."""
    if opened := journal["open"]:
        original = (opened.get("web_host"), opened.get("api_host"))
        if original != hosts:
            stop(f"Run {opened['run']} released to {original[0]} and {original[1]}, not {hosts[0]} and "
                 f"{hosts[1]}. Finish that release on its own hostnames first. Nothing was written.")
        if resume != opened["run"]:
            stop(f"Run {opened['run']} opened a release at {opened['at']} and did not finish. Before it, "
                 f"the database was {opened['db']}, web was {opened['web']} and API was {opened['api']}. "
                 "Restore production or check it is safe to go on, then set CORE_API_RELEASE_RESUME to "
                 f"{opened['run']}.")
        return "resume"
    deployed = (live.web is not None, live.api is not None, live.web_attached, live.api_attached)
    if not any(deployed):
        if journal["released"]:
            stop("A release succeeded before but its Workers are gone. Find out why before releasing.")
        return "first"
    if all(deployed):
        return "upgrade"
    stop(f"Production is partly deployed: {live}. Only an unfinished release in the journal can continue from this.")
