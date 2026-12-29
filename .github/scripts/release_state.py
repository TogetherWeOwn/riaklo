from dataclasses import dataclass
from datetime import datetime
from decimal import Decimal
from fnmatch import fnmatch
import urllib.parse
import uuid


@dataclass(frozen=True)
class Target:
    service: str
    host: str
    secret: str


@dataclass(frozen=True)
class Live:
    web: str | None
    api: str | None
    web_attached: bool
    api_attached: bool
    database: str | None


def stop(message):
    raise SystemExit(message)


def deployed_version(read, target):
    deployments = deployment_list(read, target)
    return None if deployments is None else serving(target, deployments[0])


def deployment_list(read, target):
    """The Worker's deployments, newest first, or None when it has none readable. Each has its own ID and a split
    that adds up to exactly 100%, and each is strictly older than the one above it, so a deployment replaced the one
    listed directly below it."""
    status, deployments = read(target.secret, f"workers/scripts/{target.service}/deployments", statuses=(200, 404),
                               rows="deployments")
    if status == 404:
        return None
    if not deployments:
        stop(f"{target.service} has no readable deployment.")
    if problem := unclear_history(deployments):
        stop(f"{target.service} has no readable deployment history: it lists {problem}, so which deployment "
             "replaced which is unclear.")
    return deployments


def serving(target, deployment):
    # "The first deployment in the list is the latest deployment actively serving traffic."
    # https://developers.cloudflare.com/api/resources/workers/subresources/scripts/subresources/deployments/methods/list/
    versions = deployment["versions"]
    if len(versions) != 1 or versions[0]["percentage"] != 100:
        stop(f"{target.service} is split between versions. Finish that deployment before releasing.")
    if not isinstance(version := versions[0].get("version_id"), str) or not version.strip():
        stop(f"{target.service} has no readable deployment: its version ID is blank.")
    return version


def unclear_history(deployments):
    seen, dates = set(), []
    for row in deployments:
        if not isinstance(row, dict):
            return "an entry that is not a deployment"
        if not isinstance(found := row.get("id"), str) or not found.strip():
            return "a deployment without an ID"
        if found in seen:
            return f"deployment {found} twice"
        seen.add(found)
        try:
            dates.append(datetime.fromisoformat(row["created_on"]))
        except (KeyError, TypeError, ValueError):
            return f"deployment {found} without a comparable date"
        versions = row.get("versions")
        if not isinstance(versions, list) or not all(isinstance(version, dict) for version in versions):
            return f"deployment {found} without a complete traffic split"
        ids = [version.get("version_id") for version in versions]
        shares = [version.get("percentage") for version in versions]
        # Shares add up exactly as written, so 99.9999999999% alone is not all traffic.
        if (not versions or not all(isinstance(i, str) and i.strip() for i in ids) or len(set(ids)) != len(ids)
                or not all(isinstance(share, (int, float)) and not isinstance(share, bool) and 0 < share <= 100
                           for share in shares)
                or sum(Decimal(str(share)) for share in shares) != 100):
            return f"deployment {found} without a complete traffic split"
    try:
        if all(newer > older for newer, older in zip(dates, dates[1:])):
            return None
    except TypeError:
        pass
    return "deployments out of order or at the same time"


def bound_database(read, api):
    _, settings = read(api.secret, f"workers/scripts/{api.service}/settings")
    for binding in settings["bindings"]:
        if binding.get("type") == "d1" and binding.get("name") == "ACCOUNTS_DB":
            if database_id := binding.get("database_id") or binding.get("id"):
                return str(uuid.UUID(database_id))
    stop(f"{api.service} is deployed without a readable ACCOUNTS_DB binding.")


def database(read, secret, name, bound, pinned, recorded):
    """recorded: the database IDs the release journal holds, by what used them."""
    sources = {"ACCOUNTS_DB is bound to": bound, "CORE_API_D1_ID is": pinned, **recorded}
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
        stop(f"A database named {name} already exists but nothing identifies it as this service's. Its name or "
             "creation time is not evidence. Leave CORE_API_D1_ID and the database as they are and follow \"A database "
             "nothing identifies\" in docs/operations/03_release.md.")
    return None


def route_covers(pattern, host):
    """A Cloudflare route host starting with * matches the host itself and any characters before it.

    https://developers.cloudflare.com/workers/configuration/routing/routes/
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
    def reaches(names, service):
        if names:
            stop(f"{', '.join(names)} routes to {service}, which had no readable deployment when this "
                 "release was planned.")

    zones = {target: zone_of(read, target) for target in targets}
    secrets = {}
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


def observe(read, web, api, database_name, pinned, recorded, closed=False):
    """closed: the journal's last release closed and none is open, so only the pair it left can continue."""
    versions = {target: deployed_version(read, target) for target in (web, api)}
    held = attachments(read, (web, api), [target for target in (web, api) if versions[target] is None])
    present = {"the web Worker": versions[web], "the API Worker": versions[api], web.host: held[web],
               api.host: held[api]}
    if closed and not all(present.values()):
        stop(lost_after_release("its Workers are gone" if not any(present.values()) else
                                "production has since lost " + ", ".join(name for name, kept in present.items()
                                                                         if not kept)))
    bound = bound_database(read, api) if versions[api] else None
    return Live(
        web=versions[web],
        api=versions[api],
        web_attached=held[web],
        api_attached=held[api],
        database=database(read, api.secret, database_name, bound, pinned, recorded),
    )


