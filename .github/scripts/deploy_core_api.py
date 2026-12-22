"""Deploy the built core API to production."""

import argparse
from dataclasses import asdict
from datetime import datetime
from http.client import HTTPException, IncompleteRead
import json
import os
from pathlib import Path
import re
import subprocess
import tempfile
import time
import tomllib
import urllib.error
import urllib.parse
import urllib.request
import uuid

import release_state
from release_preflight import check_production_flags, legal_mode, release_vars
from release_state import named
from test_site_sweep import CF, http


ROOT = Path(__file__).resolve().parents[2]
API = ROOT / "workers/api"
WRANGLER = API / "node_modules/.bin/wrangler"
# The most Cloudflare gives for a page of deployments.
# https://developers.cloudflare.com/api/resources/workers/subresources/scripts/subresources/deployments/methods/list/
PAGE_ROWS = 100


class Refused(RuntimeError):
    """Cloudflare answered with a 4xx status, the only proof that it did not carry out a request."""


def request(method, path, body=None, *, statuses, secret, query=""):
    account = os.environ["CLOUDFLARE_ACCOUNT_ID"]
    base = CF if path.startswith("zones") else f"{CF}/accounts/{account}"
    try:
        status, envelope = http(method, f"{base}/{path}{query}", os.environ[secret], body)
    except (OSError, HTTPException, ValueError) as error:
        # Only the kind of failure is named. Its text can carry hosts or response bytes.
        failed = ("timed out" if isinstance(error, TimeoutError) else "got a response cut short"
                  if isinstance(error, IncompleteRead) else "failed before Cloudflare answered")
        raise RuntimeError(f"Cloudflare {method} {path} {failed} ({type(error).__name__}) with the secret {secret}") \
            from None
    if not isinstance(envelope, dict):
        raise RuntimeError(  # noqa: TRY004  callers treat RuntimeError as a failed Cloudflare call
            f"Cloudflare {method} {path} returned HTTP {status} without a readable response with the secret {secret}")
    if status not in statuses:
        refused = isinstance(status, int) and 400 <= status < 500
        raise (Refused if refused else RuntimeError)(
            f"Cloudflare {method} {path} returned HTTP {status} with the secret {secret}")
    return status, envelope


def cloudflare(method, path, body=None, *, statuses=(200,), secret="CLOUDFLARE_API_TOKEN"):
    status, envelope = request(method, path, body, statuses=statuses, secret=secret)
    result, info = envelope.get("result"), envelope.get("result_info")
    if status == 200 and isinstance(result, list) and not is_page(info, len(result), len(result)):
        raise RuntimeError(incomplete(f"{method} {path}"))
    return status, result


def read(secret, path, *, statuses=(200,), rows=None):
    """A GET. rows names a list inside a result that is an object, as Worker deployments come. That list has pages, so
    all of them are read and the answer is the whole list, or None if the result has no such list."""
    if rows is None:
        return cloudflare("GET", path, statuses=statuses, secret=secret)
    pages, infos = [], []
    while not pages or len(pages[-1]) == PAGE_ROWS:
        status, envelope = request("GET", path, statuses=statuses, secret=secret,
                                   query=f"?per_page={PAGE_ROWS}&page={len(pages) + 1}")
        result = envelope.get("result")
        page = result.get(rows) if status == 200 and isinstance(result, dict) else None
        if not pages and not isinstance(page, list):
            return status, None
        if not isinstance(page, list) or page in pages:
            raise RuntimeError(incomplete(f"GET {path}"))
        pages.append(page)
        infos.append(envelope.get("result_info"))
    found = [row for page in pages for row in page]
    # A full last page has an empty one after it, which holds no rows but must agree on how many there are.
    held = len(pages) - (len(pages) > 1 and not pages[-1])
    if not all(is_page(info, len(page), len(found), number, held)
               for number, (info, page) in enumerate(zip(infos, pages), 1)):
        raise RuntimeError(incomplete(f"GET {path}"))
    return status, found


def is_page(info, rows, total, number=1, pages=1):
    """Whether result_info agrees that this page of rows is that number of the pages that hold all total rows.
    Cloudflare may leave result_info out. What it does say must be readable."""
    if info is None:
        return True
    if not isinstance(info, dict):
        return False
    cursors = {} if info.get("cursors") is None else info["cursors"]
    if not isinstance(cursors, dict) or any(c not in (None, "") for c in (info.get("cursor"), *cursors.values())):
        return False
    allowed = {"page": {number}, "total_pages": {pages}, "count": {rows, total}, "total_count": {total}}
    if total == 0:
        allowed |= {"page": {0, 1}, "total_pages": {0, 1}}
    if any(info.get(name) is not None and (type(info[name]) is not int or info[name] not in values)
           for name, values in allowed.items()):
        return False
    if (size := info.get("per_page")) is None:
        return True
    # A full page that comes without a total can have another after it.
    if type(size) is not int or rows > size:
        return False
    return rows < size or number < pages or info.get("total_pages") is not None or info.get("total_count") is not None


