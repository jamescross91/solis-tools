"""Run the decisions CI makes: what to skip, what to require, what to retry.

GitHub is the only place a workflow runs whole, so a wrong decision shows up as
a pull request that cannot merge or, worse, as a green check that tested
nothing. These take the shell out of the workflow files and run it as written.
"""

from __future__ import annotations

import os
import re
import subprocess
import tempfile
import textwrap
import unittest
from pathlib import Path
from unittest.mock import patch

from scripts import retry_lost_runners as retry

ROOT = Path(__file__).resolve().parent
WORKFLOWS = ROOT / ".github" / "workflows"


def jobs_in(workflow: str) -> dict[str, str]:
    """Each job's text by its key. PyYAML is not a dependency of the suite."""
    body = (WORKFLOWS / workflow).read_text(encoding="utf-8").split("\njobs:\n", 1)[1]
    parts = re.split(r"^  ([\w-]+):\n", body, flags=re.MULTILINE)
    return dict(zip(parts[1::2], parts[2::2], strict=True))


def script(workflow: str, step: str) -> str:
    text = (WORKFLOWS / workflow).read_text(encoding="utf-8")
    match = re.search(
        rf"^ +- name: {re.escape(step)}\n(?:(?! +- ).*\n)*? +run: \|\n((?: {{10}}.*\n|\n)+)",
        text,
        re.MULTILINE,
    )
    assert match is not None, f"no step {step!r} in {workflow}"
    return textwrap.dedent(match[1])


def bash(source: str, cwd: Path | None = None, **environment: str) -> subprocess.CompletedProcess:
    # The flags GitHub gives a `run` step with no shell of its own.
    return subprocess.run(
        ["bash", "-e", "-c", source],
        cwd=cwd,
        env={"PATH": os.environ["PATH"], **environment},
        capture_output=True,
        text=True,
        check=False,
    )


class ChangeDetectionTests(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name) / "repository"
        self.root.mkdir()
        self.output = Path(directory.name) / "output"
        self.git("init", "-q")
        self.commit("README.md")

    def git(self, *arguments: str) -> None:
        identity = ("-c", "user.name=Test", "-c", "user.email=test@example.invalid")
        subprocess.check_call(["git", "-C", str(self.root), *identity, *arguments])

    def commit(self, path: str) -> None:
        target = self.root / path
        target.parent.mkdir(parents=True, exist_ok=True)
        with target.open("a", encoding="utf-8") as handle:
            handle.write("changed\n")
        self.git("add", "-A")
        self.git("commit", "-q", "--no-gpg-sign", "-m", path)

    def detect(self, workflow: str, step: str, event: str) -> str:
        self.output.write_text("")
        result = bash(
            script(workflow, step),
            self.root,
            EVENT=event,
            BASE_REF="HEAD^",
            GITHUB_OUTPUT=str(self.output),
        )
        self.assertEqual(result.returncode, 0, result.stderr)
        return self.output.read_text().strip()

    def assert_detects(self, workflow: str, step: str, output: str, expected: dict[str, bool]):
        for path, wanted in expected.items():
            self.commit(path)
            for event in ("pull_request", "push"):
                with self.subTest(path=path, event=event):
                    self.assertEqual(
                        self.detect(workflow, step, event), f"{output}={str(wanted).lower()}"
                    )
        # The last change was one that is ignored, and these run regardless.
        for event in ("schedule", "workflow_dispatch"):
            with self.subTest(event=event):
                self.assertEqual(self.detect(workflow, step, event), f"{output}=true")

    def test_homebrew_runs_for_everything_it_packages_and_nothing_else(self):
        """A bump of the setup-homebrew action never ran the job that uses it,
        and a change to a packaged module other than solis_poll.py was missed."""
        pyproject = (ROOT / "pyproject.toml").read_text(encoding="utf-8")
        packaged = re.search(r"^py-modules = \[(.*?)\]", pyproject, re.MULTILINE | re.DOTALL)
        assert packaged is not None
        modules = re.findall(r'"(\w+)"', packaged[1])
        self.assertIn("solis_poll", modules)
        self.assert_detects(
            "ci.yml",
            "Detect packaged changes",
            "release",
            {
                **{f"{module}.py": True for module in modules},
                "Formula/solis-tools.rb": True,
                "pyproject.toml": True,
                ".github/workflows/ci.yml": True,
                "SolisMenuBar/Sources/SolisMenuBar/DashboardView.swift": True,
                "SolisMenuBar/Resources/Info.plist": True,
                "SolisHubKit/Sources/SolisHubKit/HubClient.swift": True,
                "SolisHubKit/Tests/SolisHubKitTests/Fixtures.swift": False,
                "test_solis_poll.py": False,
                ".github/workflows/codeql.yml": False,
                "docs/architecture.md": False,
            },
        )

    def test_swift_codeql_runs_only_when_swift_or_its_workflow_changed(self):
        self.assert_detects(
            "codeql.yml",
            "Detect Swift changes",
            "swift",
            {
                "Package.swift": True,
                "SolisHubKit/Tests/SolisHubKitTests/Fixtures.swift": True,
                "SolisMenuBar/Package.resolved": True,
                ".github/workflows/codeql.yml": True,
                ".github/workflows/ci.yml": False,
                "solis_poll.py": False,
            },
        )

    def test_a_base_commit_that_is_not_there_runs_the_job(self):
        for workflow, step in (
            ("ci.yml", "Detect packaged changes"),
            ("codeql.yml", "Detect Swift changes"),
        ):
            self.output.write_text("")
            result = bash(
                script(workflow, step),
                self.root,
                EVENT="pull_request",
                BASE_REF="0" * 40,
                GITHUB_OUTPUT=str(self.output),
            )
            self.assertEqual(result.returncode, 0)
            self.assertTrue(self.output.read_text().strip().endswith("=true"))


