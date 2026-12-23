"""End-to-end tests that run the real hypervolt-login CLI against a fake
Hypervolt cloud.

The SolisMenuBar app's sign-in form drives this exact script as a
subprocess: its arguments, its stdin handling and the exact text of its
stdout/stderr are a contract the Swift side depends on, so that contract is
pinned here rather than only proven by running the app.
"""

from __future__ import annotations

import json
import os
import socket
import subprocess
import sys
import tempfile
import types
import unittest
from pathlib import Path

from fake_hypervolt import FakeHypervoltCloud

LOGIN = str(Path(__file__).with_name("hypervolt_login.py"))
TIMEOUT = 10
# Python on a Mac refuses bytes that are not text as it reads them, before the
# prompt's line has ended. In a C locale, as on CI's Linux, it lets them past.
STRICT = {"PYTHONIOENCODING": "utf-8:strict"}


def run_login(
    fake: FakeHypervoltCloud,
    credentials_path: Path,
    *,
    password: str = "hunter2",
    email: str = "driver@example.com",
    stdin: str | None = None,
    env: dict[str, str] | None = None,
) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        [
            sys.executable,
            LOGIN,
            "--credentials",
            str(credentials_path),
            "--email",
            email,
            "--token-host",
            "127.0.0.1",
            "--token-port",
            str(fake.port),
            "--api-host",
            "127.0.0.1",
            "--api-port",
            str(fake.port),
            "--insecure",
        ],
        input=password + "\n" if stdin is None else stdin,
        errors="surrogateescape",
        env={**os.environ, **(env or {})},
        # As the hub runs it: no terminal for getpass to prefer to stdin.
        start_new_session=True,
        capture_output=True,
        text=True,
        timeout=TIMEOUT,
        check=False,
    )


class HypervoltLoginTests(unittest.TestCase):
    def test_a_successful_sign_in_saves_owner_only_credentials(self):
        with (
            tempfile.TemporaryDirectory() as directory,
            FakeHypervoltCloud(charger_id="abc123") as fake,
        ):
            credentials_path = Path(directory) / "hypervolt.json"
            process = run_login(fake, credentials_path)
            self.assertEqual(process.returncode, 0, process.stderr)
            self.assertIn("Saved a Hypervolt refresh token for charger abc123", process.stdout)
            self.assertIn("password was not stored", process.stdout)
            self.assertEqual(oct(credentials_path.stat().st_mode)[-3:], "600")
            saved_text = credentials_path.read_text(encoding="utf-8")
            self.assertNotIn("password", saved_text)
            saved = json.loads(saved_text)
            self.assertEqual(saved["charger_id"], "abc123")
            self.assertEqual(saved["refresh_token"], fake.refresh_token)

    def test_a_refused_login_fails_closed_without_writing_a_file(self):
        with tempfile.TemporaryDirectory() as directory, FakeHypervoltCloud() as fake:
            fake.refuse_tokens = True
            credentials_path = Path(directory) / "hypervolt.json"
            process = run_login(fake, credentials_path)
            self.assertEqual(process.returncode, 1)
            self.assertIn("error: Hypervolt login was refused", process.stderr)
            self.assertFalse(credentials_path.exists())

    def test_every_failure_ends_with_an_error_line(self):
        """The sign-in forms show the last line that starts with `error: `,
        and without one they could only say that it had failed."""
        with tempfile.TemporaryDirectory() as directory, FakeHypervoltCloud() as fake:
            file = Path(directory) / "file"
            file.write_text("")
            good = Path(directory) / "hypervolt.json"
            with socket.socket() as probe:
                probe.bind(("127.0.0.1", 0))
                closed = types.SimpleNamespace(port=probe.getsockname()[1])
            unusable = FakeHypervoltCloud()
            unusable.raw_replies["token"] = b"HTTP/1.1 200 OK\r\nContent-Length: 2\r\n\r\n{}"
            down = FakeHypervoltCloud()
            down.raw_replies["token"] = b"HTTP/1.1 502 Bad\r\nContent-Length: 0\r\n\r\n"
            empty = FakeHypervoltCloud(charger_id="")
            with unusable, down, empty:
                for name, result, wanted in (
                    ("offline", run_login(closed, good), "could not reach"),
                    ("unusable", run_login(unusable, good), "without a usable token"),
                    ("down", run_login(down, good), "answered HTTP 502"),
                    ("no charger", run_login(empty, good), "has no chargers"),
                    ("save", run_login(fake, file / "hypervolt.json"), "cannot write"),
                    ("folder", run_login(fake, Path(directory)), "cannot write"),
                    ("token as path", run_login(fake, Path("eyJx")), "not a file path"),
                    ("nothing typed", run_login(fake, good, stdin=""), "typed"),
                    ("not text", run_login(fake, good, stdin="hunter2\udcff\n"), "unexpected"),
                    (
                        "not text, on a Mac",
                        run_login(fake, good, stdin="hunter2\udcff\n", env=STRICT),
                        "unexpected UnicodeDecodeError",
                    ),
                ):
                    with self.subTest(name):
                        self.assertNotEqual(result.returncode, 0)
                        last = result.stderr.splitlines()[-1]
                        self.assertTrue(last.startswith("error: "), result.stderr)
                        self.assertIn(wanted, last)
                        self.assertNotIn("Traceback", result.stderr)
                        self.assertNotIn("hunter2", result.stdout + result.stderr)
            self.assertFalse(good.exists())
            # Nor is the token left behind under another name.
            self.assertFalse(Path(f"{directory}.tmp").exists())

    def test_missing_password_is_rejected_before_any_network_call(self):
        with tempfile.TemporaryDirectory() as directory, FakeHypervoltCloud() as fake:
            credentials_path = Path(directory) / "hypervolt.json"
            process = run_login(fake, credentials_path, password="")
            self.assertEqual(process.returncode, 2)
            self.assertIn("both an email and a password are required", process.stderr)
            self.assertEqual(fake.token_requests, [])
            self.assertFalse(credentials_path.exists())

    def test_a_token_given_as_the_credentials_path_is_rejected_unechoed(self):
        token = "eyJhbGciOiJIUzI1NiJ9.fakefakefake.fakefakefake"
        with FakeHypervoltCloud() as fake:
            process = run_login(fake, Path(token))
            self.assertEqual(process.returncode, 2)
            self.assertIn("looks like a token, not a file path", process.stderr)
            self.assertNotIn(token, process.stdout + process.stderr)
            self.assertEqual(fake.token_requests, [])
            self.assertFalse(Path(token).exists())


if __name__ == "__main__":
    unittest.main()
