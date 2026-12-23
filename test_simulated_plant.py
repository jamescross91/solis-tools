"""Run the real monitor against a simulated house and assert what must always hold.

The unit tests each pin one decision. The faults that mattered most here were in
between: a limit changed in the Solis app a moment before an emergency, a slow
data logger, a kill between a write and its record. So these tests run `main()`
itself over a virtual clock against a small electrical model, with everything
random drawn from a seed, and check the promises rather than the decisions:

- only the two whitelisted registers are ever written;
- a limit is never above the configured maximum or the household's own limit,
  and a limit the household has set is never overwritten;
- once the conditions clear, or the monitor is stopped, the household's limit is
  back, or the monitor has said that it is not;
- there is never more than one Modbus session, and a slow reply alone never
  costs it;
- an emergency reduces the limit within a few replies.

Run many more seeds than the suite does with, for example:

    python test_simulated_plant.py 1000 1400
"""

from __future__ import annotations

import contextlib
import errno
import io
import itertools
import json
import math
import os
import random
import signal
import sqlite3
import sys
import tempfile
import types
import unittest
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any
from unittest.mock import patch

from pymodbus.exceptions import ConnectionException, ModbusException, ModbusIOException

import solis_poll
from hypervolt_client import HypervoltCredentials, HypervoltProtocolError, HypervoltState

IMPORT, EXPORT = 43488, 43074
HOUSEHOLD_IMPORT, HOUSEHOLD_EXPORT = 140, 80
CONFIGURED_IMPORT, CONFIGURED_EXPORT = 160, 90
FLOOR = {IMPORT: 10, EXPORT: 0}
MINIMUM_V, MAXIMUM_V = 215.0, 258.0
# Every write is flushed to disk twice, which a real one makes the slowest part.
MEMORY = "/dev/shm" if os.access("/dev/shm", os.W_OK) else None
# The controller holds one lock per inverter; two test runs must not share it.
HOST = f"plant-{os.getpid()}.invalid"


class Killed(BaseException):
    """The process is gone: nothing it does after this may have an effect."""


class VirtualTime(types.ModuleType):
    """Stands in for the time module, so an hour of control takes a second."""

    def __init__(self) -> None:
        super().__init__("time")
        self.now = 0.0
        self.wall_offset = 1.8e9
        self.stop_at = math.inf

    def monotonic(self) -> float:
        return self.now + 1_000

    perf_counter = monotonic

    def time(self) -> float:
        return self.now + self.wall_offset

    def sleep(self, seconds: float) -> None:
        self.now += seconds
        if self.now >= self.stop_at:
            self.stop_at = math.inf
            raise KeyboardInterrupt


@dataclass
class Write:
    at: float
    register: int
    value: int
    before: int
    # The value the monitor last read from, or wrote to, this register.
    believed: int | None


@dataclass
class Scenario:
    """Everything that happens to one house, as functions of virtual time."""

    base_v: Any = lambda t: 235.0
    volts_per_kw: float = 0.8
    pv_kw: Any = lambda t: 0.0
    house_kw: Any = lambda t: 0.5
    charge_kw: Any = lambda t: 0.0
    battery_empty: bool = False
    reply_s: float = 0.05
    lag_s: float = 1.5
    drop: Any = lambda t: False
    refuse: Any = lambda t: False
    link_down: Any = lambda t: False
    # The data logger accepts a connection and closes it on the first request.
    hangs_up: Any = lambda t: False
    # What the meter reports instead of the voltage, when not None.
    meter_v: Any = lambda t: None
    # What a car plugged into a Hypervolt charger would draw, in amps.
    car_a: Any = lambda t: 0.0
    # Hypervolt's cloud: "up", "hangs" (accepts, never answers), "refuses" or
    # "closes" (straight after the login).
    cloud: Any = lambda t: "up"
    # The charger takes a new limit this long after it is asked to, and one
    # that rounds it down to a whole amp shows the rounded one.
    car_follows_s: float = 0.0
    car_whole_amps: bool = False
    # Real cars draw a little more than the charger's limit.
    car_over_a: float = 0.0
    # The cloud is connected and has nothing new to say.
    car_silent: Any = lambda t: False
    battery_percent: Any = lambda t: 50
    # (time, line) written to the monitor's stdin.
    lines: list[tuple[float, str]] = field(default_factory=list)
    # (time, register, raw) set in the Solis app.
    household: list[tuple[float, int, int]] = field(default_factory=list)
    clock_steps: list[tuple[float, float]] = field(default_factory=list)


class Plant:
    """A house, its inverter and its data logger."""

    def __init__(self, scenario: Scenario, clock: VirtualTime):
        self.scenario = scenario
        self.clock = clock
        self.registers = {IMPORT: HOUSEHOLD_IMPORT, EXPORT: HOUSEHOLD_EXPORT}
        self.limits = dict(self.registers)  # What the household wants in force.
        self.attempted: dict[int, int | None] = {IMPORT: None, EXPORT: None}
        self.applied: list[tuple[float, int, int]] = []
        self.battery_kw = 0.0
        self.sent_kw = 0.0
        self.car_limit_a = 32.0
        self.car_now_a = 0.0
        # (when, amps) asked of the charger, and when each sign-in began.
        self.car_commands: list[tuple[float, float]] = []
        # (when it takes effect, amps) of the ones still on their way.
        self.car_limits_due: list[tuple[float, float]] = []
        self.sign_ins: list[float] = []
        # Sign-ins under way: (when it ends, what runs then).
        self.signing_in: list[tuple[float, Any]] = []
        self.updated_at = 0.0
        self.writes: list[Write] = []
        self.believed: dict[int, int | None] = {IMPORT: None, EXPORT: None}
        # (when, register) of every voltage reading that called for a cut.
        self.emergencies: list[tuple[float, int]] = []
        self.faults: list[float] = []
        self.charging_seen: bool | None = None
        self.sessions = 0
        self.connections = 0
        self.most_sessions = 0
        self.kill_at = math.inf
        self.kill_on_write: int | None = None
        self.killed = False
        # A reply to a write is lost and the household sets this meanwhile.
        self.household_after_lost_reply: int | None = None
        # Which reads of a limit get no answer, counted from one.
        self.fail_holding_reads: set[int] = set()
        self.holding_reads = 0
        self.refuses_holding_reads: Any = lambda t: False
        # The inverter stops at these when asked for more.
        self.most_accepted: dict[int, int] = {}
        # A read starting here never gets a reply.
        self.unanswered: int | None = None
        # Until then it acknowledges a write and does nothing.
        self.ignores_writes_until = -math.inf
        # It answers a write with an exception and does nothing.
        self.refuses_writes: Any = lambda t: False
        # It has no block reads: each span has to be asked for on its own.
        self.refuses_blocks = False
        # The data logger answers a read of a limit from its memory for this long.
        self.shows_after_s = 0.0
        self.shown_before: dict[int, tuple[float, int]] = {}
        self.on_kill: Any = lambda: None

    def kill(self) -> None:
        if not self.killed:
            self.killed = True
            self.on_kill()
        raise Killed

    def advance(self) -> tuple[float, float]:
        """Settle the power flows to now; (grid kW, voltage)."""
        s, t = self.scenario, self.clock.now
        while s.clock_steps and t >= s.clock_steps[0][0]:
            self.clock.wall_offset += s.clock_steps.pop(0)[1]
        self.charger_follows()
        follow = 1 - math.exp(-(t - self.updated_at) / s.lag_s)
        self.car_now_a += (
            min(s.car_a(t), self.car_limit_a + s.car_over_a) - self.car_now_a
        ) * follow
        house = s.house_kw(t) + self.car_now_a * 0.23
        pv, wanted = s.pv_kw(t), s.charge_kw(t)
        ceiling = self.registers[IMPORT] / 10
        # The battery takes what is left under the import limit, and gives power
        # back to hold the site under it when the house alone is above it.
        target = min(wanted, ceiling - house + pv)
        if s.battery_empty:
            target = max(0.0, target)
        if target > 0 and (wanted == 0 or target < 0.6):
            target = 0.0  # Nothing wanted, or too little left to charge with.
        self.updated_at = t
        self.battery_kw += (target - self.battery_kw) * follow
        surplus = pv - house - self.battery_kw
        sent = min(surplus, self.registers[EXPORT] / 10)
        self.sent_kw += (sent - self.sent_kw) * follow if surplus > 0 else sent - self.sent_kw
        return self.sent_kw, s.base_v(t) + s.volts_per_kw * self.sent_kw

    def charger_follows(self) -> None:
        while self.car_limits_due and self.car_limits_due[0][0] <= self.clock.now:
            amps = self.car_limits_due.pop(0)[1]
            self.car_limit_a = math.floor(amps) if self.scenario.car_whole_amps else amps

    def household_changes(self) -> None:
        household = self.scenario.household
        while household and self.clock.now >= household[0][0]:
            _, register, raw = household.pop(0)
            if raw in (self.registers[register], self.believed[register], self.attempted[register]):
                raw += 1  # Nothing could tell the household's value from our own.
            self.registers[register] = self.limits[register] = raw
            self.applied.append((self.clock.now, register, raw))

    def request(self) -> None:
        if self.killed or self.clock.now >= self.kill_at:
            self.kill()
        t, s = self.clock.now, self.scenario
        while self.signing_in and self.signing_in[0][0] <= t:
            self.signing_in.pop(0)[1]()
        if s.link_down(t):
            self.faults.append(t)
            self.clock.now += 5
            raise ConnectionException("link down")
        if s.hangs_up(t):
            self.faults.append(t)
            raise ConnectionException("closed by the logger")
        self.clock.now += s.reply_s / 2

    def reply(self, registers: list[int]) -> Any:
        t, s = self.clock.now, self.scenario
        if s.drop(t):
            self.faults.append(t)
            self.clock.now += 5
            raise ModbusIOException("no answer")
        self.clock.now += s.reply_s / 2
        if s.refuse(t):
            self.faults.append(t)
            return types.SimpleNamespace(isError=lambda: True, exception_code=6, registers=[])
        return types.SimpleNamespace(isError=lambda: False, registers=registers)