class RequiredCheckTests(unittest.TestCase):
    def test_the_homebrew_gate_passes_only_for_a_pass_or_a_decided_skip(self):
        source = script("ci.yml", "Require Homebrew to pass or to be unneeded")
        passing = {("success", "true", "success"), ("success", "false", "skipped")}
        results = ("success", "failure", "cancelled", "skipped")
        for changes in results:
            for release in ("true", "false", ""):
                for result in results:
                    with self.subTest(changes=changes, release=release, result=result):
                        status = bash(source, CHANGES=changes, RELEASE=release, RESULT=result)
                        self.assertEqual(
                            status.returncode == 0, (changes, release, result) in passing
                        )

    def test_required_checks_report_whatever_changed(self):
        """A required check that is skipped under another name, or never
        starts, leaves a pull request waiting for it for good."""
        ci, codeql = jobs_in("ci.yml"), jobs_in("codeql.yml")
        for job, name in ((ci["homebrew-gate"], "Homebrew"), (ci["python-gate"], "Python tests")):
            self.assertIn(f"    name: {name}\n", job)
            self.assertIn("    if: always()\n", job)
        self.assertIn("    name: CodeQL (python)\n", codeql["python"])
        self.assertNotRegex(codeql["python"], r"(?m)^    (if|needs):")
        # Still required by name until the ruleset asks for "Homebrew".
        self.assertIn("    name: Homebrew (${{ matrix.os }})\n", ci["test"])
        self.assertRegex(ci["test"], r'"?macos-latest"?, "?ubuntu-latest')

    def test_the_weekly_run_needs_no_macos_runner(self):
        """Four of five weekly runs failed because GitHub had none to give."""
        found = 0
        for key, text in jobs_in("ci.yml").items():
            job = re.sub(r"(?m)^ *#.*\n", "", text)
            if "macos-latest" in job:
                found += 1
                with self.subTest(job=key):
                    self.assertRegex(
                        job,
                        r"(?m)^    if: github\.event_name != 'schedule'$"
                        r"|^        os: .*== 'schedule' && '\[\"ubuntu-latest\"\]'",
                    )
        self.assertEqual(found, 3)


def job(name: str, conclusion: str, *, ran: bool = True) -> dict:
    return {
        "name": name,
        "conclusion": conclusion,
        "runner_id": 1000004075 if ran else 0,
        "steps": [{"name": "Set up job"}] if ran else [],
    }


