"""End-to-end tests that run the real CLI against a fake Modbus inverter.

The unit tests in test_solis_poll.py call decoders directly. These drive
solis_poll.py as a subprocess so the parts that only exist in the main loop —
poll cadence, reconnect, the fatal-versus-transient decision, recording and
history restore — are covered without hardware.
"""

from __future__ import annotations

import json
import subprocess
import sys
import time
import unittest
from collections.abc import Sequence
from datetime import datetime
from pathlib import Path

from fake_hypervolt import FakeHypervoltCloud
from fake_inverter import FakeInverter, hybrid_bank
from fake_octopus import FAKE_API_KEY, FakeOctopusApi
from hypervolt_client import HypervoltCredentials
from octopus_client import OctopusCredentials

MONITOR = str(Path(__file__).with_name("solis_poll.py"))
TIMEOUT = 30


def run_monitor(*arguments: str, timeout: int = TIMEOUT) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        [sys.executable, MONITOR, *arguments],
        capture_output=True,
        text=True,
        timeout=timeout,
        check=False,
    )


def start_stream(*arguments: str) -> subprocess.Popen[str]:
    """Run the monitor in stream mode with a writable stdin, as the app does."""
    return subprocess.Popen(
        [sys.executable, MONITOR, "--stream-json", *arguments],
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
    )


def send(process: subprocess.Popen[str], line: str) -> float:
    assert process.stdin is not None
    process.stdin.write(line + "\n")
    process.stdin.flush()
    return time.monotonic()


def stop(process: subprocess.Popen[str]) -> None:
    process.terminate()
    process.wait(timeout=10)
    for pipe in (process.stdin, process.stdout, process.stderr):
        if pipe is not None:
            pipe.close()


def stream_samples(
    *arguments: str, wanted: int, timeout: int = TIMEOUT, commands: Sequence[str] = ()
) -> list[dict]:
    """Collect at least `wanted` stream samples, then stop the monitor."""
    process = start_stream(*arguments)
    samples: list[dict] = []
    deadline = time.monotonic() + timeout
    try:
        for command in commands:
            send(process, command)
        assert process.stdout is not None
        while len(samples) < wanted and time.monotonic() < deadline:
            line = process.stdout.readline()
            if not line:
                break
            samples.append(json.loads(line))
    finally:
        stop(process)
    return samples


def latest_events(samples: list[dict]) -> list[dict]:
    """The event log as a consumer sees it: the last list that was sent."""
    for sample in reversed(samples):
        if "recent_events" in sample["voltage_control"]:
            return sample["voltage_control"]["recent_events"]
    raise AssertionError("no sample carried recent_events")


def latest_octopus_schedule(samples: list[dict]) -> dict:
    """The charge plan as a consumer sees it: the last one that was sent."""
    for sample in reversed(samples):
        if "octopus_schedule" in sample["voltage_control"]:
            return sample["voltage_control"]["octopus_schedule"]
    raise AssertionError("no sample carried octopus_schedule")


def readings(*arguments: str) -> dict[str, str]:
    result = run_monitor("--once", *arguments)
    assert result.returncode == 0, result.stderr
    return dict(line.split("=", 1) for line in result.stdout.strip().splitlines() if "=" in line)


class SingleReadingTests(unittest.TestCase):
    def test_once_decodes_the_whole_register_bank(self):
        with FakeInverter() as inverter:
            values = readings("--host", "127.0.0.1", "--port", str(inverter.port), "--pv")

        self.assertEqual(values["model_code"], "12695")
        self.assertEqual(values["inverter_status"], "Generating")
        self.assertEqual(values["grid_voltage_v"], "242.7")
        self.assertEqual(values["inverter_temperature_c"], "52.4")
        self.assertEqual(values["battery_soc_percent"], "78")
        self.assertEqual(values["house_load_kw"], "2.32")
        self.assertEqual(values["battery_status"], "Discharging")
        self.assertEqual(values["battery_kw"], "2.50")
        self.assertEqual(values["grid_status"], "Importing")
        self.assertEqual(values["grid_kw"], "-0.50")
        self.assertEqual(values["pv_kw"], "2.50")
        self.assertEqual(values["pv_today_kwh"], "12.5")

    def test_pv_registers_stay_untouched_without_the_flag(self):
        with FakeInverter() as inverter:
            values = readings("--host", "127.0.0.1", "--port", str(inverter.port))
        self.assertNotIn("pv_kw", values)

    def test_a_logger_that_refuses_block_reads_decodes_the_same_values(self):
        """The coalesced read must fall back rather than lose the reading."""
        with FakeInverter() as inverter:
            expected = readings(
                "--host", "127.0.0.1", "--port", str(inverter.port), "--pv", "--meter-voltage"
            )
        with FakeInverter(max_read=20) as inverter:
            values = readings(
                "--host", "127.0.0.1", "--port", str(inverter.port), "--pv", "--meter-voltage"
            )
            refused = inverter.reads
        for key in ("grid_voltage_v", "meter_voltage_v", "battery_kw", "grid_kw", "pv_kw"):
            self.assertEqual(values[key], expected[key])
        self.assertGreater(refused, 8)