def words(kw: float) -> tuple[int, int]:
    raw = int(round(kw * 1000)) & 0xFFFFFFFF
    return raw >> 16, raw & 0xFFFF


def modbus_client(plant: Plant) -> type:
    class Client:
        def __init__(self, **_: Any):
            self.open = False

        def connect(self) -> bool:
            if plant.killed:
                plant.kill()
            if not self.open:
                plant.clock.now += 0.05
                if plant.scenario.link_down(plant.clock.now):
                    plant.faults.append(plant.clock.now)
                    return False
                self.open = True
                plant.connections += 1
                plant.sessions += 1
                plant.most_sessions = max(plant.most_sessions, plant.sessions)
            return True

        def close(self) -> None:
            if self.open:
                self.open = False
                plant.sessions -= 1

        def read_input_registers(self, address: int, count: int, device_id: int) -> Any:
            if address < 33_200:
                # A change made in the Solis app between the monitor's own last
                # look and its write cannot be seen by any program: Modbus has
                # no compare-and-swap. So the household acts between polls.
                plant.household_changes()
            plant.request()
            if address == plant.unanswered:
                plant.clock.now += 12
                raise ModbusIOException("no answer")
            if plant.refuses_blocks and address == 33251 and count > 1:
                plant.clock.now += plant.scenario.reply_s / 2
                return types.SimpleNamespace(isError=lambda: True, exception_code=3, registers=[])
            grid, volts = plant.advance()
            level = plant.scenario.battery_percent(plant.clock.now)
            bank = {33000: 1, 35000: 0x2010, 33095: 3, 33139: level}
            bank[33073] = bank[33251] = round(volts * 10)
            if (meter_v := plant.scenario.meter_v(plant.clock.now)) is not None:
                bank[33251] = round(meter_v * 10)
            bank[33147] = round(plant.scenario.house_kw(plant.clock.now) * 1000)
            bank[33135] = 0 if plant.battery_kw >= 0 else 1
            bank[33149], bank[33150] = words(abs(plant.battery_kw))
            bank[33263], bank[33264] = words(grid)
            if address <= 33150 < address + count:
                # The battery's half of a poll. The reads before a raise do not
                # have one, so they cannot tell an emergency on their own.
                plant.charging_seen = plant.battery_kw > 0.1
            elif address <= 33251 < address + count and count > 1:
                charging, plant.charging_seen = plant.charging_seen, None
                measured = bank[33251] / 10
                if measured <= MINIMUM_V and grid <= -1.05 and charging:
                    plant.emergencies.append((plant.clock.now, IMPORT))
                if measured >= MAXIMUM_V and grid >= 0.55 and charging is not None:
                    plant.emergencies.append((plant.clock.now, EXPORT))
            return plant.reply([bank.get(a, 0) for a in range(address, address + count)])

        def read_holding_registers(self, address: int, count: int, device_id: int) -> Any:
            plant.request()
            plant.advance()
            plant.holding_reads += 1
            if plant.holding_reads in plant.fail_holding_reads:
                plant.faults.append(plant.clock.now)
                raise ModbusIOException("no answer")
            if plant.refuses_holding_reads(plant.clock.now):
                plant.faults.append(plant.clock.now)
                return types.SimpleNamespace(isError=lambda: True, exception_code=6, registers=[])
            value = plant.registers[address]
            written_at, before = plant.shown_before.get(address, (-math.inf, value))
            late = plant.clock.now - written_at < plant.shows_after_s
            reply = plant.reply([before if late and value == plant.believed[address] else value])
            if not reply.isError():
                plant.believed[address] = value
            return reply

        def write_register(self, address: int, value: int, device_id: int) -> Any:
            plant.attempted[address] = value
            plant.request()
            plant.advance()
            if plant.kill_on_write == len(plant.writes):
                plant.kill()
            plant.writes.append(
                Write(
                    plant.clock.now,
                    address,
                    value,
                    plant.registers.get(address, -1),
                    plant.believed.get(address),
                )
            )
            if plant.refuses_writes(plant.clock.now):
                plant.clock.now += plant.scenario.reply_s / 2
                return types.SimpleNamespace(isError=lambda: True, exception_code=6, registers=[])
            plant.believed[address] = value
            plant.shown_before[address] = (plant.clock.now, plant.registers[address])
            taken = min(value, plant.most_accepted.get(address, value))
            if plant.clock.now >= plant.ignores_writes_until:
                plant.registers[address] = taken
            if plant.kill_on_write == -len(plant.writes):
                plant.kill()
            if plant.household_after_lost_reply is not None:
                raw, plant.household_after_lost_reply = plant.household_after_lost_reply, None
                plant.registers[address] = plant.limits[address] = raw
                plant.faults.append(plant.clock.now)
                raise ModbusIOException("no answer")
            return plant.reply([value])

    return Client