def incomplete(asked):
    return (f"Cloudflare {asked} returned part of a list or contradicts itself about its length, so it cannot be "
            "checked")


def config_for(sha):
    root = tomllib.loads((API / "wrangler.toml").read_text())
    settings = root.pop("env")["production"]
    root.pop("build")
    app = root["vars"]["APP_NAME"]
    config = root | settings
    config["vars"].update(APP_NAME=app, GIT_SHA=sha)
    if config["preview_urls"] or config["workers_dev"]:
        raise RuntimeError("The core API production config must keep previews and workers.dev off")
    if config["routes"] and production_host(config) is None:
        raise RuntimeError("Production may declare only one exact Custom Domain hostname route")
    if config["vars"]["AUTH_ENABLED"] != "false":
        raise RuntimeError("Account sign-in requires the live launch release")
    if config["vars"].get("SIGNUP_OPEN", "false") != "false":
        raise RuntimeError("Public sign-up stays closed until the public launch gate")
    if config["vars"]["MAIL_OIDC_ENABLED"] != "false":
        raise RuntimeError("Mail sign-in requires the live launch release")
    if config["vars"]["ACCOUNT_CLOSURE_REQUESTS_ENABLED"] != "false":
        raise RuntimeError("Member-initiated account closure requires the live launch release")
    return config


HOSTNAME = re.compile(r"(?:[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?\.)+[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?")


def production_host(config):
    routes = config["routes"]
    if len(routes) != 1 or set(routes[0]) != {"pattern", "custom_domain"} or routes[0]["custom_domain"] is not True:
        return None
    host = routes[0]["pattern"]
    return host if HOSTNAME.fullmatch(host) and not host.endswith(".workers.dev") else None


def note(message):
    print(message, flush=True)
    if summary := os.environ.get("GITHUB_STEP_SUMMARY"):
        with open(summary, "a") as out:
            print(message, file=out)


def create_database(name):
    _, created = cloudflare("POST", "d1/database", {"name": name}, statuses=(200, 201), secret=api_secret())
    database_id = str(uuid.UUID(created["uuid"]))
    keep_for_retries(database_id)
    note(f"Created production D1 database {name} ({database_id}).")
    return database_id


def keep_for_retries(database_id):
    Path(os.environ["RUNNER_TEMP"], "release-database").write_text(database_id)


def require_production_workflow(env, sha):
    ref = env.get("GITHUB_REF", "")
    if (ref != "refs/heads/main"
            or env.get("GITHUB_SHA") != sha
            or env.get("GITHUB_WORKFLOW_REF") !=
            f"{env.get('GITHUB_REPOSITORY')}/.github/workflows/deploy-production.yml@{ref}"):
        raise RuntimeError("Deploy production through the deploy-production workflow")


def missing_settings(env):
    missing = []
    if not env.get("CLOUDFLARE_API_TOKEN"):
        missing.append("secret CLOUDFLARE_API_TOKEN is blank")
    if not (env.get("CORE_API_CLOUDFLARE_API_TOKEN") or env.get("CLOUDFLARE_API_TOKEN")):
        missing.append("secret CORE_API_CLOUDFLARE_API_TOKEN is blank")
    if not env.get("CLOUDFLARE_ACCOUNT_ID"):
        missing.append("variable CLOUDFLARE_ACCOUNT_ID is blank")
    url = env.get("WEB_URL", "")
    if not (url.startswith("https://") and HOSTNAME.fullmatch(url.removeprefix("https://"))) \
            or url.endswith(".workers.dev"):
        missing.append("variable WEB_URL must be the public https origin of the web Worker")
    if not re.fullmatch(r"[0-9a-fA-F]{32}", env.get("CF_WEB_ANALYTICS_TOKEN", "")):
        missing.append("variable CF_WEB_ANALYTICS_TOKEN must be the 32 character Web Analytics site token")
    if database_id := env.get("CORE_API_D1_ID", ""):
        try:
            uuid.UUID(database_id)
        except ValueError:
            missing.append("variable CORE_API_D1_ID must be a D1 database ID or blank")
    return missing