class StreamContractTests(unittest.TestCase):
    def test_stream_json_matches_the_documented_schema(self):
        with FakeInverter() as inverter:
            samples = stream_samples(
                "--host",
                "127.0.0.1",
                "--port",
                str(inverter.port),
                "--interval",
                "0.05",
                wanted=3,
            )

        self.assertGreaterEqual(len(samples), 3)
        sample = samples[-1]
        self.assertEqual(sample["schema_version"], 2)
        self.assertEqual(
            set(sample),
            {
                "schema_version",
                "timestamp",
                "device",
                "reading",
                "health",
                "voltage_control",
                "cadence",
                "error",
            },
        )
        self.assertEqual(sample["cadence"], {"interval_s": 0.05, "idle": False})
        self.assertEqual(sample["reading"]["battery_flow_kw"], sample["reading"]["battery_kw"])
        self.assertEqual(sample["health"]["rejected_samples"], 0)
        self.assertIsNone(sample["error"])
        self.assertTrue(sample["device"]["profile_validated"])

    def test_meter_voltage_is_an_additive_opt_in_field(self):
        with FakeInverter() as inverter:
            values = readings(
                "--host", "127.0.0.1", "--port", str(inverter.port), "--meter-voltage"
            )
        self.assertEqual(values["grid_voltage_v"], "242.7")
        self.assertEqual(values["meter_voltage_v"], "242.5")

    def test_sigterm_restores_the_baseline_before_the_poller_exits(self):
        """systemd stops the hub's child with SIGTERM, not Ctrl-C.

        It must take the same orderly path as SIGINT: restore the inverter's own
        import limit, then exit, never leaving a reduced limit behind.
        """
        import signal
        import tempfile

        bank = hybrid_bank()
        bank[33135] = 0  # charging
        bank[33251] = 2300
        bank[33263] = 0xFFFF
        bank[33264] = 0xF830  # -2.0 kW import
        bank[43488] = 100
        with tempfile.TemporaryDirectory() as directory:
            with FakeInverter(bank) as inverter:
                process = start_stream(
                    "--host",
                    "127.0.0.1",
                    "--port",
                    str(inverter.port),
                    "--interval",
                    "0.05",
                    "--slow-interval",
                    "30",
                    "--dynamic-voltage-control",
                    "--control-activation-delay",
                    "0.1",
                    "--control-settle-time",
                    "0.1",
                    "--control-journal",
                    str(Path(directory) / "journal.json"),
                    "--voltage-history-db",
                    str(Path(directory) / "history.sqlite3"),
                )
                try:
                    assert process.stdout is not None
                    deadline = time.monotonic() + TIMEOUT
                    while (43488, 40) not in inverter.writes and time.monotonic() < deadline:
                        self.assertTrue(process.stdout.readline())
                    self.assertIn((43488, 40), inverter.writes)
                    self.assertNotEqual(inverter.bank[43488], 100)
                    process.send_signal(signal.SIGTERM)
                    code = process.wait(timeout=TIMEOUT)
                finally:
                    stop(process)
                restored = inverter.bank[43488]
                last_write = inverter.writes[-1]

        self.assertEqual(code, 130)
        self.assertEqual(restored, 100)
        self.assertEqual(last_write, (43488, 100))

    def test_dynamic_import_uses_one_session_and_restores_its_baseline(self):
        import tempfile

        bank = hybrid_bank()
        bank[33135] = 0  # charging
        bank[33251] = 2300
        bank[33263] = 0xFFFF
        bank[33264] = 0xF830  # -2.0 kW import
        bank[43488] = 100
        with tempfile.TemporaryDirectory() as directory:
            with FakeInverter(bank) as inverter:
                samples = stream_samples(
                    "--host",
                    "127.0.0.1",
                    "--port",
                    str(inverter.port),
                    "--interval",
                    "0.05",
                    "--slow-interval",
                    "30",
                    "--dynamic-voltage-control",
                    "--control-activation-delay",
                    "0.1",
                    "--control-settle-time",
                    "0.1",
                    "--control-journal",
                    str(Path(directory) / "journal.json"),
                    "--voltage-history-db",
                    str(Path(directory) / "history.sqlite3"),
                    wanted=8,
                )
                writes = list(inverter.writes)
                final_import_limit = inverter.bank[43488]
                maximum_connections = inverter.maximum_active_connections

        self.assertGreaterEqual(len(samples), 8)
        self.assertIn((43488, 40), writes)
        self.assertEqual(writes[-1], (43488, 100))
        self.assertEqual(final_import_limit, 100)
        self.assertEqual(maximum_connections, 1)
        self.assertEqual(samples[-1]["voltage_control"]["voltage_source"].split()[-1], "33251")
        # The configuration goes out once and the event log only when it grows.
        self.assertIn("configuration", samples[0]["voltage_control"])
        self.assertNotIn("configuration", samples[-1]["voltage_control"])
        self.assertLess(
            sum("recent_events" in sample["voltage_control"] for sample in samples), len(samples)
        )
        activity = latest_events(samples)
        trimmed = next(event for event in activity if event["limit_delta_w"] == -6_000)
        self.assertEqual(trimmed["previous_limit_w"], 10_000)
        self.assertEqual(trimmed["limit_delta_w"], -6_000)
        self.assertIn("2 kW above measured import", trimmed["message"])
        self.assertTrue(samples[-1]["device"]["remote_dispatch_supported"])
        self.assertEqual(samples[-1]["device"]["remote_dispatch_version"], 1)

    def test_regulation_keeps_the_fast_cadence_without_attention(self):
        import tempfile

        bank = hybrid_bank()
        bank[33135] = 0  # charging
        bank[33251] = 2300
        bank[33263] = 0xFFFF
        bank[33264] = 0xF830  # -2.0 kW import
        bank[43488] = 100
        with tempfile.TemporaryDirectory() as directory:
            with FakeInverter(bank) as inverter:
                samples = stream_samples(
                    "--host",
                    "127.0.0.1",
                    "--port",
                    str(inverter.port),
                    "--interval",
                    "0.05",
                    "--idle-interval",
                    "1",
                    "--slow-interval",
                    "30",
                    "--dynamic-voltage-control",
                    "--control-activation-delay",
                    "0.1",
                    "--control-settle-time",
                    "0.1",
                    "--control-journal",
                    str(Path(directory) / "journal.json"),
                    "--voltage-history-db",
                    str(Path(directory) / "history.sqlite3"),
                    wanted=8,
                    commands=["attention off"],
                )
        self.assertEqual(samples[-1]["voltage_control"]["state"], "Import regulating")
        # Nobody is watching, but a limit is being regulated: never idle.
        self.assertEqual(
            {json.dumps(sample["cadence"]) for sample in samples},
            {json.dumps({"interval_s": 0.05, "idle": False})},
        )

    def test_dynamic_export_requires_matching_live_validation_and_restores(self):
        import tempfile

        bank = hybrid_bank()
        bank[33251] = 2600
        bank[33263] = 0
        bank[33264] = 4_000
        bank[43074] = 50
        with tempfile.TemporaryDirectory() as directory:
            with FakeInverter(bank) as inverter:
                identity = f"127.0.0.1:{inverter.port}/1"
                validation = Path(directory) / "export-validation.json"
                validation.write_text(
                    json.dumps(
                        {
                            "device_identity": identity,
                            "validated_at": "2026-09-07T12:00:00+01:00",
                            "baseline_raw": 50,
                            "test_raw": 30,
                            "restored_raw": 50,
                            "observed_before_kw": 4.638,
                            "observed_limited_kw": 2.938,
                            "schema_version": 1,
                            "register_address": 43074,
                            "watts_per_raw_unit": 100,
                        }
                    ),
                    encoding="utf-8",
                )
                samples = stream_samples(
                    "--host",
                    "127.0.0.1",
                    "--port",
                    str(inverter.port),
                    "--interval",
                    "0.05",
                    "--dynamic-voltage-control",
                    "--dynamic-export-control",
                    "--export-control-validation",
                    str(validation),
                    "--control-journal",
                    str(Path(directory) / "journal.json"),
                    "--voltage-history-db",
                    str(Path(directory) / "history.sqlite3"),
                    wanted=3,
                )
                writes = list(inverter.writes)
                restored = inverter.bank[43074]

        self.assertTrue(samples[-1]["voltage_control"]["export_write_validated"])
        self.assertIn((43074, 20), writes)
        self.assertEqual(writes[-1], (43074, 50))
        self.assertEqual(restored, 50)

    def test_an_export_limit_the_house_is_hiding_is_trimmed_to_real_export(self):
        """An 8 kW limit with only 3 kW exported is a jump waiting for the
        house load to drop; it is brought down to the export plus headroom."""
        import tempfile

        bank = hybrid_bank()
        bank[33251] = 2450  # 245.0 V: plenty of voltage room
        bank[33263] = 0
        bank[33264] = 3_000  # exporting 3 kW
        bank[43074] = 80  # 8 kW limit
        with tempfile.TemporaryDirectory() as directory:
            with FakeInverter(bank) as inverter:
                validation = Path(directory) / "export-validation.json"
                validation.write_text(
                    json.dumps(
                        {
                            "device_identity": f"127.0.0.1:{inverter.port}/1",
                            "validated_at": "2026-09-07T12:00:00+01:00",
                            "baseline_raw": 80,
                            "test_raw": 30,
                            "restored_raw": 80,
                            "observed_before_kw": 4.638,
                            "observed_limited_kw": 2.938,
                            "schema_version": 1,
                            "register_address": 43074,
                            "watts_per_raw_unit": 100,
                        }
                    ),
                    encoding="utf-8",
                )
                samples = stream_samples(
                    "--host",
                    "127.0.0.1",
                    "--port",
                    str(inverter.port),
                    "--interval",
                    "0.05",
                    "--dynamic-voltage-control",
                    "--dynamic-export-control",
                    "--control-activation-delay",
                    "0.1",
                    "--export-headroom-kw",
                    "1.5",
                    "--export-control-validation",
                    str(validation),
                    "--control-journal",
                    str(Path(directory) / "journal.json"),
                    "--voltage-history-db",
                    str(Path(directory) / "history.sqlite3"),
                    wanted=6,
                )
                writes = list(inverter.writes)

        self.assertEqual(writes[0], (43074, 45))  # 3 kW exported + 1.5 kW headroom
        self.assertEqual(writes[-1], (43074, 80))  # shutdown restores the captured limit
        # The configuration goes out with the first sample only.
        self.assertEqual(samples[0]["voltage_control"]["configuration"]["export_headroom_w"], 1_500)

    def test_dynamic_export_fails_closed_without_validation(self):
        import tempfile

        with tempfile.TemporaryDirectory() as directory:
            with FakeInverter() as inverter:
                result = run_monitor(
                    "--host",
                    "127.0.0.1",
                    "--port",
                    str(inverter.port),
                    "--dynamic-voltage-control",
                    "--dynamic-export-control",
                    "--export-control-validation",
                    str(Path(directory) / "missing.json"),
                )
                writes = list(inverter.writes)
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("blocked until this installation is validated", result.stderr)
        self.assertEqual(writes, [])


