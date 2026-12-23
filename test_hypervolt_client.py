"""Exercises hypervolt_client.py against fake_hypervolt.py.

Hypervolt's API is undocumented and reverse-engineered (see
docs/hypervolt-integration.md); these tests pin the wire behaviour this
project depends on so a change on either side fails here, the same role
test_end_to_end.py plays for fake_inverter.py.
"""

from __future__ import annotations

import json
import tempfile
import time
import unittest
from pathlib import Path
from unittest.mock import patch

from fake_hypervolt import FakeHypervoltCloud
from hypervolt_client import (
    HypervoltAuthError,
    HypervoltClient,
    HypervoltCredentials,
    HypervoltError,
    HypervoltProtocolError,
)
from solis_poll import HypervoltCurrentActuator, HypervoltLink


def make_client(fake: FakeHypervoltCloud, **overrides) -> HypervoltClient:
    credentials = HypervoltCredentials(refresh_token=fake.refresh_token)
    kwargs = {
        "timeout": 5.0,
        "token_host": "127.0.0.1",
        "token_port": fake.port,
        "api_host": "127.0.0.1",
        "api_port": fake.port,
        "use_tls": False,
    }
    kwargs.update(overrides)
    return HypervoltClient(credentials, **kwargs)


class CredentialsTests(unittest.TestCase):
    def test_missing_file_fails_closed_with_a_setup_hint(self):
        with tempfile.TemporaryDirectory() as directory:
            with self.assertRaisesRegex(HypervoltAuthError, "hypervolt-login"):
                HypervoltCredentials.load(Path(directory) / "missing.json")

    def test_round_trips_and_is_written_owner_only(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "hypervolt.json"
            HypervoltCredentials(refresh_token="abc123", charger_id="deadbeef").save(path)
            self.assertEqual(oct(path.stat().st_mode)[-3:], "600")
            restored = HypervoltCredentials.load(path)
            self.assertEqual(restored.refresh_token, "abc123")
            self.assertEqual(restored.charger_id, "deadbeef")

    def test_a_credentials_file_never_contains_a_password(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "hypervolt.json"
            HypervoltCredentials(refresh_token="abc123").save(path)
            self.assertNotIn("password", path.read_text(encoding="utf-8"))


def _free_port() -> int:
    import socket

    with socket.socket() as probe:
        probe.bind(("127.0.0.1", 0))
        return probe.getsockname()[1]


class ClientLifecycleTests(unittest.TestCase):
    def test_connect_discovers_the_charger_and_reads_the_snapshot(self):
        with FakeHypervoltCloud() as fake:
            client = make_client(fake)
            client.connect()
            try:
                self.assertEqual(client.charger_id, fake.charger_id)
                self.assertTrue(client.state.connected)
                deadline = time.monotonic() + 2
                while time.monotonic() < deadline and client.state.max_current_ma is None:
                    client.poll()
                    time.sleep(0.01)
                self.assertEqual(client.state.max_current_ma, 32000)
            finally:
                client.close()

    def test_session_state_arrives_on_the_sync_socket(self):
        """Hypervolt retired the separate session socket (it answers 404) and
        pushes live charging state on the sync socket as `get.session`."""
        with FakeHypervoltCloud() as fake:
            client = make_client(fake)
            client.connect()
            try:
                fake.set_charging(True, true_milli_amps=14800, watt_hours=378)
                deadline = time.monotonic() + 2
                while time.monotonic() < deadline and client.state.charging is not True:
                    client.poll()
                    time.sleep(0.01)
                self.assertTrue(client.state.charging)
                self.assertEqual(client.state.true_milli_amps, 14800)
                self.assertEqual(client.state.watt_hours, 378)
                self.assertIsNone(client.state.session_error)
            finally:
                client.close()

    def test_a_connection_gone_silent_is_reported_lost_and_reconnects(self):
        """A network blip left the sync socket looking open for 36 hours with
        nothing arriving, so the charger showed no readings and was never
        reconnected."""
        with FakeHypervoltCloud() as fake:
            client = make_client(fake)
            client.keepalive_ping_s = 0.05
            client.silent_limit_s = 0.3
            client.connect()
            try:
                fake.silent = True
                deadline = time.monotonic() + 3
                with self.assertRaisesRegex(HypervoltProtocolError, "sent nothing"):
                    while time.monotonic() < deadline:
                        client.poll()
                        time.sleep(0.01)
                self.assertFalse(client.state.connected)

                fake.silent = False
                client.connect()
                fake.set_charging(True, true_milli_amps=16000)
                deadline = time.monotonic() + 2
                while time.monotonic() < deadline and client.state.charging is not True:
                    client.poll()
                    time.sleep(0.01)
                self.assertTrue(client.state.charging)
            finally:
                client.close()

    def test_pings_keep_a_quiet_but_live_connection(self):
        with FakeHypervoltCloud() as fake:
            client = make_client(fake)
            client.keepalive_ping_s = 0.05
            client.silent_limit_s = 0.3
            client.connect()
            try:
                deadline = time.monotonic() + 1.0
                while time.monotonic() < deadline:
                    client.poll()
                    time.sleep(0.01)
                self.assertTrue(client.state.connected)
            finally:
                client.close()

    def test_a_quiet_link_stays_distinguishable_from_a_dead_one(self):
        """Values can stop arriving while the car is idle, so the time of the
        last update alone read the same for a healthy link and a lost one."""
        with FakeHypervoltCloud() as fake:
            client = make_client(fake)
            client.keepalive_ping_s = 0.05
            client.silent_limit_s = 60.0
            self.assertIsNone(client.state.last_frame_monotonic)

            def run(seconds: float) -> None:
                deadline = time.monotonic() + seconds
                while time.monotonic() < deadline:
                    client.poll()
                    time.sleep(0.01)

            client.connect()
            try:
                # Connected, but nothing has been read from the link yet.
                self.assertIsNone(client.state.last_frame_monotonic)
                run(0.3)
                updated = client.state.updated_monotonic
                run(0.5)
                # Only pongs arrived: no new values, but proof of a live link.
                self.assertEqual(client.state.updated_monotonic, updated)
                self.assertGreater(client.state.last_frame_monotonic, updated + 0.3)

                fake.silent = True
                run(0.2)  # whatever was already on its way
                last_frame = client.state.last_frame_monotonic
                run(0.3)
                self.assertEqual(client.state.last_frame_monotonic, last_frame)
                self.assertTrue(client.state.connected)

                # A new socket that delivers nothing is not evidence of life.
                client.close()
                client.connect()
                run(0.2)
                self.assertTrue(client.state.connected)
                self.assertEqual(client.state.last_frame_monotonic, last_frame)
            finally:
                client.close()

    def test_an_unreachable_api_is_a_hypervolt_error_not_a_bare_socket_error(self):
        from hypervolt_client import HypervoltProtocolError

        with FakeHypervoltCloud() as fake:
            client = make_client(fake)
            client._ensure_access_token()
            client.charger_id = fake.charger_id
            client.api_port = _free_port()
            with self.assertRaises(HypervoltProtocolError):
                client.connect()

    def test_a_stored_charger_id_skips_discovery(self):
        with FakeHypervoltCloud(charger_id="already-known") as fake:
            client = make_client(fake)
            client.credentials.charger_id = "already-known"
            client.charger_id = "already-known"
            client.connect()
            try:
                self.assertEqual(len(fake.token_requests), 1)
            finally:
                client.close()

    def test_refresh_token_is_rotated_and_persisted_by_the_caller(self):
        with FakeHypervoltCloud() as fake:
            original_refresh = fake.refresh_token
            client = make_client(fake)
            client.connect()
            try:
                self.assertNotEqual(client.credentials.refresh_token, original_refresh)
                self.assertEqual(fake.token_requests[0]["grant_type"], "refresh_token")
                self.assertEqual(fake.token_requests[0]["refresh_token"], original_refresh)
            finally:
                client.close()

    def test_an_invalid_refresh_token_fails_closed(self):
        with FakeHypervoltCloud() as fake:
            fake.refuse_tokens = True
            client = make_client(fake)
            with self.assertRaises(HypervoltAuthError) as raised:
                client.connect()
        # Not a network fault, although the exception is an OSError.
        self.assertTrue(str(raised.exception).startswith("Hypervolt login was refused (HTTP 401)"))
        self.assertNotIn("could not reach", str(raised.exception))

    def test_an_account_with_no_chargers_fails_closed(self):
        with FakeHypervoltCloud() as fake:
            fake.charger_id = ""
            client = make_client(fake)
            with self.assertRaisesRegex(HypervoltAuthError, "^this Hypervolt account has no"):
                client.connect()

    def test_a_login_service_that_is_failing_has_not_refused_anyone(self):
        with FakeHypervoltCloud() as fake:
            fake.raw_replies["token"] = (
                b"HTTP/1.1 503 Down\r\nContent-Length: 12\r\n\r\n<html>secret"
            )
            with self.assertRaisesRegex(HypervoltAuthError, "answered HTTP 503") as raised:
                make_client(fake).connect()
        self.assertNotIn("refused", str(raised.exception))
        self.assertNotIn("secret", str(raised.exception))


def http_reply(body: bytes, length: int | None = None) -> bytes:
    size = len(body) if length is None else length
    return f"HTTP/1.1 200 OK\r\nContent-Length: {size}\r\n\r\n".encode("ascii") + body


class BadReplyTests(unittest.TestCase):
    """Every way the cloud can answer badly is a HypervoltError.

    Anything else ends the poller, and the voltage protection with it."""

    def test_an_unusable_login_reply_is_an_authentication_error(self):
        replies = {
            "cut short": http_reply(b'{"access_token": "a"', length=400),
            "not HTTP": b"SSH-2.0-OpenSSH_9.9\r\n",
            "no fields": http_reply(b"{}"),
            "not an object": http_reply(b"[1]"),
            "null fields": http_reply(
                b'{"access_token": "a", "refresh_token": "b", "expires_in": null}'
            ),
            "not text": http_reply(b"\xff\xfe\xfd"),
        }
        for name, reply in replies.items():
            with self.subTest(name), FakeHypervoltCloud() as fake:
                fake.raw_replies["token"] = reply
                with self.assertRaises(HypervoltAuthError):
                    make_client(fake).connect()

    def test_an_unusable_charger_list_is_an_authentication_error(self):
        for body in (b"[]", b'{"chargers": 3}', b'{"chargers": {"id": 1}}', b"\xff"):
            with self.subTest(body), FakeHypervoltCloud() as fake:
                fake.raw_replies["chargers"] = http_reply(body)
                with self.assertRaises(HypervoltAuthError):
                    make_client(fake).connect()

    def test_a_new_token_is_kept_from_a_reply_that_is_otherwise_unusable(self):
        # The old one may already have been spent.
        with FakeHypervoltCloud() as fake:
            fake.raw_replies["token"] = http_reply(b'{"refresh_token": "new"}')
            client = make_client(fake)
            with self.assertRaises(HypervoltAuthError) as raised:
                client.connect()
            self.assertEqual(client.credentials.refresh_token, "new")
            self.assertNotIn("new", str(raised.exception))

    def test_a_reset_during_the_login_leaves_no_half_open_connection(self):
        with FakeHypervoltCloud() as fake:
            client = make_client(fake)
            with patch.object(HypervoltClient, "_send", side_effect=ConnectionResetError("reset")):
                with self.assertRaises(HypervoltProtocolError):
                    client.connect()
            # Used to be ValueError: select on a closed socket.
            with self.assertRaises(HypervoltError):
                client.poll()

    def test_a_ping_that_cannot_be_answered_is_a_lost_connection(self):
        with FakeHypervoltCloud() as fake:
            client = make_client(fake)
            client.connect()
            self.addCleanup(client.close)
            with patch.object(client._sync_ws, "_send_frame", side_effect=BrokenPipeError("gone")):
                fake.send_raw(b"\x89\x00")
                deadline = time.monotonic() + 2
                with self.assertRaisesRegex(HypervoltProtocolError, "gone"):
                    while time.monotonic() < deadline:
                        client.poll()
                        time.sleep(0.01)


class SavingTests(unittest.TestCase):
    """The login service may accept a refresh token only once."""

    def test_a_rotated_token_is_saved_before_the_websocket_is_tried(self):
        with FakeHypervoltCloud() as fake:
            saved: list[str] = []
            client = make_client(
                fake, on_credentials_changed=lambda c: saved.append(c.refresh_token)
            )
            client.charger_id = fake.charger_id
            client.api_port = _free_port()
            with self.assertRaises(HypervoltProtocolError):
                client.connect()
            self.assertEqual(saved, [fake.refresh_token])

    def test_a_failed_save_does_not_stop_the_connection_and_is_tried_again(self):
        with FakeHypervoltCloud() as fake:
            attempts: list[str | None] = []

            def save(credentials: HypervoltCredentials) -> None:
                attempts.append(credentials.charger_id)
                if len(attempts) < 3:
                    raise OSError("disk full")

            client = make_client(fake, on_credentials_changed=save)
            self.addCleanup(client.close)
            client.connect()
            self.assertEqual(attempts, [None, fake.charger_id])
            for _ in range(2):
                client.close()
                client.connect()
            # Saved once it could be, and not again: nothing had changed.
            self.assertEqual(len(attempts), 3)

    def test_the_access_token_is_dropped_when_the_login_is_answered_by_a_close(self):
        with FakeHypervoltCloud() as fake:
            client = make_client(fake)
            self.addCleanup(client.close)

            def connect_until_lost() -> None:
                client.connect()
                deadline = time.monotonic() + 2
                with self.assertRaises(HypervoltProtocolError):
                    while time.monotonic() < deadline:
                        client.poll()
                        if client.state.max_current_ma is not None:
                            fake.drop_all_connections()
                        time.sleep(0.01)

            connect_until_lost()  # An ordinary drop: the token is still good.
            fake.close_after_login = True
            connect_until_lost()
            self.assertEqual(len(fake.token_requests), 1)
            with self.assertRaises(HypervoltProtocolError):
                client.connect()
                while True:
                    client.poll()
            self.assertEqual(len(fake.token_requests), 2)


class RefusedLoginTests(unittest.TestCase):
    def poll_for(self, client: HypervoltClient, seconds: float = 2) -> None:
        deadline = time.monotonic() + seconds
        while time.monotonic() < deadline:
            client.poll()
            time.sleep(0.01)

    def test_a_refused_login_ends_the_connection(self):
        """The socket stays open and answers pings, so the charger showed as
        connected, with no readings and no error, for good."""
        with FakeHypervoltCloud() as fake:
            fake.refuse_login = True
            client = make_client(fake)
            self.addCleanup(client.close)
            client.connect()
            with self.assertRaisesRegex(HypervoltAuthError, "refused the login"):
                self.poll_for(client)
            self.assertFalse(client.state.connected)
            # So that the poller waits before it tries again.
            self.assertFalse(client.heard)
            fake.refuse_login = False
            client.connect()
            # The access token was what was refused.
            self.assertEqual(len(fake.token_requests), 2)

    def test_no_other_message_ends_a_working_connection(self):
        with FakeHypervoltCloud() as fake:
            client = make_client(fake)
            self.addCleanup(client.close)
            client.connect()
            for message in (
                {"id": 0, "result": {"authenticated": True}},
                {"id": 0, "result": {}},
                {"id": 0, "result": {"authenticated": None}},
                {"id": 0, "result": {"authenticated": "false"}},
                {"id": 0, "result": [{"authenticated": False}]},
                {"method": "x", "params": {"authenticated": False}},
                {"authenticated": False},
                {"id": "1", "error": {"code": 409, "error": "Concurrent modifications"}},
                {"id": "1", "error": "schedules.get not allowed"},
                {"something": "new"},
            ):
                body = json.dumps(message).encode()
                fake.send_raw(b"\x81" + bytes([len(body)]) + body)
            self.poll_for(client, 0.3)
            self.assertTrue(client.state.connected)
            self.assertEqual(client.state.max_current_ma, 32000)

    def test_an_error_in_answer_to_the_login_is_a_refusal(self):
        with FakeHypervoltCloud() as fake:
            fake.login_answer = {"error": {"code": 401, "message": "Unauthorized"}}
            client = make_client(fake)
            self.addCleanup(client.close)
            client.connect()
            with self.assertRaisesRegex(HypervoltAuthError, "refused the login"):
                self.poll_for(client)
            self.assertFalse(client.state.connected)

    def test_the_poller_waits_longer_each_time_a_login_leads_nowhere(self):
        """The answer arrives after the connection has been made, so signing in
        again at once would do the same on every cycle."""
        error = {"error": {"code": 401, "message": "Unauthorized"}}
        for name, answer, close, reported in (
            ("refused", {"result": {"authenticated": False}}, False, "refused the login"),
            ("an error", error, False, "refused the login"),
            ("accepted, then closed", {"result": {"authenticated": True}}, True, "was closed"),
        ):
            with self.subTest(name), FakeHypervoltCloud() as fake:
                fake.login_answer = answer
                fake.close_after_answer = close
                self.check_backoff(fake, reported)

    def check_backoff(self, fake: FakeHypervoltCloud, reported: str) -> None:
        actuator = HypervoltCurrentActuator(make_client(fake), 6, 32, 5)
        link = HypervoltLink(actuator.client, actuator)
        self.addCleanup(link.close)
        now, sign_ins, errors = 0.0, [], set()
        deadline = time.monotonic() + 10
        while len(sign_ins) < 4 and time.monotonic() < deadline:
            before = len(fake.token_requests)
            link.poll(now)
            while link.connecting and link.outcome.empty():
                time.sleep(0.005)
            # Each attempt also gets a new token: the old one may be the reason.
            if len(fake.token_requests) > before:
                sign_ins.append(now)
            if actuator.last_error:
                errors.add(actuator.last_error)
            time.sleep(0.02)
            now += 0.25
        gaps = [b - a for a, b in zip(sign_ins, sign_ins[1:], strict=False)]
        self.assertEqual(len(gaps), 3)
        for gap, least in zip(gaps, (1, 2, 4), strict=True):
            self.assertGreaterEqual(gap, least)
        self.assertEqual(len(errors), 1)
        self.assertIn(reported, errors.pop())


class TelemetryAndControlTests(unittest.TestCase):
    def test_one_poll_reads_everything_that_is_waiting(self):
        """A pong read as "nothing more", so newer readings waited a cycle."""
        with FakeHypervoltCloud() as fake:
            client = make_client(fake)
            self.addCleanup(client.close)
            client.connect()
            deadline = time.monotonic() + 2
            while time.monotonic() < deadline and client.state.max_current_ma is None:
                client.poll()
                time.sleep(0.01)
            pong, ping = b"\x8a\x00", b"\x89\x00"
            for charging in (b"true", b"false"):
                body = b'{"params": {"charging": ' + charging + b"}}"
                frame = b"\x81" + bytes([len(body)]) + body
                fake.send_raw(pong + ping + pong + frame)
                time.sleep(0.1)
                client.poll()
                self.assertEqual(client.state.charging, charging == b"true")

    def test_a_flood_of_frames_that_are_not_messages_does_not_hold_the_caller(self):
        """Only messages were counted, so the control loop read pings for as long
        as they kept coming."""
        for frame in (b"\x8a\x00", b"\x89\x00", b"\x82\x00"):
            with self.subTest(frame), FakeHypervoltCloud() as fake:
                client = make_client(fake)
                self.addCleanup(client.close)
                client.connect()
                ws = client._sync_ws
                assert ws is not None
                deadline = time.monotonic() + 2
                while time.monotonic() < deadline and client.state.max_current_ma is None:
                    client.poll()
                    time.sleep(0.01)
                body = b'{"params": {"charging": true}}'
                fake.send_raw(frame * 1000 + b"\x81" + bytes([len(body)]) + body)
                for _ in range(20):
                    before = ws.frames_received
                    client.poll()
                    self.assertLessEqual(ws.frames_received - before, client.max_frames_per_poll)
                    time.sleep(0.01)
                # Read in the end, across several polls.
                self.assertTrue(client.state.charging)

    def test_half_a_message_does_not_hold_up_the_caller(self):
        with FakeHypervoltCloud() as fake:
            client = make_client(fake)
            self.addCleanup(client.close)
            client.connect()
            # Until the fake has answered, its own frames could land in the middle.
            deadline = time.monotonic() + 2
            while time.monotonic() < deadline and client.state.max_current_ma is None:
                client.poll()
                time.sleep(0.01)
            body = b'{"params": {"max_current": 20000}}'
            fake.send_raw(b"\x81" + bytes([len(body)]) + body[:10])
            for _ in range(5):
                time.sleep(0.02)
                started = time.monotonic()
                client.poll()
                self.assertLess(time.monotonic() - started, 0.5)
            fake.send_raw(body[10:])
            deadline = time.monotonic() + 2
            while time.monotonic() < deadline and client.state.max_current_ma != 20000:
                client.poll()
                time.sleep(0.01)
            self.assertEqual(client.state.max_current_ma, 20000)

    def test_charging_state_arrives_on_poll_and_expires_when_stale(self):
        with FakeHypervoltCloud() as fake:
            client = make_client(fake)
            client.connect()
            try:
                self.assertFalse(client.state.is_charging(time.monotonic(), stale_age_s=30))
                fake.set_charging(True, true_milli_amps=32000, watt_hours=500)
                deadline = time.monotonic() + 2
                while time.monotonic() < deadline and client.state.charging is not True:
                    client.poll()
                    time.sleep(0.01)
                state = client.state
                self.assertTrue(state.charging)
                self.assertEqual(state.true_milli_amps, 32000)
                self.assertEqual(state.watt_hours, 500)
                self.assertTrue(state.is_charging(time.monotonic(), stale_age_s=30))
                # Fail closed: telemetry older than the configured age is not
                # trusted, so a stalled connection reads as "not charging"
                # rather than as whatever it last confirmed.
                self.assertFalse(state.is_charging(time.monotonic() + 60, stale_age_s=30))
            finally:
                client.close()

    def test_set_max_current_round_trips_through_a_confirmed_push(self):
        with FakeHypervoltCloud() as fake:
            client = make_client(fake)
            client.connect()
            try:
                deadline = time.monotonic() + 2
                while time.monotonic() < deadline and client.state.max_current_ma is None:
                    client.poll()
                    time.sleep(0.01)
                self.assertEqual(client.state.max_current_ma, 32000)
                client.set_max_current_ma(6000)
                deadline = time.monotonic() + 2
                while time.monotonic() < deadline and client.state.max_current_ma != 6000:
                    client.poll()
                    time.sleep(0.01)
                self.assertEqual(client.state.max_current_ma, 6000)
                self.assertEqual(fake.applied[-1], {"max_current": 6000})
            finally:
                client.close()

    def test_set_max_current_is_clamped_to_hardware_bounds(self):
        with FakeHypervoltCloud() as fake:
            client = make_client(fake)
            client.connect()
            try:
                client.set_max_current_ma(1)
                client.poll()
                client.set_max_current_ma(999_999)
                deadline = time.monotonic() + 2
                while time.monotonic() < deadline and len(fake.applied) < 2:
                    client.poll()
                    time.sleep(0.01)
                self.assertEqual(fake.applied[0]["max_current"], 6000)
                self.assertEqual(fake.applied[1]["max_current"], 32000)
            finally:
                client.close()

    def test_set_charging_enabled_false_pauses_and_is_visible_on_the_session_socket(self):
        with FakeHypervoltCloud() as fake:
            client = make_client(fake)
            client.connect()
            try:
                fake.set_charging(True, true_milli_amps=16000)
                deadline = time.monotonic() + 2
                while time.monotonic() < deadline and client.state.charging is not True:
                    client.poll()
                    time.sleep(0.01)
                client.set_charging_enabled(False)
                deadline = time.monotonic() + 2
                while time.monotonic() < deadline and client.state.charging is not False:
                    client.poll()
                    time.sleep(0.01)
                self.assertFalse(client.state.charging)
                self.assertEqual(fake.applied[-1], {"release": True})
            finally:
                client.close()

    def test_a_dropped_connection_surfaces_as_a_protocol_error(self):
        with FakeHypervoltCloud() as fake:
            client = make_client(fake)
            client.connect()
            fake.drop_all_connections()
            with self.assertRaises(HypervoltProtocolError):
                deadline = time.monotonic() + 2
                while time.monotonic() < deadline:
                    client.poll()
                    time.sleep(0.05)

    def test_every_real_message_shape_updates_the_state(self):
        # The live charging rate went missing because only `result` replies
        # were read: the session socket's bare objects and the sync socket's
        # `params` notifications were dropped without a trace.
        client = HypervoltClient(HypervoltCredentials(refresh_token="unused"))
        client._apply_message('{"id": "1", "result": [{"max_current": 16000}]}')
        self.assertEqual(client.state.max_current_ma, 16000)
        client._apply_message(
            '{"jsonrpc": "2.0", "method": "sync.apply", "params": {"max_current": 24000}}'
        )
        self.assertEqual(client.state.max_current_ma, 24000)
        client._apply_message('{"method": "sync.apply", "params": [{"max_current": 20000}]}')
        self.assertEqual(client.state.max_current_ma, 20000)
        client._apply_message(
            '{"charging": true, "session": 7, "true_milli_amps": 15800, "watt_hours": 1200}'
        )
        self.assertTrue(client.state.charging)
        self.assertEqual(client.state.true_milli_amps, 15800)
        self.assertEqual(client.state.watt_hours, 1200)
        self.assertIsNotNone(client.state.updated_monotonic)

    def test_malformed_values_are_ignored_rather_than_stored(self):
        client = HypervoltClient(HypervoltCredentials(refresh_token="unused"))
        client._apply_message('{"charging": "yes", "true_milli_amps": "lots"}')
        client._apply_message('{"max_current": NaN, "watt_hours": Infinity}')
        client._apply_message("not json")
        client._apply_message("[1, 2, 3]")
        self.assertIsNone(client.state.charging)
        self.assertIsNone(client.state.true_milli_amps)
        self.assertIsNone(client.state.updated_monotonic)

    def test_poll_before_connect_fails_closed_rather_than_crashing_oddly(self):
        with FakeHypervoltCloud() as fake:
            client = make_client(fake)
            with self.assertRaises(HypervoltError):
                client.poll()


if __name__ == "__main__":
    unittest.main()
