"""Run the decisions CI makes: what to skip and what to require.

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

    def test_a_base_commit_that_is_not_there_runs_the_job(self):
        for workflow, step in (("ci.yml", "Detect packaged changes"),):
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


if __name__ == "__main__":
    unittest.main()


if __name__ == "__main__":
    unittest.main()