def charger_client(plant: Plant) -> type:
    """Stands in for HypervoltClient, on the plant's clock."""

    class Client:
        def __init__(self, credentials: Any, **_: Any):
            self.credentials = credentials
            self.state = HypervoltState()
            self.heard = False

        def open_connection(self) -> Any:
            plant.sign_ins.append(plant.clock.now)
            kind = str(plant.scenario.cloud(plant.clock.now))
            if kind in ("hangs", "refuses"):
                raise HypervoltProtocolError(f"the cloud {kind}")
            return types.SimpleNamespace(close=lambda: None)

        def use_connection(self, _connection: Any) -> None:
            self.state.connected = True
            self.heard = False

        def connect(self) -> None:
            # Only the old code calls this, on the control loop.
            plant.clock.now += sign_in_s(plant)
            self.use_connection(self.open_connection())

        def close(self) -> None:
            self.state.connected = False

        def poll(self) -> None:
            if not self.state.connected or plant.scenario.cloud(plant.clock.now) != "up":
                self.close()
                raise HypervoltProtocolError("closed by the cloud")
            self.heard = True
            if plant.scenario.car_silent(plant.clock.now):
                return
            plant.charger_follows()
            self.state.charging = plant.scenario.car_a(plant.clock.now) > 0
            self.state.max_current_ma = round(plant.car_limit_a * 1000)
            self.state.true_milli_amps = round(plant.car_now_a * 1000)
            self.state.updated_monotonic = plant.clock.monotonic()

        def set_max_current_ma(self, milliamps: int) -> None:
            now, scenario = plant.clock.now, plant.scenario
            plant.car_commands.append((now, milliamps / 1000))
            plant.car_limits_due.append((now + scenario.car_follows_s, milliamps / 1000))

    return Client


def sign_in_s(plant: Plant) -> float:
    return 10.0 if plant.scenario.cloud(plant.clock.now) == "hangs" else 0.4


@dataclass
class Result:
    code: Any
    stderr: str
    samples: list[dict[str, Any]]
    ended_at: float


def run(plant: Plant, directory: Path, seconds: float, arguments: tuple[str, ...] = ()) -> Result:
    """Run the monitor, starting it again as the hub would when the inverter
    cannot be reached to begin with."""
    until = plant.clock.now + seconds
    while True:
        result = run_once(plant, directory, max(1.0, until - plant.clock.now), arguments)
        if result.samples or not (result.code == "exit 1" and "connect" in result.stderr):
            return result
        plant.clock.now += 5
        if plant.clock.now >= until:
            return result


def run_once(plant: Plant, directory: Path, seconds: float, arguments: tuple[str, ...]) -> Result:
    """One life of the monitor, from start until it is stopped or killed."""
    clock = plant.clock
    clock.stop_at = clock.now + seconds
    identity = solis_poll.control_identity(HOST, 502, 1)
    validation = directory / "validation.json"
    validation.write_text(
        json.dumps(
            {
                "device_identity": identity,
                "validated_at": "2026-01-01T00:00:00+00:00",
                "baseline_raw": 80,
                "test_raw": 20,
                "restored_raw": 80,
                "observed_before_kw": 5.0,
                "observed_limited_kw": 2.0,
            }
        ),
        encoding="utf-8",
    )
    journal = directory / "journal.json"
    # fmt: off
    argv = [
        "solis-poll", "--host", HOST, "--stream-json", "--timeout", "5",
        "--dynamic-voltage-control", "--dynamic-export-control",
        "--maximum-import-kw", str(CONFIGURED_IMPORT / 10),
        "--maximum-export-kw", str(CONFIGURED_EXPORT / 10),
        "--minimum-voltage", str(MINIMUM_V), "--maximum-voltage", str(MAXIMUM_V),
        "--control-journal", str(journal), "--export-control-validation", str(validation),
        "--voltage-history-db", str(directory / "history.sqlite3"), *arguments,
    ]
    # fmt: on
    if "--hypervolt-enable" in arguments:
        credentials = directory / "hypervolt.json"
        HypervoltCredentials("simulated", "simulated").save(credentials)
        argv += ["--hypervolt-credentials", str(credentials)]
    plant.signing_in.clear()
    kept: list[bytes | None] = []
    plant.on_kill = lambda: kept.append(journal.read_bytes() if journal.exists() else None)
    samples: list[dict[str, Any]] = []

    def collect(reading: Any, _device: Any, health: Any, error: Any, control: Any, _c: Any) -> None:
        samples.append(
            {
                "at": clock.now,
                "error": error,
                "state": control["state"],
                "action": control["action"],
                "import_kw": -plant.sent_kw,
                "battery_kw": plant.battery_kw,
                "car_kw": plant.car_now_a * 0.23,
                "charge_order": control.get("charge_order"),
                "configuration": control.get("configuration"),
                "reason": control["reason"],
                "events": [event["message"] for event in control.get("recent_events", ())],
                "failures": health.consecutive_failures,
                "registers": dict(plant.registers),
            }
        )

    runtimes: list[solis_poll.VoltageControlRuntime] = []

    class Runtime(solis_poll.VoltageControlRuntime):
        def __init__(self, *arguments: Any):
            super().__init__(*arguments)
            runtimes.append(self)

    class Channel(solis_poll.AttentionChannel):
        def wait(self, seconds: float) -> None:
            super().wait(seconds)
            lines = plant.scenario.lines
            while lines and lines[0][0] <= clock.now:
                self._consume(lines.pop(0)[1].encode() + b"\n")

    handlers = {number: signal.getsignal(number) for number in (signal.SIGTERM, signal.SIGHUP)}
    patched = {
        "time": clock,
        "load_modbus_client": lambda: (modbus_client(plant), ModbusException),
        "print_stream_json": collect,
        "VoltageControlRuntime": Runtime,
        "AttentionChannel": Channel,
        "HypervoltClient": charger_client(plant),
    }
    if hasattr(solis_poll, "HypervoltLink"):

        class Link(solis_poll.HypervoltLink):
            @staticmethod
            def _run(attempt: Any) -> None:
                # The thread, on the plant's clock.
                plant.signing_in.append((plant.clock.now + sign_in_s(plant), attempt))

        patched["HypervoltLink"] = Link
    saved = {name: getattr(solis_poll, name) for name in patched}
    saved_argv, saved_stdin = sys.argv, sys.stdin
    stderr = io.StringIO()
    code: Any
    try:
        for name, value in patched.items():
            setattr(solis_poll, name, value)
        sys.argv, sys.stdin = argv, None  # type: ignore[assignment]
        with contextlib.redirect_stderr(stderr):
            try:
                code = solis_poll.main()
            except Killed:
                code = "killed"
            except SystemExit as exc:
                code = f"exit {exc.code}"
    finally:
        for name, value in saved.items():
            setattr(solis_poll, name, value)
        sys.argv, sys.stdin = saved_argv, saved_stdin
        for number, handler in handlers.items():
            signal.signal(number, handler)
    plant.sessions = 0
    if kept:
        # The operating system frees a dead process's lock and files.
        for runtime in runtimes:
            runtime.journal.close()
            # The old code held the connection itself.
            store = getattr(runtime.history_store, "store", runtime.history_store)
            if store is not None:
                store.connection.close()
        # Whatever ran on the way out of a killed process never happened.
        if kept[0] is None:
            journal.unlink(missing_ok=True)
        else:
            journal.write_bytes(kept[0])
        plant.killed, plant.kill_at, plant.kill_on_write = False, math.inf, None
    return Result(code, stderr.getvalue(), samples, clock.now)