def api_secret():
    dedicated = "CORE_API_CLOUDFLARE_API_TOKEN"
    return dedicated if os.environ.get(dedicated) else "CLOUDFLARE_API_TOKEN"


def inspect(sha, journal):
    env = dict(os.environ)
    if missing := missing_settings(env):
        raise SystemExit("The production environment is not ready:\n" + "\n".join(f"- {item}" for item in missing))
    check_production_flags(ROOT, sha, env.get("RELEASE_RECORD", ""), release_vars())
    legal_mode(ROOT)
    config = config_for(sha)
    web_name = tomllib.loads((ROOT / "wrangler.toml").read_text())["env"]["production"]["name"]
    web = release_state.Target(web_name, env["WEB_URL"].removeprefix("https://"), "CLOUDFLARE_API_TOKEN")
    api = release_state.Target(config["name"], production_host(config), api_secret())
    if web.host == api.host:
        raise SystemExit(f"WEB_URL must not be {api.host}, which the API Worker serves.")
    releases, unfinished = journal["releases"], (journal["open"] or {}).get("dbs", [])
    if not all(len(dbs) == 1 and dbs == releases[0] for dbs in releases) or len(unfinished) > 1:
        found = [f"successful release {n} recorded {', '.join(dbs) or 'no database'}"
                 for n, dbs in enumerate(releases, 1)]
        if unfinished:
            found.append(f"the unfinished release recorded {', '.join(unfinished)}")
        raise SystemExit(f"The release journal does not name one database for every release: {'; '.join(found)}. "
                         "Nothing was read from or written to production. No journal entry, resume or "
                         "CORE_API_D1_ID clears this, because journal entries cannot be removed. Keep the evidence "
                         "listed under \"A journal that does not name one database\" in "
                         "docs/operations/03_release.md for the Release Reviewer. Releasing again needs a reviewed "
                         "code change.")
    opened = (journal["open"] or {}).get("db", "new")
    recorded = {"the unfinished release used": "" if opened == "new" else opened}
    if releases:
        recorded["the last successful release used"] = releases[-1][0]
    live = release_state.observe(
        read, web, api, config["d1_databases"][0]["database_name"], env.get("CORE_API_D1_ID", ""), recorded,
        closed=journal["released"] and not journal["open"])
    kind = release_state.decide(live, journal, env.get("CORE_API_RELEASE_RESUME", ""), (web.host, api.host))
    return config, web, api, live, kind


def journal_from_workflow():
    """The journal summary the workflow read from GitHub. A missing or malformed one is unknown history, never
    an empty one."""
    try:
        journal = json.loads(os.environ.get("RELEASE_JOURNAL") or "null")
        opened = journal["open"]
        if not isinstance(journal["released"], bool) or not (opened is None or str(opened.get("run", "")).strip()):
            raise TypeError
        journal["releases"] = [[str(uuid.UUID(db)) for db in dbs] for dbs in journal.get("releases", [])]
        journal["completed"] = [
            {"run": str(done["run"]), "attempt": str(done.get("attempt", "unknown")),
             "left": [(str(name), str(value)) for name, value in done["left"]]}
            for done in journal.get("completed", [])]
        journal["attempts"] = [{str(name): str(value) for name, value in attempt.items()}
                               for attempt in journal.get("attempts", [])]
        publish = journal.get("publish", {"unproven": "the workflow did not show which attempt began publishing last"})
        journal["publish"] = {str(name): str(value) for name, value in publish.items()}
        if set(publish) not in ({"unproven"}, {"run", "attempt"}):
            raise ValueError
        if journal["released"] != bool(journal["releases"]):
            raise ValueError
        if opened is not None:
            opened["dbs"] = [str(uuid.UUID(db)) for db in opened.get("dbs", [])]
    except (AttributeError, KeyError, TypeError, ValueError):
        raise SystemExit("The workflow did not supply a readable release journal, so production history is "
                         "unknown. Nothing was inspected and nothing may be written.") from None
    return journal


def rollback_advice(journal, live, histories, before, reason):
    """The one place that names versions to roll back to. What an entry, a plan or a deployment list shows only ran,
    and a failed release can have been part of it. before and reason come from release_state.rollback_target."""
    if not before:
        opened = journal["open"]
        fix = f"resume run {opened['run']} by hand" if opened else "release it as the next upgrade"
        return (f"Run no rollback: {reason}. If this release is at fault, fix forward: merge the fix and {fix}, as "
                "\"Recovering\" in docs/operations/03_release.md says.")
    left, (web, api) = dict(before["left"]), histories
    if (live.web, live.api) == (left["web"], left["api"]):
        return f"Run no rollback: both Workers already run what {named(before)} left."
    return (f"To go back from {named(journal['publish'])} to {named(before)}, which completed right before it with "
            "both versions and this database, check that no later attempt of any `Deploy production` run began "
            "\"Publish the release\". Then run both "
            f"`wrangler rollback {left['api']} --name {api.service}` and "
            f"`wrangler rollback {left['web']} --name {web.service}`.")