class HypervoltPriorityTests(unittest.TestCase):
    """Proves the priority arbitration end to end: which of the battery's
    import limit or the EV's charging current absorbs a voltage-driven
    reduction is exactly the one --ev-priority names, and the other is left
    completely alone.

    215.5 V sits just below the default import deadband (215.75 V) but above
    the emergency threshold (215 V), and neither the battery's ~13 kW nor the
    EV's ~5.5 kW of headroom is anywhere near exhausted by the single ~1 kW
    reduction this triggers, so the write-rate guard (a hard five-second
    floor) caps each run at exactly one write; the test only has to observe
    that one write, not race a compounding series of them.
    """

    def _bank(self, *, battery_charging: bool = True, voltage_raw: int = 2155) -> dict[int, int]:
        bank = hybrid_bank()
        bank[33135] = 0 if battery_charging else 1
        bank[33251] = voltage_raw  # default 215.5 V: below the deadband, not an emergency
        # (the general 215 V floor is tighter than Hypervolt's own 207 V, so
        # it is the one that applies while the car charges)
        bank[33263] = 0xFFFF
        bank[33264] = 0xF830  # -2.0 kW import
        bank[43488] = 140  # 14.0 kW import ceiling
        return bank

    def _run(
        self,
        priority: str,
        inverter,
        hypervolt,
        directory: str,
        *extra: str,
        saved: bool = True,
        commands: Sequence[str] = (),
    ) -> list[dict]:
        credentials_path = Path(directory) / "hypervolt.json"
        credentials = HypervoltCredentials(refresh_token=hypervolt.refresh_token)
        if saved:
            credentials.save(credentials_path)
        else:  # The directory cannot be written with save().
            credentials_path.write_text(
                json.dumps({"refresh_token": credentials.refresh_token}), encoding="utf-8"
            )
        return stream_samples(
            "--host",
            "127.0.0.1",
            "--port",
            str(inverter.port),
            "--interval",
            "0.05",
            "--slow-interval",
            "30",
            "--dynamic-voltage-control",
            "--control-activation-delay",
            "0.1",
            "--control-settle-time",
            "0.1",
            "--control-journal",
            str(Path(directory) / "journal.json"),
            "--voltage-history-db",
            str(Path(directory) / "history.sqlite3"),
            "--hypervolt-enable",
            "--hypervolt-credentials",
            str(credentials_path),
            "--hypervolt-token-host",
            "127.0.0.1",
            "--hypervolt-token-port",
            str(hypervolt.port),
            "--hypervolt-api-host",
            "127.0.0.1",
            "--hypervolt-api-port",
            str(hypervolt.port),
            "--hypervolt-insecure",
            "--ev-priority",
            priority,
            *extra,
            # A raise waits two settle times on top of the first samples.
            wanted=12,
            commands=commands,
        )

    def test_session_telemetry_streams_from_the_sync_socket_alone(self):
        """Hypervolt answers the old session socket with 404; the charger's
        live current must still reach the stream, from the sync socket."""
        import tempfile

        with tempfile.TemporaryDirectory() as directory:
            with FakeInverter(self._bank()) as inverter, FakeHypervoltCloud() as hypervolt:
                hypervolt.set_charging(True, true_milli_amps=16000, watt_hours=500)
                samples = self._run("battery", inverter, hypervolt, directory)

        self.assertGreaterEqual(len(samples), 5)
        self.assertIsNotNone(samples[-1]["reading"])
        charger = samples[-1]["voltage_control"]["hypervolt_actuator"]
        self.assertTrue(charger["connected"])
        self.assertIsNone(charger["session_error"])
        self.assertEqual(charger["measured_current_a"], 16.0)

    def test_a_charger_that_cannot_be_reached_at_startup_does_not_stop_the_run(self):
        import tempfile

        with tempfile.TemporaryDirectory() as directory:
            with FakeInverter(self._bank()) as inverter, FakeHypervoltCloud() as hypervolt:
                hypervolt.refuse_tokens = True
                samples = self._run("battery", inverter, hypervolt, directory)

        self.assertGreaterEqual(len(samples), 5)
        self.assertIsNotNone(samples[-1]["reading"])
        charger = samples[-1]["voltage_control"]["hypervolt_actuator"]
        self.assertFalse(charger["connected"])
        self.assertTrue(charger["last_error"])
        self.assertFalse(samples[-1]["voltage_control"]["ev_charging"])

    def test_battery_priority_cuts_the_ev_and_the_site_ceiling_together(self):
        """The Solis ceiling caps the whole site, car included. Cutting only
        the car handed its import to the battery and left the voltage where
        it was, so the ceiling has to fall by the same amount."""
        import tempfile

        with tempfile.TemporaryDirectory() as directory:
            with FakeInverter(self._bank()) as inverter, FakeHypervoltCloud() as hypervolt:
                hypervolt.set_charging(True, true_milli_amps=32000)
                samples = self._run("battery", inverter, hypervolt, directory)
                inverter_writes = list(inverter.writes)
                hypervolt_applied = list(hypervolt.applied)

        self.assertGreaterEqual(len(samples), 5)
        last = samples[-1]["voltage_control"]
        self.assertTrue(last["ev_charging"])
        self.assertEqual(last["ev_priority"], "battery")
        # The reduction, then the shutdown restore of the captured baseline.
        self.assertEqual(inverter_writes, [(43488, 130), (43488, 140)])
        self.assertTrue(hypervolt_applied, "expected the EV current to be cut")
        self.assertLess(hypervolt_applied[-1]["max_current"], 32000)
        self.assertLess(last["hypervolt_actuator"]["commanded_current_a"], 32.0)
        self.assertIn("EV current adjusted", latest_events(samples)[0]["message"])

    def test_an_emergency_under_battery_priority_also_lowers_the_ceiling(self):
        """Seen live: the car took the whole 2 kW emergency cut and the 18.1 kW
        ceiling stayed put, so the battery took the import back."""
        import tempfile

        bank = self._bank()
        bank[33251] = 2140  # 214.0 V: under the 215 V floor
        bank[33264] = 0xC950  # -14.0 kW import: the cut counts from the import
        with tempfile.TemporaryDirectory() as directory:
            with FakeInverter(bank) as inverter, FakeHypervoltCloud() as hypervolt:
                hypervolt.set_charging(True, true_milli_amps=32000)
                samples = self._run("battery", inverter, hypervolt, directory)
                inverter_writes = list(inverter.writes)
                hypervolt_applied = list(hypervolt.applied)

        self.assertEqual(samples[0]["voltage_control"]["state"], "Emergency low voltage")
        self.assertEqual(inverter_writes[0], (43488, 120))
        self.assertTrue(hypervolt_applied, "expected the EV current to be cut")
        self.assertLess(hypervolt_applied[0]["max_current"], 32000)

    def test_ev_priority_cuts_the_inverter_and_leaves_the_ev_untouched(self):
        import tempfile

        with tempfile.TemporaryDirectory() as directory:
            with FakeInverter(self._bank()) as inverter, FakeHypervoltCloud() as hypervolt:
                hypervolt.set_charging(True, true_milli_amps=32000)
                samples = self._run("ev", inverter, hypervolt, directory)
                inverter_writes = list(inverter.writes)
                hypervolt_applied = list(hypervolt.applied)

        self.assertGreaterEqual(len(samples), 5)
        last = samples[-1]["voltage_control"]
        self.assertTrue(last["ev_charging"])
        self.assertEqual(last["ev_priority"], "ev")
        self.assertEqual(hypervolt_applied, [])
        self.assertTrue(inverter_writes, "expected the Solis import limit to be cut")
        # inverter_writes[-1] is the shutdown restore back to the captured
        # baseline (140); the reduction itself is the first write.
        self.assertEqual(inverter_writes[0], (43488, 130))
        self.assertEqual(inverter_writes[-1], (43488, 140))
        self.assertEqual(last["hypervolt_actuator"]["commanded_current_a"], 32.0)

    def test_battery_priority_leaves_the_ev_alone_while_the_battery_discharges(self):
        # The reported fault: battery priority trimmed the car although the
        # battery was not charging from the grid, so there was nothing to
        # protect. Below the deadband but above the floor, the reduction now
        # falls on the Solis ceiling alone, as it would without Hypervolt.
        import tempfile

        with tempfile.TemporaryDirectory() as directory:
            bank = self._bank(battery_charging=False)
            with FakeInverter(bank) as inverter, FakeHypervoltCloud() as hypervolt:
                hypervolt.set_charging(True, true_milli_amps=32000)
                samples = self._run("battery", inverter, hypervolt, directory)
                inverter_writes = list(inverter.writes)
                hypervolt_applied = list(hypervolt.applied)

        last = samples[-1]["voltage_control"]
        self.assertTrue(last["ev_charging"])
        self.assertEqual(hypervolt_applied, [])
        self.assertEqual(inverter_writes[0], (43488, 130))
        self.assertEqual(last["hypervolt_actuator"]["commanded_current_a"], 32.0)

    def test_trimming_unused_allowance_never_cuts_the_ev(self):
        # At a healthy 240 V the 14 kW ceiling is only trimmed down to
        # measured import. That is Solis bookkeeping, not a voltage response,
        # and battery priority used to pass it to the car first.
        import tempfile

        with tempfile.TemporaryDirectory() as directory:
            bank = self._bank(voltage_raw=2400)
            with FakeInverter(bank) as inverter, FakeHypervoltCloud() as hypervolt:
                hypervolt.set_charging(True, true_milli_amps=32000)
                samples = self._run("battery", inverter, hypervolt, directory)
                inverter_writes = list(inverter.writes)
                hypervolt_applied = list(hypervolt.applied)

        self.assertTrue(samples[-1]["voltage_control"]["ev_charging"])
        self.assertEqual(hypervolt_applied, [])
        self.assertTrue(inverter_writes, "expected the unused allowance to be trimmed")
        self.assertLess(inverter_writes[0][1], 140)

    def test_a_trimmed_ev_is_restored_once_the_battery_stops_grid_charging(self):
        import tempfile

        with tempfile.TemporaryDirectory() as directory:
            bank = self._bank(battery_charging=False, voltage_raw=2400)
            with FakeInverter(bank) as inverter, FakeHypervoltCloud() as hypervolt:
                hypervolt.max_current_ma = 16000
                hypervolt.set_charging(True, true_milli_amps=16000)
                self._run("battery", inverter, hypervolt, directory)
                hypervolt_applied = list(hypervolt.applied)

        self.assertTrue(hypervolt_applied, "expected the EV current to be raised")
        self.assertGreater(hypervolt_applied[0]["max_current"], 16000)

    def test_battery_priority_trims_the_car_while_the_ceiling_holds_the_battery_back(self):
        """Seen live: import pinned at the 16.5 kW ceiling while the car drew
        32 A, so the inverter charged the battery at 3.3 kW instead of 9.4."""
        import tempfile

        bank = self._bank(voltage_raw=2400)
        bank[33263], bank[33264] = 0xFFFF, 0xC950  # -14.0 kW: at the ceiling
        with tempfile.TemporaryDirectory() as directory:
            with FakeInverter(bank) as inverter, FakeHypervoltCloud() as hypervolt:
                hypervolt.set_charging(True, true_milli_amps=32000)
                samples = self._run("battery", inverter, hypervolt, directory)
                hypervolt_applied = list(hypervolt.applied)

        self.assertTrue(samples[-1]["voltage_control"]["ev_charging"])
        self.assertTrue(hypervolt_applied, "expected the EV current to be cut")
        self.assertLess(hypervolt_applied[0]["max_current"], 32000)
        self.assertTrue(
            all(applied["max_current"] < 32000 for applied in hypervolt_applied),
            "the car must never be raised while the battery is held back",
        )

    def test_battery_priority_gives_the_car_headroom_the_battery_leaves(self):
        import tempfile

        with tempfile.TemporaryDirectory() as directory:
            bank = self._bank(voltage_raw=2400)  # charging, 2 kW import, 14 kW ceiling
            with FakeInverter(bank) as inverter, FakeHypervoltCloud() as hypervolt:
                hypervolt.max_current_ma = 16000
                hypervolt.set_charging(True, true_milli_amps=16000)
                self._run("battery", inverter, hypervolt, directory)
                hypervolt_applied = list(hypervolt.applied)

        self.assertTrue(hypervolt_applied, "expected the EV current to be raised")
        self.assertGreater(hypervolt_applied[0]["max_current"], 16000)

    def test_ev_priority_raises_a_trimmed_car_while_the_battery_charges(self):
        """Seen live: after a switch from battery to EV priority the car stayed
        at the 9 A battery priority had trimmed it to."""
        import tempfile

        with tempfile.TemporaryDirectory() as directory:
            bank = self._bank(voltage_raw=2400)
            bank[33263], bank[33264] = 0xFFFF, 0xC950  # -14.0 kW: at the ceiling
            with FakeInverter(bank) as inverter, FakeHypervoltCloud() as hypervolt:
                hypervolt.max_current_ma = 9000
                hypervolt.set_charging(True, true_milli_amps=9000)
                self._run("ev", inverter, hypervolt, directory)
                hypervolt_applied = list(hypervolt.applied)

        self.assertTrue(hypervolt_applied, "expected the EV current to be raised")
        self.assertGreater(hypervolt_applied[0]["max_current"], 9000)

    def test_the_charge_order_changes_on_the_running_poller(self):
        """Two lines and a refused one, all written before the first poll."""
        import tempfile

        with tempfile.TemporaryDirectory() as directory:
            with FakeInverter(self._bank(voltage_raw=2400)) as inverter:
                with FakeHypervoltCloud() as hypervolt:
                    hypervolt.set_charging(True, true_milli_amps=16000)
                    samples = self._run(
                        "ev",
                        inverter,
                        hypervolt,
                        directory,
                        "--ev-first-kw",
                        "4",
                        commands=(
                            "charge-order battery_first_kw=3 battery_first_until_percent=80",
                            "charge-order maximum_import_kw=25",
                            "ev-priority battery",
                        ),
                    )

        control = [sample["voltage_control"] for sample in samples]
        self.assertEqual(
            control[-1]["charge_order"],
            {
                "ev_priority": "battery",
                "battery_first_kw": 3.0,
                "battery_first_until_percent": 80,
                "ev_first_kw": 4.0,
                "ev_share_percent": 0,
                "first": "battery",
            },
        )
        # The configuration again, and the maximum import where it was.
        sent = [each["configuration"] for each in control if "configuration" in each]
        self.assertEqual(sent[-1]["battery_first_w"], 3_000)
        self.assertEqual({each["maximum_import_w"] for each in sent}, {14_000})
        self.assertLess(len(sent), len(control))
        events = [event["message"] for event in latest_events(samples)]
        self.assertTrue(any("'maximum_import_kw' is not part of" in event for event in events))

    def test_a_cloud_that_accepts_and_never_answers_does_not_slow_the_samples(self):
        """Each sign-in used to hold readings and limit writes for its whole
        ten second timeout, and again at every retry."""
        import socket
        import tempfile

        class Silent:
            refresh_token = "unused"

            def __init__(self) -> None:
                self.socket = socket.create_server(("127.0.0.1", 0))
                self.port = self.socket.getsockname()[1]

        silent = Silent()
        self.addCleanup(silent.socket.close)
        with tempfile.TemporaryDirectory() as directory, FakeInverter(self._bank()) as inverter:
            started = time.monotonic()
            samples = self._run("battery", inverter, silent, directory)
            elapsed = time.monotonic() - started
            writes = list(inverter.writes)

        self.assertGreaterEqual(len(samples), 5)
        # Stopping does not wait for the attempt either.
        self.assertLess(elapsed, 9)
        self.assertEqual(writes[0], (43488, 130))
        self.assertEqual(writes[-1], (43488, 140))
        self.assertFalse(samples[-1]["voltage_control"]["hypervolt_actuator"]["connected"])

    def test_a_token_that_cannot_be_saved_is_a_warning(self):
        import tempfile

        with tempfile.TemporaryDirectory() as directory:
            (Path(directory) / "hypervolt.json.tmp").mkdir()
            with FakeInverter(self._bank()) as inverter, FakeHypervoltCloud() as hypervolt:
                hypervolt.set_charging(True, true_milli_amps=16000)
                samples = self._run("battery", inverter, hypervolt, directory, saved=False)

        self.assertGreaterEqual(len(samples), 5)
        self.assertTrue(samples[-1]["voltage_control"]["hypervolt_actuator"]["connected"])

    def test_the_stream_carries_the_live_charging_rate(self):
        import tempfile

        with tempfile.TemporaryDirectory() as directory:
            with FakeInverter(self._bank()) as inverter, FakeHypervoltCloud() as hypervolt:
                hypervolt.set_charging(True, true_milli_amps=31500, watt_hours=4200)
                samples = self._run("ev", inverter, hypervolt, directory)

        hypervolt_details = samples[-1]["voltage_control"]["hypervolt_actuator"]
        self.assertEqual(hypervolt_details["measured_current_a"], 31.5)
        self.assertAlmostEqual(hypervolt_details["charging_power_kw"], 31.5 * 215.5 / 1000, 2)
        self.assertEqual(hypervolt_details["session_energy_kwh"], 4.2)
        self.assertIsNotNone(hypervolt_details["telemetry_age_s"])
        self.assertIsInstance(hypervolt_details["last_frame_age_s"], float)
        # An update is itself a frame, so the link is never older than the values.
        self.assertLessEqual(
            hypervolt_details["last_frame_age_s"], hypervolt_details["telemetry_age_s"]
        )