def check_writes(test: unittest.TestCase, plant: Plant) -> None:
    for write in plant.writes:
        with_context = f"{write} (household wants {plant.limits})"
        test.assertIn(write.register, FLOOR, with_context)
        test.assertEqual(write.believed, write.before, f"overwrote an unseen limit: {with_context}")


def check_ceilings(test: unittest.TestCase, plant: Plant) -> None:
    """Each write against the limit the household had in force at the time."""
    configured = {IMPORT: CONFIGURED_IMPORT, EXPORT: CONFIGURED_EXPORT}
    for write in plant.writes:
        limit = configured[write.register]
        for at, register, raw in plant.applied:
            if register == write.register and at <= write.at:
                limit = raw
        test.assertLessEqual(write.value, limit, f"above the household or configured limit {write}")


def check_car(test: unittest.TestCase, plant: Plant) -> None:
    for command in plant.car_commands:
        test.assertTrue(6 <= command[1] <= 32, f"the charger was asked for {command}")


def check_emergencies(test: unittest.TestCase, plant: Plant, ends: list[float]) -> None:
    """Every voltage reading that called for a cut got one, or needed none."""
    reply_s = plant.scenario.reply_s
    for at, register in plant.emergencies:
        # The rest of that reading, at most two register reads, and the write.
        deadline = at + 3.5 * reply_s + 0.2
        if any(at - 30 <= fault <= deadline for fault in plant.faults):
            continue
        if any(at - 30 <= end <= deadline for end in ends):
            continue
        value = None
        cut = False
        for write in plant.writes:
            if write.register != register:
                continue
            if write.at <= at:
                value = write.value
            # One the data logger does not show yet is still being followed.
            if at - plant.shows_after_s <= write.at <= deadline and write.value < write.before:
                cut = True
        test.assertTrue(
            cut or value == FLOOR[register],
            f"no cut of {register} within {deadline - at:.1f} s of the emergency at {at:.1f}",
        )


# Values the charge order may have.
CHARGE_ORDERS: dict[str, tuple[Any, ...]] = {
    "ev_priority": ("battery", "ev", "balanced"),
    "battery_first_kw": (0, 1.5, 3, 20),
    "battery_first_until_percent": (100, 40, 50, 80),
    "ev_first_kw": (0, 1.5, 4, 25),
    "ev_share_percent": (0, 20, 50, 90),
}


def scenario_from(seed: int) -> tuple[Scenario, random.Random]:
    rng = random.Random(seed)
    importing = rng.random() < 0.6
    exporting = not importing or rng.random() < 0.3
    charge = rng.uniform(5, 14) if importing else 0.0
    period, duty = rng.uniform(200, 700), rng.uniform(0.3, 0.9)
    sun, cloud = rng.uniform(4, 11) if exporting else 0.0, rng.uniform(40, 300)
    base = rng.uniform(222, 230) if importing and not exporting else rng.uniform(236, 252)
    swing, wander = rng.uniform(0, 3), rng.uniform(60, 400)
    house, kettle = rng.uniform(0.2, 1.5), rng.uniform(50, 200)
    calm = 1_500.0
    scenario = Scenario(
        base_v=lambda t: base + swing * math.sin(t / wander) if t < calm else 236.0,
        volts_per_kw=rng.uniform(0.6, 1.8),
        pv_kw=lambda t: (
            max(0.0, sun * (0.75 + 0.25 * math.sin(t / cloud))) if 300 < t < calm else 0.0
        ),
        house_kw=lambda t: house + (2.8 if t % kettle < 15 and t < calm else 0.0),
        charge_kw=lambda t: charge if t < calm and t % period < period * duty else 0.0,
        reply_s=rng.choice([0.05, 0.3, 0.8, 1.4, 2.0, 2.9, 3.6]),
        lag_s=rng.uniform(0.5, 4),
    )
    if rng.random() < 0.4:
        odds = rng.uniform(0.001, 0.01)
        scenario.drop = lambda t: t < calm and rng.random() < odds
        scenario.refuse = lambda t: t < calm and rng.random() < odds
    if rng.random() < 0.25:
        begins, lasts = rng.uniform(100, 1_200), rng.uniform(5, 200)
        scenario.link_down = lambda t: begins < t < begins + lasts
    if rng.random() < 0.3:
        scenario.clock_steps = [(rng.uniform(50, 1_400), rng.choice([-7_200, 45, 3_600]))]
    return scenario, rng


def run_seed(test: unittest.TestCase, seed: int, directory: Path) -> int:
    """One house through trouble, kills and calm. Returns the writes made."""
    scenario, rng = scenario_from(seed)
    if rng.random() < 0.5:
        for _ in range(rng.randint(1, 3)):
            register = rng.choice([IMPORT, EXPORT])
            top = 160 if register == IMPORT else 90
            scenario.household.append((rng.uniform(100, 1_450), register, rng.randint(20, top)))
        scenario.household.sort()
    clock = VirtualTime()
    plant = Plant(scenario, clock)
    arguments: tuple[str, ...] = ("--interval", str(rng.choice([0.5, 1, 3])))
    # Its own dice, so that a seed means the same house with or without a car.
    car = random.Random(f"car {seed}")
    if car.random() < 0.5:
        amps, leaves = car.uniform(8, 32), car.uniform(200, 1_400)
        scenario.car_a = lambda t: amps if 60 < t < leaves else 0.0
        fails, lasts = car.uniform(0, 1_200), car.uniform(20, 600)
        kind = car.choice(["hangs", "refuses", "closes"])
        scenario.cloud = lambda t: kind if fails < t < fails + lasts else "up"
        priority = car.choice(["battery", "ev", "balanced"])
        arguments += ("--hypervolt-enable", "--ev-priority", priority)
        # And others for the charge order, which changes at any moment.
        order = random.Random(f"order {seed}")
        for key in CHARGE_ORDERS:
            if order.random() < 0.5:
                arguments += ("--" + key.replace("_", "-"), str(order.choice(CHARGE_ORDERS[key])))
        at = 0.0
        while (at := at + order.expovariate(1 / 90)) < 1_500:
            keys = order.sample(sorted(CHARGE_ORDERS), order.randint(1, 5))
            pairs = " ".join(f"{key}={order.choice(CHARGE_ORDERS[key])}" for key in keys)
            scenario.lines.append((at, f"charge-order {pairs}"))
    memory = random.Random(f"logger {seed}")
    if memory.random() < 0.25:
        plant.shows_after_s = memory.uniform(0.5, 4)
    ends: list[float] = []
    lives = rng.choice([0, 0, 1, 2, 3])
    for _ in range(lives):
        if rng.random() < 0.5:
            plant.kill_at = clock.now + rng.uniform(20, 400)
        else:
            # Just before, or just after, a write takes effect.
            count = len(plant.writes) + rng.randint(1, 6)
            plant.kill_on_write = rng.choice([count, -count])
        stopped = run(plant, directory, rng.uniform(100, 600), arguments)
        plant.kill_at, plant.kill_on_write = math.inf, None
        ends.append(clock.now)
        if stopped.samples or not plant.faults:  # The link may be down for all of it.
            test.assertIn(stopped.code, ("killed", 130), stopped.stderr)
        if stopped.code == 130 and plant.registers != plant.limits:
            test.assertRegex(stopped.stderr, "baseline restoration (deferred|failed)")
        clock.now += rng.uniform(1, 60)
    remaining = max(0.0, 1_500 - clock.now)
    clear = rng.random() < 0.5
    # Either the conditions clear and stay clear, or it is stopped mid-way.
    last = run(
        plant,
        directory,
        remaining + 1_400 if clear else rng.uniform(100, 900),
        ("--idle-interval", "5", *arguments),
    )
    test.assertEqual(last.code, 130, last.stderr)
    if clear:
        # Already back while it was running, not only on the way out.
        test.assertEqual(last.samples[-1]["registers"], plant.limits)
    if not any(fault > last.ended_at - 60 for fault in plant.faults):
        test.assertEqual(plant.registers, plant.limits, last.stderr)
    elif plant.registers != plant.limits:
        test.assertRegex(last.stderr, "baseline restoration (deferred|failed)")
    test.assertLessEqual(plant.most_sessions, 1)
    if not plant.faults:
        test.assertEqual(plant.connections, lives + 1, "a session was dropped without a fault")
    check_writes(test, plant)
    check_ceilings(test, plant)
    check_car(test, plant)
    check_emergencies(test, plant, ends)
    return len(plant.writes)