def inspection_verdict(sha, kind, journal, live, histories):
    """Only the versions and database that the newest completed release left, or the one proven to come right before it,
    clear consumers. A resume is recovery, not readiness."""
    revision = (f"Verified live revision: web {live.web or 'none'}, API {live.api or 'none'}, database "
                f"{live.database or 'none'}.")
    if kind == "first":
        return (f"Inspection passed at {sha}: first release. {revision} Consumer ready: no, the journal shows no "
                "completed release.")
    before, reason = release_state.rollback_target(journal, live, histories)
    unproven = "unproven" in journal["publish"]
    revision += (f" Last attempt to begin publishing: {'not proven' if unproven else named(journal['publish'])}. "
                 f"{rollback_advice(journal, live, histories, before, reason)}")
    if kind == "resume":
        # A close that GitHub keeps but does not list reads like one that never happened, however often it is read.
        return (f"Inspection passed at {sha}: resume of run {journal['open']['run']}. The journal shows no close for "
                "that release, which does not prove that it never completed, so remove nothing. Its entry stays "
                f"open until a resumed release closes it. {revision} Consumer ready: no.")
    done = release_state.completed_with(journal, live.web, live.api)
    if done and dict(done["left"])["db"] == live.database:
        if unproven:
            return (f"Inspection passed at {sha}: upgrade release. {revision} Consumer ready: no, {named(done)} "
                    "completed with these versions and this database, but nothing proves that no unrecorded attempt "
                    "changed the database after it.")
        if done not in (journal["completed"][-1], before):
            return (f"Inspection passed at {sha}: upgrade release. {revision} Consumer ready: no, {named(done)} "
                    "completed with these versions and this database, but nothing proves that only one release "
                    "completed after it. They may not read what a later release wrote.")
        return (f"Inspection passed at {sha}: upgrade release. The journal's last release closed and none is "
                f"open. {revision} {named(done).capitalize()} completed with these versions and this database. "
                "Consumer ready: yes.")
    held = [done for done in journal["completed"] if {live.web, live.api} & {value for _, value in done["left"]}]
    reason = "; ".join(f"{named(done)} completed with {', '.join(' '.join(kept) for kept in done['left'])}"
                       for done in held) or "no completed release recorded either version"
    return (f"Inspection passed at {sha}: upgrade release. {revision} Consumer ready: no, these versions and this "
            f"database are not recorded as one completed release: {reason}.")


def inspect_twice(sha, journal):
    """The reads of one inspection are not atomic, so they can mix production from before a change and after it. Every
    deploy and rollback adds a deployment, so two rounds that agree down to each deployment had none in between."""
    seen = []
    for _ in range(2):
        _, web, api, live, kind = inspect(sha, journal)
        seen.append((live, kind, {target: release_state.deployment_list(read, target) for target in (web, api)}))
    if seen[0] != seen[1]:
        raise SystemExit("Production changed during the inspection, so its reads may mix two states and nothing is "
                         "reported. Inspect again once nothing changes production.")
    return seen[0]


def plan(sha, path):
    journal = journal_from_workflow()
    _, web, api, live, kind = inspect(sha, journal)
    if kind == "resume" and os.environ.get("GITHUB_EVENT_NAME") != "workflow_dispatch":
        # A merge's push run would otherwise resume with whatever CORE_API_RELEASE_RESUME still holds.
        raise SystemExit(f"Only a manual run resumes run {journal['open']['run']}, so a push cannot skip the "
                         "inspection a resume needs. Nothing was written. Inspect, then run Deploy production by hand.")
    before = f"db={live.database or 'new'} web={live.web or 'none'} api={live.api or 'none'}"
    hosts = {"web_host": web.host, "api_host": api.host}
    Path(path).write_text(json.dumps({"sha": sha, "live": asdict(live), "journal": before, "hosts": hosts}))
    note(f"Planned a {kind} release of {sha}. Before it: {before}.")
    if kind == "resume":
        note(f"Resuming run {journal['open']['run']}. It opened at {journal['open']['at']}.")
    # This is written before the release ends, and a run can fail after it closed its journal entry.
    note("This summary does not know how the release ended. A failed run can still have completed it, so remove "
         "nothing. The versions above only ran before it, and a failed release can have left them, so never roll back "
         "to them from here. Inspect again and follow \"Recovering\" in docs/operations/03_release.md. Only that "
         "inspection can name versions to roll back to. Keep the database: migrations only add to the schema, and Time "
         "Travel would drop later writes. For damaged data follow docs/operations/d1-restore.md with the last time the "
         "data is known to be good.")


