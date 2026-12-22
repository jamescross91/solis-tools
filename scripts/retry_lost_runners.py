#!/usr/bin/env python3
"""Decide whether a failed workflow run only failed for want of a runner.

GitHub cancels a job it cannot find a machine for after 15 minutes or so, and
the run then fails although nothing in it did. From mid-November 2026 that hit
most weekly CI runs, always on macOS. The Retry workflow asks this script about
each failed run and re-runs its failed jobs once when the answer is yes.

A job that got a runner and failed is a result, never retried here.
"""

from __future__ import annotations

import json
import os
import subprocess
from typing import Any

# Jobs that only restate other jobs' results. One that failed because a runner
# was lost must not look like a real failure; if a job it covers really failed,
# that job is in the list under its own name and stops the retry.
AGGREGATE_JOBS = {"Python tests", "Homebrew"}
PASSED = {"success", "skipped", "neutral"}


def never_started(job: dict[str, Any]) -> bool:
    return job["conclusion"] == "cancelled" and not job["runner_id"] and not job["steps"]


def only_lost_runners(jobs: list[dict[str, Any]]) -> bool:
    unsuccessful = [job for job in jobs if job["conclusion"] not in PASSED]
    return any(never_started(job) for job in unsuccessful) and all(
        never_started(job) or job["name"] in AGGREGATE_JOBS for job in unsuccessful
    )


def superseded(run: dict[str, Any], others: list[dict[str, Any]]) -> bool:
    """Whether the same branch has a later run, which a re-run would cancel:
    the two share a concurrency group and the last one to start wins."""
    return any(
        other["run_number"] > run["run_number"]
        and other["head_branch"] == run["head_branch"]
        and (other["head_repository"] or {}).get("id") == (run["head_repository"] or {}).get("id")
        for other in others
    )


def should_retry(
    run: dict[str, Any], jobs: list[dict[str, Any]], others: list[dict[str, Any]]
) -> bool:
    # A run cancelled by a person or by a newer push also leaves jobs that
    # never started, but concludes "cancelled"; a lost runner concludes
    # "failure". Attempt 2 is this script's own work, so it stops there.
    return (
        run["conclusion"] == "failure"
        and run["run_attempt"] == 1
        and only_lost_runners(jobs)
        and not superseded(run, others)
    )


def api(path: str, *arguments: str) -> Any:
    output = subprocess.check_output(["gh", "api", *arguments, path], text=True)
    return json.loads(output) if output.strip() else None


def main() -> None:
    repository = os.environ["GITHUB_REPOSITORY"]
    actions = f"repos/{repository}/actions"
    run = api(f"{actions}/runs/{int(os.environ['RUN_ID'])}")
    jobs = api(f"{actions}/runs/{run['id']}/attempts/1/jobs?per_page=100")
    others = api(f"{actions}/workflows/{run['workflow_id']}/runs?per_page=100")
    if jobs["total_count"] > len(jobs["jobs"]):
        print("Not retried: the run has more jobs than were read.")
    elif should_retry(run, jobs["jobs"], others["workflow_runs"]):
        api(f"{actions}/runs/{run['id']}/rerun-failed-jobs", "--method", "POST")
        print("Retried the jobs that never got a runner.")
    else:
        print("Not retried: the run failed for another reason, or is no longer the latest.")


if __name__ == "__main__":
    main()