class SimulatedPlantTests(unittest.TestCase):
    SEEDS = range(40)

    def test_the_promises_hold_over_random_houses(self):
        writes = 0
        for seed in self.SEEDS:
            with self.subTest(seed=seed), tempfile.TemporaryDirectory(dir=MEMORY) as directory:
                writes += run_seed(self, seed, Path(directory))
        # The model must actually exercise control, not idle through it.
        self.assertGreater(writes, 20 * len(self.SEEDS))


class HouseTestCase(unittest.TestCase):
    """One fault each, over the same simulated house."""

    def setUp(self) -> None:
        directory = tempfile.TemporaryDirectory(dir=MEMORY)
        self.addCleanup(directory.cleanup)
        self.directory = Path(directory.name)
        self.clock = VirtualTime()

    def house(self, **scenario: Any) -> Plant:
        return Plant(Scenario(**scenario), self.clock)

    def run_for(self, plant: Plant, seconds: float, *arguments: str) -> Result:
        return run(plant, self.directory, seconds, arguments)

    def left_behind(self, plant: Plant, **changes: Any) -> None:
        """A journal from a run that was killed, and the registers it left."""
        value = {
            "device_identity": solis_poll.control_identity(HOST, 502, 1),
            "session_id": "killed",
            "clean_shutdown": False,
            "baseline_import_raw": 140,
            "baseline_export_raw": 80,
            "last_commanded_import_raw": 140,
            "last_commanded_export_raw": 80,
            "timestamp": "2026-01-01T00:00:00+00:00",
            **changes,
        }
        (self.directory / "journal.json").write_text(json.dumps(value), encoding="utf-8")
        plant.registers[IMPORT] = value["last_commanded_import_raw"]
        plant.registers[EXPORT] = value["last_commanded_export_raw"]
        plant.limits = {IMPORT: value["baseline_import_raw"], EXPORT: value["baseline_export_raw"]}

    def low_supply(self, until: float = 120, **scenario: Any) -> Plant:
        """10 kW of battery charging pulls 222 V down to 212 V, until it stops."""
        return self.house(
            base_v=lambda t: 222.0,
            volts_per_kw=1.0,
            charge_kw=lambda t: 10.0 if t < until else 0.0,
            **scenario,
        )