def run_deploy(service, command, **kwargs):
    with tempfile.TemporaryDirectory() as folder:
        output = Path(folder, "wrangler-output.json")
        env = kwargs.pop("env", os.environ) | {"WRANGLER_OUTPUT_FILE_PATH": str(output)}
        subprocess.run(command, env=env, check=True, **kwargs)
        lines = output.read_text().splitlines() if output.exists() else []
    versions = {entry.get("version_id") for entry in map(json.loads, lines)
                if entry.get("type") == "deploy" and entry.get("worker_name") == service}
    if len(versions) != 1 or not all(isinstance(version, str) and version.strip() for version in versions):
        raise SystemExit(f"Wrangler did not report which version of {service} it deployed.")
    return versions.pop()


def web_script(step, *args):
    subprocess.run(["bash", str(ROOT / "scripts/deploy-web.sh"), "production", step, *args], cwd=ROOT, check=True)


def upload_web(web, before_upload):
    with tempfile.TemporaryDirectory() as folder:
        prepared = Path(folder, "upload")
        web_script("prepare", str(prepared))
        command = prepared.read_text().split("\0")[:-1]
    before_upload()
    return run_deploy(web.service, command, cwd=ROOT)


def described(version):
    return f"version {version}" if version else "no readable deployment"


def attach(target):
    """Wrangler sends this request too, but with stdout not a TTY it sets override_existing_origin and
    override_existing_dns_record, taking a hostname from another Worker or DNS record. With every override
    off, the request leaves Cloudflare to refuse a taken hostname.
    """
    cloudflare("PUT", f"workers/scripts/{target.service}/domains/records", {
        "override_scope": False, "override_existing_origin": False, "override_existing_dns_record": False,
        "origins": [{"hostname": target.host}],
    }, secret=target.secret)


def publish(sha, path):
    verified = Path(os.environ["RUNNER_TEMP"], "release-verified.json")
    verified.unlink(missing_ok=True)
    planned = json.loads(Path(path).read_text())
    config, web, api, live, _ = inspect(sha, journal_from_workflow())
    if planned["sha"] != sha or planned["live"] != asdict(live):
        raise SystemExit(f"Production changed since this release was planned. Planned {planned['live']}, "
                         f"found {asdict(live)}. Nothing was written.")
    attached = {api: live.api_attached, web: live.web_attached}
    expected_versions = {web: live.web, api: live.api}
    unreachable = [target for target, version in expected_versions.items() if version is None]
    # The deployment each Worker served at this release's last read, which its next upload must replace.
    serving = {}
    # What this release has done to the database so far, for a stop after an upload.
    database = {"done": f"This release has written nothing to database {live.database}." if live.database
                else "This release has not created a database."}

    def check_unchanged():
        now = release_state.attachments(read, (web, api), unreachable)
        for target, held in attached.items():
            if held and not now[target]:
                raise SystemExit(f"{target.host} is no longer attached to {target.service}.")
        for target, version in expected_versions.items():
            deployments = release_state.deployment_list(read, target)
            if (shown := first_listed(deployments)) != described(version):
                raise SystemExit(f"{target.service} has {shown} where this release expected {described(version)}. "
                                 "Another change reached it, so nothing more is written.")
            serving[target] = deployments and deployments[0]["id"]

    def uploaded(target, version):
        """A read cannot stop a change landing just before the upload, so the deployment list must show that the
        upload replaced the deployment the last read saw. If it replaced another, that one is put back."""
        # Every way the list can fail to show this release's upload on top stops the same way: the release cannot
        # tell what serves or what the upload replaced, so it names no target and asks for reconciliation.
        try:
            deployments = release_state.deployment_list(read, target)
            shown = first_listed(deployments)
            reason = shown != described(version) and (
                f"After the upload the {target.service} list shows {shown} first, where this release expected its "
                f"own upload, {described(version)}.")
        except RuntimeError as error:
            reason = f"Reading the {target.service} deployments after the upload failed: {error}."
        except SystemExit as error:
            reason = str(error)
        if reason:
            raise SystemExit(unclear(target, version, serving[target], reason, database["done"]))
        upload = deployments[0]
        replaced = deployments[1] if len(deployments) > 1 else None
        if replaced is None and serving[target]:
            reason = f"{target.service} lists nothing before this release's upload, deployment {upload['id']}."
            raise SystemExit(unclear(target, version, serving[target], reason, database["done"]))
        if replaced and replaced["id"] != serving[target]:
            put_back(target, upload, replaced, serving[target], database["done"])
        serving[target] = upload["id"]
        expected_versions[target] = version

    def claim(target):
        if not attached[target]:
            check_unchanged()
            attach(target)
            attached[target] = True

    if live.web is None:
        uploaded(web, upload_web(web, before_upload=check_unchanged))
    name = config["d1_databases"][0]["database_name"]
    if not (database_id := live.database):
        check_unchanged()
        database_id = create_database(name)
    check_unchanged()
    api_version = deploy(config, database_id, token=os.environ[api.secret], before_upload=check_unchanged)
    database["done"] = (f"This release applied its migrations to database {database_id} before uploading the API. "
                        "They stay, and the release writes nothing more to the database.")
    uploaded(api, api_version)
    unreachable = [target for target in unreachable if target is web]
    claim(api)
    smoke(f"https://{api.host}", sha, attempts=60)
    unreachable = []
    uploaded(web, upload_web(web, before_upload=check_unchanged))
    claim(web)
    web_script("smoke")
    smoke(f"https://{api.host}", sha)
    expected = release_state.Live(expected_versions[web], expected_versions[api], True, True, database_id)
    found = release_state.observe(read, web, api, name, "", {"this release used": database_id})
    if changed := [f"{key} is {value}, not {asdict(expected)[key]}"
                   for key, value in asdict(found).items() if value != asdict(expected)[key]]:
        raise SystemExit(f"Production no longer holds this release: {'; '.join(changed)}.")
    # What the journal records when it closes this release, so an inspection can tell its versions from any others.
    verified.write_text(json.dumps({"db": found.database, "web": found.web, "api": found.api}))
    note(f"Release verified on {web.host} and {api.host} at {sha} with database {database_id}.")


