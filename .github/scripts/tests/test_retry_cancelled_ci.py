import unittest
from unittest.mock import patch

from retry_cancelled_ci import retry


class RetryCancelledCITest(unittest.TestCase):
    def setUp(self):
        self.repo = "owner/repo"
        self.path = f"repos/{self.repo}/actions/runs/50"
        self.source = {"id": 29, "owner": {"login": "contributor"}}
        self.run = {
            "id": 50,
            "workflow_id": 25,
            "run_number": 10,
            "run_attempt": 1,
            "path": ".github/workflows/ci.yml",
            "event": "pull_request",
            "conclusion": "cancelled",
            "head_repository": self.source,
            "head_branch": "topic",
            "head_sha": "a" * 40,
            "created_at": "2026-01-01T10:00:00Z",
            "pull_requests": [],
        }
        self.jobs = [
            {"name": "Rust checks", "conclusion": "failure"},
            {"name": "Web checks", "conclusion": "cancelled"},
            {"name": "Changed areas", "conclusion": "success"},
        ]
        self.pr = {
            "number": 12,
            "head": {"repo": self.source, "sha": self.run["head_sha"]},
        }

    def check_retry(self, *, request_retry=False, other_runs=None, other_prs=(), current_attempt=1):
        with patch("retry_cancelled_ci.api") as api:
            prs = [self.pr] if self.pr is not None else []
            api.side_effect = [
                [{"jobs": self.jobs}],
                [{"workflow_runs": other_runs or []}],
                {"run_attempt": current_attempt, "status": "completed"},
                [prs + list(other_prs)],
                None,
            ]
            retry(self.run, self.repo)
            posts = [call.args for call in api.call_args_list if "POST" in call.args]
            expected = [(f"{self.path}/rerun-failed-jobs", "-X", "POST")] if request_retry else []
            self.assertEqual(posts, expected)

    def test_interruption_retries_failed_jobs_and_summary_without_repeating_successes(self):
        for conclusion in ("cancelled", "failure", "timed_out"):
            with self.subTest(conclusion=conclusion):
                self.run["conclusion"] = conclusion
                self.check_retry(request_retry=True)

    def test_selected_job_failure_keeps_the_run_red(self):
        self.jobs[2]["conclusion"] = "failure"
        self.check_retry()

    def test_summary_failure_alone_does_not_retry(self):
        self.jobs[1]["conclusion"] = "success"
        self.check_retry()

    def test_a_job_that_hit_its_time_limit_is_not_a_cancellation(self):
        self.run["conclusion"] = "timed_out"
        self.jobs[2]["conclusion"] = "timed_out"
        self.check_retry()

    def test_a_new_push_keeps_the_old_run_cancelled(self):
        self.pr["head"]["sha"] = "b" * 40
        self.check_retry()

    def test_a_closed_pr_stays_cancelled(self):
        self.pr = None
        self.check_retry()

    def test_a_newer_run_can_supersede_the_same_sha(self):
        self.check_retry(other_runs=[{
            "run_number": 11,
            "head_repository": self.source,
            "head_sha": self.run["head_sha"],
        }])

    def test_a_newer_run_from_a_different_fork_does_not_supersede_this_pr(self):
        self.check_retry(
            request_retry=True,
            other_runs=[{
                "run_number": 11,
                "head_repository": {"id": 30},
                "head_sha": self.run["head_sha"],
            }],
        )

    def test_the_linked_pr_disambiguates_a_shared_fork_branch(self):
        self.run["pull_requests"] = [{"number": 12}]
        self.check_retry(
            request_retry=True,
            other_prs=[{**self.pr, "number": 13}],
            other_runs=[{
                "run_number": 11,
                "head_repository": self.source,
                "head_sha": self.run["head_sha"],
                "pull_requests": [{"number": 13}],
            }],
        )

    def test_multiple_unlinked_prs_at_the_same_head_stay_cancelled(self):
        self.check_retry(other_prs=[{**self.pr, "number": 13}])

    def test_mismatched_pr_link_stays_cancelled(self):
        self.run["pull_requests"] = [{"number": 13}]
        self.check_retry()

    def test_a_second_attempt_never_retries(self):
        self.run["run_attempt"] = 2
        self.check_retry()

    def test_a_retry_started_after_the_event_is_left_alone(self):
        self.check_retry(current_attempt=2)

    def test_a_release_is_not_retried(self):
        self.run["event"] = "workflow_dispatch"
        self.check_retry()
