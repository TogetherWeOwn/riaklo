"""Retry an interrupted PR CI run once using only trusted GitHub API data."""

import json
import os
import subprocess


def api(path, *args):
    response = subprocess.check_output(["gh", "api", path, *args], text=True)
    return json.loads(response) if response.strip() else None


def paginated(path, key=None, **fields):
    args = [arg for name, value in fields.items() for arg in ("-f", f"{name}={value}")]
    for page in api(path, "-X", "GET", "--paginate", "--slurp", *args):
        yield from page[key] if key else page


def retry(run, repository):
    if (
        run["event"] != "pull_request"
        or run["path"] != ".github/workflows/ci.yml"
        or run["run_attempt"] != 1
        or run["conclusion"] not in {"cancelled", "failure"}
        or not run["head_repository"]
    ):
        return "Run is outside the retry policy."

    repo = f"repos/{repository}"
    path = f"{repo}/actions/runs/{run['id']}"
    jobs = list(paginated(f"{path}/attempts/1/jobs", "jobs", per_page=100))
    # The required summary can fail solely because a dependency was cancelled.
    checks = [job for job in jobs if job["name"] != "Rust checks"]
    if not any(job["conclusion"] == "cancelled" for job in jobs):
        return "No job was cancelled."
    if any(job["conclusion"] not in {"success", "skipped", "cancelled"} for job in checks):
        return "A check failed independently of the cancellation."

    source = run["head_repository"]
    branch = run["head_branch"]
    candidates = paginated(
        f"{repo}/actions/workflows/{run['workflow_id']}/runs",
        "workflow_runs",
        event="pull_request",
        branch=branch,
        created=f">={run['created_at']}",
        per_page=100,
    )
    if any(
        candidate["run_number"] > run["run_number"]
        and (candidate["head_repository"] or {}).get("id") == source["id"]
        for candidate in candidates
    ):
        return "A newer CI run already covers this branch."

    # The run's pull_requests array can be empty, including for forks.
    prs = list(paginated(
        f"{repo}/pulls", state="open", head=f"{source['owner']['login']}:{branch}", per_page=100
    ))
    if len(prs) != 1:
        return "The run does not have a unique open pull request."
    pr = prs[0]
    linked_prs = run.get("pull_requests", [])
    if (
        (pr["head"]["repo"] or {}).get("id") != source["id"]
        or pr["head"]["sha"] != run["head_sha"]
        or (linked_prs and {entry["number"] for entry in linked_prs} != {pr["number"]})
    ):
        return "The pull request has superseded this run."

    current = api(path)
    if current["run_attempt"] != 1 or current["status"] != "completed":
        return "Another retry already started."
    api(f"{path}/rerun-failed-jobs", "-X", "POST")
    return f"Queued one retry for CI run {run['id']} on PR #{pr['number']}."


if __name__ == "__main__":
    with open(os.environ["GITHUB_EVENT_PATH"], encoding="utf-8") as event:
        print(retry(json.load(event)["workflow_run"], os.environ["GITHUB_REPOSITORY"]))