def lost_after_release(lost):
    return (f"A release succeeded before but {lost}. No release continues from this, with or without "
            "CORE_API_RELEASE_RESUME or CORE_API_D1_ID, and nothing was written. Recover by hand as \"After a release "
            "closed\" in docs/operations/03_release.md says.")


def named(entry):
    """A rerun keeps its run's ID, so only the run and the attempt together name what one attempt did."""
    return f"run {entry['run']} attempt {entry['attempt']}"


def completed_with(journal, web, api):
    """The completed release that left exactly this pair, or None. Every upload is a new version, so a version belongs
    to one release. One that several name proves nothing."""
    held = [done for done in journal["completed"] if {web, api} & {value for _, value in done["left"]}]
    left = sorted(held[0]["left"]) if len(held) == 1 else []
    if [name for name, _ in left] == ["api", "db", "web"] and (left[0][1], left[2][1]) == (api, web):
        return held[0]
    return None


def came_before(journal):
    """The completed release whose web version every attempt at the newest release found, or None. A release uploads web
    last, so an attempt that found another web version can follow a completed release whose close the list lacks.
    Attempts that name versions of two completed releases contradict each other."""
    found = {attempt.get(name) for attempt in journal["attempts"] for name in ("web", "api")}
    named = [done for done in journal["completed"] if found & {value for _, value in done["left"]}]
    left = dict(named[0]["left"]) if len(named) == 1 else {}
    if {attempt.get("web") for attempt in journal["attempts"]} != {left.get("web")}:
        return None
    return completed_with(journal, left.get("web"), left.get("api"))


def uploads_since(left, histories):
    """What was uploaded since both Workers served the pair in left, as (worker, version), oldest first. Its return
    starts that over, unless a web upload came before, which can have completed a release. When they serve it now, what
    was uploaded before it came back. None if they never served it, if anything but its return follows a web upload, or
    if another version came back or a split served, which no release does."""
    rows = [(datetime.fromisoformat(row["created_on"]), worker, row["versions"])
            for worker, deployments in zip(("web", "api"), histories.values()) for row in deployments or []]
    try:
        rows.sort(key=lambda row: row[0])
    except TypeError:
        return None
    pair, serving, known = {name: left[name] for name in ("web", "api")}, {}, set()
    uploads, returned = None, []
    for _, worker, versions in rows:
        version = serving[worker] = versions[0]["version_id"] if len(versions) == 1 else None
        replaced = "web" in dict(uploads or [])
        if serving == pair and not replaced:
            uploads, returned = [], uploads or returned
        elif uploads is not None and version != pair[worker]:
            if replaced or version is None or version in known:
                return None
            uploads.append((worker, version))
        known.add(version)
    return None if uploads is None else uploads or returned


def rollback_target(journal, live, histories):
    """The release that completed right before the one that is open or, with none open, closed last, as (release, None),
    or (None, why that is not proven). histories holds each Worker's deployments, web first. GitHub's list can lack any
    record, so the attempt that began publishing last has to be in it, and the deployments also have to show that no
    release completed in between."""
    if "unproven" in journal["publish"]:
        return None, journal["publish"]["unproven"]
    done = came_before(journal)
    if not done:
        return None, "the journal does not show which completed release ran right before this one"
    left = dict(done["left"])
    if left["db"] != live.database:
        return None, f"{named(done)} came before this release but completed with database {left['db']}"
    if named(done) == named(journal["publish"]) and (live.web, live.api) != (left["web"], left["api"]):
        return None, f"no attempt began publishing after {named(done)}, so something else changed what runs now"
    uploads = uploads_since(left, histories)
    if uploads is None:
        proven = False
    elif journal["open"]:
        # After the API version it found, the newest attempt uploads the API and then web, or stops before either.
        went, found = [("api", left["api"]), *uploads], ("api", journal["attempts"][-1].get("api"))
        after = [worker for worker, _ in went[went.index(found) + 1:]] if found in went else None
        proven = after in ([], ["api"], ["api", "web"])
    else:
        ended = dict(journal["completed"][-1]["left"])
        proven = uploads[-2:] == [("api", ended.get("api")), ("web", ended.get("web"))]
    if not proven:
        return None, ("the deployments of both Workers do not rule out that another release completed after "
                      f"{named(done)}")
    return done, None


def decide(live, journal, resume, hosts):
    if opened := journal["open"]:
        original = (opened.get("web_host"), opened.get("api_host"))
        if original != hosts:
            stop(f"Run {opened['run']} released to {original[0]} and {original[1]}, not {hosts[0]} and "
                 f"{hosts[1]}. Finish that release on its own hostnames first. Nothing was written.")
        if resume != opened["run"]:
            stop(f"Run {opened['run']} opened a release at {opened['at']} and the journal shows no close for it. "
                 "That does not prove that it never completed, so remove nothing. To recover, set "
                 f"CORE_API_RELEASE_RESUME to {opened['run']}, inspect and follow \"Recovering\" in "
                 "docs/operations/03_release.md. Only the inspection can name versions to roll back to.")
        return "resume"
    deployed = (live.web is not None, live.api is not None, live.web_attached, live.api_attached)
    if not any(deployed):
        if journal["released"]:
            stop(lost_after_release("its Workers are gone"))
        return "first"
    if all(deployed):
        return "upgrade"
    stop(f"Production is partly deployed: {live}. Only an open journal entry can explain this and the journal shows "
         "none. That does not prove that there is none, so remove nothing. Follow \"Recovering\" in "
         "docs/operations/03_release.md.")
