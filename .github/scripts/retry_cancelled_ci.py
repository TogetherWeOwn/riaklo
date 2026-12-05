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
        or run["conclusion"] not in {"cancelled", "failure", "timed_out"}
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
    newer_runs = [
        candidate
        for candidate in paginated(
            f"{repo}/actions/workflows/{run['workflow_id']}/runs",
            "workflow_runs",
            event="pull_request",
            branch=branch,
            created=f">={run['created_at']}",
            per_page=100,
        )
        if candidate["run_number"] > run["run_number"]
        and (candidate["head_repository"] or {}).get("id") == source["id"]
    ]

    current = api(path)
    if current["run_attempt"] != 1 or current["status"] != "completed":
        return "Another retry already started."

    # Read the live PR head last. The run can omit PR links, including for forks.
    matching_prs = [
        pr
        for pr in paginated(
            f"{repo}/pulls", state="open", head=f"{source['owner']['login']}:{branch}", per_page=100
        )
        if (pr["head"]["repo"] or {}).get("id") == source["id"]
        and pr["head"]["sha"] == run["head_sha"]
    ]
    linked_prs = {pr["number"] for pr in run.get("pull_requests", [])}
    prs = [pr for pr in matching_prs if not linked_prs or pr["number"] in linked_prs]
    if len(prs) != 1:
        return "The run does not have a unique open pull request at this SHA."

    number = prs[0]["number"]
    for candidate in newer_runs:
        candidate_prs = {pr["number"] for pr in candidate.get("pull_requests", [])}
        if number in candidate_prs or (
            not candidate_prs and len(matching_prs) == 1 and candidate["head_sha"] == run["head_sha"]
        ):
            return "A newer CI run already covers this pull request."

    # GitHub's failed-jobs endpoint includes cancelled jobs and their dependents.
    api(f"{path}/rerun-failed-jobs", "-X", "POST")
    return f"Queued one retry for CI run {run['id']} on PR #{number}."


if __name__ == "__main__":
    with open(os.environ["GITHUB_EVENT_PATH"], encoding="utf-8") as event:
        print(retry(json.load(event)["workflow_run"], os.environ["GITHUB_REPOSITORY"]))