class OctopusChargeWindowTests(unittest.TestCase):
    """A planned Intelligent Octopus charge holds export regulation to the
    charger's 253 V ceiling, where the general 258 V ceiling would let it
    trip. 254 V with 4 kW of export is the reported failure: fine for the
    house, fatal for a Hypervolt about to start charging.
    """

    def _bank(self) -> dict[int, int]:
        bank = hybrid_bank()
        bank[33251] = 2540  # 254.0 V
        bank[33263] = 0
        bank[33264] = 4_000  # 4.0 kW export
        bank[43074] = 50  # 5.0 kW export limit
        return bank

    def _run(
        self,
        inverter,
        octopus,
        directory: str,
        wanted: int,
        *extra: str,
        commands: Sequence[str] = (),
        saved_devices: Sequence[str] | None = None,
    ) -> list[dict]:
        validation = Path(directory) / "export-validation.json"
        validation.write_text(
            json.dumps(
                {
                    "device_identity": f"127.0.0.1:{inverter.port}/1",
                    "validated_at": "2026-09-07T12:00:00+01:00",
                    "baseline_raw": 50,
                    "test_raw": 30,
                    "restored_raw": 50,
                    "observed_before_kw": 4.638,
                    "observed_limited_kw": 2.938,
                    "schema_version": 1,
                    "register_address": 43074,
                    "watts_per_raw_unit": 100,
                }
            ),
            encoding="utf-8",
        )
        credentials = Path(directory) / "octopus.json"
        OctopusCredentials(
            FAKE_API_KEY,
            "A-1234ABCD",
            list(octopus.devices[:1] if saved_devices is None else saved_devices),
        ).save(credentials)
        return stream_samples(
            "--host",
            "127.0.0.1",
            "--port",
            str(inverter.port),
            "--interval",
            "0.05",
            "--dynamic-voltage-control",
            "--dynamic-export-control",
            "--export-control-validation",
            str(validation),
            "--control-journal",
            str(Path(directory) / "journal.json"),
            "--voltage-history-db",
            str(Path(directory) / "history.sqlite3"),
            "--octopus-enable",
            "--octopus-credentials",
            str(credentials),
            "--octopus-host",
            "127.0.0.1",
            "--octopus-port",
            str(octopus.port),
            "--octopus-insecure",
            *extra,
            wanted=wanted,
            commands=commands,
        )

    def test_a_planned_charge_cuts_export_before_the_charger_trips(self):
        import tempfile

        with tempfile.TemporaryDirectory() as directory:
            with FakeInverter(self._bank()) as inverter, FakeOctopusApi() as octopus:
                octopus.plan_charge(60, 3600)  # inside the five-minute lead-in
                samples = self._run(inverter, octopus, directory, wanted=3)
                writes = list(inverter.writes)

        control = samples[-1]["voltage_control"]
        self.assertTrue(control["ev_voltage_limits_active"])
        self.assertEqual(control["effective_maximum_voltage_v"], 253.0)
        schedule = latest_octopus_schedule(samples)
        self.assertEqual(schedule["charge_window_active"], True)
        self.assertEqual(schedule["active_window"]["kind"], "SMART")
        self.assertEqual(samples[0]["voltage_control"]["state"], "Emergency high voltage")
        # 4 kW is being exported, so the emergency cuts from that, not from the
        # 5 kW limit.
        self.assertEqual(writes[0], (43074, 20))
        # Shutdown restores the pre-session export limit.
        self.assertEqual(writes[-1], (43074, 50))
        self.assertTrue(
            any(
                event["message"].startswith("Octopus charge planned until")
                for event in latest_events(samples)
            )
        )

    def test_a_car_enrolled_again_under_a_new_device_is_followed(self):
        """Deleting and re-adding the car in the Octopus app gives it a new
        device ID, and Octopus answers the old one with an empty plan. The
        poller must find the new device on its own and save it."""
        import tempfile

        with tempfile.TemporaryDirectory() as directory:
            with (
                FakeInverter(self._bank()) as inverter,
                FakeOctopusApi(devices=("car-old",)) as octopus,
            ):
                octopus.reenrol("car-old", "car-new")
                octopus.plan_device_charge("car-new", 2 * 3600, 3600)
                samples = self._run(
                    inverter, octopus, directory, wanted=3, saved_devices=["car-old"]
                )
            saved = OctopusCredentials.load(Path(directory) / "octopus.json")

        schedule = latest_octopus_schedule(samples)
        self.assertEqual(len(schedule["planned_windows"]), 1)
        self.assertEqual(len(schedule["dispatches"]), 1)
        self.assertIsNone(schedule["last_error"])
        self.assertEqual(saved.device_ids, ["car-new"])
        self.assertEqual(saved.api_key, FAKE_API_KEY)

    def test_under_a_hub_the_plan_comes_from_its_file_and_octopus_is_never_asked(self):
        """The hub is the one thing that reads Octopus: with three readers of
        one account, Octopus refused requests as too many."""
        import tempfile
        from datetime import datetime, timedelta, timezone

        now = datetime.now(timezone.utc)
        with tempfile.TemporaryDirectory() as directory:
            plan = Path(directory) / "octopus-plan.json"
            plan.write_text(
                json.dumps(
                    {
                        "fetched_at": (now - timedelta(minutes=10)).isoformat(),
                        "planned": [
                            {
                                "start": (now + timedelta(seconds=60)).isoformat(),
                                "end": (now + timedelta(hours=1)).isoformat(),
                                "kind": "SMART",
                            }
                        ],
                        "error": None,
                    }
                )
            )
            with FakeInverter(self._bank()) as inverter, FakeOctopusApi() as octopus:
                samples = self._run(
                    inverter, octopus, directory, 3, "--octopus-plan-file", str(plan)
                )
                asked = list(octopus.queries)

        self.assertEqual(asked, [])
        control = samples[-1]["voltage_control"]
        self.assertTrue(control["ev_voltage_limits_active"])
        schedule = latest_octopus_schedule(samples)
        self.assertEqual(len(schedule["dispatches"]), 1)
        self.assertIsNone(schedule["last_error"])
        # When the hub read Octopus, not when the poller read the file.
        self.assertEqual(
            datetime.fromisoformat(schedule["fetched_at"]),
            now.replace(microsecond=0) - timedelta(minutes=10),
        )

    def test_a_later_charge_is_reported_without_tightening_the_band(self):
        import tempfile

        with tempfile.TemporaryDirectory() as directory:
            with FakeInverter(self._bank()) as inverter, FakeOctopusApi() as octopus:
                octopus.plan_charge(2 * 3600, 3600)
                samples = self._run(inverter, octopus, directory, wanted=3)
                writes = list(inverter.writes)

        control = samples[-1]["voltage_control"]
        self.assertFalse(control["ev_voltage_limits_active"])
        self.assertEqual(control["effective_maximum_voltage_v"], 258.0)
        schedule = latest_octopus_schedule(samples)
        self.assertFalse(schedule["charge_window_active"])
        self.assertIsNotNone(schedule["next_window"])
        self.assertEqual(len(schedule["planned_windows"]), 1)
        # Enough for the app to say, before the charge, what the band becomes
        # and what it returns to afterwards.
        self.assertEqual(schedule["normal_minimum_voltage_v"], 215.0)
        self.assertEqual(schedule["normal_maximum_voltage_v"], 258.0)
        self.assertEqual(schedule["charge_minimum_voltage_v"], 215.0)
        self.assertEqual(schedule["charge_maximum_voltage_v"], 253.0)
        self.assertNotIn((43074, 30), writes)
        # Sent with the first sample only: nothing changed in between.
        self.assertIn("octopus_schedule", samples[0]["voltage_control"])
        self.assertTrue(all("octopus_schedule" not in s["voltage_control"] for s in samples[1:]))

    def test_a_window_with_nothing_to_regulate_keeps_the_idle_cadence(self):
        """An overnight slot is six hours of importing with no export: the
        window must not hold the fast poll, and its wakeups, all night."""
        import tempfile

        bank = self._bank()
        bank[33251] = 2400  # 240.0 V
        bank[33264] = 0  # no grid flow
        with tempfile.TemporaryDirectory() as directory:
            with FakeInverter(bank) as inverter, FakeOctopusApi() as octopus:
                octopus.plan_charge(0, 6 * 3600)
                samples = self._run(
                    inverter,
                    octopus,
                    directory,
                    4,
                    "--interval",
                    "0.02",
                    "--idle-interval",
                    "0.2",
                    commands=("attention off",),
                )

        self.assertTrue(latest_octopus_schedule(samples)["charge_window_active"])
        self.assertTrue(samples[-1]["voltage_control"]["ev_voltage_limits_active"])
        self.assertEqual(samples[-1]["cadence"], {"interval_s": 0.2, "idle": True})

    def test_a_refused_api_key_is_reported_and_the_readings_carry_on(self):
        """Octopus is one optional source: a refused key must not stop the
        inverter readings or voltage control, only leave no plan."""
        import tempfile

        with tempfile.TemporaryDirectory() as directory:
            with FakeInverter(self._bank()) as inverter, FakeOctopusApi() as octopus:
                octopus.refuse_key = True
                samples = self._run(inverter, octopus, directory, 3)

        self.assertGreaterEqual(len(samples), 3)
        self.assertIsNotNone(samples[-1]["reading"])
        schedule = latest_octopus_schedule(samples)
        self.assertFalse(schedule["charge_window_active"])
        self.assertTrue(schedule["last_error"])
        self.assertNotIn(FAKE_API_KEY, json.dumps(samples))