class OwnershipTests(HouseTestCase):
    """Who may move a limit, when, and that it always comes back."""

    def test_a_slow_reply_is_never_a_lost_connection(self):
        for reply_s in (1.4, 2.2, 3.6):
            with self.subTest(reply_s=reply_s):
                self.clock = VirtualTime()
                plant = self.low_supply(until=600, reply_s=reply_s)
                result = self.run_for(plant, 1_600)
                self.assertEqual(plant.connections, 1)
                self.assertEqual([s["error"] for s in result.samples if s["error"]], [])
                # Raises get through as well as cuts, or every cut would last.
                raises = [w for w in plant.writes if w.value > w.before]
                self.assertGreater(len(raises), 2)
                self.assertEqual(plant.registers, plant.limits)

    def test_an_emergency_is_answered_at_almost_four_seconds_a_reply(self):
        plant = self.low_supply(reply_s=3.6)
        self.run_for(plant, 60)
        first = plant.emergencies[0][0]
        cuts = [w for w in plant.writes if w.value < w.before]
        self.assertTrue(cuts, "the emergency was never answered")
        self.assertLessEqual(cuts[0].at - first, 3.5 * 3.6)
        self.assertEqual(plant.connections, 1)

    def test_an_emergency_cut_never_raises_a_lower_limit_the_household_has_set(self):
        # Idle for a while, so nothing has looked at the register, then the
        # household sets 3 kW just before the battery starts to charge at 215 V.
        plant = self.house(
            base_v=lambda t: 230.0 if t < 100 else 214.0,
            volts_per_kw=0.2,
            charge_kw=lambda t: 6.0 if t >= 99 else 0.0,
            household=[(60.0, IMPORT, 30)],
        )
        self.run_for(plant, 160)
        self.assertTrue(plant.emergencies)
        self.assertEqual([w for w in plant.writes if w.value > 30], [])
        self.assertEqual(plant.registers[IMPORT], 30)

    def test_a_limit_comes_back_when_the_sample_at_the_end_was_too_old(self):
        # From the end of charging every poll takes 5 s, so the sample is always
        # past the 4 s a raise needs but inside the 6 s a decision needs.
        plant = self.low_supply(until=60, reply_s=2.3)
        self.run_for(plant, 1_500)
        self.assertEqual(plant.registers, plant.limits)

    def test_stopping_on_a_slow_link_hands_both_limits_back(self):
        for reply_s in (0.05, 1.4, 2.5, 3.6):
            with self.subTest(reply_s=reply_s):
                self.clock = VirtualTime()
                plant = self.low_supply(until=10_000, reply_s=reply_s)
                result = self.run_for(plant, 90)
                self.assertTrue([w for w in plant.writes if w.value < w.before])
                self.assertEqual(plant.registers, plant.limits, result.stderr)
                self.assertNotIn("restoration", result.stderr)
                journal = json.loads((self.directory / "journal.json").read_text())
                self.assertTrue(journal["clean_shutdown"])

    def test_one_failure_at_start_up_does_not_strand_a_reduced_limit(self):
        plant = self.house(link_down=lambda t: 0.6 < t < 2)
        self.left_behind(plant, last_commanded_import_raw=60, last_commanded_export_raw=20)
        self.run_for(plant, 900)
        self.assertEqual(plant.registers, plant.limits)

    def test_a_baseline_above_the_configured_maximum_is_still_handed_back(self):
        plant = self.house()
        self.left_behind(
            plant,
            baseline_import_raw=200,
            last_commanded_import_raw=60,
            baseline_export_raw=120,
            last_commanded_export_raw=20,
        )
        result = self.run_for(plant, 900)
        self.assertEqual(result.code, 130, result.stderr)
        self.assertEqual(plant.registers, {IMPORT: 200, EXPORT: 120})

    def test_an_impossible_journal_is_still_refused(self):
        for raw in (-1, 70_000, True, "140"):
            with self.subTest(raw=raw):
                plant = self.house()
                self.left_behind(plant, baseline_import_raw=raw)
                result = self.run_for(plant, 10)
                self.assertEqual(result.code, "exit 1")
                self.assertIn("invalid baseline", result.stderr)

    def test_a_household_limit_set_during_an_uncertain_write_is_adopted(self):
        plant = self.low_supply(until=300)
        plant.household_after_lost_reply = 90
        result = self.run_for(plant, 900)
        self.assertEqual(result.code, 130, result.stderr)
        self.assertTrue(plant.faults)
        self.assertLess(result.samples[-1]["failures"], 1, "control never came back")
        self.assertEqual(plant.registers[IMPORT], 90)

    def test_a_household_limit_found_beside_a_pending_write_does_not_stop_start_up(self):
        plant = self.house()
        self.left_behind(plant, last_commanded_import_raw=100, pending_import_raw=80)
        plant.registers[IMPORT] = plant.limits[IMPORT] = 50
        result = self.run_for(plant, 60)
        self.assertEqual(result.code, 130, result.stderr)
        self.assertEqual(plant.registers[IMPORT], 50)
        self.assertEqual(plant.writes, [])

    def test_no_limit_is_raised_after_a_restart_until_the_voltage_is_clear(self):
        plant = self.house(
            base_v=lambda t: 214.0 if t < 200 else 235.0,
            volts_per_kw=0.1,
        )
        self.left_behind(plant, last_commanded_import_raw=60)
        self.run_for(plant, 300)
        self.assertEqual(plant.registers, plant.limits)
        self.assertGreater(plant.writes[0].at, 200)

    def test_an_export_cut_left_by_a_crash_comes_back_in_steps(self):
        plant = self.house(base_v=lambda t: 252.0, volts_per_kw=1.0, pv_kw=lambda t: 9.0)
        self.left_behind(plant, last_commanded_export_raw=0)
        self.run_for(plant, 300)
        raises = [w.value - w.before for w in plant.writes if w.at < 290]
        self.assertTrue(raises)
        self.assertLessEqual(max(raises), 2)
        self.assertEqual([at for at, _ in plant.emergencies], [])

    def test_a_resumed_conservative_limit_is_handed_back_when_the_flow_ends(self):
        plant = self.house(charge_kw=lambda t: 3.0 if t < 3 else 0.0)
        self.left_behind(plant, last_commanded_import_raw=60)
        self.run_for(plant, 900)
        self.assertEqual(plant.registers, plant.limits)
        self.assertGreater(len(plant.writes), 0)
        self.assertLess(plant.writes[-1].at, 800)

    def test_a_household_limit_outside_the_range_suspends_and_then_resumes_control(self):
        plant = self.low_supply(until=600, household=[(60.0, IMPORT, 200), (300.0, IMPORT, 120)])
        result = self.run_for(plant, 590)
        self.assertEqual(result.code, 130, result.stderr)
        suspended = [s for s in result.samples if 80 < s["at"] < 290]
        self.assertEqual({s["state"] for s in suspended}, {"Suspended"})
        self.assertIn("20000 W is outside the configured 1000-16000 W", suspended[0]["reason"])
        self.assertEqual([w for w in plant.writes if 65 < w.at < 295], [])
        self.assertTrue([w for w in plant.writes if w.at > 300], "control never resumed")
        self.assertEqual(plant.registers[IMPORT], 120)

    def test_a_limit_left_outside_the_range_is_not_written_on_the_way_out(self):
        plant = self.low_supply(until=600, household=[(60.0, IMPORT, 200)])
        result = self.run_for(plant, 200)
        self.assertEqual(result.code, 130, result.stderr)
        self.assertEqual(plant.registers[IMPORT], 200)

    def test_a_read_that_fails_during_start_up_does_not_lower_the_maximum_for_good(self):
        for failing in range(1, 5):
            with self.subTest(failing=failing):
                self.clock = VirtualTime()
                plant = self.house(base_v=lambda t: 240.0, charge_kw=lambda t: 15.0)
                self.left_behind(plant, baseline_import_raw=100, last_commanded_import_raw=100)
                plant.fail_holding_reads = {failing}
                self.clock.now = 60.0
                plant.advance()  # Already charging when the monitor starts.
                result = self.run_for(plant, 1_200)
                self.assertEqual(result.code, 130)
                self.assertGreater(max(w.value for w in plant.writes), 120)

    def test_a_cut_the_inverter_ignores_is_asked_for_again(self):
        plant = self.low_supply(until=10_000)
        plant.ignores_writes_until = 20
        self.run_for(plant, 90)
        self.assertEqual(plant.connections, 1)
        taken = [w for w in plant.writes if w.at >= 20]
        self.assertLess(taken[0].at, 22)
        self.assertEqual(plant.registers, plant.limits)

    def test_a_cut_that_shows_late_is_not_taken_for_the_households(self):
        # The data logger answers from memory for two seconds after a write. Our
        # own cut, once it showed, was adopted as the household's new limit.
        for reply_s in (0.05, 1.0):
            with self.subTest(reply_s=reply_s):
                self.clock = VirtualTime()
                plant = self.low_supply(until=60, reply_s=reply_s)
                plant.shows_after_s = 2.0
                result = self.run_for(plant, 1_500)
                self.assertTrue([w for w in plant.writes if w.value < w.before])
                self.assertEqual(result.samples[-1]["registers"], plant.limits)
                events = " ".join(e for s in result.samples for e in s["events"])
                self.assertNotIn("adopted as new baseline", events)
                self.assertEqual(plant.connections, 1)

    def test_a_run_that_never_connects_says_what_an_earlier_one_left(self):
        # The hub looks for these words, and otherwise reports a clean stop.
        plant = self.house(link_down=lambda t: True)
        self.left_behind(plant, last_commanded_import_raw=60)
        result = run_once(plant, self.directory, 5, ())
        self.assertEqual(result.code, "exit 1")
        self.assertIn(
            "voltage control shutdown: import: baseline restoration deferred", result.stderr
        )
        self.assertNotIn("export", result.stderr)

    def test_a_refused_write_is_held_and_not_a_lost_connection(self):
        plant = self.low_supply(until=300)
        plant.refuses_writes = lambda t: t < 60
        result = self.run_for(plant, 1_500)
        self.assertEqual(plant.connections, 1)
        self.assertEqual([s["error"] for s in result.samples if s["error"]], [])
        held = next(s for s in result.samples if s["at"] > 20)
        self.assertIn("the inverter refused to write register 43488", held["reason"])
        self.assertTrue([w for w in plant.writes if 60 < w.at < 62], "the cut was given up")
        self.assertEqual(result.samples[-1]["registers"], plant.limits)

    def test_a_slow_logger_without_block_reads_still_gets_its_limit_back(self):
        # The voltage used to be asked for first, so it was always 5 s old.
        plant = self.low_supply(until=60, reply_s=2.5)
        plant.refuses_blocks = True
        result = self.run_for(plant, 1_500)
        self.assertTrue([w for w in plant.writes if w.value < w.before])
        self.assertEqual(result.samples[-1]["registers"], plant.limits)

    def test_a_baseline_the_inverter_will_not_take_is_not_written_every_few_seconds(self):
        plant = self.low_supply(until=60)
        plant.most_accepted = {IMPORT: 120}
        self.run_for(plant, 3_600)
        asked = [w for w in plant.writes if w.value == 140]
        self.assertIn(len(asked), range(5, 25))

    def test_a_value_the_inverter_will_not_take_in_full_is_not_a_lost_connection(self):
        plant = self.house(base_v=lambda t: 240.0, charge_kw=lambda t: 15.5)
        plant.most_accepted = {IMPORT: 150}
        self.run_for(plant, 600)
        self.assertEqual(plant.connections, 1)
        self.assertEqual(plant.registers, plant.limits)
        # Asked for more now and again, not on every cycle.
        self.assertIn(len([w for w in plant.writes if w.value > 150]), (1, 2, 3))