def unclear(target, version, seen, reason, database):
    return (f"{reason} This release uploaded version {version} to {target.service} and cannot tell what that upload "
            f"replaced. Before it, the release saw {f'deployment {seen}' if seen else 'no deployment'} serving. "
            f"{stopped(database)} {reconcile(target, seen)}")


def stopped(database):
    return f"Nothing more is written to either Worker and the journal entry stays open. {database}"


def reconcile(target, since):
    return (f"Do not redeploy or resume from this message. With whoever made each change, reconcile every deployment "
            f"{f'since {since}' if since else 'of the Worker'} in `wrangler deployments list --name {target.service}` "
            "and agree what should serve. Restore a deployment only with every version and percentage it lists, as "
            f"in `wrangler versions deploy <version-id>@<percentage>% ... --name {target.service}`. Then resume or "
            "roll back as the runbook says.")


def share(percentage):
    return str(int(percentage)) if percentage == int(percentage) else repr(percentage)


def first_listed(deployments):
    """What the list shows first, as described() names a version that takes exactly 100%, or every share."""
    if not deployments:
        return described(None)
    if len(shares := split(deployments[0])) == 1 and shares[0][1] == 100:
        return described(shares[0][0])
    return (f"deployment {deployments[0]['id']} {'split' if len(shares) > 1 else 'with only'} "
            + ", ".join(f"{version}@{share(percentage)}%" for version, percentage in shares))


def split(deployment):
    return sorted((row["version_id"], row["percentage"]) for row in deployment["versions"])


def record(deployment):
    """What a deployment is: its ID, when it was made and its shares, in any order."""
    return deployment["id"], datetime.fromisoformat(deployment["created_on"]), split(deployment)


def described_record(deployment):
    shares = ", ".join(f"{version}@{share(percentage)}%" for version, percentage in split(deployment))
    return f"{shares}, made {deployment['created_on']}"


def redeploy(target, deployment):
    specs = " ".join(f"{version}@{share(percentage)}%" for version, percentage in split(deployment))
    return f"`wrangler versions deploy {specs} --name {target.service}`"