class CadenceTests(unittest.TestCase):
    def test_idle_interval_applies_without_attention_and_lifts_at_once(self):
        with FakeInverter() as inverter:
            process = start_stream(
                "--host",
                "127.0.0.1",
                "--port",
                str(inverter.port),
                "--interval",
                "0.02",
                "--idle-interval",
                "0.4",
            )
            try:
                assert process.stdout is not None
                for _ in range(3):
                    sample = json.loads(process.stdout.readline())
                    self.assertEqual(sample["cadence"], {"interval_s": 0.02, "idle": False})

                send(process, "attention off")
                idle: list[dict] = []
                deadline = time.monotonic() + TIMEOUT
                while len(idle) < 3 and time.monotonic() < deadline:
                    sample = json.loads(process.stdout.readline())
                    if sample["cadence"]["idle"]:
                        idle.append(sample)
                self.assertEqual(len(idle), 3)
                self.assertEqual(idle[-1]["cadence"]["interval_s"], 0.4)
                stamps = [datetime.fromisoformat(sample["timestamp"]) for sample in idle]
                gaps = [
                    (later - earlier).total_seconds()
                    for earlier, later in zip(stamps, stamps[1:], strict=False)
                ]
                self.assertTrue(all(gap >= 0.35 for gap in gaps), gaps)

                # Opening the popover must not wait out the idle interval.
                sent_at = send(process, "attention on")
                while True:
                    sample = json.loads(process.stdout.readline())
                    if not sample["cadence"]["idle"]:
                        break
                self.assertLess(time.monotonic() - sent_at, 0.3)
                self.assertEqual(sample["cadence"]["interval_s"], 0.02)
            finally:
                stop(process)

    def test_idle_interval_needs_the_stream_and_a_sane_length(self):
        result = run_monitor("--host", "127.0.0.1", "--idle-interval", "5")
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("--idle-interval requires --stream-json", result.stderr)
        result = run_monitor(
            "--host", "127.0.0.1", "--stream-json", "--interval", "2", "--idle-interval", "1"
        )
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("no shorter than --interval", result.stderr)