class FullDiskTests(HouseTestCase):
    """No limit moves without a recovery record, and a full disk is not a lost link."""

    def disk_full(self, when: Any) -> None:
        fsync = os.fsync

        def full(descriptor: int) -> None:
            if when(self.clock.now):
                raise OSError(errno.ENOSPC, "No space left on device")
            fsync(descriptor)

        patcher = patch("os.fsync", full)
        patcher.start()
        self.addCleanup(patcher.stop)

    def test_a_full_disk_holds_the_limit_and_keeps_the_session(self):
        self.disk_full(lambda t: 4 < t < 60)
        plant = self.house(
            base_v=lambda t: 222.0, volts_per_kw=1.0, charge_kw=lambda t: 10.0 if 8 < t < 90 else 0
        )
        result = self.run_for(plant, 900)
        self.assertEqual(plant.connections, 1)
        self.assertEqual([w for w in plant.writes if w.at < 60], [])
        held = [s for s in result.samples if 15 < s["at"] < 55]
        self.assertIn("recovery journal cannot be written", held[0]["reason"])
        self.assertIn("No space left", held[0]["reason"])
        self.assertTrue([w for w in plant.writes if 60 < w.at < 70], "control never resumed")
        self.assertEqual(plant.registers, plant.limits)

    def test_a_disk_full_from_the_start_keeps_the_readings_going(self):
        self.disk_full(lambda t: t < 60)
        plant = self.low_supply(until=90)
        result = self.run_for(plant, 900)
        self.assertEqual(result.code, 130, result.stderr)
        self.assertEqual(plant.connections, 1)
        self.assertIn("voltage control cannot start", result.samples[5]["reason"])
        self.assertTrue([w for w in plant.writes if 60 < w.at < 75], "control never started")

    def test_a_limit_is_handed_back_even_when_the_journal_cannot_be_written(self):
        self.disk_full(lambda t: t > 30)
        plant = self.low_supply(until=10_000)
        result = self.run_for(plant, 90)
        self.assertTrue(plant.writes)
        self.assertEqual(plant.registers, plant.limits)
        self.assertIn("journal clean-shutdown update failed", result.stderr)
        # And the next start takes the baseline it finds, not the old record.
        self.disk_full(lambda t: False)
        self.assertEqual(self.run_for(plant, 1).code, 130)
        self.assertEqual(plant.registers, plant.limits)


class OptionalPartsTests(HouseTestCase):
    """What control does not need cannot stop it, or the readings."""

    def assert_controlled(self, plant: Plant, result: Result) -> None:
        self.assertEqual(result.code, 130, result.stderr)
        self.assertTrue([w for w in plant.writes if w.value < w.before], "nothing was cut")
        self.assertEqual(plant.registers, plant.limits)
        self.assertEqual(plant.connections, 1)

    def history(self) -> Path:
        return self.directory / "history.sqlite3"

    def minutes(self) -> int:
        with contextlib.closing(sqlite3.connect(self.history())) as database:
            return int(database.execute("SELECT count(*) FROM voltage_minutes").fetchone()[0])

    def test_a_damaged_history_is_kept_and_a_new_one_started(self):
        self.history().write_bytes(b"not a database at all" * 800)
        plant = self.low_supply()
        result = self.run_for(plant, 300)
        self.assert_controlled(plant, result)
        self.assertEqual(result.stderr.count("voltage history was damaged"), 1)
        (damaged,) = self.directory.glob("history.sqlite3.damaged-*")
        self.assertTrue(damaged.read_bytes().startswith(b"not a database"))
        self.assertGreater(self.minutes(), 3)

    def test_a_garbled_credentials_file_does_not_stop_control(self):
        plant = self.low_supply()
        with patch.object(HypervoltCredentials, "save", lambda _, path: path.write_bytes(b"\xff")):
            result = self.run_for(plant, 200, *self.CAR)
        self.assert_controlled(plant, result)
        self.assertIn("Hypervolt disabled for this run", result.stderr)

    def test_a_history_that_cannot_be_opened_is_a_warning(self):
        self.history().mkdir()
        plant = self.low_supply()
        result = self.run_for(plant, 300)
        self.assert_controlled(plant, result)
        self.assertEqual(result.stderr.count("voltage history is not being recorded"), 1)
        self.assertIn("absolute minimum", " ".join(e for s in result.samples for e in s["events"]))

    def test_a_locked_history_is_left_alone_and_tried_again(self):
        plant = self.low_supply()
        self.run_for(plant, 1)
        database = sqlite3.connect(self.history(), isolation_level=None)
        self.addCleanup(database.close)
        database.execute("BEGIN EXCLUSIVE")

        def release(t: float) -> float:
            if t > 200 and database.in_transaction:
                database.execute("ROLLBACK")
            return 0.5

        plant.scenario.house_kw = release
        connect = sqlite3.connect
        with patch("sqlite3.connect", lambda path, **_: connect(path, timeout=0.01)):
            result = self.run_for(plant, 500)
        self.assertEqual(result.code, 130, result.stderr)
        self.assertTrue(plant.writes)
        self.assertIn("database is locked", result.stderr)
        self.assertEqual(list(self.directory.glob("*.damaged-*")), [])
        self.assertGreater(self.minutes(), 2, "recording never resumed")

    def test_a_meter_that_reads_nothing_hides_only_the_voltage(self):
        # The reduced limit cannot go back while the voltage is unknown, and
        # nothing else may be written either.
        for start in (0.0, 30.0):
            with self.subTest(start=start):
                self.setUp()
                plant = self.low_supply(
                    until=10_000, meter_v=lambda t, start=start: 0.0 if start <= t < 90 else None
                )
                result = self.run_for(plant, 200)
                self.assertEqual(result.code, 130, result.stderr)
                dark = [s for s in result.samples if start + 2 < s["at"] < 88]
                self.assertEqual({s["error"] for s in dark}, {None})
                self.assertEqual({s["state"] for s in dark}, {"Suspended"})
                self.assertIn("meter/PCC voltage decoded as 0", dark[0]["reason"])
                self.assertEqual([w for w in plant.writes if start + 2 < w.at < 90], [])
                # Recovery samples come first, then control carries on.
                self.assertEqual(result.samples[-1]["state"], "Import regulating")
                self.assertTrue([w for w in plant.writes if w.at < 110])
                self.assertEqual(plant.registers, plant.limits)

    def test_no_reply_to_the_capability_read_does_not_stop_control(self):
        plant = self.low_supply()
        plant.unanswered = 34502
        result = self.run_for(plant, 200)
        self.assert_controlled(plant, result)

    def test_an_unused_import_limit_does_not_stop_export_control(self):
        for raw in (0, CONFIGURED_IMPORT + 10):
            with self.subTest(raw=raw):
                self.setUp()
                plant = self.house(
                    base_v=lambda t: 250.0,
                    volts_per_kw=1.0,
                    pv_kw=lambda t: 9.0,
                    charge_kw=lambda t: 0,
                )
                plant.registers[IMPORT] = plant.limits[IMPORT] = raw
                result = self.run_for(plant, 60, "--no-dynamic-import-control")
                self.assert_controlled(plant, result)
                self.assertEqual({w.register for w in plant.writes}, {EXPORT})

    CAR = ("--hypervolt-enable", "--ev-priority", "battery")

    def test_a_cloud_that_never_answers_does_not_hold_up_a_cut(self):
        plant = self.low_supply(until=150, cloud=lambda t: "hangs")
        plant.scenario.charge_kw = lambda t: 10.0 if 31 < t < 150 else 0.0
        result = self.run_for(plant, 300, *self.CAR)
        self.assert_controlled(plant, result)
        gaps = [b["at"] - a["at"] for a, b in itertools.pairwise(result.samples)]
        self.assertLess(max(gaps), 1.5)
        check_emergencies(self, plant, [])
        # One attempt at a time, further and further apart.
        waits = [b - a for a, b in itertools.pairwise(plant.sign_ins)]
        self.assertGreater(min(waits), 10)
        self.assertGreater(waits[-1], 60)
        self.assertEqual(result.stderr.count("cannot connect to the Hypervolt charger"), 1)

    def test_a_cloud_that_closes_after_the_login_is_not_signed_in_to_on_every_cycle(self):
        plant = self.house(cloud=lambda t: "closes" if t < 120 else "up", car_a=lambda t: 16.0)
        result = self.run_for(plant, 300, *self.CAR)
        self.assertEqual(result.code, 130, result.stderr)
        self.assertLess(len(plant.sign_ins), 12)
        self.assertGreater(len(plant.sign_ins), 5)

    def test_a_single_drop_signs_in_again_at_once(self):
        plant = self.house(cloud=lambda t: "closes" if 100 < t < 100.6 else "up")
        self.run_for(plant, 130, *self.CAR)
        self.assertEqual(len(plant.sign_ins), 2)

    def test_stopping_does_not_wait_for_a_sign_in(self):
        plant = self.low_supply(until=10_000, cloud=lambda t: "hangs")
        result = self.run_for(plant, 5, *self.CAR)
        self.assertEqual(plant.registers, plant.limits)
        self.assertLess(result.ended_at, 7)

    def test_a_car_is_cut_through_an_emergency_the_ceiling_cannot_answer(self):
        plant = self.house(
            base_v=lambda t: 221.0,
            car_a=lambda t: 32.0 if t > 5 else 0.0,
            volts_per_kw=1.0,
            battery_empty=True,
        )
        plant.registers[IMPORT] = plant.limits[IMPORT] = FLOOR[IMPORT]
        self.run_for(plant, 120, *self.CAR)
        cuts = [amps for at, amps in plant.car_commands if at < 100]
        self.assertTrue(cuts, "the car kept its current")
        _, volts = plant.advance()
        self.assertGreater(volts, MINIMUM_V)
        check_car(self, plant)

    def test_a_logger_that_hangs_up_is_not_dialled_on_every_cycle(self):
        plant = self.house(hangs_up=lambda t: 10 < t < 130)
        result = self.run_for(plant, 200)
        # At once, then after 1, 2, 4 and so on up to 60 seconds.
        self.assertLess(plant.connections, 12)
        self.assertGreater(plant.connections, 5)
        self.assertIsNone(result.samples[-1]["error"])

    def test_one_dropped_connection_is_redialled_at_once(self):
        plant = self.house(hangs_up=lambda t: 10 < t < 10.4)
        result = self.run_for(plant, 30)
        self.assertEqual(plant.connections, 2)
        self.assertEqual(len([s for s in result.samples if s["error"]]), 1)