class RetryTests(unittest.TestCase):
    """The shapes are those GitHub's API returned for real runs."""

    lost = job("macOS menu-bar build", "cancelled", ran=False)
    passed = job("Lint, types and versions", "success")
    skipped = job("Formula style", "skipped", ran=False)

    def run_record(self, **changes) -> dict:
        return {
            "id": 7,
            "workflow_id": 3,
            "run_number": 40,
            "run_attempt": 1,
            "conclusion": "failure",
            "head_branch": "main",
            "head_repository": {"id": 1},
            **changes,
        }

    def decide(self, jobs: list[dict], others: list[dict] | None = None, **run) -> bool:
        return retry.should_retry(self.run_record(**run), jobs, others or [])

    def test_a_run_that_only_lost_its_runner_is_retried(self):
        self.assertTrue(self.decide([self.passed, self.skipped, self.lost]))

    def test_the_gate_that_failed_because_of_the_lost_job_does_not_stop_it(self):
        python = job("Python 3.14 macos-latest", "cancelled", ran=False)
        self.assertTrue(self.decide([python, job("Python tests", "failure")]))

    def test_a_job_that_ran_and_failed_is_never_retried(self):
        failures = (
            job("Python 3.14 ubuntu-latest", "failure"),
            job("Python 3.14 ubuntu-latest", "timed_out"),
            job("Python 3.14 ubuntu-latest", "cancelled"),  # stopped while running
            job("CodeQL (swift)", "failure", ran=False),  # refused, not unassigned
        )
        for failed in failures:
            with self.subTest(failed=failed):
                self.assertFalse(self.decide([failed]))
                self.assertFalse(self.decide([self.lost, failed]))
        self.assertFalse(self.decide([job("Python tests", "failure"), self.passed]))

    def test_it_happens_once(self):
        self.assertFalse(self.decide([self.lost], run_attempt=2))

    def test_a_run_somebody_cancelled_stays_cancelled(self):
        """A newer push cancels the older run, whose queued jobs look lost."""
        self.assertFalse(self.decide([self.lost], conclusion="cancelled"))

    def test_a_run_with_a_successor_is_left_alone(self):
        """They share a concurrency group, so the re-run would cancel it."""
        newer = self.run_record(run_number=41)
        self.assertFalse(self.decide([self.lost], [self.run_record(), newer]))
        for unrelated in (
            {**newer, "head_branch": "feature"},
            {**newer, "head_repository": {"id": 2}},
            {**newer, "head_repository": None},
            {**newer, "run_number": 39},
        ):
            self.assertTrue(self.decide([self.lost], [unrelated]))

    def calls(self, jobs: list[dict], total: int | None = None) -> list[tuple[str, ...]]:
        made = []

        def api(path: str, *arguments: str):
            made.append((path, *arguments))
            if path.endswith("/runs/7"):
                return self.run_record()
            if "/attempts/1/jobs" in path:
                return {"total_count": len(jobs) if total is None else total, "jobs": jobs}
            return {"workflow_runs": [self.run_record()]}

        environment = {"GITHUB_REPOSITORY": "owner/name", "RUN_ID": "7"}
        with patch.object(retry, "api", api), patch.dict(os.environ, environment):
            with patch("builtins.print"):
                retry.main()
        return [call for call in made if len(call) > 1]

    def test_only_the_failed_jobs_of_a_lost_run_are_asked_for(self):
        self.assertEqual(
            self.calls([self.passed, self.lost]),
            [("repos/owner/name/actions/runs/7/rerun-failed-jobs", "--method", "POST")],
        )
        self.assertEqual(self.calls([self.passed, job("Installed package", "failure")]), [])
        # A page that does not hold every job may be hiding a real failure.
        self.assertEqual(self.calls([self.lost], total=101), [])

    def test_the_workflow_cannot_be_steered_by_the_run_it_judges(self):
        """workflow_run holds a write token, so nothing from a pull request may
        be checked out or reach a shell."""
        text = (WORKFLOWS / "retry.yml").read_text(encoding="utf-8")
        used = set(re.findall(r"github\.event\.workflow_run\.(\w+)", text))
        self.assertEqual(used, {"conclusion", "run_attempt", "id"})
        self.assertEqual(
            re.findall(r"^ +ref: (.*)$", text, re.MULTILINE),
            ["${{ github.event.repository.default_branch }}"],
        )
        self.assertEqual(
            re.findall(r"^ +run: (.*)$", text, re.MULTILINE),
            ["python3 scripts/retry_lost_runners.py"],
        )
        self.assertEqual(
            re.findall(r"^ +(\w[\w-]*): (read|write)$", text, re.MULTILINE),
            [("contents", "read"), ("actions", "write")],
        )


if __name__ == "__main__":
    unittest.main()