class TransientFaultTests(unittest.TestCase):
    def test_a_corrupt_frame_mid_run_does_not_end_the_process(self):
        """This exact case used to exit 1 after a single sample."""
        with FakeInverter(corrupt_after=8) as inverter:
            samples = stream_samples(
                "--host",
                "127.0.0.1",
                "--port",
                str(inverter.port),
                "--interval",
                "0.05",
                "--slow-interval",
                "30",
                wanted=12,
            )

        self.assertGreaterEqual(len(samples), 12)
        last = samples[-1]
        self.assertGreater(last["health"]["rejected_samples"], 0)
        self.assertIn("implausible sample discarded", last["error"])
        # The last good reading is retained rather than lost with the process.
        self.assertEqual(last["reading"]["house_load_kw"], 2.32)

    def test_an_implausible_first_sample_still_fails_fast(self):
        with FakeInverter(corrupt_after=0) as inverter:
            result = run_monitor("--host", "127.0.0.1", "--port", str(inverter.port), "--once")

        self.assertEqual(result.returncode, 1)
        self.assertIn("unsupported register map", result.stderr)
        self.assertIn("--skip-profile-check", result.stderr)

    def test_a_bad_first_sample_that_later_recovers_needs_the_override(self):
        """Without the flag the monitor cannot tell a bad map from a bad frame."""
        with FakeInverter(corrupt_until=6) as inverter:
            result = run_monitor("--host", "127.0.0.1", "--port", str(inverter.port), "--once")
        self.assertEqual(result.returncode, 1)
        self.assertIn("unsupported register map", result.stderr)

        with FakeInverter(corrupt_until=6) as inverter:
            samples = stream_samples(
                "--host",
                "127.0.0.1",
                "--port",
                str(inverter.port),
                "--interval",
                "0.05",
                "--slow-interval",
                "30",
                "--skip-profile-check",
                wanted=4,
            )
        self.assertGreaterEqual(len(samples), 4)
        self.assertGreater(samples[-1]["health"]["successful_polls"], 0)
        self.assertEqual(samples[-1]["reading"]["battery_kw"], 2.5)

    def test_a_permanently_bad_register_is_reported_as_no_reading(self):
        """Not as an unsupported map: the override cannot invent a sample."""
        with FakeInverter(corrupt_after=0) as inverter:
            result = run_monitor(
                "--host",
                "127.0.0.1",
                "--port",
                str(inverter.port),
                "--once",
                "--skip-profile-check",
            )
        self.assertEqual(result.returncode, 1)
        self.assertIn("unable to obtain an inverter reading", result.stderr)

    def test_reconnect_backoff_waits_instead_of_polling_every_interval(self):
        """PyModbus dials inside every read, so the backoff was only a message."""
        inverter = FakeInverter()
        inverter.serve()
        process = subprocess.Popen(
            [
                sys.executable,
                MONITOR,
                "--stream-json",
                "--host",
                "127.0.0.1",
                "--port",
                str(inverter.port),
                "--interval",
                "0.02",
                "--timeout",
                "1",
            ],
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
        )
        failing: list[dict] = []
        try:
            assert process.stdout is not None
            first = json.loads(process.stdout.readline())
            self.assertIsNone(first["error"])
            # Nothing listens on the port any more, so every reconnect is refused.
            inverter.close()
            deadline = time.monotonic() + TIMEOUT
            while len(failing) < 60 and time.monotonic() < deadline:
                line = process.stdout.readline()
                if not line:
                    break
                sample = json.loads(line)
                if sample["error"] and "reconnect" in sample["error"]:
                    failing.append(sample)
        finally:
            process.terminate()
            process.wait(timeout=10)
            for pipe in (process.stdout, process.stderr):
                if pipe is not None:
                    pipe.close()

        self.assertEqual(len(failing), 60)
        # Sixty samples span over a second of backoff. Polling through it
        # counted a failed dial on every one of them.
        self.assertLess(failing[-1]["health"]["total_failures"], 10)
        self.assertIn("reconnect backoff", failing[-1]["error"])
        self.assertEqual(failing[-1]["reading"]["house_load_kw"], 2.32)

    def test_a_dropped_connection_reconnects(self):
        with FakeInverter(drop_after=10) as inverter:
            samples = stream_samples(
                "--host",
                "127.0.0.1",
                "--port",
                str(inverter.port),
                "--interval",
                "0.05",
                "--slow-interval",
                "30",
                wanted=14,
            )

        self.assertGreaterEqual(len(samples), 14)
        self.assertGreater(samples[-1]["health"]["reconnects"], 0)
        self.assertGreater(samples[-1]["health"]["successful_polls"], 1)