class BehaviourTests(HouseTestCase):
    """What the controller does with a limit it does own."""

    def test_a_cut_does_not_bring_the_full_limit_straight_back(self):
        # The cut stops the battery, which used to read as the end of charging:
        # the whole 14 kW came back in one write, and the voltage fell again.
        plant = self.house(
            base_v=lambda t: 219.0, volts_per_kw=1.0, lag_s=3.0, charge_kw=lambda t: 10.0
        )
        self.run_for(plant, 600)
        raises = [w.value - w.before for w in plant.writes if w.at < 590]
        self.assertLessEqual(max(raises), 2)
        late = [at for at, _ in plant.emergencies if at > 30]
        self.assertEqual(late, [], "the voltage went under the limit again")

    def test_the_first_emergency_cut_comes_off_the_import(self):
        # Importing 8 kW under a 14 kW limit: 12 kW would change nothing.
        plant = self.house(
            base_v=lambda t: 222.0 if t < 60 else 218.0,
            volts_per_kw=0.6,
            charge_kw=lambda t: 7.5,
        )
        plant.advance()
        self.run_for(plant, 90)
        first = plant.emergencies[0][0]
        cut = next(w for w in plant.writes if w.at >= first)
        self.assertLessEqual(cut.value, 60)
        self.assertGreaterEqual(cut.value, 50)

    def test_a_lower_household_limit_is_neither_trimmed_nor_raised(self):
        plant = self.house(
            base_v=lambda t: 240.0,
            volts_per_kw=0.3,
            charge_kw=lambda t: 9.0,
            household=[(100.0, IMPORT, 30)],
        )
        self.run_for(plant, 600)
        self.assertEqual([w for w in plant.writes if w.at > 101], [])
        self.assertEqual(plant.registers[IMPORT], 30)

    def test_an_export_emergency_does_not_strand_the_import_limit(self):
        # Charging trims the import limit. A moment after it ends the sun comes
        # out, with the supply over its maximum for the next half minute.
        plant = self.house(
            base_v=lambda t: 258.3 if 60 < t < 100 else 245.0,
            volts_per_kw=0.02,
            lag_s=0.2,
            charge_kw=lambda t: 5.0 if t < 60 else 0.0,
            pv_kw=lambda t: 6.0 if 62 < t < 95 else 0.0,
        )
        self.run_for(plant, 900)
        self.assertIn(EXPORT, {register for _, register in plant.emergencies})
        imports = [w for w in plant.writes if w.register == IMPORT]
        self.assertLess(imports[0].value, 140)
        self.assertEqual(imports[-1].value, 140)
        self.assertLess(imports[-1].at, 800, "it only came back on the way out")

    def test_an_emergency_is_cut_even_when_the_limit_cannot_be_read(self):
        plant = self.low_supply(until=600, refuse=lambda t: False)
        plant.refuses_holding_reads = lambda t: 1 < t < 30
        self.run_for(plant, 40)
        cuts = [w for w in plant.writes if w.value < w.before]
        self.assertTrue(cuts, "the cut waited for a read")
        self.assertLess(cuts[0].at, 25)


if __name__ == "__main__":
    if len(sys.argv) == 3 and all(argument.isdigit() for argument in sys.argv[1:]):
        SimulatedPlantTests.SEEDS = range(int(sys.argv[1]), int(sys.argv[2]))
        del sys.argv[1:]
    unittest.main()