def put_back(target, first, replaced, expected, database):
    """Cloudflare offers no conditional upload, so the release undoes its own: it deploys again exactly what served
    before its upload, every version at its percentage, then stops. Its advice names a deployment to restore only
    when the list read afterwards shows the whole history since that upload, and records the upload and the
    deployment it replaced as the first read did."""
    upload = first["id"]
    shares = ", ".join(f"{version} at {share(percentage)}%" for version, percentage in split(replaced))
    lead = (f"{target.service} changed after this release last read it: deployment {replaced['id']} ({shares}) "
            f"replaced {expected or 'no readable deployment'}, and this release's upload, deployment {upload}, "
            "then replaced it.")
    ours, refused, unanswered, unreadable = None, None, None, None
    try:
        _, result = cloudflare("POST", f"workers/scripts/{target.service}/deployments", {
            "strategy": "percentage",
            "versions": [{"version_id": version, "percentage": percentage} for version, percentage in split(replaced)],
            "annotations": {"workers/message": f"Put back after release deployment {upload} replaced it"},
        }, secret=target.secret)
        ours = result.get("id") if isinstance(result, dict) else None
    except Refused as error:
        refused = error
    except (RuntimeError, SystemExit) as error:
        # Any other failure, an unreadable reply included, may follow a put-back that landed.
        unanswered = error
    try:
        now = release_state.deployment_list(read, target) or []
    except (RuntimeError, SystemExit) as error:
        now, unreadable = [], error
    ids = [row["id"] for row in now]
    at = ids.index(upload) if upload in ids else None
    changed = [f"deployment {before['id']} was {described_record(before)} and is now {described_record(after)}"
               for before, after in ((first, now[at] if at is not None else None),
                                     (replaced, now[at + 1] if at is not None and at + 1 < len(now) else None))
               if after and after["id"] == before["id"] and record(after) != record(before)]
    if (not (refused or unanswered or unreadable or changed) and ids[:3] == [ours, upload, replaced["id"]]
            and split(now[0]) == split(replaced)):
        raise SystemExit(f"{lead} The release put {shares} back as deployment {ours} and stopped. "
                         f"{stopped(database)}")
    outcome = (f"Cloudflare refused the put-back: {refused}." if refused else
               f"The put-back got no usable answer: {unanswered}." if unanswered else "The put-back did not verify.")
    # The list shows the whole history since the upload only if it is readable, still lists the upload directly
    # above the deployment it replaced, and lists the put-back above the upload when Cloudflare accepted it.
    gap = ("whether the put-back landed is unknown" if unanswered else
           f"the list is unreadable: {str(unreadable).rstrip('.')}" if unreadable else
           f"the list does not show this release's upload, deployment {upload}" if at is None else
           f"the list does not show deployment {replaced['id']} directly below the upload" if
           ids[at + 1:at + 2] != [replaced["id"]] else
           f"the two reads contradict each other: {'; '.join(changed)}" if changed else
           "Cloudflare did not say which deployment the put-back made" if not refused and not ours else
           f"the list does not show the put-back, deployment {ours}, above the upload" if
           not refused and ours not in ids[:at] else
           f"deployment {ours} serves a different split than the put-back sent" if
           not refused and split(now[ids.index(ours)]) != split(replaced) else None)
    if gap:
        raise SystemExit(f"{lead} {outcome} It cannot show what serves or what the put-back replaced, because {gap}. "
                         f"{stopped(database)} {reconcile(target, expected)}")
    history = "; ".join(f"{row['id']} ({', '.join(f'{v}@{share(p)}%' for v, p in split(row))})"
                        for row in now[:at + 2])
    above = now[:at]
    newer = above[:above.index(next(row for row in above if row["id"] == ours))] if ours in ids else above
    overwritten = above[len(newer) + 1] if ours in ids and len(above) > len(newer) + 1 else None
    if newer:
        advice = (f"Deployment {now[0]['id']} serves and is newer than this release's deployments, so leave it "
                  "unless whoever made it agrees.")
    elif overwritten:
        advice = (f"Deployment {overwritten['id']} came after this release's upload and the put-back replaced it. "
                  "If whoever made it wants it back, deploy it again with every version and percentage it had: "
                  f"{redeploy(target, overwritten)}.")
    else:
        advice = (f"This release's upload serves directly above deployment {replaced['id']}, which it replaced. "
                  "Once the list still shows nothing newer than the upload, deploy that again with every version and "
                  f"percentage it had: {redeploy(target, replaced)}.")
    raise SystemExit(f"{lead} {outcome} The list shows the whole history since this release's last read, newest "
                     f"first: {history}. {advice} {stopped(database)}")