class LimitedLoggerTests(unittest.TestCase):
    """Loggers differ in how wide a read they take, and in what they do with
    one that is too wide. None may cost the session or a steady stream of
    retries: a real logger can refuse new connections for minutes."""

    # The widest read any release has sent, with --pv.
    WIDEST_PROVEN_READ = 94

    def _stream(self, inverter: FakeInverter, *arguments: str) -> list[dict]:
        return stream_samples(
            "--host",
            "127.0.0.1",
            "--port",
            str(inverter.port),
            "--interval",
            "0.05",
            "--timeout",
            "0.5",
            *arguments,
            wanted=12,
        )

    def _assert_undisturbed(self, inverter: FakeInverter, samples: list[dict]) -> None:
        self.assertGreaterEqual(len(samples), 12)
        self.assertEqual([sample["error"] for sample in samples], [None] * len(samples))
        self.assertEqual(samples[-1]["health"]["reconnects"], 0)
        self.assertEqual(inverter.connections, 1)
        reading = samples[-1]["reading"]
        self.assertEqual(reading["grid_voltage_v"], 242.7)
        self.assertEqual(reading["inverter_temperature_c"], 52.4)
        self.assertEqual(reading["inverter_status"], "Generating")
        self.assertEqual(reading["pv_today_kwh"], 12.5)

    def test_no_poll_reads_wider_than_a_real_logger_has_been_seen_to_take(self):
        for fault in ("refuse", "stall", "short"):
            with self.subTest(fault=fault):
                limit = self.WIDEST_PROVEN_READ
                with FakeInverter(max_read=limit, over_max_read=fault) as inverter:
                    samples = self._stream(inverter, "--pv", "--slow-interval", "0.05")
                    self._assert_undisturbed(inverter, samples)
                    self.assertLessEqual(max(count for _, count in inverter.input_reads), limit)

    def test_a_refused_or_short_block_is_given_up_after_two_polls(self):
        for fault in ("refuse", "short"):
            with self.subTest(fault=fault):
                with FakeInverter(max_read=20, over_max_read=fault) as inverter:
                    samples = self._stream(inverter, "--pv", "--slow-interval", "0.05")
                    self._assert_undisturbed(inverter, samples)
                    wide = [read for read in inverter.input_reads if read[1] > 20]
                # Two tries each of the fast block and the separate slow one,
                # however many polls follow.
                self.assertEqual(sorted(wide), [(33035, 86)] * 2 + [(33057, 94)] * 2)

    def test_a_block_that_gets_no_answer_mid_run_recovers_by_reconnecting(self):
        """Silence is a dead link, not a refusal: one reconnect, no more reads."""
        with FakeInverter(over_max_read="stall") as inverter:
            process = start_stream(
                *("--host", "127.0.0.1", "--port", str(inverter.port)),
                *("--interval", "0.05", "--slow-interval", "0.05", "--timeout", "0.1"),
            )
            try:
                assert process.stdout is not None
                samples = [json.loads(process.stdout.readline()) for _ in range(3)]
                before = len(inverter.input_reads)
                inverter.max_read = 20
                while samples[-1]["error"] is None:
                    samples.append(json.loads(process.stdout.readline()))
                inverter.max_read = None
                during = inverter.input_reads[before:]
                while samples[-1]["error"] is not None:
                    samples.append(json.loads(process.stdout.readline()))
            finally:
                stop(process)
        self.assertEqual(samples[-1]["health"]["reconnects"], 1)
        self.assertEqual(samples[-1]["reading"]["inverter_temperature_c"], 52.4)
        # Nothing but the usual two blocks went out, before or after the fault.
        self.assertLessEqual(set(during), {(33073, 78), (33263, 2)})

    def test_the_slow_poll_costs_no_request_of_its_own(self):
        with FakeInverter() as inverter:
            samples = self._stream(inverter, "--slow-interval", "0.05")
            reads = [read for read in inverter.input_reads if 33000 < read[0] < 34000]
        self.assertGreaterEqual(len(samples), 12)
        self.assertEqual(set(reads), {(33073, 78), (33263, 2)})

    def test_pv_energy_today_is_read_far_less_often_than_the_slow_poll(self):
        with FakeInverter() as inverter:
            samples = self._stream(inverter, "--pv", "--slow-interval", "0.05")
            reads = [address for address, _ in inverter.input_reads]
        self.assertGreaterEqual(len(samples), 12)
        self.assertEqual(reads.count(33035), 1)
        self.assertGreaterEqual(reads.count(33057), 12)