def deploy(config, database_id, *, token=None, dry_run=False, before_upload=lambda: None):
    # Wrangler without a TTY replaces whatever holds a hostname it is given, so it gets none. See attach().
    config = {key: value for key, value in config.items() if key not in ("route", "routes")}
    database = config["d1_databases"][0]
    database["database_id"] = str(uuid.UUID(database_id))
    with tempfile.NamedTemporaryFile(mode="w", dir=API / ".wrangler", suffix=".json") as file:
        # Wrangler resolves its entry point and migrations relative to the config.
        config["main"] = str(API / config["main"])
        database["migrations_dir"] = str(API / database["migrations_dir"])
        json.dump(config, file)
        file.flush()
        args = ["--config", file.name]
        env = os.environ | ({"CLOUDFLARE_API_TOKEN": token} if token else {})
        if dry_run:
            subprocess.run([WRANGLER, "deploy", "--no-bundle", *args, "--dry-run"], cwd=API, env=env, check=True)
            return None
        subprocess.run(
            [WRANGLER, "d1", "migrations", "apply", database["binding"], "--remote", *args],
            cwd=API, env=env, check=True,
        )
        before_upload()
        return run_deploy(config["name"], [WRANGLER, "deploy", "--no-bundle", *args], cwd=API, env=env)


def smoke_request(url):
    request = urllib.request.Request(url, headers={"User-Agent": "Core-API-Release/1.0"})
    return urllib.request.urlopen(request, timeout=10)


def smoke(url, sha, attempts=12):
    for attempt in range(attempts):
        try:
            with smoke_request(f"{url}/health") as response:
                body = json.load(response)
                if body.get("ok") is True and body.get("sha") == sha:
                    break
        except (OSError, ValueError):
            pass
        time.sleep(5)
    else:
        raise RuntimeError(f"{url}/health did not report the expected commit SHA")
    for attempt in range(12):
        try:
            smoke_request(f"{url}/missing").close()
        except urllib.error.HTTPError as error:
            with error:
                request_id = error.headers.get("X-Request-ID", "")
                body = error.read()
            if (error.code == 404 and re.fullmatch(r"[a-f0-9]{32}", request_id)
                    and f"Request ID {request_id}".encode() in body):
                message = f"Core API smoke passed at {url}/health at {sha}. 404 request ID {request_id}."
                print(message, flush=True)
                if summary := os.environ.get("GITHUB_STEP_SUMMARY"):
                    with open(summary, "a") as out:
                        print(message, file=out)
                return
            # A different edge can still be waiting for the workers.dev route.
            if error.code == 404 and body.strip() == b"error code: 1042" and attempt < 11:
                time.sleep(5)
                continue
        break
    raise RuntimeError(f"{url} error response did not expose a matching request ID")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    mode = parser.add_mutually_exclusive_group(required=True)
    mode.add_argument("--dry-run", action="store_true", help="Validate the Worker bundle and config offline")
    mode.add_argument("--preflight", action="store_true", help="Inspect production with reads only")
    mode.add_argument("--plan", metavar="FILE", help="In the release, record what production holds now")
    mode.add_argument("--publish", metavar="FILE", help="In the release, publish what the plan describes")
    args = parser.parse_args()
    sha = subprocess.check_output(["git", "rev-parse", "HEAD"], cwd=ROOT, text=True).strip()
    if args.preflight:
        # The verdict is reported by the workflow's last step, and only if main and the journal still match the
        # read this inspection used. Nothing here may look like a result.
        verdict = Path(os.environ["RUNNER_TEMP"], "inspection-verdict")
        verdict.unlink(missing_ok=True)
        journal = journal_from_workflow()
        live, kind, histories = inspect_twice(sha, journal)
        verdict.write_text(inspection_verdict(sha, kind, journal, live, histories) + " Nothing was changed.\n")
        print("Provider reads finished. The verdict waits for a second read of main and the release journal.",
              flush=True)
        return
    if not args.dry_run:
        require_production_workflow(os.environ, sha)
    if args.plan:
        plan(sha, args.plan)
        return
    check_production_flags(ROOT, sha, os.environ.get("RELEASE_RECORD", ""), release_vars())
    config = config_for(sha)
    if not (API / config["main"]).is_file():
        raise RuntimeError("The built API Worker is missing")
    (API / ".wrangler").mkdir(exist_ok=True)
    if args.dry_run:
        deploy(config, config["d1_databases"][0]["database_id"], dry_run=True)
        return
    if not list((API / config["d1_databases"][0]["migrations_dir"]).glob("*.sql")):
        raise RuntimeError("The API D1 migration files are missing")
    publish(sha, args.publish)


if __name__ == "__main__":
    try:
        main()
    except RuntimeError as error:
        raise SystemExit(str(error)) from None