class ProfileRejectionTests(unittest.TestCase):
    def test_a_string_inverter_is_rejected_by_default(self):
        bank = hybrid_bank()
        bank[35000] = 0x1001
        with FakeInverter(bank) as inverter:
            result = run_monitor("--host", "127.0.0.1", "--port", str(inverter.port), "--once")

        self.assertEqual(result.returncode, 1)
        self.assertIn("string-inverter family", result.stderr)

    def test_a_string_inverter_can_be_forced(self):
        bank = hybrid_bank()
        bank[35000] = 0x1001
        with FakeInverter(bank) as inverter:
            values = readings(
                "--host", "127.0.0.1", "--port", str(inverter.port), "--skip-profile-check"
            )
        self.assertEqual(values["battery_soc_percent"], "78")

    def test_a_decimal_family_code_no_longer_rejects_a_hybrid(self):
        """1000-1099 used to hard-fail on a decimal reading of register 35000."""
        bank = hybrid_bank()
        bank[35000] = 1050
        with FakeInverter(bank) as inverter:
            values = readings("--host", "127.0.0.1", "--port", str(inverter.port))
        self.assertEqual(values["battery_soc_percent"], "78")


class RecordingTests(unittest.TestCase):
    def test_recorded_samples_are_restored_on_the_next_run(self):
        import tempfile

        with tempfile.TemporaryDirectory() as directory:
            csv_path = Path(directory) / "readings.csv"
            with FakeInverter() as inverter:
                first = stream_samples(
                    "--host",
                    "127.0.0.1",
                    "--port",
                    str(inverter.port),
                    "--interval",
                    "0.05",
                    "--csv",
                    str(csv_path),
                    wanted=5,
                )
                self.assertGreaterEqual(len(first), 5)
                recorded = csv_path.read_text(encoding="utf-8").splitlines()
                self.assertEqual(recorded[0].split(",")[0], "timestamp")
                self.assertGreaterEqual(len(recorded), 6)

                # A second run must read that file back rather than start empty.
                result = run_monitor(
                    "--host",
                    "127.0.0.1",
                    "--port",
                    str(inverter.port),
                    "--once",
                    "--csv",
                    str(csv_path),
                )
                self.assertEqual(result.returncode, 0, result.stderr)
            self.assertGreater(
                len(csv_path.read_text(encoding="utf-8").splitlines()), len(recorded)
            )


if __name__ == "__main__":
    unittest.main()
