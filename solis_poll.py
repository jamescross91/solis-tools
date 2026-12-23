#!/usr/bin/env python3
"""Live terminal monitor for a Solis hybrid inverter over Modbus TCP."""

from __future__ import annotations

import argparse
import contextlib
import csv
import hashlib
import ipaddress
import json
import logging
import math
import os
import queue
import re
import select
import shutil
import signal
import sqlite3
import sys
import threading
import time
import uuid
from collections import deque
from collections.abc import Callable, Iterator, Mapping, Sequence
from dataclasses import dataclass, replace
from datetime import datetime, timezone
from pathlib import Path
from typing import IO, Any, NoReturn, TypeVar

from hypervolt_client import (
    HYPERVOLT_MAX_CURRENT_A,
    HYPERVOLT_MIN_CURRENT_A,
    HypervoltClient,
    HypervoltCredentials,
    HypervoltError,
    HypervoltWebSocket,
)
from octopus_client import (
    HUB_PLAN_INTERVAL_S,
    ChargeWindow,
    HubPlanFile,
    OctopusClient,
    OctopusCredentials,
    OctopusError,
    OctopusSchedule,
    OctopusScheduleMonitor,
)
from voltage_control import (
    CHARGE_ORDER_FIELDS,
    EV_PRIORITIES,
    ChargeSharing,
    ControlAction,
    ControlDecision,
    ControllerJournal,
    DynamicVoltageConfiguration,
    DynamicVoltageController,
    ExportControlValidation,
    GridTelemetrySample,
    JournalError,
    SharingSample,
    VoltageControlState,
    allocate_import_step,
    charge_order_values,
    configuration_dict,
    export_validation_path,
)

_T = TypeVar("_T")

MIN_PYTHON = (3, 10)
VERSION = "0.11.0"
# Bumped whenever a stream field is renamed, removed or changes meaning; the
# menu-bar app refuses a version it does not know. Two sends configuration
# once per run and recent_events only when they change.
STREAM_SCHEMA_VERSION = 2
HISTORY_SECONDS = 6 * 60 * 60
HISTORY_READ_CHUNK = 1 << 20
HISTORY_READ_LIMIT = 16 << 20
# After an unclean shutdown the import ceiling is held at the old baseline
# until telemetry has been fresh for this long; it used to be held for the
# whole run, so the ceiling could never rise above the baseline again.
CONSERVATIVE_HOLD_S = 120.0
STARTUP_ATTEMPTS = 5
# PV energy today costs a round trip of its own and moves in 0.1 kWh steps, one
# a minute at 6 kW, so asking with every slow poll delayed the voltage reading
# for a number that had rarely changed.
PV_TODAY_INTERVAL_S = 60.0
SPARK_LEVELS = "▁▂▃▄▅▆▇█"
# Inclusive raw zero-based address ranges, ordered and non-overlapping.
RegisterSpans = tuple[tuple[int, int], ...]

# ESINV fault registers 33116-33120. Bit numbers run from the least-significant
# bit of the first register through to the most-significant bit of the fifth.
# Cross-checked against the Solis hybrid protocol and the MIT-licensed map at
# https://github.com/szlaskidaniel/solar-inverter-modbus-registers
INVERTER_FAULTS = {
    0: ("1015", "NO-Grid", "fault"),
    1: ("1010", "OV-G-V", "fault"),
    2: ("1011", "UN-G-V", "fault"),
    3: ("1012", "OV-G-F", "fault"),
    4: ("1013", "UN-G-F", "fault"),
    5: ("1016", "G-PHASE", "fault"),
    6: ("1017", "G-F-FLU", "fault"),
    7: ("1014", "Reve-Grid", "fault"),
    8: ("1019", "IGFOL-F", "fault"),
    9: ("2011", "MET_Comm_FAIL", "warning"),
    10: ("2010", "Fail Safe", "warning"),
    16: ("1056", "OV-VBackup", "fault"),
    17: ("1057", "Over-Load", "fault"),
    32: ("1055", "NO-Battery", "warning"),
    33: ("1053", "OV-Vbatt", "fault"),
    34: ("1054", "UN-Vbatt", "fault"),
    48: ("1020", "OV-DC", "fault"),
    49: ("1021", "OV-BUS", "fault"),
    50: ("1022", "UNB-BUS", "fault"),
    51: ("1023", "UN-BUS", "fault"),
    52: ("1024", "UNB2-BUS", "fault"),
    53: ("1025", "OV-DCA-I", "fault"),
    54: ("1026", "OV-DCB-I", "fault"),
    55: ("1027", "DC-INTF.", "warning"),
    56: ("1018", "OV-G-I", "fault"),
    57: ("1048", "IGBT-OV-I", "fault"),
    58: ("1046", "GRID-INTF02", "warning"),
    59: ("1040", "AFCI-Check", "warning"),
    60: ("1041", "ARC-FAULT", "fault"),
    61: ("1047", "IG-AD", "warning"),
    62: ("1058", "DspSelfChk", "fault"),
    64: ("1030", "GRID-INTF.", "warning"),
    65: ("1037", "DCInj-FAULT", "warning"),
    66: ("1032", "OV-TEM", "fault"),
    67: ("1035", "Relay-FAULT", "fault"),
    68: ("103A", "UN-TEM", "warning"),
    69: ("1033", "PV ISO-PRO", "fault"),
    70: ("1038", "12Power-FAULT", "fault"),
    71: ("1034", "ILeak-FAULT", "fault"),
    72: ("1039", "ILeak-Check", "warning"),
    73: ("1031", "INI-FAULT", "fault"),
    74: ("1036", "DSP-B-FAULT", "fault"),
    75: ("1051", "OV-Vbatt-H", "fault"),
    76: ("1052", "OV-ILLC", "fault"),
    77: ("1050", "OV-IgTr", "fault"),
    78: ("2012", "CAN_Comm_FAIL", "warning"),
    79: ("2014", "DSP_Comm_FAIL", "warning"),
}

STATUS_LABELS = {
    0x0000: "Waiting",
    0x0001: "OpenRun",
    0x0002: "SoftRun",
    0x0003: "Generating",
    0x0004: "Standby",
    0x0005: "StandbySync",
    0x0006: "GridToLoad",
    0x000F: "Normal",
    0x1004: "Off-grid",
    0x1010: "OV-G-V",
    0x1011: "UN-G-V",
    0x1012: "OV-G-F",
    0x1013: "UN-G-F",
    0x1014: "G-IMP",
    0x1015: "NO-Grid",
    0x1016: "G-PHASE",
    0x1017: "G-F-FLU",
    0x1018: "OV-G-I",
    0x1019: "IGFOL-F",
    0x1020: "OV-DC",
    0x1021: "OV-BUS",
    0x1031: "INI-FAULT",
    0x1032: "OV-TEM",
    0x1033: "PV ISO-PRO",
    0x1041: "ARC-FAULT",
}


def warn(message: str) -> None:
    """Report a degraded optional source; the run carries on without it."""
    print(f"warning: {message}", file=sys.stderr, flush=True)


def fail(message: str, code: int = 2) -> NoReturn:
    """Print a concise, actionable error without starting the dashboard."""
    print(f"error: {message}", file=sys.stderr)
    raise SystemExit(code)


def load_modbus_client():
    """Load the native Modbus dependency and provide an actionable failure."""
    if sys.version_info < MIN_PYTHON:
        required = ".".join(map(str, MIN_PYTHON))
        fail(f"Python {required} or newer is required (found {sys.version.split()[0]}).")
    try:
        from pymodbus.client import ModbusTcpClient
        from pymodbus.exceptions import ModbusException
    except ImportError:
        fail(
            "required Python package 'pymodbus' is not installed. "
            "Create/activate a virtual environment, then run: "
            "python3 -m pip install -r requirements.txt"
        )
    logging.getLogger("pymodbus").setLevel(logging.CRITICAL)
    return ModbusTcpClient, ModbusException


@dataclass(frozen=True)
class Alarm:
    code: str
    message: str
    severity: str

    def display(self) -> str:
        return f"{self.code} {self.message}"


@dataclass(frozen=True)
class DeviceInfo:
    model_code: int
    dsp_version: int
    hmi_version: int
    protocol_version: int
    type_definition: int | None
    profile_validated: bool
    remote_dispatch_supported: bool | None = None
    remote_dispatch_version: int | None = None

    def display(self) -> str:
        validation = "validated hybrid" if self.profile_validated else "hybrid register map"
        return (
            f"model {self.model_code} · DSP {self.dsp_version} · HMI {self.hmi_version} · "
            f"protocol {self.protocol_version} · {validation}"
        )


@dataclass(frozen=True)
class SlowMetrics:
    inverter_temperature_c: float
    inverter_status_code: int
    inverter_status: str
    inverter_alarms: tuple[Alarm, ...]
    pv_today_kwh: float | None


@dataclass(frozen=True)
class Reading:
    voltage: float
    inverter_temperature_c: float
    inverter_status_code: int
    inverter_status: str
    state_of_charge: int
    house_load_kw: float
    battery_kw: float
    battery_status: str
    grid_kw: float
    grid_status: str
    alarms: tuple[Alarm, ...] = ()
    pv_kw: float | None = None
    pv_today_kwh: float | None = None
    meter_voltage_v: float | None = None
    meter_sample_monotonic: float | None = None
    # Why the meter's voltage was not believed, when the rest of the sample was.
    meter_voltage_fault: str | None = None


@dataclass
class ConnectionHealth:
    last_success_at: float | None = None
    latency_ms: float = 0.0
    successful_polls: int = 0
    total_failures: int = 0
    consecutive_failures: int = 0
    reconnects: int = 0
    rejected_samples: int = 0

    def succeeded(self, completed_at: float, latency_ms: float) -> None:
        self.last_success_at = completed_at
        self.latency_ms = latency_ms
        self.successful_polls += 1
        self.consecutive_failures = 0

    def failed(self, rejected: bool = False) -> None:
        self.total_failures += 1
        self.consecutive_failures += 1
        if rejected:
            self.rejected_samples += 1


class UnsupportedProfileError(ConnectionError):
    """The responding device does not use the supported hybrid register map."""


class ImplausibleReadingError(ConnectionError):
    """A decoded value fell outside its physical range for this sample only.

    A corrupt Modbus frame and a genuinely wrong register map both surface here.
    Only the caller knows which: before the first successful poll it means the
    map is wrong and the monitor must stop; afterwards it is transient noise and
    must be retried, or a single bad frame would end an unattended run.
    """


class RecordingError(OSError):
    """A local recording file could not be opened, read or written."""


class WriteDeferred(Exception):
    """A limit was not written because it was not safe to write it yet.

    Deliberately neither a ConnectionError nor an OSError: the link is fine. It
    used to be raised as a lost connection, so on a data logger that takes 1.4 s
    to answer every refused increase dropped the only Modbus session, and a
    logger that then refuses a new one leaves the voltage unprotected.
    """


class WriteNotTaken(WriteDeferred):
    """The inverter refused a write, or acknowledged it and still shows its old
    value. It may yet take effect, so the value stays among our own."""


class VoltageMoved(WriteDeferred):
    """The voltage read just before a raise no longer allows it."""

    def __init__(self, volts: float, grid_kw: float, sampled_at: float):
        super().__init__(f"increase deferred: the voltage has moved to {volts:g} V")
        self.volts = volts
        self.grid_kw = grid_kw
        self.sampled_at = sampled_at


class ModbusResponseError(ConnectionError):
    """The device answered a read with an exception response or a short frame.

    Distinct from a transport failure because it proves the device is reachable
    and objects to the request itself.
    """


def decode_inverter_status(code: int) -> str:
    if code in STATUS_LABELS:
        return STATUS_LABELS[code]
    if code >= 0x1000:
        return f"Alarm 0x{code:04X}"
    return f"Status 0x{code:04X}"


def decode_inverter_faults(words: list[int]) -> tuple[Alarm, ...]:
    alarms: list[Alarm] = []
    for word_index, word in enumerate(words):
        for bit in range(16):
            if not word & (1 << bit):
                continue
            index = word_index * 16 + bit
            code, message, severity = INVERTER_FAULTS.get(
                index, (f"INV.{word_index + 1}.{bit}", "unknown fault bit", "warning")
            )
            alarms.append(Alarm(code, message, severity))
    return tuple(alarms)


def decode_bms_faults(words: list[int]) -> tuple[Alarm, ...]:
    """Surface active BMS bits without guessing the model-specific meaning."""
    alarms: list[Alarm] = []
    for word_index, word in enumerate(words):
        for bit in range(16):
            if word & (1 << bit):
                register = 33145 + word_index
                alarms.append(
                    Alarm(
                        f"BMS{word_index + 1}.{bit}",
                        f"active (register {register} bit {bit})",
                        "fault",
                    )
                )
    return tuple(alarms)


def checked(value: float, low: float, high: float, name: str) -> float:
    if not low <= value <= high:
        raise ImplausibleReadingError(
            f"{name} decoded as {value:g}, outside the expected {low:g}..{high:g} range"
        )
    return value


def control_identity(host: str, port: int, slave: int) -> str:
    """The endpoint the controller's journal and export validation belong to.
    solis-hub derives it too, to report whether export control is validated."""
    return f"{host.strip().lower()}:{port}/{slave}"


class SolisClient:
    """Persistent native Modbus TCP client and Solis ESINV register decoder."""

    def __init__(self, host: str, port: int, slave: int, timeout: float):
        ModbusTcpClient, self.modbus_exception = load_modbus_client()
        self.client = ModbusTcpClient(host=host, port=port, timeout=timeout)
        self.slave = slave
        self.control_identity = control_identity(host, port, slave)
        self.narrow_spans: set[RegisterSpans] = set()
        self.block_failures: dict[RegisterSpans, int] = {}
        self.meter_register_available: bool | None = None

    def connect(self) -> None:
        if not self.client.connect():
            raise ConnectionError("could not connect to the inverter")

    def close(self) -> None:
        self.client.close()

    def _registers(self, reference: int, count: int) -> list[int]:
        # The original mbpoll script used 1-based references. PyModbus sends
        # zero-based PDU addresses, so subtract one to preserve those reads.
        response = self.client.read_input_registers(
            address=reference - 1,
            count=count,
            device_id=self.slave,
        )
        if response.isError():
            raise ModbusResponseError(f"Modbus error reading register {reference}: {response}")
        registers = response.registers
        if len(registers) != count:
            raise ModbusResponseError(
                f"incomplete response at register {reference} "
                f"(expected {count}, received {len(registers)})"
            )
        return registers

    def _holding_registers(self, address: int, count: int = 1) -> list[int]:
        """Read raw zero-based holding-register PDU addresses."""
        response = self.client.read_holding_registers(
            address=address,
            count=count,
            device_id=self.slave,
        )
        if response.isError():
            raise ModbusResponseError(
                f"Modbus error reading holding register {address}: {response}"
            )
        registers = response.registers
        if len(registers) != count:
            raise ConnectionError(
                f"incomplete response at holding register {address} "
                f"(expected {count}, received {len(registers)})"
            )
        return registers

    def _input_block(self, first: int, last: int) -> dict[int, int]:
        """Read raw zero-based input registers first..last, keyed by raw address."""
        words = self._registers(first + 1, last - first + 1)
        return dict(zip(range(first, last + 1), words, strict=True))

    def _input_registers(self, spans: RegisterSpans) -> dict[int, int]:
        """Read every span, in one request wherever the device allows it.

        Each request is a full round trip through the data logger, and a Wi-Fi
        logger takes tens of milliseconds over each one, so a poll made of
        several small reads spent most of its latency waiting rather than
        transferring. Covering the gap between two spans costs a few bytes.

        A device that refuses the covering block is read span by span, and
        after refusing twice in a row it is read that way for the rest of the
        run; a single refusal may be a gateway hiccup rather than a limit.
        A transport failure is left to propagate. It says nothing about block
        support, and retrying narrowly on a dead link would only lengthen the
        stall before the reconnect path runs.
        """
        wide = len(spans) > 1 and spans not in self.narrow_spans
        if wide:
            try:
                registers = self._input_block(spans[0][0], spans[-1][1])
            except ModbusResponseError:
                failures = self.block_failures.get(spans, 0) + 1
                self.block_failures[spans] = failures
                if failures >= self.BLOCK_FAILURES_BEFORE_NARROW:
                    self.narrow_spans.add(spans)
            else:
                self.block_failures.pop(spans, None)
                return registers
        registers = {}
        for first, last in spans:
            registers.update(self._input_block(first, last))
        return registers

    def _meter_register_available(self) -> bool:
        """Probe raw 33251 once; older firmware answers it with illegal address.

        The probe used to run on every fast poll, so an inverter without the
        register paid a rejected round trip every half second for the whole run.
        """
        if self.meter_register_available is None:
            self.meter_register_available = self._optional_input_register(33252) is not None
        return self.meter_register_available

    def _optional_input_register(self, reference: int) -> int | None:
        response = self.client.read_input_registers(
            address=reference - 1,
            count=1,
            device_id=self.slave,
        )
        if response.isError():
            if getattr(response, "exception_code", None) == 2:
                return None
            raise ConnectionError(f"Modbus error reading register {reference}: {response}")
        if len(response.registers) != 1:
            raise ConnectionError(f"incomplete response at register {reference}")
        return response.registers[0]

    def _write_control_register(self, address: int, value: int) -> None:
        """Write only deliberately approved actuator registers with FC06."""
        if address not in {43488, 43074}:
            raise PermissionError(f"holding register {address} is not in the control whitelist")
        response = self.client.write_register(
            address=address,
            value=value,
            device_id=self.slave,
        )
        if response.isError():
            # An answer, so the link is fine: dropping it on a refusal dialled
            # the logger again on every poll for as long as it kept refusing.
            raise WriteNotTaken(f"the inverter refused to write register {address}: {response}")

    def _grid_registers(self, meter: bool) -> tuple[dict[int, int], float]:
        """The grid block, and when the voltage in it was asked for.

        A device that refuses the block takes a request for each half. The
        voltage is then the later one, because raises and recovery need it
        under 4 s old: asked for first, a logger that takes 2 s to answer never
        gave one, and a reduced limit stayed reduced for the rest of the run.
        """
        spans = self.GRID_METER_SPANS if meter else self.GRID_SPANS
        if meter and spans in self.narrow_spans:
            grid = self._input_registers(self.GRID_SPANS)
            sampled_at = time.monotonic()
            grid.update(self._input_block(33251, 33251))
            return grid, sampled_at
        sampled_at = time.monotonic()
        return self._input_registers(spans), sampled_at

    def read_grid_meter(self) -> tuple[float | None, float, float]:
        """The meter voltage, the grid power in kW (positive when exporting) and
        when they were asked for, in one round trip.

        For the last check before a limit is raised. The voltage is None when
        the register is missing or its value is not a plausible one.
        """
        if not self._meter_register_available():
            return None, 0.0, time.monotonic()
        grid, sampled_at = self._grid_registers(True)
        voltage = grid[33251] / 10
        return (
            voltage if 100 <= voltage <= 300 else None,
            self._signed_32(grid[33263], grid[33264]) / 1000,
            sampled_at,
        )

    def limit_retries(self, retries: int) -> None:
        """Answer sooner on a dead link; for shutdown, which others wait on."""
        transaction: Any = getattr(self.client, "transaction", None)
        if transaction is not None and hasattr(transaction, "retries"):
            transaction.retries = min(transaction.retries, retries)

    def read_peak_shaving_limit_raw(self) -> int:
        return self._holding_registers(43488)[0]

    def set_peak_shaving_limit_raw(self, value: int) -> None:
        self._write_control_register(43488, value)

    def read_export_limit_raw(self) -> int:
        return self._holding_registers(43074)[0]

    def set_export_limit_raw(self, value: int, *, installation_validated: bool) -> None:
        if not installation_validated:
            raise PermissionError(
                "export control is blocked until register 43074 is live-validated"
            )
        self._write_control_register(43074, value)

    @staticmethod
    def _unsigned_32(high: int, low: int) -> int:
        return (high << 16) | low

    @staticmethod
    def _signed_32(high: int, low: int) -> int:
        value = (high << 16) | low
        return value - 0x1_0000_0000 if value >= 0x8000_0000 else value

    @staticmethod
    def _signed_16(value: int) -> int:
        return value - 0x1_0000 if value >= 0x8000 else value

    # Register 35000 packs the inverter family into its high byte: 0x10 is the
    # string-inverter family and 0x20 the hybrid family this monitor decodes.
    # The value's leading decimal digits are a second, incompatible reading of
    # the same 16 bits. Treating either as grounds for rejection hard-failed
    # 2368 values, all of 1000-1099 and 10000-10999 among them, so only the
    # packed form can reject; the decimal form may still confirm a match.
    STRING_INVERTER_FAMILY = 0x10
    HYBRID_INVERTER_FAMILY = 0x20
    HYBRID_DECIMAL_PREFIX = 20

    def identify(
        self, skip_profile_check: bool = False, control_diagnostics: bool = False
    ) -> DeviceInfo:
        """Read model metadata and reject a positively identified string map."""
        metadata = self._registers(33001, 4)  # Raw PDU addresses 33000-33003.
        type_definition: int | None = None
        try:
            type_definition = self._registers(35001, 1)[0]  # Raw address 35000.
        except ConnectionError as exc:
            # Older firmware may not expose the type-definition register. A
            # Modbus illegal-address response is safe to ignore; I/O failures are not.
            if "Modbus error reading register 35001" not in str(exc):
                raise

        profile_validated = False
        if type_definition is not None:
            family = type_definition >> 8
            decimal_prefix = int(str(type_definition)[:2]) if type_definition >= 10 else 0
            if family == self.STRING_INVERTER_FAMILY and not skip_profile_check:
                raise UnsupportedProfileError(
                    f"register 35000 reports the Solis string-inverter family "
                    f"(0x{type_definition:04X}); this monitor supports the hybrid "
                    "ESINV-33000 map. Re-run with --skip-profile-check to continue anyway."
                )
            profile_validated = (
                family == self.HYBRID_INVERTER_FAMILY
                or decimal_prefix == self.HYBRID_DECIMAL_PREFIX
            )

        if not any(metadata) and not profile_validated and not skip_profile_check:
            raise UnsupportedProfileError(
                "the Solis hybrid identity block returned only zeroes; "
                "the ESINV-33000 register map could not be verified. "
                "Re-run with --skip-profile-check to continue anyway."
            )
        model_code, dsp_version, hmi_version, protocol_version = metadata
        remote_dispatch_supported: bool | None = None
        remote_dispatch_version: int | None = None
        if control_diagnostics:
            try:
                remote_dispatch = self._registers(34503, 3)  # Raw 34502-34504.
                remote_dispatch_supported = remote_dispatch[0] == 0xAA55
                remote_dispatch_version = remote_dispatch[1]
            except (ConnectionError, self.modbus_exception):
                # Capability diagnostics do not authorise Remote Dispatch and
                # must not prevent the independently verified actuator running.
                # No reply at all is PyModbus's own exception. A link that is
                # really dead shows itself in the first poll.
                pass
        return DeviceInfo(
            model_code=model_code,
            dsp_version=dsp_version,
            hmi_version=hmi_version,
            protocol_version=protocol_version,
            type_definition=type_definition,
            profile_validated=profile_validated,
            remote_dispatch_supported=remote_dispatch_supported,
            remote_dispatch_version=remote_dispatch_version,
        )

    # Raw zero-based spans the polls need. Each tuple is read by
    # _input_registers as one block from its first to its last address; the
    # widest, 33057-33150, is 94 registers, inside the Modbus limit of 125.
    # Grid power at 33263 cannot join the fast block: 33073-33264 is 192.
    # The fast block already covers SLOW_SPANS, so those need no request of
    # their own while the device accepts it. PV energy today at 33035 is not
    # covered, and the block is deliberately not widened to reach it: 116
    # registers is wider than anything ever sent to a real logger, and one that
    # hangs or drops its connection over it can refuse new ones for minutes,
    # leaving voltage control blind. poll() reads it alone, and rarely.
    FAST_SPANS: RegisterSpans = ((33073, 33073), (33135, 33150))
    FAST_PV_SPANS: RegisterSpans = ((33057, 33058), *FAST_SPANS)
    GRID_SPANS: RegisterSpans = ((33263, 33264),)
    GRID_METER_SPANS: RegisterSpans = ((33251, 33251), *GRID_SPANS)
    SLOW_SPANS: RegisterSpans = ((33093, 33095), (33116, 33120))
    SLOW_PV_SPANS: RegisterSpans = ((33035, 33035), *SLOW_SPANS)
    BLOCK_FAILURES_BEFORE_NARROW = 2

    def poll(
        self,
        slow: SlowMetrics | None,
        pv_enabled: bool,
        meter_voltage_enabled: bool = False,
        *,
        slow_due: bool = True,
        pv_today_due: bool = True,
    ) -> tuple[Reading, SlowMetrics]:
        """Take one sample, refreshing the slow metrics when they are due.

        They come out of the fast block at no extra round trip. A device that
        refuses that block gets the separate slow request instead, and only
        when due: adding the slow spans to every narrow poll would delay the
        voltage reading on exactly the loggers that are slowest already.
        """
        spans = self.FAST_PV_SPANS if pv_enabled else self.FAST_SPANS
        if slow is None:
            slow_due = pv_today_due = True
        if slow_due and spans in self.narrow_spans:
            # Before the power registers, so the voltage is the fresher one.
            slow = self.poll_slow(pv_enabled)
            slow_due = False
        pv_today = slow.pv_today_kwh if slow is not None else None
        if slow_due and pv_enabled and pv_today_due:
            try:
                block = self._input_block(33035, 33035)
            except ModbusResponseError:
                # A single span has no narrower form to fall back to, but a busy
                # gateway's one refusal must not cost the session either: some
                # loggers then refuse to reconnect for minutes.
                block = self._input_block(33035, 33035)
            pv_today = self._decode_pv_today(block)
        registers = self._input_registers(spans)
        if slow is None or slow_due:
            if all(first in registers for first, _last in self.SLOW_SPANS):
                slow = self._decode_slow(registers, pv_today)
            else:  # The block was refused just now, so only its spans were read.
                slow = self.poll_slow(pv_enabled)
        return self._complete_poll(registers, slow, pv_enabled, meter_voltage_enabled), slow

    def poll_slow(self, pv_enabled: bool) -> SlowMetrics:
        registers = self._input_registers(self.SLOW_PV_SPANS if pv_enabled else self.SLOW_SPANS)
        return self._decode_slow(
            registers, self._decode_pv_today(registers) if pv_enabled else None
        )

    @staticmethod
    def _decode_pv_today(registers: dict[int, int]) -> float:
        return checked(registers[33035] / 10, 0, 1000, "PV energy today")

    def _decode_slow(self, registers: dict[int, int], pv_today: float | None) -> SlowMetrics:
        temperature = self._signed_16(registers[33093]) / 10
        checked(temperature, -50, 150, "inverter temperature")
        status_code = registers[33095]
        fault_words = [registers[address] for address in range(33116, 33121)]
        return SlowMetrics(
            inverter_temperature_c=temperature,
            inverter_status_code=status_code,
            inverter_status=decode_inverter_status(status_code),
            inverter_alarms=decode_inverter_faults(fault_words),
            pv_today_kwh=pv_today,
        )

    def poll_fast(
        self, slow: SlowMetrics, pv_enabled: bool, meter_voltage_enabled: bool = False
    ) -> Reading:
        registers = self._input_registers(self.FAST_PV_SPANS if pv_enabled else self.FAST_SPANS)
        return self._complete_poll(registers, slow, pv_enabled, meter_voltage_enabled)

    def _complete_poll(
        self,
        registers: dict[int, int],
        slow: SlowMetrics,
        pv_enabled: bool,
        meter_voltage_enabled: bool,
    ) -> Reading:
        """Read the grid block and decode it with the fast registers."""
        meter_enabled = meter_voltage_enabled and self._meter_register_available()
        grid, meter_sample_monotonic = self._grid_registers(meter_enabled)

        voltage = registers[33073] / 10
        meter_voltage = grid[33251] / 10 if meter_enabled else None
        meter_voltage_fault = None
        state_of_charge = registers[33139]
        house_load_kw = registers[33147] / 1000
        battery_kw = self._unsigned_32(registers[33149], registers[33150]) / 1000
        grid_kw = self._signed_32(grid[33263], grid[33264]) / 1000
        checked(voltage, 0, 300, "grid voltage")
        if meter_voltage is not None:
            # Alone among these, a value out of range may be true and last: in a
            # power cut, or with the meter's link down. Refusing the sample for
            # it hid the battery and every alarm for as long as that lasted.
            try:
                checked(meter_voltage, 100, 300, "meter/PCC voltage")
            except ImplausibleReadingError as exc:
                meter_voltage, meter_voltage_fault = None, str(exc)
        checked(state_of_charge, 0, 100, "battery state of charge")
        checked(house_load_kw, 0, 70, "house load")
        checked(battery_kw, 0, 250, "battery power")
        checked(grid_kw, -500, 500, "grid power")

        battery_status = (
            "Idle" if battery_kw < 0.05 else "Discharging" if registers[33135] == 1 else "Charging"
        )
        grid_status = "Exporting" if grid_kw > 0.05 else "Importing" if grid_kw < -0.05 else "Idle"
        pv_kw = None
        if pv_enabled:
            pv_kw = self._unsigned_32(registers[33057], registers[33058]) / 1000
            checked(pv_kw, 0, 250, "PV power")

        return Reading(
            voltage=voltage,
            inverter_temperature_c=slow.inverter_temperature_c,
            inverter_status_code=slow.inverter_status_code,
            inverter_status=slow.inverter_status,
            state_of_charge=state_of_charge,
            house_load_kw=house_load_kw,
            battery_kw=battery_kw,
            battery_status=battery_status,
            grid_kw=grid_kw,
            grid_status=grid_status,
            alarms=slow.inverter_alarms + decode_bms_faults([registers[33145], registers[33146]]),
            pv_kw=pv_kw,
            pv_today_kwh=slow.pv_today_kwh,
            meter_voltage_v=meter_voltage,
            meter_sample_monotonic=meter_sample_monotonic,
            meter_voltage_fault=meter_voltage_fault,
        )


class _LimitActuator:
    """Shared mechanics for typed, whitelisted actuator implementations.

    Four things say who owns the limit. `baseline_raw` is the household's own,
    the one to hand back. `last_commanded_raw` is what the register held when
    this program last wrote or read it. `sent_raws` are values this program has
    sent that the register has not been seen to settle on: one of them turning
    up later is our own write arriving, not the household. `out_of_range_raw` is
    a limit the household has set outside the configured range, which is left
    alone.
    """

    address: int
    resolution_w = 100
    accepted_bound_s = 300.0
    # How often an emergency asks again past a bound the inverter stopped at.
    emergency_bound_s = 15.0
    # How long a write that got an answer but did not show may still take effect.
    sent_memory_s = 60.0

    def __init__(self, minimum_w: int, maximum_w: int, minimum_write_interval_s: float):
        self.minimum_w = minimum_w
        self.configured_maximum_w = maximum_w
        # Lowered for a while after an unclean restart; see CONSERVATIVE_HOLD_S.
        self.maximum_w = maximum_w
        self.minimum_write_interval_s = minimum_write_interval_s
        self.last_requested_raw: int | None = None
        self.last_write_monotonic: float | None = None
        self.last_write_at: str | None = None
        self.last_error: str | None = None
        self.write_times: deque[float] = deque()
        self.total_write_count = 0
        self.before_write: Callable[[int], None] | None = None
        self.after_write: Callable[[int], None] | None = None
        self.forget()

    def forget(self) -> None:
        """Start again from a register nothing is known about."""
        self.maximum_w = self.configured_maximum_w
        self.baseline_raw: int | None = None
        self.last_commanded_raw: int | None = None
        self.sent_raws: dict[int, float] = {}  # When each was sent, oldest first.
        self.out_of_range_raw: int | None = None
        # The limit the household last set while this program was running.
        self.household_raw: int | None = None
        # What the inverter settled for when it would not take a value in full,
        # believed for a while so that it is not asked again on every cycle.
        self.accepted_minimum_raw = 0
        self.accepted_maximum_raw = 0xFFFF
        self.accepted_until = -math.inf
        self.pending_external_change: tuple[int, int] | None = None
        self.last_checked_at: float | None = None

    @property
    def ceiling_w(self) -> int:
        """The most this program may set: never above the household's own limit."""
        if self.household_raw is None:
            return self.maximum_w
        return min(self.maximum_w, self.household_raw * self.resolution_w)

    @property
    def outstanding(self) -> bool:
        """Whether this program has, or may have, a changed limit to hand back."""
        if self.out_of_range_raw is not None:
            return False
        return bool(self.sent_raws) or self.last_commanded_raw != self.baseline_raw

    @property
    def uncertain_raw(self) -> int | None:
        """The last value sent, until the register has been seen to hold it."""
        return next(reversed(self.sent_raws), None)

    def raises(self, raw: int) -> bool:
        """Whether writing this could raise the limit, whichever write arrived."""
        return raw > min((self.last_commanded_raw or 0, *self.sent_raws))

    def _seen(self, current: int, now: float) -> None:
        """Note what the register holds when it is one of our own values."""
        if current != self.last_commanded_raw:
            # It moved, so what looked like a bound of the inverter's was not.
            self.accepted_minimum_raw, self.accepted_maximum_raw = 0, 0xFFFF
        # Before anything is forgotten or recorded: a stop signal can arrive in
        # between, and shutdown must still find the limit outstanding.
        self.last_commanded_raw = current
        if not self.sent_raws:
            return
        if current == self.uncertain_raw:
            self.sent_raws = {}
        else:
            self.sent_raws = {
                raw: at for raw, at in self.sent_raws.items() if now - at < self.sent_memory_s
            }
        if self.after_write:
            self.after_write(current)

    def _verified_write(self, raw: int, now: float) -> None:
        if self.before_write:
            self.before_write(raw)
        self.sent_raws.pop(raw, None)
        self.sent_raws[raw] = now
        self.last_write_monotonic = now
        self.write_times.append(now)
        self.total_write_count += 1
        self._write(raw)
        current = self._read()
        previous = self.last_commanded_raw or 0
        if current == raw:
            self._seen(current, now)
            self.last_write_at = datetime.now().astimezone().isoformat(timespec="seconds")
            self.last_error = None
            self._trim_write_times(now)
            return
        if current not in self.sent_raws and not min(previous, raw) <= current <= max(
            previous, raw
        ):
            raise ConnectionError(f"write verification failed: requested {raw}")
        if current == previous or current in self.sent_raws:
            # Refused, or not visible yet: a data logger may answer a read from
            # what it last saw. Forgetting the value sent here made our own cut,
            # when it did show, look like a lower limit set by the household.
            if raw > previous and current == previous:
                self.accepted_until = now + self.accepted_bound_s
                self.accepted_maximum_raw = current
            raise WriteNotTaken(
                f"the inverter still shows {current * self.resolution_w} W when asked for "
                f"{raw * self.resolution_w} W"
            )
        # The inverter stopped short, at a bound of its own. Treating that as a
        # failed write dropped the connection on every attempt, and then took
        # the inverter's bound for a change by the household.
        self.sent_raws[current] = now
        self._seen(current, now)
        self.accepted_until = now + self.accepted_bound_s
        if raw > previous:
            self.accepted_maximum_raw = current
        else:
            self.accepted_minimum_raw = current
        self.last_write_at = datetime.now().astimezone().isoformat(timespec="seconds")
        self.last_error = None
        self._trim_write_times(now)

    def _read(self) -> int:
        raise NotImplementedError

    def _write(self, value: int) -> None:
        raise NotImplementedError

    def capture(self) -> int:
        """Take the register's present value as the household's own limit."""
        current = self._read()
        self.baseline_raw = current
        self.last_commanded_raw = current
        return current

    def synchronise_external(self, now: float) -> tuple[int, int] | None:
        """Read the register, settle an uncertain write, and adopt a limit the
        household has set. A value that is neither the old one nor one we sent
        is the household's too: it used to suspend control for good."""
        current = self._read()
        self.last_checked_at = now
        previous = self.last_commanded_raw
        if previous is None or current == self.out_of_range_raw:
            return None
        if current == previous or current in self.sent_raws:
            self.out_of_range_raw = None
            self._seen(current, now)
            return None
        if not self.minimum_w <= current * self.resolution_w <= self.configured_maximum_w:
            self.out_of_range_raw = current
            return None
        self.out_of_range_raw = None
        self.baseline_raw = current
        self.last_commanded_raw = current
        self.last_requested_raw = current
        self.household_raw = current
        # A conservative maximum came from the baseline this one replaces.
        self.maximum_w = self.configured_maximum_w
        self.accepted_minimum_raw, self.accepted_maximum_raw = 0, 0xFFFF
        # Give a manual change the same dwell as a controller write so the next
        # optimisation step cannot immediately undo it.
        self.last_write_monotonic = now
        self.pending_external_change = (previous, current)
        return self.pending_external_change

    def consume_external_change(self) -> tuple[int, int] | None:
        change = self.pending_external_change
        self.pending_external_change = None
        return change

    @property
    def commanded_w(self) -> int:
        return (self.last_commanded_raw or 0) * self.resolution_w

    @property
    def out_of_range_message(self) -> str:
        return (
            f"{(self.out_of_range_raw or 0) * self.resolution_w} W is outside the configured "
            f"{self.minimum_w}-{self.configured_maximum_w} W"
        )

    def command(self, watts: int, now: float, *, emergency: bool = False) -> tuple[bool, str]:
        """Move the limit. An emergency skips the ownership read, which the
        caller has already made, so nothing delays the cut."""
        lower = math.ceil(self.minimum_w / self.resolution_w)
        upper = self.ceiling_w // self.resolution_w
        if lower > upper:
            raise ValueError("no representable register value within actuator bounds")
        raw = min(upper, max(lower, round(watts / self.resolution_w)))
        if now >= self.accepted_until or (
            emergency and now - (self.last_write_monotonic or 0) >= self.emergency_bound_s
        ):
            self.accepted_minimum_raw, self.accepted_maximum_raw = 0, 0xFFFF
        raw = min(self.accepted_maximum_raw, max(self.accepted_minimum_raw, raw))
        if emergency:
            # Counted from the limit last seen, so a deeper cut that has not
            # shown yet must not be taken back by a shallower one.
            raw = min((raw, *self.sent_raws))
        self.last_requested_raw = raw
        checked = emergency
        if self.uncertain_raw is not None and not emergency:
            checked = True
            if self.synchronise_external(now) is not None:
                return False, "manual limit change adopted"
        if raw == self.last_commanded_raw and not self.sent_raws:
            return False, "unchanged command suppressed"
        if (
            not emergency
            and self.last_write_monotonic is not None
            and now - self.last_write_monotonic < self.minimum_write_interval_s
        ):
            return False, "write-rate guard active"
        if not checked and self.synchronise_external(now) is not None:
            return False, "manual limit change adopted"
        if self.out_of_range_raw is not None:
            return False, f"left alone: the live limit of {self.out_of_range_message}"
        try:
            self._verified_write(raw, now)
        except Exception as exc:
            self.last_error = str(exc)
            raise
        return True, "write acknowledged"

    def restore(self, now: float) -> tuple[bool, str]:
        """Hand the baseline back, whatever the configured maximum: it is the
        household's own limit, and refusing it left the reduced one for good."""
        if self.baseline_raw is None or self.last_commanded_raw is None:
            return False, "no captured baseline"
        if self.synchronise_external(now) is not None or self.out_of_range_raw is not None:
            return False, "external modification detected; baseline not restored"
        if not self.outstanding:
            return False, "baseline already present"
        try:
            self._verified_write(self.baseline_raw, now)
        except Exception as exc:
            self.last_error = str(exc)
            raise
        return True, "captured baseline restored"

    def _trim_write_times(self, now: float) -> None:
        while self.write_times and self.write_times[0] < now - 3600:
            self.write_times.popleft()

    def diagnostics(self, now: float) -> dict[str, Any]:
        self._trim_write_times(now)
        return {
            "pdu_address": self.address,
            "resolution_w": self.resolution_w,
            "baseline_raw": self.baseline_raw,
            "last_commanded_raw": self.last_commanded_raw,
            "last_requested_raw": self.last_requested_raw,
            "last_write_at": self.last_write_at,
            "writes_last_hour": len(self.write_times),
            "total_write_count": self.total_write_count,
            "last_error": self.last_error,
        }


class ImportLimitActuator(_LimitActuator):
    address = 43488

    def __init__(
        self,
        client: SolisClient,
        minimum_w: int,
        maximum_w: int,
        minimum_write_interval_s: float,
    ):
        super().__init__(minimum_w, maximum_w, minimum_write_interval_s)
        self.client = client

    def _read(self) -> int:
        return self.client.read_peak_shaving_limit_raw()

    def _write(self, value: int) -> None:
        self.client.set_peak_shaving_limit_raw(value)


class ExportLimitActuator(_LimitActuator):
    address = 43074

    def __init__(
        self,
        client: SolisClient,
        maximum_w: int,
        minimum_write_interval_s: float,
        installation_validated: bool,
    ):
        super().__init__(0, maximum_w, minimum_write_interval_s)
        self.client = client
        self.installation_validated = installation_validated

    def _read(self) -> int:
        return self.client.read_export_limit_raw()

    def _write(self, value: int) -> None:
        self.client.set_export_limit_raw(value, installation_validated=self.installation_validated)


class HypervoltCurrentActuator:
    """Typed, rate-limited control of a Hypervolt charger's maximum current.

    Deliberately not a subclass of `_LimitActuator`: that class's unit is a
    Solis register value at a fixed watt-per-tick resolution, while
    Hypervolt's own control surface is a current in milliamps with a
    hardware-enforced 6-32 A range, so the two do not share a representation.
    The safety shape is the same: a write-rate guard, and reasoning only from
    a CONFIRMED value, never an optimistically-assumed one — see
    HypervoltState's own docstring for why a Hypervolt write cannot be
    verified the synchronous way the Solis actuators are.

    Unlike the Solis import/export actuators, this deliberately has no
    baseline capture or shutdown restore: there is no universally-correct
    current to return an EV charger to (unlike Solis, where the pre-session
    register value is known and safe to restore), and an un-restored current
    limit has no ongoing safety or cost exposure the way a mis-set grid
    import register would. See docs/hypervolt-integration.md.
    """

    def __init__(
        self,
        client: HypervoltClient,
        minimum_a: float,
        maximum_a: float,
        minimum_write_interval_s: float,
    ):
        self.client = client
        self.minimum_ma = round(max(HYPERVOLT_MIN_CURRENT_A, minimum_a) * 1000)
        self.maximum_ma = round(min(HYPERVOLT_MAX_CURRENT_A, maximum_a) * 1000)
        self.minimum_write_interval_s = minimum_write_interval_s
        self.last_write_monotonic: float | None = None
        self.last_error: str | None = None
        self.total_write_count = 0

    @property
    def commanded_ma(self) -> int | None:
        return self.client.state.max_current_ma

    def commanded_w(self, voltage_v: float) -> int:
        return round((self.commanded_ma or 0) / 1000 * voltage_v)

    def command_ma(
        self, milliamps: int, now: float, *, emergency: bool = False
    ) -> tuple[bool, str]:
        clamped = min(self.maximum_ma, max(self.minimum_ma, round(milliamps)))
        if self.commanded_ma == clamped:
            return False, "unchanged command suppressed"
        if (
            not emergency
            and self.last_write_monotonic is not None
            and now - self.last_write_monotonic < self.minimum_write_interval_s
        ):
            return False, "write-rate guard active"
        try:
            self.client.set_max_current_ma(clamped)
        except HypervoltError as exc:
            self.last_error = str(exc)
            raise
        self.last_write_monotonic = now
        self.total_write_count += 1
        self.last_error = None
        return True, "write submitted"

    def note_connection_error(self, message: str | None) -> None:
        """Record a poll/reconnect failure alongside write failures in
        diagnostics(), even though no write was attempted."""
        self.last_error = message

    def diagnostics(self, now: float, voltage_v: float | None) -> dict[str, Any]:
        # The commanded current is only a cap; what the car actually draws is
        # the charger's measured session current. Both are streamed so the
        # dashboard can show the charging rate rather than the limit.
        state = self.client.state
        measured_a = state.true_milli_amps / 1000 if state.true_milli_amps is not None else None
        return {
            "connected": state.connected,
            "commanded_current_a": (self.commanded_ma or 0) / 1000,
            "minimum_current_a": self.minimum_ma / 1000,
            "maximum_current_a": self.maximum_ma / 1000,
            "total_write_count": self.total_write_count,
            "last_error": self.last_error,
            # Always null since Hypervolt retired the session socket; kept so
            # existing consumers still find the field.
            "session_error": state.session_error,
            "measured_current_a": measured_a,
            "charging_power_kw": (
                round(measured_a * voltage_v / 1000, 3)
                if measured_a is not None and voltage_v is not None
                else None
            ),
            "session_energy_kwh": (
                state.watt_hours / 1000 if state.watt_hours is not None else None
            ),
            "telemetry_age_s": (
                round(max(0.0, now - state.updated_monotonic), 1)
                if state.updated_monotonic is not None
                else None
            ),
            "last_frame_age_s": (
                round(max(0.0, now - state.last_frame_monotonic), 1)
                if state.last_frame_monotonic is not None
                else None
            ),
        }


class HypervoltLink:
    """Keeps the charger's cloud connection up without waiting for the cloud.

    Signing in takes several round trips, and a cloud that accepts connections
    but does not answer held the control loop for ten seconds or more at each
    attempt. So an attempt runs on a thread of its own, one at a time, and hands
    over either a finished connection or the reason there is none. Everything
    else, commands included, stays on the loop, where nothing waits. Until a
    connection is handed over the charger's state reads as not connected, and so
    as not charging.
    """

    def __init__(self, client: HypervoltClient, actuator: HypervoltCurrentActuator):
        self.client = client
        self.actuator = actuator
        self.connecting = False
        self.failures = 0
        self.not_before = -math.inf
        self.last_reason: str | None = None
        self.outcome: queue.SimpleQueue[HypervoltWebSocket | HypervoltError] = queue.SimpleQueue()
        self.lock = threading.Lock()
        self.closed = False

    def poll(self, now: float) -> None:
        """Do whatever is due. Call it once per cycle; it returns at once."""
        if self.connecting:
            try:
                outcome = self.outcome.get_nowait()
            except queue.Empty:
                return
            self.connecting = False
            if isinstance(outcome, HypervoltError):
                if self.last_reason is None and self.failures == 0:
                    warn(f"cannot connect to the Hypervolt charger yet, retrying: {outcome}")
                self._failed(f"reconnect failed: {outcome}", now)
                return
            self.client.use_connection(outcome)
        if self.client.state.connected:
            try:
                self.client.poll()
            except HypervoltError as exc:
                self.last_reason = str(exc)
                self.actuator.note_connection_error(self.last_reason)
                if not self.client.heard:
                    # Closed again before it said anything. Signing in at once
                    # would do the same on every cycle.
                    self._failed(None, now)
                    return
            else:
                if self.client.heard:
                    self.failures = 0
                    self.last_reason = None
                self.actuator.note_connection_error(None)
                return
        if now >= self.not_before:
            self.connecting = True
            try:
                self._run(self._attempt)
            except RuntimeError as exc:  # The system has no thread to give.
                self.connecting = False
                self._failed(f"reconnect failed: {exc}", now)

    def _failed(self, reason: str | None, now: float) -> None:
        self.not_before = now + _next_backoff_delay_s(self.failures)
        self.failures += 1
        if reason is not None:
            if self.last_reason is not None:
                reason = f"{self.last_reason}; {reason}"
            self.actuator.note_connection_error(reason)

    @staticmethod
    def _run(attempt: Callable[[], None]) -> None:
        threading.Thread(target=attempt, name="hypervolt-connect", daemon=True).start()

    def _attempt(self) -> None:
        outcome: HypervoltWebSocket | HypervoltError
        try:
            outcome = self.client.open_connection()
        except HypervoltError as exc:
            outcome = exc
        except Exception as exc:
            # Nothing else would ever clear `connecting`.
            outcome = HypervoltError(f"unexpected {type(exc).__name__}: {exc}")
        with self.lock:
            if not self.closed:
                self.outcome.put(outcome)
                return
        if not isinstance(outcome, HypervoltError):
            outcome.close()

    def close(self) -> None:
        """Close the connection. An attempt still running closes its own."""
        with self.lock:
            self.closed = True
        self.client.close()
        with contextlib.suppress(queue.Empty):
            outcome = self.outcome.get_nowait()
            if not isinstance(outcome, HypervoltError):
                outcome.close()


def control_event(
    timestamp: datetime,
    decision: ControlDecision,
    grid_kw: float | None,
    limit_w: int | None,
    previous_limit_w: int | None = None,
    message: str | None = None,
) -> dict[str, Any]:
    """One entry of the control log, as streamed and as kept in the history."""
    return {
        "timestamp": timestamp.isoformat(timespec="seconds"),
        "state": decision.state.value,
        "action": decision.action.value,
        "mode": decision.mode,
        "message": message or decision.reason,
        "voltage_v": decision.raw_voltage_v,
        "grid_kw": grid_kw,
        "limit_w": limit_w,
        "previous_limit_w": previous_limit_w,
        "limit_delta_w": (
            limit_w - previous_limit_w
            if limit_w is not None and previous_limit_w is not None
            else None
        ),
    }


@dataclass
class _PendingVoltageMinute:
    minute: int
    voltage_min: float
    voltage_max: float
    voltage_sum: float
    grid_kw_min: float
    grid_kw_max: float
    grid_kw_sum: float
    limit_w_min: int | None
    limit_w_max: int | None
    limit_w_sum: int
    sample_count: int
    seconds_import: float
    seconds_export: float
    seconds_increasing: float
    seconds_holding: float
    seconds_reducing: float
    emergency_count: int


class VoltageHistoryStore:
    """Minute aggregates and sparse events with bounded retention."""

    def __init__(self, path: Path, retention_days: int = 30):
        self.path = path
        self.retention_days = retention_days
        path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
        # SQLite gives the files it keeps beside this one the same permissions.
        if not path.exists():
            path.touch(mode=0o600)
        os.chmod(path, 0o600)
        # The control loop waits for this. SQLite's own 5 s is most of the way to
        # a sample being too old to act on.
        self.connection = sqlite3.connect(path, timeout=1.0)
        self._write_ahead()
        self.connection.execute(
            """
            CREATE TABLE IF NOT EXISTS voltage_minutes (
                minute INTEGER PRIMARY KEY,
                voltage_min REAL NOT NULL,
                voltage_max REAL NOT NULL,
                voltage_sum REAL NOT NULL,
                grid_kw_min REAL NOT NULL,
                grid_kw_max REAL NOT NULL,
                grid_kw_sum REAL NOT NULL,
                limit_w_min INTEGER,
                limit_w_max INTEGER,
                limit_w_sum INTEGER NOT NULL,
                sample_count INTEGER NOT NULL,
                seconds_import REAL NOT NULL,
                seconds_export REAL NOT NULL,
                seconds_increasing REAL NOT NULL,
                seconds_holding REAL NOT NULL,
                seconds_reducing REAL NOT NULL,
                emergency_count INTEGER NOT NULL
            )
            """
        )
        self.connection.execute(
            """
            CREATE TABLE IF NOT EXISTS voltage_events (
                timestamp TEXT NOT NULL,
                state TEXT NOT NULL,
                action TEXT NOT NULL,
                message TEXT NOT NULL,
                voltage_v REAL,
                grid_kw REAL,
                limit_w INTEGER
            )
            """
        )
        self.connection.commit()
        self.last_sample_at: float | None = None
        self.last_retention_at = 0.0
        self.last_flush_at: float | None = None
        self.pending_minute: _PendingVoltageMinute | None = None

    def _write_ahead(self) -> None:
        """Commit without waiting for the disk, or for whoever is reading.

        Every commit made the control loop wait for four syncs, on an SD card
        for what only feeds charts. A power cut can now lose the last rows but
        not damage the file. The recovery journal still syncs every write.
        """
        try:
            # An older file can change mode only while nobody else has it open.
            # Not waited for: it works as it is, and is tried at the next start.
            self.connection.execute("PRAGMA busy_timeout = 0")
            (mode,) = self.connection.execute("PRAGMA journal_mode = WAL").fetchone()
        except sqlite3.OperationalError:
            mode = None
        if mode == "wal":
            self.connection.execute("PRAGMA synchronous = NORMAL")
        self.connection.execute("PRAGMA busy_timeout = 1000")

    def record_sample(
        self,
        timestamp: float,
        voltage_v: float,
        grid_kw: float,
        limit_w: int | None,
        decision: ControlDecision,
        emergency_intervention: bool = False,
    ) -> None:
        minute = int(timestamp // 60) * 60
        duration = 0.0
        if self.last_sample_at is not None:
            duration = min(10.0, max(0.0, timestamp - self.last_sample_at))
        self.last_sample_at = timestamp
        import_s = duration if decision.mode == "import" else 0.0
        export_s = duration if decision.mode == "export" else 0.0
        increasing_s = duration if decision.action == ControlAction.INCREASING else 0.0
        holding_s = duration if decision.action == ControlAction.HOLDING else 0.0
        reducing_s = duration if decision.action == ControlAction.REDUCING else 0.0
        if self.pending_minute is not None and self.pending_minute.minute != minute:
            self._flush_pending_minute()
        if self.pending_minute is None:
            self.pending_minute = _PendingVoltageMinute(
                minute=minute,
                voltage_min=voltage_v,
                voltage_max=voltage_v,
                voltage_sum=voltage_v,
                grid_kw_min=grid_kw,
                grid_kw_max=grid_kw,
                grid_kw_sum=grid_kw,
                limit_w_min=limit_w,
                limit_w_max=limit_w,
                limit_w_sum=limit_w or 0,
                sample_count=1,
                seconds_import=import_s,
                seconds_export=export_s,
                seconds_increasing=increasing_s,
                seconds_holding=holding_s,
                seconds_reducing=reducing_s,
                emergency_count=1 if emergency_intervention else 0,
            )
        else:
            pending = self.pending_minute
            pending.voltage_min = min(pending.voltage_min, voltage_v)
            pending.voltage_max = max(pending.voltage_max, voltage_v)
            pending.voltage_sum += voltage_v
            pending.grid_kw_min = min(pending.grid_kw_min, grid_kw)
            pending.grid_kw_max = max(pending.grid_kw_max, grid_kw)
            pending.grid_kw_sum += grid_kw
            if limit_w is not None:
                pending.limit_w_min = (
                    limit_w if pending.limit_w_min is None else min(pending.limit_w_min, limit_w)
                )
                pending.limit_w_max = (
                    limit_w if pending.limit_w_max is None else max(pending.limit_w_max, limit_w)
                )
                pending.limit_w_sum += limit_w
            pending.sample_count += 1
            pending.seconds_import += import_s
            pending.seconds_export += export_s
            pending.seconds_increasing += increasing_s
            pending.seconds_holding += holding_s
            pending.seconds_reducing += reducing_s
            pending.emergency_count += 1 if emergency_intervention else 0
        if timestamp - self.last_retention_at >= 3600:
            self._flush_pending_minute()
            cutoff = timestamp - self.retention_days * 86400
            self.connection.execute("DELETE FROM voltage_minutes WHERE minute < ?", (cutoff,))
            self.connection.execute(
                "DELETE FROM voltage_events WHERE timestamp < ?",
                (datetime.fromtimestamp(cutoff).astimezone().isoformat(),),
            )
            self.last_retention_at = timestamp
        if self.last_flush_at is None or timestamp - self.last_flush_at >= 60:
            self._flush_pending_minute()
            self.connection.commit()
            self.last_flush_at = timestamp

    def _flush_pending_minute(self) -> None:
        pending = self.pending_minute
        if pending is None:
            return
        self.connection.execute(
            """
            INSERT INTO voltage_minutes VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            ON CONFLICT(minute) DO UPDATE SET
                voltage_min = min(voltage_min, excluded.voltage_min),
                voltage_max = max(voltage_max, excluded.voltage_max),
                voltage_sum = voltage_sum + excluded.voltage_sum,
                grid_kw_min = min(grid_kw_min, excluded.grid_kw_min),
                grid_kw_max = max(grid_kw_max, excluded.grid_kw_max),
                grid_kw_sum = grid_kw_sum + excluded.grid_kw_sum,
                limit_w_min = CASE WHEN excluded.limit_w_min IS NULL THEN limit_w_min
                    WHEN limit_w_min IS NULL THEN excluded.limit_w_min
                    ELSE min(limit_w_min, excluded.limit_w_min) END,
                limit_w_max = CASE WHEN excluded.limit_w_max IS NULL THEN limit_w_max
                    WHEN limit_w_max IS NULL THEN excluded.limit_w_max
                    ELSE max(limit_w_max, excluded.limit_w_max) END,
                limit_w_sum = limit_w_sum + excluded.limit_w_sum,
                sample_count = sample_count + excluded.sample_count,
                seconds_import = seconds_import + excluded.seconds_import,
                seconds_export = seconds_export + excluded.seconds_export,
                seconds_increasing = seconds_increasing + excluded.seconds_increasing,
                seconds_holding = seconds_holding + excluded.seconds_holding,
                seconds_reducing = seconds_reducing + excluded.seconds_reducing,
                emergency_count = emergency_count + excluded.emergency_count
            """,
            (
                pending.minute,
                pending.voltage_min,
                pending.voltage_max,
                pending.voltage_sum,
                pending.grid_kw_min,
                pending.grid_kw_max,
                pending.grid_kw_sum,
                pending.limit_w_min,
                pending.limit_w_max,
                pending.limit_w_sum,
                pending.sample_count,
                pending.seconds_import,
                pending.seconds_export,
                pending.seconds_increasing,
                pending.seconds_holding,
                pending.seconds_reducing,
                pending.emergency_count,
            ),
        )
        self.pending_minute = None

    def record_event(self, event: dict[str, Any]) -> None:
        self.connection.execute(
            "INSERT INTO voltage_events VALUES (?, ?, ?, ?, ?, ?, ?)",
            (
                event["timestamp"],
                event["state"],
                event["action"],
                event["message"],
                event["voltage_v"],
                event["grid_kw"],
                event["limit_w"],
            ),
        )
        self.connection.commit()

    def daily_summary(self, now: datetime) -> dict[str, Any]:
        self._flush_pending_minute()
        # From a date without an offset: `now` carries the one in force now, which
        # on the two clock-change days is not the one at midnight.
        start = datetime(now.year, now.month, now.day).timestamp()
        row = self.connection.execute(
            """
            SELECT min(voltage_min), max(voltage_max),
                   sum(seconds_import), sum(seconds_export), sum(emergency_count),
                   min(grid_kw_min), max(grid_kw_max), sum(grid_kw_sum), sum(sample_count)
            FROM voltage_minutes WHERE minute >= ?
            """,
            (start,),
        ).fetchone()
        if row is None or row[-1] in (None, 0):
            return {}
        grid_average = row[7] / row[8]
        return {
            "lowest_voltage_v": row[0],
            "highest_voltage_v": row[1],
            "import_regulating_s": row[2] or 0,
            "export_regulating_s": row[3] or 0,
            "emergency_interventions": row[4] or 0,
            "maximum_import_kw": max(0.0, -(row[5] or 0)),
            "maximum_export_kw": max(0.0, row[6] or 0),
            "average_grid_kw": grid_average,
        }

    def close(self) -> None:
        self._flush_pending_minute()
        self.connection.commit()
        self.connection.close()


class OptionalVoltageHistory:
    """The history store for a control loop that does not need it.

    The file feeds charts and a daily summary. A damaged, locked or full one
    used to end the poller, and with it the readings and the voltage protection.
    Here a failure is a warning, the store is closed, and it is tried again every
    `retry_s`. The samples in between are missing from the charts.
    """

    retry_s = 60.0

    def __init__(self, path: Path, retention_days: int):
        self.path = path
        self.retention_days = retention_days
        self.store: VoltageHistoryStore | None = None
        self.retry_at = -math.inf
        self.last_error: str | None = None
        self._use(lambda store: None)

    def _use(self, work: Callable[[VoltageHistoryStore], _T]) -> _T | None:
        if self.store is None and time.monotonic() < self.retry_at:
            return None
        try:
            if self.store is None:
                self.store = VoltageHistoryStore(self.path, self.retention_days)
            return work(self.store)
        except (sqlite3.Error, OSError) as exc:
            self._set_aside(exc)
            return None

    def _set_aside(self, error: Exception) -> None:
        store, self.store = self.store, None
        if store is not None:
            with contextlib.suppress(sqlite3.Error):
                store.connection.close()
        self.retry_at = time.monotonic() + self.retry_s
        message = f"voltage history is not being recorded: {error}"
        # Only these two say the file itself is bad. A locked or full database
        # raises the same class, and moving it would lose a healthy history.
        if "not a database" in str(error) or "malformed" in str(error):
            damaged = self.path.with_name(f"{self.path.name}.damaged-{int(time.time())}")
            try:
                os.replace(self.path, damaged)
                for suffix in ("-journal", "-wal", "-shm"):
                    with contextlib.suppress(FileNotFoundError):
                        os.replace(f"{self.path}{suffix}", f"{damaged}{suffix}")
            except OSError as exc:
                message += f"; it cannot be moved aside either: {exc}"
            else:
                message = f"voltage history was damaged ({error}); starting a new one, the old one is {damaged}"
                self.retry_at = -math.inf
        if message != self.last_error:
            warn(message)
            self.last_error = message

    def record_sample(
        self,
        timestamp: float,
        voltage_v: float,
        grid_kw: float,
        limit_w: int | None,
        decision: ControlDecision,
        emergency_intervention: bool = False,
    ) -> None:
        self._use(
            lambda store: store.record_sample(
                timestamp, voltage_v, grid_kw, limit_w, decision, emergency_intervention
            )
        )

    def record_event(self, event: dict[str, Any]) -> None:
        self._use(lambda store: store.record_event(event))

    def daily_summary(self, now: datetime) -> dict[str, Any] | None:
        return self._use(lambda store: store.daily_summary(now))

    def close(self) -> None:
        if self.store is not None:
            self._use(lambda store: store.close())
            self.store = None


def sent_before(mode: str, journal: dict[str, Any]) -> list[int]:
    """Values an earlier run sent and did not see settle, the last one last."""
    sent = [*journal.get(f"unsettled_{mode}_raws", ()), journal.get(f"pending_{mode}_raw")]
    return [raw for raw in sent if type(raw) is int]


def unrecovered_limits(journal: ControllerJournal) -> list[str]:
    """What to say when a run stops before it has looked at a limit that an
    earlier one left reduced. Nothing said it, so the hub reported a clean stop
    and whoever then switched control off never learnt that the household's
    limit was not back."""
    if journal.lock_descriptor is None:
        return []  # It may be the record of a monitor that is still running.
    try:
        previous = journal.load() or {}
    except (JournalError, ValueError):
        return []  # Starting control says so.
    if previous.get("clean_shutdown", True):
        return []
    messages = []
    for mode in ("import", "export"):
        baseline = previous.get(f"baseline_{mode}_raw")
        left = {previous.get(f"last_commanded_{mode}_raw"), *sent_before(mode, previous)}
        if isinstance(baseline, int) and left != {baseline}:
            messages.append(
                f"{mode}: baseline restoration deferred: stopped before the limit an earlier "
                "run left could be read; the next start will return it to "
                f"{baseline * _LimitActuator.resolution_w / 1_000:g} kW"
            )
    return messages


def unrecovered_by_an_earlier_run(path: Path, identity: str) -> list[str]:
    """The same for a run that ends before control exists: connecting to a slow
    data logger and identifying the inverter can take half a minute."""
    journal = ControllerJournal(path, identity)
    try:
        journal.acquire_lock()
        return unrecovered_limits(journal)
    except (JournalError, RuntimeError):
        return []
    finally:
        journal.close()


class VoltageControlRuntime:
    """Own controller, actuators, journal and event/history side effects.

    The rules for who may move a limit, and when, are written out in
    docs/architecture.md under "Who owns a limit". In short, for each direction
    on its own:

    - A limit is ours to hand back while its register holds something other than
      the captured baseline because of us (`_LimitActuator.outstanding`). That
      stays true until the baseline is back or the household sets a new limit,
      whatever else fails in between.
    - Every write is preceded by a read of the register, so a limit the
      household has set is adopted, never overwritten, and never exceeded.
    - A cut is judged on the sample that asked for it and then always sent. A
      raise needs a voltage no older than `fresh_age_s` that is still clear.
    - A write refused by these rules (WriteDeferred) or by the journal
      (JournalError) is held and tried again. It is never a lost connection.
    """

    def __init__(
        self,
        client: SolisClient,
        configuration: DynamicVoltageConfiguration,
        minimum_write_interval_s: float,
        journal_path: Path,
        history_path: Path | None,
        retention_days: int,
        hypervolt_actuator: HypervoltCurrentActuator | None = None,
        octopus_monitor: OctopusScheduleMonitor | None = None,
    ):
        self.client = client
        self.configuration = configuration
        self.hypervolt_actuator = hypervolt_actuator
        self.sharing = (
            ChargeSharing(
                configuration,
                hypervolt_actuator.minimum_ma / 1000,
                hypervolt_actuator.maximum_ma / 1000,
            )
            if hypervolt_actuator is not None
            else None
        )
        # The car was given another current beside a decision to cut, which the
        # event log has to show even when the import limit did not move.
        self.car_cut_unlogged = False
        self.octopus_monitor = octopus_monitor
        self.ev_window_active = False
        self.ev_limits_active = False
        self.ev_emergency_at: float | None = None
        self.window_schedule: OctopusSchedule | None = None
        self.window_active: ChargeWindow | None = None
        self.window_recheck_at = 0.0
        self.octopus_revision = 0
        self.streamed_octopus_revision: int | None = None
        # The configuration is frozen, and asdict() on it cost more per stream
        # sample than encoding the whole JSON payload did.
        self.configuration_payload = configuration_dict(configuration)
        self.configuration_unsent = True
        self.controller = DynamicVoltageController(configuration)
        self.import_actuator = ImportLimitActuator(
            client,
            configuration.minimum_import_w,
            configuration.maximum_import_w,
            minimum_write_interval_s,
        )
        self.export_actuator = ExportLimitActuator(
            client,
            configuration.effective_maximum_export_w,
            minimum_write_interval_s,
            configuration.export_control_validated,
        )
        identity = getattr(client, "control_identity", str(journal_path.resolve()))
        self.journal = ControllerJournal(journal_path, identity)
        # Without a lock there is no control, but there are still readings;
        # `initialise` tries for it again.
        with contextlib.suppress(JournalError):
            self.journal.acquire_lock()
        self.journal_value: dict[str, Any] | None = None
        self.history_store = (
            OptionalVoltageHistory(history_path, retention_days) if history_path else None
        )
        self.events: deque[dict[str, Any]] = deque(maxlen=20)
        self.initialised = False
        self.last_event_signature: tuple[str, str, bool] | None = None
        self.recovery_note: str | None = None
        self.summary: dict[str, Any] = {}
        self.summary_updated_at = 0.0
        self.last_meter_monotonic: float | None = None
        # The loop time of the update in progress, for hooks called by writes.
        self.cycle_now = 0.0
        # What a voltage read just before a raise has to satisfy: the "working"
        # band, the "absolute" one, or neither on the way "out".
        self.raise_rule = "working"
        self.initialise_not_before = -math.inf
        self.restore_not_before: dict[str, float] = {}
        self.restore_refusals: dict[str, int] = {}
        self.restore_waiting: dict[str, tuple[float, str]] = {}
        # Directions whose limit an unclean earlier run left reduced.
        self.recovering_modes: set[str] = set()
        # An export limit an earlier run left reduced that this one may not write.
        self.locked_export_debt: str | None = None
        # Directions whose last read before a cut got no answer.
        self.unreadable_modes: set[str] = set()
        self.journal_error: str | None = None
        self.journal_retry_at: float | None = None
        # (actuator, earliest lift) while a conservative post-crash ceiling is
        # in force.
        self.conservative_holds: list[tuple[_LimitActuator, float]] = []
        self.events_revision = 0
        self.streamed_events_revision: int | None = None

    external_check_interval_s = 5.0
    # How long a limit nobody is regulating waits for the full safety margin.
    restore_patience_s = 600.0

    # States in which nothing is being regulated or restored, so a slower poll
    # loses nothing: the first sample showing controllable flow moves the
    # controller into a candidate state and the cadence follows it.
    IDLE_STATES = frozenset(
        {
            VoltageControlState.DISABLED,
            VoltageControlState.STANDBY,
            VoltageControlState.UNSUPPORTED,
            VoltageControlState.SUSPENDED,
            VoltageControlState.COMMUNICATION_UNAVAILABLE,
        }
    )

    def needs_fast_telemetry(self) -> bool:
        """Whether a slower idle poll would delay regulation or restoration."""
        # A charge window alone does not keep the fast cadence: an overnight
        # slot would hold it for six hours with nothing to regulate. Export
        # during a window leaves the idle states on its first sample, and at
        # or over the ceiling that same sample is already an emergency.
        return (
            any(actuator.outstanding for _, actuator in self._actuators())
            or self.controller.decision.state not in self.IDLE_STATES
        )

    def _actuators(self) -> tuple[tuple[str, _LimitActuator], ...]:
        return (("import", self.import_actuator), ("export", self.export_actuator))

    def _enabled(self, mode: str) -> bool:
        c = self.configuration
        if mode == "import":
            return c.import_enabled
        return c.export_enabled and c.export_control_validated

    def _charge_window(self) -> ChargeWindow | None:
        """The Octopus window covering now, rescanned only when the monitor
        publishes a new schedule or a window boundary passes; every other
        sample costs an identity check and one float comparison."""
        if self.octopus_monitor is None:
            return None
        schedule = self.octopus_monitor.snapshot()
        if schedule is not self.window_schedule or time.time() >= self.window_recheck_at:
            active, changes_at = schedule.window_at(
                datetime.now(timezone.utc), self.configuration.octopus_lead_time_s
            )
            self.window_schedule = schedule
            self.window_active = active
            self.window_recheck_at = changes_at.timestamp() if changes_at else math.inf
            self.octopus_revision += 1
        return self.window_active

    def set_ev_priority(self, priority: str) -> bool:
        return self.set_charge_order({"ev_priority": priority})

    def request_charge_order(self, request: str) -> bool:
        """Apply the settings of one ``charge-order`` line."""
        try:
            changes = parse_charge_order(request)
        except ValueError as exc:
            self._refuse_charge_order(exc)
            return False
        return self.set_charge_order(changes)

    def set_charge_order(self, changes: Mapping[str, Any]) -> bool:
        """Change who gets the grid power on the running poller, all of it or
        none; True if anything changed.

        A Wattlark hub used to restart the poller for this, and the data
        logger then refused new connections for minutes, so a change took
        about five minutes to land and left the restart unclean.

        The controller keeps the configuration it started with, so nothing sent
        here can reach how, or how soon, the voltage is protected.
        """
        try:
            configuration = self.configuration.with_charge_order(changes)
        except ValueError as exc:
            self._refuse_charge_order(exc)
            return False
        if configuration == self.configuration:
            return False
        self.configuration = configuration
        self.configuration_payload = configuration_dict(configuration)
        self.configuration_unsent = True
        if self.sharing is not None:
            self.sharing.configure(configuration)
        named = ", ".join(f"{key}={value}" for key, value in changes.items())
        self._event(
            self.controller.decision,
            None,
            None,
            None,
            f"charge order changed ({named}): {configuration.describe_charge_order()}",
        )
        return True

    def _refuse_charge_order(self, reason: Exception) -> None:
        self._event(
            self.controller.decision, None, None, None, f"charge order not changed: {reason}"
        )

    def _note_battery_level(self, percent: int | None, now: float) -> None:
        if self.sharing is None:
            return
        before = self.sharing.first
        self.sharing.note_level(percent, now)
        if self.sharing.first == before:
            return
        until = self.configuration.battery_first_until_percent
        message = (
            f"the battery has reached {until}%: the car comes first"
            if self.sharing.first == "ev"
            else f"the battery is below {until}%: the battery comes first"
        )
        self._event(self.controller.decision, None, None, None, message)

    def _note_car_limit(self) -> None:
        if self.sharing is None or self.hypervolt_actuator is None:
            return
        limit_ma = self.hypervolt_actuator.commanded_ma
        if limit_ma is not None:
            self.sharing.note_limit(limit_ma / 1000)

    def _lift_conservative_holds(self, now: float) -> None:
        if not self.conservative_holds or not self._fresh():
            return
        remaining = []
        for actuator, lift_at in self.conservative_holds:
            if now < lift_at:
                remaining.append((actuator, lift_at))
                continue
            actuator.maximum_w = actuator.configured_maximum_w
            self._event(
                self.controller.decision,
                None,
                None,
                None,
                f"conservative limit after unclean shutdown lifted after {CONSERVATIVE_HOLD_S:g} s",
            )
        self.conservative_holds = remaining
        if not remaining and self.recovery_note:
            self.recovery_note = f"{self.recovery_note}; lifted"

    def _fresh(self) -> bool:
        return (
            self.last_meter_monotonic is not None
            and time.monotonic() - self.last_meter_monotonic <= self.configuration.fresh_age_s
            and not self.controller.recovering
        )

    def _active_now(self, reading: Reading, mode: str) -> bool:
        if mode == "import":
            return (
                reading.grid_kw * -1_000 >= self.configuration.import_activation_w
                and reading.battery_status == "Charging"
            )
        return reading.grid_kw * 1_000 >= self.configuration.export_activation_w

    def initialise(self, reading: Reading, now: float) -> bool:
        """Capture both limits and settle what an earlier run left behind.

        This only reads. A limit left reduced becomes outstanding and goes back
        through `_restore_released` like any other, so it waits for a clear
        voltage and for telemetry to recover. Everything is set from scratch
        because a read that failed part way leads back here: a maximum lowered
        by the failed attempt used to stay lowered for the whole run.
        """
        if self.journal.lock_descriptor is None:
            self.journal.acquire_lock()
        self.conservative_holds = []
        self.recovering_modes = set()
        self.locked_export_debt = None
        for mode, actuator in self._actuators():
            actuator.forget()
            actuator.before_write = lambda raw, mode=mode: self._prepare_write(mode, raw)
            actuator.after_write = lambda raw, mode=mode: self._complete_write(mode, raw)
        previous = self.journal.load() or {}
        for _, actuator in self._actuators():
            actuator.capture()
            actuator.last_checked_at = now
        notes: list[str] = []
        if previous and not previous.get("clean_shutdown", True):
            for mode, actuator in self._actuators():
                self._recover(mode, actuator, previous, reading, now, notes)
        record: dict[str, Any] = {}
        for mode, actuator in self._actuators():
            if actuator.sent_raws:
                record[f"unsettled_{mode}_raws"] = list(actuator.sent_raws)
            if mode in self.recovering_modes:
                # For the next start, should this one be killed before it writes.
                record[f"{mode}_voltage_cut"] = self.controller.holds_cut(mode, now)
            # A limit set in the Solis app is still the household's after a
            # restart, and so is one set while the monitor was stopped or idle:
            # the register no longer holds what the last run left there.
            limit = actuator.baseline_raw
            if mode == "export" and self.locked_export_debt:
                # Still owed, by whichever run may write it again.
                record.update({key: raw for key, raw in previous.items() if "_export_raw" in key})
                continue
            if limit is not None and (
                limit == previous.get(f"household_{mode}_raw")
                or limit != previous.get(f"baseline_{mode}_raw", limit)
            ):
                actuator.household_raw = limit
                record[f"household_{mode}_raw"] = limit
        self.journal_value = self.journal.start(
            str(uuid.uuid4()),
            self.import_actuator.baseline_raw or 0,
            self.export_actuator.baseline_raw or 0,
            self.import_actuator.last_commanded_raw or 0,
            self.export_actuator.last_commanded_raw or 0,
            datetime.now().astimezone().isoformat(timespec="seconds"),
            **record,
        )
        imports = self.import_actuator
        if (
            self.configuration.import_enabled
            and not imports.outstanding
            and not imports.minimum_w <= imports.commanded_w <= imports.configured_maximum_w
        ):
            imports.out_of_range_raw = imports.last_commanded_raw
            self._event_out_of_range("import", imports)
        self.recovery_note = "; ".join(notes) if notes else None
        self.initialised = True
        return True

    def _recover(
        self,
        mode: str,
        actuator: _LimitActuator,
        previous: dict[str, Any],
        reading: Reading,
        now: float,
        notes: list[str],
    ) -> None:
        """Work out from an unclean journal whether the live limit is ours."""
        last = previous.get(f"last_commanded_{mode}_raw")
        baseline = previous.get(f"baseline_{mode}_raw")
        if any(type(raw) is not int or not 0 <= raw <= 0xFFFF for raw in (last, baseline)):
            raise ValueError("invalid baseline or command in control journal")
        assert isinstance(baseline, int)
        current = actuator.last_commanded_raw
        # A write may or may not have arrived before the crash; either value is
        # ours. Any other was set by the household and stands, whether or not a
        # write was pending: refusing to start over it stopped the monitor too.
        sent = sent_before(mode, previous)
        if current != last and current not in sent:
            notes.append(f"{mode} external modification detected after unclean shutdown")
            return
        if mode == "export" and not self.configuration.export_control_validated:
            notes.append("export recovery left untouched because its write gate is locked")
            if current != baseline:
                self.locked_export_debt = (
                    "its write gate is locked, so the limit is left at "
                    f"{(current or 0) * actuator.resolution_w / 1_000:g} kW until export control "
                    "is validated again; the household's own limit was "
                    f"{baseline * actuator.resolution_w / 1_000:g} kW"
                )
                notes.append(self.locked_export_debt)
            return
        # One that never got its reply may still be on its way.
        if sent and current != sent[-1]:
            actuator.sent_raws = dict.fromkeys(sent, now)
        actuator.baseline_raw = baseline
        baseline_w = baseline * actuator.resolution_w
        if actuator.outstanding:
            self.recovering_modes.add(mode)
            # Older journals do not say why the limit was reduced. Export is
            # only ever cut hard for the voltage, so it is assumed there.
            if previous.get(f"{mode}_voltage_cut", mode == "export"):
                self.controller.note_recovered_cut(mode, now)
            if baseline_w > actuator.configured_maximum_w:
                notes.append(
                    f"{mode} baseline of {baseline_w / 1_000:g} kW is above the configured "
                    f"maximum of {actuator.configured_maximum_w / 1_000:g} kW and will be "
                    "restored as the household's own limit"
                )
        if self._active_now(reading, mode):
            self.conservative_holds.append((actuator, now + CONSERVATIVE_HOLD_S))
            actuator.maximum_w = max(actuator.minimum_w, min(actuator.maximum_w, baseline_w))
            notes.append(f"resumed conservative {mode} limit after unclean shutdown")

    def _sample_age_s(self) -> float:
        if self.last_meter_monotonic is None:
            return math.inf
        return time.monotonic() - self.last_meter_monotonic

    def _voltage_allows_raise(self, mode: str, volts: float, rule: str) -> bool:
        minimum_v, maximum_v = self.controller.voltage_bounds_v
        margin_v = self.configuration.safety_margin_v if rule == "working" else 0.0
        if mode == "import":
            return volts > minimum_v + margin_v
        return volts < maximum_v - margin_v

    def _confirm_raise(self, mode: str) -> None:
        """Refuse to raise a limit on a voltage that is old, or no longer clear.

        The reads that come first (the rest of the poll, then the register's
        own value) each take a round trip, so on a slow data logger the sample
        behind the decision has always expired by now. The meter is asked again
        rather than the 4 s being relaxed, and it is asked last.
        """
        leaving = self.raise_rule == "out"
        if self.controller.recovering and not leaving:
            raise WriteDeferred("increase deferred until telemetry has recovered")
        fresh_age_s = self.configuration.fresh_age_s
        if self._sample_age_s() <= fresh_age_s:
            return
        volts, grid_kw, sampled_at = self.client.read_grid_meter()
        if volts is None:
            raise WriteDeferred("increase deferred: no plausible meter voltage")
        self.last_meter_monotonic = sampled_at
        if self._sample_age_s() > fresh_age_s:
            raise WriteDeferred(
                f"increase deferred: the inverter takes longer than {fresh_age_s:g} s to answer"
            )
        if not leaving and not self._voltage_allows_raise(mode, volts, self.raise_rule):
            raise VoltageMoved(volts, grid_kw, sampled_at)

    def _prepare_write(self, mode: str, raw: int) -> None:
        actuator = self.import_actuator if mode == "import" else self.export_actuator
        if actuator.raises(raw):
            self._confirm_raise(mode)
        if self.journal_value is None:
            raise JournalError("there is no recovery journal")
        try:
            self.journal.prepare_command(
                self.journal_value,
                mode,
                raw,
                self.controller.holds_cut(mode, self.cycle_now),
                list(actuator.sent_raws),
            )
        except JournalError as exc:
            self._note_journal_error(str(exc))
            # The baseline is the one value that needs no record: whatever
            # happens next, a restart finds the household's own limit in force.
            if raw != actuator.baseline_raw:
                raise
        else:
            self._note_journal_written()

    def _complete_write(self, mode: str, raw: int) -> None:
        if self.journal_value is None:
            raise RuntimeError("cannot acknowledge without a recovery journal")
        actuator = self.import_actuator if mode == "import" else self.export_actuator
        timestamp = datetime.now().astimezone().isoformat(timespec="seconds")
        self._record(
            self.journal.update_command,
            self.journal_value,
            mode,
            raw,
            timestamp,
            list(actuator.sent_raws),
        )

    def _record(self, write: Callable[..., None], *arguments: Any) -> None:
        """Bring the journal up to date with a register that has already
        changed. A failure is retried: the record on disk still names the value
        as pending, or predates the household's change, and recovery reads
        either one correctly."""
        try:
            write(*arguments)
        except JournalError as exc:
            self._note_journal_error(str(exc))
            self.journal_retry_at = self.cycle_now + self.external_check_interval_s
        else:
            self.journal_retry_at = None
            self._note_journal_written()

    def _note_journal_error(self, message: str) -> None:
        if self.journal_error is None:
            self._event(self.controller.decision, None, None, None, message)
        self.journal_error = message

    def _note_journal_written(self) -> None:
        if self.journal_error is not None:
            self.journal_error = None
            self._event(
                self.controller.decision, None, None, None, "the recovery journal is written again"
            )

    def _event_out_of_range(self, mode: str, actuator: _LimitActuator) -> None:
        self._event(
            self.controller.decision,
            None,
            (actuator.out_of_range_raw or 0) * actuator.resolution_w,
            None,
            f"{mode} control suspended: the live limit of {actuator.out_of_range_message}",
        )

    def _adopt_external_change(
        self,
        mode: str,
        actuator: _LimitActuator,
        change: tuple[int, int],
        sample: GridTelemetrySample,
    ) -> None:
        previous_raw, current_raw = change
        if self.journal_value is None:
            raise RuntimeError("cannot adopt an external limit without a recovery journal")
        timestamp = datetime.now().astimezone().isoformat(timespec="seconds")
        self._record(self.journal.adopt_external, self.journal_value, mode, current_raw, timestamp)
        self.conservative_holds = [
            hold for hold in self.conservative_holds if hold[0] is not actuator
        ]
        self.recovering_modes.discard(mode)
        decision = self.controller.decision
        if decision.mode == mode:
            decision = self.controller.adopt_external_limit(
                mode, current_raw * actuator.resolution_w, sample
            )
            self.last_event_signature = (
                decision.state.value,
                decision.mode or "",
                decision.emergency,
            )
        self._event(
            decision,
            sample.grid_kw,
            current_raw * actuator.resolution_w,
            previous_raw * actuator.resolution_w,
            f"manual {mode} limit changed from "
            f"{previous_raw * actuator.resolution_w / 1_000:g} to "
            f"{current_raw * actuator.resolution_w / 1_000:g} kW; adopted as new baseline",
        )

    def _check_ownership(
        self, mode: str, actuator: _LimitActuator, sample: GridTelemetrySample, now: float
    ) -> bool:
        """Read one live limit; True if the household has changed it."""
        was_out_of_range = actuator.out_of_range_raw
        actuator.synchronise_external(now)
        self.unreadable_modes.discard(mode)
        change = actuator.consume_external_change()
        if change is not None:
            self._adopt_external_change(mode, actuator, change, sample)
        if actuator.out_of_range_raw not in (None, was_out_of_range):
            self._event_out_of_range(mode, actuator)
        return change is not None

    def _check_before_emergency(self, sample: GridTelemetrySample, now: float) -> None:
        """Read the live limit before an emergency cut is worked out from it.

        The household may have set a lower one since the last look, and a cut
        counted from the old value would then raise it. An inverter that will
        not answer, twice running, is cut from the last known limit instead:
        the voltage is past its limit, and a read must not stand in the way.
        """
        mode = self.controller.emergency_mode(sample)
        if mode is None:
            return
        actuator = self.import_actuator if mode == "import" else self.export_actuator
        if actuator.commanded_w <= actuator.minimum_w and not actuator.sent_raws:
            return  # Nothing left to cut; the periodic check still runs.
        if actuator.last_checked_at == now:
            return  # Start-up has only just read it.
        for refused_before in (False, True):
            try:
                self._check_ownership(mode, actuator, sample, now)
            except ModbusResponseError as exc:
                actuator.last_error = str(exc)
                if not refused_before:
                    continue  # A busy gateway's one refusal; ask again.
            except (OSError, self.client.modbus_exception) as exc:
                if mode not in self.unreadable_modes:
                    self.unreadable_modes.add(mode)
                    raise
                actuator.last_error = str(exc)
            self.unreadable_modes.discard(mode)
            return

    def _restore_wait_reason(self, mode: str, decision: ControlDecision, now: float) -> str | None:
        """Why an unregulated limit cannot be raised to its baseline yet."""
        since, _ = self.restore_waiting.setdefault(mode, (now, ""))
        if self._enabled(mode) and self.controller.holds_cut(mode, now):
            return "it was cut for the voltage and comes back in steps"
        # A supply that idles between the working and the absolute limit would
        # keep a limit reduced for good, so the margin is waived in the end.
        self.raise_rule = "working" if now - since < self.restore_patience_s else "absolute"
        volts = [v for v in (decision.raw_voltage_v, decision.filtered_voltage_v) if v is not None]
        if not volts or not all(
            self._voltage_allows_raise(mode, v, self.raise_rule) for v in volts
        ):
            return "waiting for the voltage to be clear"
        return None

    def _restore_released(
        self, decision: ControlDecision, sample: GridTelemetrySample, now: float
    ) -> None:
        """Hand back every limit this program has changed and is not regulating.

        Each direction on its own: one emergency used to take over from the
        other direction and leave its limit reduced for the rest of the run.
        """
        if self.controller.recovering:
            return
        for mode, actuator in self._actuators():
            if not actuator.outstanding or decision.mode == mode:
                self.restore_waiting.pop(mode, None)
                self.restore_refusals.pop(mode, None)
                continue
            if now < self.restore_not_before.get(mode, -math.inf):
                continue
            previous_w = actuator.commanded_w
            waiting: str | None = None
            changed = False
            message = ""
            try:
                if actuator.raises(actuator.baseline_raw or 0):
                    waiting = self._restore_wait_reason(mode, decision, now)
                if waiting is None:
                    changed, message = actuator.restore(now)
            except (WriteDeferred, JournalError) as exc:
                waiting = str(exc)
                delay_s = self.external_check_interval_s
                if isinstance(exc, WriteNotTaken):
                    # Not for ever at that rate: each may cost the inverter's
                    # settings memory a write.
                    refusals = self.restore_refusals.get(mode, 0)
                    self.restore_refusals[mode] = refusals + 1
                    delay_s = min(actuator.accepted_bound_s, delay_s * 2 ** min(refusals, 6))
                self.restore_not_before[mode] = now + delay_s
            finally:
                self.raise_rule = "working"
            if waiting is not None:
                since, last_reason = self.restore_waiting.get(mode, (now, ""))
                if not last_reason:
                    self._event(
                        decision,
                        sample.grid_kw,
                        previous_w,
                        None,
                        f"{mode} limit not yet back to "
                        f"{(actuator.baseline_raw or 0) * actuator.resolution_w / 1_000:g} kW: "
                        f"{waiting}",
                    )
                self.restore_waiting[mode] = (since, waiting)
                continue
            change = actuator.consume_external_change()
            if change is not None:
                self._adopt_external_change(mode, actuator, change, sample)
                continue
            self._event(decision, sample.grid_kw, actuator.commanded_w, previous_w, message)
            if changed and mode in self.recovering_modes:
                self._note_recovered(mode)

    def _note_recovered(self, mode: str) -> None:
        self.recovering_modes.discard(mode)
        note = f"restored {mode} baseline after unclean shutdown"
        self.recovery_note = f"{self.recovery_note}; {note}" if self.recovery_note else note

    def update(self, reading: Reading, now: float, sampled_at: float) -> ControlDecision:
        age = (
            max(0.0, time.monotonic() - reading.meter_sample_monotonic)
            if reading.meter_sample_monotonic is not None
            else max(0.0, time.time() - sampled_at)
        )
        self.last_meter_monotonic = time.monotonic() - age
        self.cycle_now = now
        self.car_cut_unlogged = False
        self._lift_conservative_holds(now)
        self._note_battery_level(reading.state_of_charge, now)
        self._note_car_limit()
        if age > self.configuration.stale_age_s:
            return self.controller.communication_unavailable()
        if reading.meter_voltage_v is None:
            self.last_meter_monotonic = None
            self.controller.communication_unavailable()
            fault = reading.meter_voltage_fault
            decision = self.controller.decision = ControlDecision(
                VoltageControlState.SUSPENDED if fault else VoltageControlState.UNSUPPORTED,
                ControlAction.SUSPENDED,
                None,
                None,
                None,
                None,
                f"{fault}; no limit is changed until it reads normally"
                if fault
                else "meter/PCC voltage register 33251 is unavailable",
            )
            signature = (decision.state.value, "", False)
            if fault and signature != self.last_event_signature:
                self._event(decision, reading.grid_kw, None)
                self.last_event_signature = signature
            return decision
        if not self.initialised:
            if age > self.configuration.fresh_age_s:
                return self.controller.communication_unavailable()
            if now < self.initialise_not_before:
                return self.controller.decision
            try:
                self.initialise(reading, now)
            except JournalError as exc:
                # Nothing may be written without a journal, so there is nothing
                # to do but say so, keep reading, and look again shortly.
                self.initialise_not_before = now + self.external_check_interval_s
                self.controller.decision = ControlDecision(
                    VoltageControlState.SUSPENDED,
                    ControlAction.SUSPENDED,
                    None,
                    None,
                    reading.meter_voltage_v,
                    None,
                    f"voltage control cannot start: {exc}",
                )
                self._note_journal_error(str(exc))
                return self.controller.decision
        if self.journal_retry_at is not None and now >= self.journal_retry_at:
            assert self.journal_value is not None
            self._record(self.journal.write, self.journal_value)

        ev_charging = False
        ev_power_w = 0.0
        if self.hypervolt_actuator is not None:
            hypervolt_state = self.hypervolt_actuator.client.state
            ev_charging = hypervolt_state.is_charging(
                time.monotonic(), self.configuration.ev_stale_age_s
            )
            if ev_charging and hypervolt_state.true_milli_amps is not None:
                ev_power_w = max(
                    0.0, hypervolt_state.true_milli_amps / 1000 * reading.meter_voltage_v
                )
        charge_window = self._charge_window()
        sample = GridTelemetrySample(
            monotonic_s=now,
            raw_voltage_v=reading.meter_voltage_v,
            grid_kw=reading.grid_kw,
            battery_status=reading.battery_status,
            age_s=age,
            ev_charging=ev_charging,
            ev_power_w=ev_power_w,
            ev_charge_window=charge_window is not None,
        )
        self.ev_limits_active = self.controller.ev_limits_apply(sample)
        self._check_before_emergency(sample, now)
        self.controller.detector.blocked_modes = frozenset(
            mode for mode, each in self._actuators() if each.out_of_range_raw is not None
        )
        self.controller.import_maximum_w = self.import_actuator.ceiling_w
        self.controller.export_maximum_w = self.export_actuator.ceiling_w
        decision = self.controller.evaluate(
            sample,
            self.import_actuator.commanded_w,
            self.export_actuator.commanded_w,
            (self.export_actuator.baseline_raw or 0) * self.export_actuator.resolution_w,
            (self.import_actuator.baseline_raw or 0) * self.import_actuator.resolution_w,
        )
        decision = self._explain_blocked(decision)
        if self.hypervolt_actuator is not None and ev_charging:
            # Raising or trimming the import limit is never by itself a reason to
            # move the car. Handing it a restore before the ceiling write, which
            # could be suppressed, raised the car by a step on every cycle while
            # the ceiling stayed put: live, the car climbed from 16 A to 32 A and
            # the battery fell from 9.4 kW to 3.3 kW.
            halves = self.configuration.halves_each_change
            moves_ceiling = decision.mode == "import" and decision.action in (
                ControlAction.REDUCING,
                ControlAction.EMERGENCY,
                ControlAction.INCREASING,
            )
            cuts = (
                moves_ceiling
                and decision.action != ControlAction.INCREASING
                and not decision.allowance_trim
            )
            if cuts or (halves and moves_ceiling):
                battery_charge_w = (
                    round(reading.battery_kw * 1_000) if reading.battery_status == "Charging" else 0
                )
                decision = self._allocate_ev_priority(decision, sample, now, battery_charge_w)
            elif halves:
                decision = self._return_ev_current(decision, sample, now)
            else:
                decision = self._balance_ev_current(decision, reading, sample, now)
        actuator: _LimitActuator | None = None
        if decision.mode == "import":
            actuator = self.import_actuator
        elif decision.mode == "export":
            actuator = self.export_actuator

        old_w = actuator.commanded_w if actuator else None
        changed = False
        command_message: str | None = None
        if actuator is not None and decision.desired_limit_w is not None:
            assert old_w is not None
            try:
                changed, command_message = actuator.command(
                    decision.desired_limit_w, now, emergency=decision.emergency
                )
            except (WriteDeferred, JournalError) as exc:
                # The link is fine, so this is a hold, not a lost connection.
                command_message = str(exc)
                if isinstance(exc, VoltageMoved):
                    # Act on it now when it calls for a cut: the next poll of a
                    # slow data logger can be ten seconds away.
                    newer = replace(
                        reading,
                        meter_voltage_v=exc.volts,
                        grid_kw=exc.grid_kw,
                        meter_sample_monotonic=exc.sampled_at,
                    )
                    moved = replace(sample, raw_voltage_v=exc.volts, grid_kw=exc.grid_kw)
                    if self.controller.emergency_mode(moved) is not None:
                        return self.update(newer, now, sampled_at)
            external_change = actuator.consume_external_change()
            if external_change is not None:
                self._adopt_external_change(decision.mode or "", actuator, external_change, sample)
                decision = self.controller.decision
                command_message = None
            if changed:
                self.controller.command_applied(
                    decision.mode or "",
                    old_w,
                    actuator.commanded_w,
                    reading.meter_voltage_v,
                    now,
                    reading.grid_kw,
                )

        if not changed and command_message is not None:
            decision = replace(
                decision,
                action=ControlAction.HOLDING,
                desired_limit_w=actuator.commanded_w if actuator else decision.desired_limit_w,
                reason=f"{decision.reason}; {command_message}",
            )
            self.controller.decision = decision
        if not changed:
            # Not in the same cycle as a write: on a slow data logger every
            # further request holds up the next voltage reading.
            for mode, each in self._actuators():
                due = each.last_checked_at is None or (
                    now - each.last_checked_at >= self.external_check_interval_s
                )
                if due and (decision.mode == mode or each.out_of_range_raw is not None):
                    self._check_ownership(mode, each, sample, now)
                    decision = self.controller.decision
            self._restore_released(decision, sample, now)

        signature = (decision.state.value, decision.mode or "", decision.emergency)
        if changed or self.car_cut_unlogged or signature != self.last_event_signature:
            self._event(
                decision,
                reading.grid_kw,
                actuator.commanded_w if actuator else None,
                old_w,
                decision.reason,
            )
            self.last_event_signature = signature
        if (charge_window is not None) != self.ev_window_active:
            self.ev_window_active = charge_window is not None
            minimum_v, maximum_v = self.controller.voltage_bounds_v
            if charge_window is not None:
                message = (
                    f"Octopus charge planned until "
                    f"{charge_window.end.astimezone():%H:%M}; voltage band held to "
                    f"{minimum_v:g}–{maximum_v:g} V for the charger"
                )
            else:
                message = (
                    f"Octopus charge window ended; voltage band back to "
                    f"{minimum_v:g}–{maximum_v:g} V"
                )
            self._event(decision, reading.grid_kw, None, None, message)
        if self.history_store:
            self.history_store.record_sample(
                sampled_at,
                reading.meter_voltage_v,
                reading.grid_kw,
                actuator.commanded_w if actuator else None,
                decision,
                emergency_intervention=changed and decision.emergency,
            )
        return decision

    def _explain_blocked(self, decision: ControlDecision) -> ControlDecision:
        """Say why a direction is not being controlled, unless the other is."""
        if decision.state != VoltageControlState.STANDBY:
            return decision
        for mode, actuator in self._actuators():
            if actuator.out_of_range_raw is not None and self._enabled(mode):
                decision = replace(
                    decision,
                    state=VoltageControlState.SUSPENDED,
                    action=ControlAction.SUSPENDED,
                    reason=f"{mode} control is suspended: the live limit of "
                    f"{actuator.out_of_range_message}",
                )
                self.controller.decision = decision
                break
        return decision

    def _allocate_ev_priority(
        self,
        decision: ControlDecision,
        sample: GridTelemetrySample,
        now: float,
        battery_charge_w: int,
    ) -> ControlDecision:
        """Give the car its part of a change to the site import ceiling, per
        the charge order.

        The Solis import register caps the whole site's grid import, the car
        included: the inverter charges the battery with whatever the house
        and the car leave under it. The controller's change to that ceiling
        is therefore always applied in full, and the Hypervolt current only
        chooses whose share moves. Cutting the car while leaving the ceiling
        alone used to hand the freed import straight to the battery, so the
        site demand and the voltage did not move and the next reduction cut
        the car again.

        If the Hypervolt command fails the ceiling change still lands, so a
        cloud outage leaves the battery absorbing it exactly as it would
        without Hypervolt enabled, and voltage protection never depends on
        the cloud link.
        """
        assert self.hypervolt_actuator is not None and self.sharing is not None
        ev_ma = self.hypervolt_actuator.commanded_ma
        if ev_ma is None or decision.desired_limit_w is None:
            return decision  # no confirmed Hypervolt state yet; do not guess
        if decision.allowance_trim:
            return decision
        emergency = decision.action == ControlAction.EMERGENCY
        if emergency:
            # The car's share of the cut the emergency calls for, not of the
            # change to the ceiling. That is nothing at all once the ceiling is
            # at its floor, which left a car drawing 7 kW through an emergency
            # nobody else could answer, and far more than is called for when
            # the ceiling comes down from well above the import.
            if (
                self.ev_emergency_at is not None
                and now - self.ev_emergency_at < self.configuration.settle_time_s
            ):
                return decision  # The charger is still following the last cut.
            delta_w = -self.configuration.emergency_reduction_w
        else:
            delta_w = decision.desired_limit_w - self.import_actuator.commanded_w
        if delta_w == 0:
            return decision
        voltage_v = sample.raw_voltage_v
        ev_w = round(ev_ma / 1000 * voltage_v)
        halves = self.configuration.halves_each_change
        priority = "balanced" if halves else "ev"
        battery_floor_w = 0
        if sample.battery_status != "Charging":
            # The charge order settles a contest between two loads charging from
            # the grid. With the battery idle or discharging there is no contest:
            # an ordinary reduction lowers the ceiling alone and the inverter
            # covers it from the battery. Only an emergency may still cut the
            # car, because it is then the one load whose current moves the
            # voltage, and a restore goes back to the car first for the same
            # reason.
            if decision.action == ControlAction.REDUCING:
                return decision
            priority = "battery"
            battery_charge_w = 0
        elif not halves:
            others_w = -sample.grid_kw * 1_000 - ev_w - battery_charge_w
            battery_floor_w = self.sharing.cut_floor_w(
                battery_charge_w, self.import_actuator.commanded_w + delta_w - others_w
            )
        _, new_ev_w = allocate_import_step(
            delta_w,
            battery_w=battery_charge_w,
            battery_min_w=battery_floor_w,
            battery_max_w=max(battery_charge_w, self.configuration.maximum_import_w),
            ev_w=ev_w,
            ev_min_w=round(self.hypervolt_actuator.minimum_ma / 1000 * voltage_v),
            ev_max_w=round(self.hypervolt_actuator.maximum_ma / 1000 * voltage_v),
            priority=priority,
        )
        if new_ev_w == ev_w:
            return decision
        new_ev_ma = round(new_ev_w / voltage_v * 1000)
        unconfirmed_a = self.sharing.unconfirmed_a(ev_ma / 1000, now)
        if not halves and unconfirmed_a is not None and unconfirmed_a * 1000 < new_ev_ma:
            # This cut was worked out from the limit the charger last confirmed.
            # A lower one is on its way, and must not be replaced by a higher.
            new_ev_ma = round(unconfirmed_a * 1000)
            new_ev_w = round(unconfirmed_a * voltage_v)
        try:
            written, _ = self.hypervolt_actuator.command_ma(new_ev_ma, now, emergency=emergency)
        except HypervoltError:
            return decision
        if emergency:
            self.ev_emergency_at = now
        if written:
            self.sharing.note_command(now, new_ev_ma / 1000)
            self.car_cut_unlogged = not halves
        return replace(
            decision,
            reason=f"{decision.reason}; EV current adjusted towards {new_ev_w / 1_000:.2f} kW",
        )

    def _balance_ev_current(
        self,
        decision: ControlDecision,
        reading: Reading,
        sample: GridTelemetrySample,
        now: float,
    ) -> ControlDecision:
        """Move the car's current to the part the charge order gives it, when
        the voltage does not call for a cut. `ChargeSharing` has the rule."""
        assert self.hypervolt_actuator is not None and self.sharing is not None
        c = self.configuration
        ceiling_w = self.import_actuator.commanded_w
        if not c.import_enabled and ceiling_w < c.minimum_import_w:
            # Nothing here ever wrote this, and an inverter may hold 0 there for
            # no limit. Taken at its word it left no room for a car at all, and
            # one at its minimum was never raised.
            ceiling_w = c.maximum_import_w
        ev_ma = self.hypervolt_actuator.commanded_ma
        if (
            ev_ma is None
            or decision.filtered_voltage_v is None
            or decision.emergency
            or decision.action == ControlAction.SUSPENDED
            or sample.age_s > c.fresh_age_s
        ):
            return decision
        if decision.action == ControlAction.REDUCING:
            # The demand ceiling is in watts and the register in steps of 100. A
            # trim that rounds to nothing is decided again on every cycle, and
            # waiting for it to pass left the car where it was for good.
            resolution_w = self.import_actuator.resolution_w
            trimmed_w = round((decision.desired_limit_w or 0) / resolution_w) * resolution_w
            if not decision.allowance_trim or trimmed_w != ceiling_w:
                return decision
        state = self.hypervolt_actuator.client.state
        commanded_at = self.sharing.commanded_at
        # Until the charger has had time to follow, what it reports is what the
        # car drew before the command.
        measured = state.true_milli_amps is not None and (
            commanded_at is None or (state.updated_monotonic or 0) >= commanded_at + c.settle_time_s
        )
        battery_w = reading.battery_kw * 1_000
        if reading.battery_status != "Charging":
            battery_w = -battery_w if reading.battery_status == "Discharging" else 0.0
        target_v = self.controller.voltage_bounds_v[0] + c.safety_margin_v
        move = self.sharing.tick(
            SharingSample(
                now=now,
                ceiling_w=ceiling_w,
                import_w=-sample.grid_kw * 1_000,
                battery_w=battery_w,
                voltage_v=sample.raw_voltage_v,
                filtered_voltage_v=decision.filtered_voltage_v,
                clear_voltage_v=target_v + c.deadband_v,
                hold_voltage_v=target_v - c.deadband_v,
                sensitivity_v_per_kw=self.controller.sensitivity_v_per_kw,
                limit_a=ev_ma / 1000,
                draw_a=(state.true_milli_amps or 0) / 1000 if measured else None,
                settled=now >= self.controller.settle_until,
            )
        )
        if move is None:
            return decision
        amps, reason = move
        if not self._command_car(round(amps * 1000), sample, now):
            return decision
        raised = amps * 1000 > ev_ma
        if raised:
            self.controller.expect_car_to_rise()
        message = f"EV current {'raised' if raised else 'lowered'} to {amps:g} A; {reason}"
        self._event(decision, sample.grid_kw, None, None, message)
        if decision.mode == "import" and decision.desired_limit_w is not None:
            # One lever in a cycle, or neither effect could be told from the
            # other: raising or trimming the import limit waits for the next.
            # A cut for the voltage never gets this far.
            return replace(
                decision,
                action=ControlAction.HOLDING,
                desired_limit_w=ceiling_w,
                reason=f"{decision.reason}; {message}",
            )
        return replace(decision, reason=f"{decision.reason}; {message}")

    def _return_ev_current(
        self, decision: ControlDecision, sample: GridTelemetrySample, now: float
    ) -> ControlDecision:
        """Give a trimmed car its current back under `balanced` without a share.

        With the battery not charging from the grid nothing competes for the
        supply, so the car steps back towards its maximum while the voltage is
        clear of the import target. The controller only restores through the
        Solis ceiling, which stops at measured demand, so a car trimmed earlier
        used to stay trimmed for the rest of its session.
        """
        assert self.hypervolt_actuator is not None
        c = self.configuration
        maximum_ma = self.hypervolt_actuator.maximum_ma
        ev_ma = self.hypervolt_actuator.commanded_ma
        filtered = decision.filtered_voltage_v
        if (
            sample.battery_status == "Charging"
            or ev_ma is None
            or ev_ma >= maximum_ma
            or filtered is None
            or filtered <= self.controller.voltage_bounds_v[0] + c.safety_margin_v + c.deadband_v
            or decision.emergency
            or decision.action in (ControlAction.REDUCING, ControlAction.SUSPENDED)
            or sample.age_s > c.fresh_age_s
            or now < self.controller.settle_until
        ):
            return decision
        step_ma = round(c.increase_step_w / sample.raw_voltage_v * 1000)
        target_ma = min(maximum_ma, ev_ma + step_ma)
        if not self._command_car(target_ma, sample, now):
            return decision
        message = (
            f"EV current restored towards {target_ma / 1000:g} A; "
            "the battery is not charging from the grid"
        )
        self._event(decision, sample.grid_kw, None, None, message)
        return replace(decision, reason=f"{decision.reason}; {message}")

    def _command_car(self, milliamps: int, sample: GridTelemetrySample, now: float) -> bool:
        """Ask for a current between voltage-control actions; True if it was sent.
        The voltage controller then waits for it to settle like its own."""
        assert self.hypervolt_actuator is not None and self.sharing is not None
        try:
            written, _ = self.hypervolt_actuator.command_ma(milliamps, now)
        except HypervoltError:
            return False
        if written:
            self.sharing.note_command(now, milliamps / 1000)
            ceiling_w = self.import_actuator.commanded_w
            self.controller.command_applied(
                "import", ceiling_w, ceiling_w, sample.raw_voltage_v, now
            )
        return written

    def communication_unavailable(self) -> None:
        decision = self.controller.communication_unavailable()
        signature = (decision.state.value, decision.mode or "", decision.emergency)
        if signature != self.last_event_signature:
            self._event(decision, None, None)
            self.last_event_signature = signature

    def _event(
        self,
        decision: ControlDecision,
        grid_kw: float | None,
        limit_w: int | None,
        previous_limit_w: int | None = None,
        message: str | None = None,
    ) -> None:
        event = control_event(
            datetime.now().astimezone(), decision, grid_kw, limit_w, previous_limit_w, message
        )
        if self.history_store:
            self.history_store.record_event(event)
        self.events.appendleft(event)
        self.events_revision += 1

    def _charge_order_payload(self) -> dict[str, Any] | None:
        if self.sharing is None:
            return None
        first = self.sharing.first
        return {
            **self.configuration.charge_order(),
            # Who comes first now, which a battery level can change.
            "first": "shared" if first == "balanced" else first,
        }

    def stream_dict(self, now: float) -> dict[str, Any]:
        """One stream sample's control section; call it once per emitted sample.

        The configuration and the event log change rarely, yet together they
        were two thirds of every sample the menu-bar app decoded. Each goes out
        with the first sample and then only when it has changed.
        """
        decision = self.controller.decision
        if self.history_store and now - self.summary_updated_at >= 60:
            summary = self.history_store.daily_summary(datetime.now().astimezone())
            if summary is not None:
                self.summary = summary
            self.summary_updated_at = now
        result = decision.stream_dict()
        first_sample = self.streamed_events_revision is None
        if self.configuration_unsent:
            result["configuration"] = self.configuration_payload
            self.configuration_unsent = False
        result.update(
            {
                "voltage_source": "meter/PCC input register, raw PDU 33251",
                "estimated_voltage_sensitivity_v_per_kw": self.controller.sensitivity_v_per_kw,
                "import_demand_ceiling_w": self.controller.import_demand_ceiling_w,
                "import_actuator": self.import_actuator.diagnostics(now),
                "export_actuator": self.export_actuator.diagnostics(now),
                "export_write_validated": self.configuration.export_control_validated,
                "daily_summary": self.summary or None,
                "recovery_note": self.recovery_note,
                "ev_priority": self.configuration.ev_priority if self.hypervolt_actuator else None,
                # What a consumer may change on stdin without a restart.
                "live_settings": list(CHARGE_ORDER_FIELDS),
                "charge_order": self._charge_order_payload(),
                "ev_charging": (
                    self.hypervolt_actuator.client.state.is_charging(
                        now, self.configuration.ev_stale_age_s
                    )
                    if self.hypervolt_actuator
                    else None
                ),
                "hypervolt_actuator": (
                    self.hypervolt_actuator.diagnostics(now, self.controller.decision.raw_voltage_v)
                    if self.hypervolt_actuator
                    else None
                ),
                "ev_voltage_limits_active": self.ev_limits_active,
                "effective_minimum_voltage_v": self.controller.voltage_bounds_v[0],
                "effective_maximum_voltage_v": self.controller.voltage_bounds_v[1],
            }
        )
        # Like the event log, the plan goes out only when it changes: a new
        # refresh or a window boundary, not every sample of a six-hour window.
        self._charge_window()
        if self.window_schedule is None:
            if first_sample:
                result["octopus_schedule"] = None
        elif first_sample or self.octopus_revision != self.streamed_octopus_revision:
            c = self.configuration
            octopus = self.window_schedule.stream_dict(
                datetime.now(timezone.utc), c.octopus_lead_time_s
            )
            # Both bands, so the app can say what a charge changes and what it
            # returns to, before the window rather than only during it.
            octopus.update(
                {
                    "normal_minimum_voltage_v": c.minimum_voltage_v,
                    "normal_maximum_voltage_v": c.maximum_voltage_v,
                    "charge_minimum_voltage_v": max(c.minimum_voltage_v, c.ev_minimum_voltage_v),
                    "charge_maximum_voltage_v": min(c.maximum_voltage_v, c.ev_maximum_voltage_v),
                }
            )
            result["octopus_schedule"] = octopus
            self.streamed_octopus_revision = self.octopus_revision
        if first_sample or self.events_revision != self.streamed_events_revision:
            result["recent_events"] = list(self.events)
            self.streamed_events_revision = self.events_revision
        return result

    # The menu bar waits 15 s for the poller to leave and the hub 20 s.
    shutdown_retry_s = 6.0
    shutdown_attempts = 3

    def shutdown(self) -> list[str]:
        """Hand back every limit this program changed, then close.

        Wattlark's hub looks for "baseline restoration deferred" and "baseline
        restoration failed" in these messages to tell whether the household's
        limit is back, so keep the words.
        """
        messages: list[str] = []
        started = time.monotonic()
        left_reduced = False
        if self.initialised and any(each.outstanding for _, each in self._actuators()):
            self.raise_rule = "out"
            # One retry: a dead link must not use up the time allowed to leave.
            self.client.limit_retries(1)
        for mode, actuator in self._actuators() if self.initialised else ():
            for attempt in range(1, self.shutdown_attempts + 1):
                if not actuator.outstanding:
                    break
                try:
                    changed, message = actuator.restore(time.monotonic())
                    change = actuator.consume_external_change()
                    if change is not None and self.journal_value is not None:
                        self._record(
                            self.journal.adopt_external,
                            self.journal_value,
                            mode,
                            change[1],
                            datetime.now().astimezone().isoformat(timespec="seconds"),
                        )
                    if changed or "external modification" in message:
                        messages.append(f"{mode}: {message}")
                    break
                except Exception as exc:
                    deferred = isinstance(exc, WriteDeferred)
                    if isinstance(exc, WriteNotTaken):
                        deferred = attempt == self.shutdown_attempts
                    if (
                        not deferred
                        and attempt < self.shutdown_attempts
                        and time.monotonic() - started < self.shutdown_retry_s
                    ):
                        # Longer for one that may only be slow to show.
                        time.sleep(1.0 if isinstance(exc, WriteNotTaken) else 0.5)
                        continue
                    left_reduced = True
                    messages.append(
                        f"{mode}: baseline restoration {'deferred' if deferred else 'failed'}: "
                        f"{exc}; the limit is left at {actuator.commanded_w / 1_000:g} kW and "
                        "the next start will return it to "
                        f"{(actuator.baseline_raw or 0) * actuator.resolution_w / 1_000:g} kW"
                    )
                    break
        if self.locked_export_debt:
            left_reduced = True
            messages.append(f"export: baseline restoration deferred: {self.locked_export_debt}")
        if not self.initialised:
            messages.extend(unrecovered_limits(self.journal))
        # Not after a stop that landed between start-up's journal record and the
        # end of start-up: nothing above has looked at the limits then. Marked
        # clean, the next start would take a reduced one for the household's.
        if self.initialised and self.journal_value is not None and not left_reduced:
            try:
                self.journal.mark_clean(
                    self.journal_value,
                    datetime.now().astimezone().isoformat(timespec="seconds"),
                )
            except JournalError as exc:
                messages.append(f"journal clean-shutdown update failed: {exc}")
        if self.hypervolt_actuator is not None:
            messages.append(
                "hypervolt: charging current left at its last commanded value; "
                "no baseline restore for this device"
            )
        if self.history_store:
            self.history_store.close()
        self.journal.close()
        return messages


class Recorder:
    """Append successful samples to CSV and/or JSONL and restore recent history."""

    CSV_FIELDS = (
        "timestamp",
        "grid_voltage_v",
        "inverter_temperature_c",
        "inverter_status_code",
        "inverter_status",
        "battery_soc_percent",
        "house_load_kw",
        "battery_kw",
        "battery_status",
        "grid_kw",
        "grid_status",
        "pv_kw",
        "pv_today_kwh",
        "alarms",
        "latency_ms",
    )

    def __init__(self, csv_path: Path | None, jsonl_path: Path | None):
        self.csv_path = csv_path
        self.jsonl_path = jsonl_path
        self.csv_file: IO[str] | None = None
        self.csv_writer: csv.DictWriter | None = None
        self.jsonl_file: IO[str] | None = None
        try:
            if csv_path:
                self._check_parent(csv_path)
                new_file = not csv_path.exists() or csv_path.stat().st_size == 0
                if not new_file:
                    self._validate_csv_header(csv_path)
                self.csv_file = open(  # noqa: SIM115 -- closed by close()
                    csv_path, "a", encoding="utf-8", newline="", opener=self._private_opener
                )
                self.csv_writer = csv.DictWriter(self.csv_file, fieldnames=self.CSV_FIELDS)
                if new_file:
                    self.csv_writer.writeheader()
                    self.csv_file.flush()
            if jsonl_path:
                self._check_parent(jsonl_path)
                self.jsonl_file = open(  # noqa: SIM115 -- closed by close()
                    jsonl_path, "a", encoding="utf-8", opener=self._private_opener
                )
        except OSError as exc:
            self.close()
            raise RecordingError(f"cannot open recording file: {exc}") from exc

    @staticmethod
    def _private_opener(path: str, flags: int) -> int:
        """Create recordings readable only by their owner.

        A half-second power trace shows when a house is empty and what is
        running in it. The mode applies at creation, so an existing file keeps
        whatever the user chose.
        """
        return os.open(path, flags, 0o600)

    @staticmethod
    def _check_parent(path: Path) -> None:
        if not path.parent.exists():
            raise OSError(f"parent directory does not exist: {path.parent}")

    @classmethod
    def _validate_csv_header(cls, path: Path) -> None:
        with path.open(encoding="utf-8", newline="") as source:
            header = next(csv.reader(source), [])
        if tuple(header) != cls.CSV_FIELDS:
            raise OSError(
                f"existing CSV has an incompatible header: {path}; choose a new recording file"
            )

    @staticmethod
    def _record(reading: Reading, health: ConnectionHealth, timestamp: datetime) -> dict[str, Any]:
        return {
            "timestamp": timestamp.isoformat(timespec="seconds"),
            "grid_voltage_v": reading.voltage,
            "inverter_temperature_c": reading.inverter_temperature_c,
            "inverter_status_code": reading.inverter_status_code,
            "inverter_status": reading.inverter_status,
            "battery_soc_percent": reading.state_of_charge,
            "house_load_kw": reading.house_load_kw,
            "battery_kw": reading.battery_kw,
            "battery_status": reading.battery_status,
            "grid_kw": reading.grid_kw,
            "grid_status": reading.grid_status,
            "pv_kw": reading.pv_kw,
            "pv_today_kwh": reading.pv_today_kwh,
            "alarms": "; ".join(alarm.display() for alarm in reading.alarms),
            "latency_ms": round(health.latency_ms, 1),
        }

    def write(self, reading: Reading, health: ConnectionHealth, timestamp: datetime) -> None:
        record = self._record(reading, health, timestamp)
        try:
            if self.csv_writer and self.csv_file:
                self.csv_writer.writerow(
                    {key: "" if value is None else value for key, value in record.items()}
                )
                self.csv_file.flush()
            if self.jsonl_file:
                self.jsonl_file.write(json.dumps(record, separators=(",", ":")) + "\n")
                self.jsonl_file.flush()
        except (OSError, csv.Error) as exc:
            raise RecordingError(f"cannot write recording: {exc}") from exc

    def load_history(self, now: float) -> deque[tuple[float, Reading]]:
        path = self.csv_path or self.jsonl_path
        if not path or not path.exists() or path.stat().st_size == 0:
            return deque()
        history: deque[tuple[float, Reading]] = deque()
        cutoff = now - HISTORY_SECONDS
        is_csv = path == self.csv_path
        try:
            lines = self._tail_lines(path, cutoff, is_csv)
            records: Any
            if is_csv:
                records = csv.DictReader(lines, fieldnames=self.CSV_FIELDS)
            else:
                records = self._json_records(lines)
            self._restore_records(records, history, cutoff)
        except (OSError, csv.Error) as exc:
            raise RecordingError(f"cannot restore history from {path}: {exc}") from exc
        return history

    @staticmethod
    def _json_records(lines: list[str]) -> Iterator[dict[str, Any]]:
        """Yield parseable records, skipping any that are not.

        A recording interrupted mid-write leaves a truncated final line. Raising
        for it made a power cut during one run stop every run afterwards.
        """
        for line in lines:
            try:
                record = json.loads(line)
            except json.JSONDecodeError:
                continue
            if isinstance(record, dict):
                yield record

    @classmethod
    def _tail_lines(cls, path: Path, cutoff: float, is_csv: bool) -> list[str]:
        """Return the trailing lines that can still hold samples after `cutoff`.

        Recordings are append-only and grow by roughly 17 MB (CSV) or 58 MB
        (JSONL) a day at the default interval, so reading the whole file to
        recover six hours makes startup scale with uptime. Walking backwards
        in chunks keeps the read proportional to the window instead.
        """
        size = path.stat().st_size
        position = size
        buffer = b""
        reached_start = False
        timestamped = False
        with path.open("rb") as source:
            while True:
                if position == 0:
                    reached_start = True
                    break
                step = min(HISTORY_READ_CHUNK, position)
                position -= step
                source.seek(position)
                buffer = source.read(step) + buffer
                # Until the file start is reached the first line is a fragment,
                # so the second is the oldest one safe to timestamp.
                complete = buffer.split(b"\n")[1:]
                if complete:
                    oldest = cls._record_timestamp(cls._decode(complete[0]), is_csv)
                    if oldest is not None:
                        timestamped = True
                        if oldest < cutoff:
                            break
                # A file this large with no readable timestamp anywhere in it is
                # not a recording, and walking to its start defeats the point of
                # reading backwards. A dense but valid recording keeps going,
                # because a short interval can legitimately fill the window.
                if not timestamped and size - position >= HISTORY_READ_LIMIT:
                    break

        lines = [cls._decode(line) for line in buffer.split(b"\n")]
        if not reached_start:
            lines = lines[1:]
        lines = [line for line in lines if line.strip()]
        if reached_start and is_csv and lines and lines[0].startswith(f"{cls.CSV_FIELDS[0]},"):
            lines = lines[1:]
        return lines

    @staticmethod
    def _decode(line: bytes) -> str:
        # csv.writer emits CRLF; splitting on newlines alone leaves the CR.
        return line.decode("utf-8", "replace").rstrip("\r")

    @staticmethod
    def _record_timestamp(line: str, is_csv: bool) -> float | None:
        """Timestamp of one recorded line, or None when it cannot be read."""
        try:
            if is_csv:
                fields = next(csv.reader([line]))
                value: Any = fields[0]
            else:
                value = json.loads(line)["timestamp"]
            return datetime.fromisoformat(str(value)).timestamp()
        except (StopIteration, IndexError, KeyError, TypeError, ValueError, csv.Error):
            return None

    @staticmethod
    def _restore_records(
        records: Any, history: deque[tuple[float, Reading]], cutoff: float
    ) -> None:
        for record in records:
            try:
                sampled_at = datetime.fromisoformat(str(record["timestamp"])).timestamp()
                if sampled_at < cutoff:
                    continue
                history.append((sampled_at, for_history(reading_from_record(record))))
            except (KeyError, TypeError, ValueError):
                continue

    def close(self) -> None:
        if self.csv_file:
            self.csv_file.close()
            self.csv_file = None
        if self.jsonl_file:
            self.jsonl_file.close()
            self.jsonl_file = None


ALARM_SEVERITIES = {code: severity for code, _, severity in INVERTER_FAULTS.values()}


def severity_for_code(code: str) -> str:
    """Recover an alarm's severity when restoring it from a recording.

    Recordings carry only the code and message, so the severity that drives the
    fault banner has to be looked back up instead of defaulting to a warning.
    """
    if code in ALARM_SEVERITIES:
        return ALARM_SEVERITIES[code]
    return "fault" if code.startswith("BMS") else "warning"


def optional_float(value: Any) -> float | None:
    return None if value in (None, "") else float(value)


def reading_from_record(record: dict[str, Any]) -> Reading:
    alarm_text = str(record.get("alarms", ""))
    restored_alarms = tuple(
        Alarm(
            part.split(" ", 1)[0],
            part.split(" ", 1)[1] if " " in part else "",
            severity_for_code(part.split(" ", 1)[0]),
        )
        for part in alarm_text.split("; ")
        if part
    )
    return Reading(
        voltage=float(record["grid_voltage_v"]),
        inverter_temperature_c=float(record["inverter_temperature_c"]),
        inverter_status_code=int(record["inverter_status_code"]),
        inverter_status=str(record["inverter_status"]),
        state_of_charge=int(record["battery_soc_percent"]),
        house_load_kw=float(record["house_load_kw"]),
        battery_kw=float(record["battery_kw"]),
        battery_status=str(record["battery_status"]),
        grid_kw=float(record["grid_kw"]),
        grid_status=str(record["grid_status"]),
        alarms=restored_alarms,
        pv_kw=optional_float(record.get("pv_kw")),
        pv_today_kwh=optional_float(record.get("pv_today_kwh")),
    )


class Palette:
    """ANSI colours, disabled automatically for redirected output or --no-colour."""

    def __init__(self, enabled: bool):
        self.enabled = enabled

    def apply(self, code: str, text: str) -> str:
        return f"\033[{code}m{text}\033[0m" if self.enabled else text

    def title(self, text: str) -> str:
        return self.apply("1;36", text)

    def good(self, text: str) -> str:
        return self.apply("1;32", text)

    def warn(self, text: str) -> str:
        return self.apply("1;33", text)

    def bad(self, text: str) -> str:
        return self.apply("1;31", text)

    def dim(self, text: str) -> str:
        return self.apply("2", text)


def bar(value: float, maximum: float, width: int, palette: Palette, colour: str) -> str:
    filled = max(0, min(width, round((abs(value) / maximum) * width)))
    return palette.apply(colour, "█" * filled + "·" * (width - filled))


def for_history(reading: Reading) -> Reading:
    """Drop the alarm list before retaining a sample for the graphs.

    The graphs only ever read voltage, temperature, PV, load and the two flows.
    An inverter reporting every fault bit produced a fresh 80-alarm tuple every
    poll, and six hours of those cost 452 MB instead of 11 MB.
    """
    return reading if not reading.alarms else replace(reading, alarms=())


def battery_flow(reading: Reading) -> float:
    if reading.battery_status == "Discharging":
        return reading.battery_kw
    if reading.battery_status == "Charging":
        return -reading.battery_kw
    return 0.0


def sparkline(values: list[float], width: int) -> tuple[str, float, float]:
    """Downsample retained history into a fixed-width Unicode line graph."""
    if not values:
        return " " * width, 0.0, 0.0
    low, high = min(values), max(values)
    if len(values) == 1:
        sampled = values * width
    elif len(values) < width:
        sampled = []
        for column in range(width):
            position = column * (len(values) - 1) / (width - 1)
            left = int(position)
            right = min(left + 1, len(values) - 1)
            fraction = position - left
            sampled.append(values[left] + (values[right] - values[left]) * fraction)
    else:
        sampled = []
        for column in range(width):
            start = column * len(values) // width
            end = max(start + 1, (column + 1) * len(values) // width)
            bucket = values[start:end]
            sampled.append(sum(bucket) / len(bucket))
    if high == low:
        graph = SPARK_LEVELS[len(SPARK_LEVELS) // 2] * len(sampled)
    else:
        graph = "".join(
            SPARK_LEVELS[
                min(
                    len(SPARK_LEVELS) - 1,
                    round((value - low) / (high - low) * (len(SPARK_LEVELS) - 1)),
                )
            ]
            for value in sampled
        )
    return graph, low, high


def format_duration(seconds: float) -> str:
    elapsed = max(0, int(seconds))
    hours, remainder = divmod(elapsed, 3600)
    minutes, seconds = divmod(remainder, 60)
    return f"{hours:d}:{minutes:02d}:{seconds:02d}"


def history_window_label(
    history: deque[tuple[float, Reading]], started_at: float, now: float
) -> str:
    if history and history[0][0] < started_at - 1:
        return f"restored · last {format_duration(min(HISTORY_SECONDS, now - history[0][0]))}"
    return f"since launch {format_duration(now - started_at)}"


def history_row(
    label: str,
    values: list[float],
    width: int,
    unit: str,
    palette: Palette,
    colour: str,
    decimals: int = 1,
) -> str:
    if not values:
        return f" {label:<10} {' ' * width}  unavailable"
    graph, low, high = sparkline(values, width)
    return (
        f" {label:<10} {palette.apply(colour, graph)}  "
        f"{low:.{decimals}f}…{high:.{decimals}f} {unit}"
    )


def fit(variants: list[str], width: int) -> str:
    """Return the first variant that fits, else the last one truncated.

    Every other dashboard row is sized from the terminal width; these were not,
    so at the common 80 columns the status line wrapped and pushed the footer
    out of the fixed-height redraw.
    """
    for variant in variants:
        if len(variant) <= width:
            return variant
    last = variants[-1]
    return last if width < 2 else last[: width - 1] + "…"


def health_state(health: ConnectionHealth) -> str:
    """Describe the connection from the counters rather than assuming it is up."""
    if health.consecutive_failures == 0:
        return "Connection OK"
    if health.successful_polls == 0:
        return "No reading yet"
    return f"Connection failing ({health.consecutive_failures} in a row)"


def health_variants(age: float, health: ConnectionHealth) -> list[str]:
    """Connection summaries from most to least verbose."""
    rejected = f" · rejected {health.rejected_samples}" if health.rejected_samples else ""
    short_rejected = f" · rej {health.rejected_samples}" if health.rejected_samples else ""
    state = health_state(health)
    return [
        (
            f"{state} · last sample {age:.1f}s ago · {health.latency_ms:.0f} ms · "
            f"failures {health.total_failures} ({health.consecutive_failures} consecutive) · "
            f"reconnects {health.reconnects}{rejected}"
        ),
        (
            f"{state} · {age:.1f}s ago · {health.latency_ms:.0f} ms · "
            f"failures {health.total_failures}/{health.consecutive_failures} · "
            f"reconnects {health.reconnects}{short_rejected}"
        ),
        (
            f"{'OK' if health.consecutive_failures == 0 else 'FAILING'} · {age:.0f}s · "
            f"{health.latency_ms:.0f}ms · fail {health.total_failures} · "
            f"rec {health.reconnects}{short_rejected}"
        ),
    ]


class HistoryGraphs:
    """The dashboard's history rows, not redrawn when nothing in them can show.

    With six hours kept, reading every sample again for every frame was nearly
    all of the dashboard's work, on the thread that polls and controls. A column
    then covers minutes, so the rows are kept for `refresh_s`. While there are
    fewer than `few` samples each still shows, and drawing them costs little.
    """

    refresh_s = 10.0
    few = 2000

    def __init__(self) -> None:
        self.kept: list[str] = []
        self.kept_for: tuple[int, bool] | None = None
        self.drawn_at = -math.inf

    def rows(
        self, history: deque[tuple[float, Reading]], pv: bool, width: int, palette: Palette
    ) -> list[str]:
        now = time.monotonic()
        if (
            len(history) < self.few
            or self.kept_for != (width, pv)
            or now - self.drawn_at >= self.refresh_s
        ):
            self.kept = self._draw([item for _, item in history], pv, width, palette)
            self.kept_for = (width, pv)
            self.drawn_at = now
        return self.kept

    @staticmethod
    def _draw(readings: list[Reading], pv: bool, width: int, palette: Palette) -> list[str]:
        generation = [item.pv_kw for item in readings if item.pv_kw is not None] if pv else []
        series: list[tuple[str, list[float], str, str, int]] = [
            ("Voltage", [item.voltage for item in readings], "V", "1;36", 1),
            ("Inv temp", [item.inverter_temperature_c for item in readings], "°C", "1;33", 1),
            *([("PV", generation, "kW", "1;32", 2)] if pv else []),
            ("House load", [item.house_load_kw for item in readings], "kW", "1;35", 2),
            ("Battery", [battery_flow(item) for item in readings], "kW", "1;34", 2),
            ("Grid", [item.grid_kw for item in readings], "kW", "1;33", 2),
        ]
        return [
            history_row(label, values, width, unit, palette, colour, decimals)
            for label, values, unit, colour, decimals in series
        ]


def render(
    reading: Reading,
    device: DeviceInfo,
    health: ConnectionHealth,
    args: argparse.Namespace,
    palette: Palette,
    error: str | None,
    history: deque[tuple[float, Reading]],
    started_at: float,
    graphs: HistoryGraphs | None = None,
) -> str:
    columns = shutil.get_terminal_size(fallback=(100, 30)).columns
    chart_width = max(12, min(42, columns - 47))
    history_width = max(12, min(48, columns - 37))
    line = "─" * max(30, min(columns - 1, 96))
    timestamp = datetime.now().strftime("%H:%M:%S")
    now = time.time()
    battery_colour = "1;32" if reading.battery_status == "Discharging" else "1;34"
    grid_colour = "1;36" if reading.grid_status == "Exporting" else "1;33"
    status_is_bad = (
        reading.inverter_status_code >= 0x1000 and reading.inverter_status_code != 0x1004
    )
    status_text = (
        palette.bad(reading.inverter_status)
        if status_is_bad
        else palette.good(reading.inverter_status)
    )
    target_variants = [
        f"{args.host}:{args.port}  slave {args.slave}",
        f"{args.host}:{args.port}",
    ]
    target = fit(target_variants, max(8, columns - 24))
    rows = [
        f"{palette.title('SOLIS LIVE')}  {palette.dim(target)}  {palette.dim(timestamp)}",
        f" {palette.dim(fit([device.display()], columns - 2))}",
        f" Status         {status_text}  {palette.dim(f'(0x{reading.inverter_status_code:04X})')}",
    ]
    if reading.alarms:
        alarm_text = " · ".join(alarm.display() for alarm in reading.alarms)
        has_fault = any(alarm.severity == "fault" for alarm in reading.alarms)
        banner = palette.bad if has_fault else palette.warn
        label = "ALARMS" if has_fault else "WARNINGS"
        rows.append(
            f" {banner(label)}{' ' * (15 - len(label))}"
            f"{banner(alarm_text[: max(20, columns - 18)])}"
        )
    rows.extend(
        [
            line,
            f" Grid voltage   {reading.voltage:6.1f} V   {bar(reading.voltage, 260, chart_width, palette, '1;36')}",
            f" Inverter temp  {reading.inverter_temperature_c:6.1f} °C  {bar(reading.inverter_temperature_c, 100, chart_width, palette, '1;33')}",
            f" Battery SoC    {reading.state_of_charge:6d} %   {bar(reading.state_of_charge, 100, chart_width, palette, '1;32')}",
            line,
        ]
    )
    if args.pv and reading.pv_kw is not None:
        rows.append(
            f" PV generation  {reading.pv_kw:6.2f} kW  {bar(reading.pv_kw, args.inverter_max_kw, chart_width, palette, '1;32')}  today {reading.pv_today_kwh or 0:.1f} kWh"
        )
    rows.extend(
        [
            f" House load     {reading.house_load_kw:6.2f} kW  {bar(reading.house_load_kw, args.inverter_max_kw, chart_width, palette, '1;35')}",
            f" Battery        {reading.battery_kw:6.2f} kW  {bar(reading.battery_kw, args.inverter_max_kw, chart_width, palette, battery_colour)} {palette.good(reading.battery_status) if reading.battery_status != 'Idle' else palette.dim('Idle')}",
            f" Grid           {abs(reading.grid_kw):6.2f} kW  {bar(reading.grid_kw, args.grid_max_kw, chart_width, palette, grid_colour)} {palette.apply(grid_colour, reading.grid_status) if reading.grid_status != 'Idle' else palette.dim('Idle')}",
            line,
            f" {palette.title('HISTORY')}  {palette.dim(f'{history_window_label(history, started_at, now)} · 6h maximum')}",
            *(graphs or HistoryGraphs()).rows(history, args.pv, history_width, palette),
            line,
        ]
    )
    age = now - health.last_success_at if health.last_success_at is not None else 0
    health_text = fit(health_variants(age, health), columns - 1)
    rows.append(palette.good(f" {health_text}") if not error else palette.warn(f" {health_text}"))
    recording = []
    if args.csv:
        recording.append(f"CSV {args.csv}")
    if args.jsonl:
        recording.append(f"JSONL {args.jsonl}")
    footer = (
        f"Bars: inverter {args.inverter_max_kw:g} kW · grid {args.grid_max_kw:g} kW · "
        f"fast {args.interval:g}s · slow {args.slow_interval:g}s"
    )
    if recording:
        footer += " · recording " + ", ".join(recording)
    footer_variants = [f"{footer}. Ctrl-C to quit.", footer]
    rows.append(palette.dim(f" {fit(footer_variants, columns - 1)}"))
    if error:
        rows.append(palette.warn(f" {fit([f'Last poll failed: {error}'], columns - 1)}"))
    return "\n".join(rows)


def print_once(reading: Reading, device: DeviceInfo, health: ConnectionHealth) -> None:
    print(f"model_code={device.model_code}")
    print(f"dsp_version={device.dsp_version}")
    print(f"hmi_version={device.hmi_version}")
    print(f"protocol_version={device.protocol_version}")
    print(f"inverter_status={reading.inverter_status}")
    print(f"inverter_status_code=0x{reading.inverter_status_code:04X}")
    print(f"alarms={'; '.join(alarm.display() for alarm in reading.alarms)}")
    print(f"grid_voltage_v={reading.voltage:.1f}")
    if reading.meter_voltage_v is not None:
        print(f"meter_voltage_v={reading.meter_voltage_v:.1f}")
    print(f"inverter_temperature_c={reading.inverter_temperature_c:.1f}")
    print(f"battery_soc_percent={reading.state_of_charge}")
    print(f"house_load_kw={reading.house_load_kw:.2f}")
    print(f"battery_status={reading.battery_status}")
    print(f"battery_kw={reading.battery_kw:.2f}")
    print(f"grid_status={reading.grid_status}")
    print(f"grid_kw={reading.grid_kw:.2f}")
    if reading.pv_kw is not None:
        print(f"pv_kw={reading.pv_kw:.2f}")
        if reading.pv_today_kwh is not None:
            print(f"pv_today_kwh={reading.pv_today_kwh:.1f}")
    print(f"poll_latency_ms={health.latency_ms:.1f}")


def stream_payload(
    reading: Reading,
    device: DeviceInfo,
    health: ConnectionHealth,
    error: str | None,
    timestamp: datetime,
    voltage_control: dict[str, Any] | None = None,
    cadence: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Return the versioned JSON contract consumed by the menu-bar app."""
    sampled_at = timestamp.isoformat(timespec="milliseconds")
    age = None
    if health.last_success_at is not None:
        age = max(0.0, timestamp.timestamp() - health.last_success_at)
    return {
        "schema_version": STREAM_SCHEMA_VERSION,
        "timestamp": sampled_at,
        "device": {
            "model_code": device.model_code,
            "dsp_version": device.dsp_version,
            "hmi_version": device.hmi_version,
            "protocol_version": device.protocol_version,
            "type_definition": device.type_definition,
            "profile_validated": device.profile_validated,
            "remote_dispatch_supported": device.remote_dispatch_supported,
            "remote_dispatch_version": device.remote_dispatch_version,
        },
        "reading": {
            "grid_voltage_v": reading.voltage,
            "meter_voltage_v": reading.meter_voltage_v,
            "inverter_temperature_c": reading.inverter_temperature_c,
            "inverter_status_code": reading.inverter_status_code,
            "inverter_status": reading.inverter_status,
            "battery_soc_percent": reading.state_of_charge,
            "house_load_kw": reading.house_load_kw,
            "battery_kw": reading.battery_kw,
            "battery_flow_kw": battery_flow(reading),
            "battery_status": reading.battery_status,
            "grid_kw": reading.grid_kw,
            "grid_status": reading.grid_status,
            "pv_kw": reading.pv_kw,
            "pv_today_kwh": reading.pv_today_kwh,
            "alarms": [
                {
                    "code": alarm.code,
                    "message": alarm.message,
                    "severity": alarm.severity,
                }
                for alarm in reading.alarms
            ],
        },
        "health": {
            "last_sample_age_s": round(age, 3) if age is not None else None,
            "latency_ms": round(health.latency_ms, 1),
            "successful_polls": health.successful_polls,
            "total_failures": health.total_failures,
            "consecutive_failures": health.consecutive_failures,
            "reconnects": health.reconnects,
            "rejected_samples": health.rejected_samples,
        },
        "voltage_control": voltage_control,
        "cadence": cadence,
        "error": error,
    }


def print_stream_json(
    reading: Reading,
    device: DeviceInfo,
    health: ConnectionHealth,
    error: str | None,
    voltage_control: dict[str, Any] | None = None,
    cadence: dict[str, Any] | None = None,
) -> None:
    payload = stream_payload(
        reading,
        device,
        health,
        error,
        datetime.now().astimezone(),
        voltage_control,
        cadence,
    )
    print(json.dumps(payload, separators=(",", ":")), flush=True)


class AttentionChannel:
    """Learn from stdin whether anyone is looking at the stream.

    The menu-bar app writes ``attention on`` when its popover opens and
    ``attention off`` when it closes. The poller waits on stdin instead of
    sleeping between polls, so an opened popover is answered with a poll at
    once rather than at the end of an idle interval. Without a readable stdin,
    or once it closes, attention is assumed and the cadence never slows.

    A Wattlark hub also writes ``charge-order`` and one or more settings, such
    as ``ev_priority=battery battery_first_kw=3``, to change who gets the grid
    power without restarting the poller. ``ev-priority battery|ev|balanced`` is
    the older form, for the order alone. The requests wait in
    `charge_order_requests` until the main loop applies them in turn.
    """

    def __init__(self, stream: IO[str] | None):
        self.attention = True
        self.charge_order_requests: list[str] = []
        self.descriptor: int | None = None
        self.pending = b""
        if stream is not None:
            try:
                self.descriptor = stream.fileno()
            except (OSError, ValueError):
                self.descriptor = None

    def wait(self, seconds: float) -> None:
        """Sleep for `seconds`, or until an attention change arrives."""
        deadline = time.monotonic() + seconds
        while self.descriptor is not None:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                return
            try:
                ready, _, _ = select.select([self.descriptor], [], [], remaining)
                chunk = os.read(self.descriptor, 4096) if ready else None
            except (OSError, ValueError):
                self.descriptor = None
                break
            if chunk is None:
                return
            if not chunk:
                self.descriptor = None
                break
            if self._consume(chunk):
                return
        remaining = deadline - time.monotonic()
        if remaining > 0:
            time.sleep(remaining)

    def _consume(self, chunk: bytes) -> bool:
        """Apply complete lines; True when something needs acting on now."""
        self.pending += chunk
        changed = False
        while b"\n" in self.pending:
            line, _, self.pending = self.pending.partition(b"\n")
            words = line.decode("utf-8", "replace").split()
            if len(words) == 2 and words[0] == "attention" and words[1] in ("on", "off"):
                attention = words[1] == "on"
                changed = changed or attention != self.attention
                self.attention = attention
            elif len(words) == 2 and words[0] == "ev-priority" and words[1] in EV_PRIORITIES:
                self.charge_order_requests.append(f"ev_priority={words[1]}")
                changed = True
            elif words and words[0] == "charge-order":
                self.charge_order_requests.append(" ".join(words[1:]))
                changed = True
        if len(self.pending) > 4096:
            self.pending = b""
        return changed


HOSTNAME_LABEL = re.compile(r"^(?!-)[A-Za-z0-9-]{1,63}(?<!-)$")


def is_valid_host(value: str) -> bool:
    """Accept an IP literal or a DNS/mDNS hostname, reject URLs and rubbish.

    Data loggers are commonly reached by name on a DHCP network, so an
    IP-literal-only check turned a routine setup into a lookup exercise.
    """
    try:
        ipaddress.ip_address(value)
        return True
    except ValueError:
        pass
    candidate = value.rstrip(".")
    if not candidate or len(candidate) > 253:
        return False
    return all(HOSTNAME_LABEL.match(label) for label in candidate.split("."))


class PollerArgumentError(ValueError):
    """A command line solis-poll would refuse, reported instead of exiting."""


class _CheckingParser(argparse.ArgumentParser):
    def error(self, message: str) -> NoReturn:
        raise PollerArgumentError(message)


# How each part of the charge order is read, on the command line and on stdin.
CHARGE_ORDER_TYPES: dict[str, Callable[[str], Any]] = {
    "ev_priority": str,
    "battery_first_kw": float,
    "battery_first_until_percent": int,
    "ev_first_kw": float,
    "ev_share_percent": int,
}


def parse_charge_order(request: str) -> dict[str, Any]:
    """Read ``key=value`` pairs, each key at most once. Ranges are checked by
    `DynamicVoltageConfiguration.validate`, as they are for the flags."""
    changes: dict[str, Any] = {}
    for word in request.split():
        key, _, value = word.partition("=")
        if key not in CHARGE_ORDER_TYPES:
            raise ValueError(f"{key[:40]!r} is not part of the charge order")
        if key in changes:
            raise ValueError(f"{key} is given twice")
        try:
            changes[key] = CHARGE_ORDER_TYPES[key](value)
        except ValueError:
            raise ValueError(f"{key} cannot be {value[:40]!r}") from None
    if not changes:
        raise ValueError("no setting is named")
    return changes


def build_parser(
    parser_class: type[argparse.ArgumentParser] = argparse.ArgumentParser,
) -> argparse.ArgumentParser:
    parser = parser_class(description=__doc__)
    parser.add_argument("--version", action="version", version=f"%(prog)s {VERSION}")
    parser.add_argument("--host", required=True, help="inverter data-logger IP address (required)")
    parser.add_argument("--port", type=int, default=502, help="Modbus TCP port (default: 502)")
    parser.add_argument("--slave", type=int, default=1, help="Modbus slave/unit ID (default: 1)")
    parser.add_argument(
        "--interval", type=float, default=0.5, help="fast poll interval in seconds (default: 0.5)"
    )
    parser.add_argument(
        "--slow-interval",
        type=float,
        default=10,
        help="temperature/status poll interval in seconds (default: 10)",
    )
    parser.add_argument(
        "--idle-interval",
        type=float,
        help=(
            "with --stream-json, poll interval while the consumer reports no attention "
            "and dynamic control is idle (default: same as --interval)"
        ),
    )
    parser.add_argument(
        "--timeout", type=float, default=3, help="Modbus timeout in seconds (default: 3)"
    )
    parser.add_argument(
        "--inverter-max-kw", type=float, default=10, help="inverter/PV bar full scale (default: 10)"
    )
    parser.add_argument(
        "--grid-max-kw", type=float, default=23, help="grid bar full scale (default: 23)"
    )
    parser.add_argument(
        "--pv", action="store_true", help="enable PV power, daily energy and history (default: off)"
    )
    parser.add_argument(
        "--meter-voltage",
        action="store_true",
        help="read meter/PCC voltage from raw input-register PDU address 33251",
    )
    parser.add_argument(
        "--dynamic-voltage-control",
        action="store_true",
        help="enable closed-loop voltage control and authorised import-limit writes",
    )
    parser.add_argument(
        "--dynamic-import-control",
        action=argparse.BooleanOptionalAction,
        default=True,
        help="allow import regulation when dynamic control is enabled (default: enabled)",
    )
    parser.add_argument(
        "--dynamic-export-control",
        action="store_true",
        help="request export regulation (blocked until installation validation)",
    )
    parser.add_argument("--minimum-voltage", type=float, default=215.0)
    parser.add_argument("--maximum-voltage", type=float, default=258.0)
    parser.add_argument("--voltage-safety-margin", type=float, default=1.5)
    parser.add_argument("--voltage-deadband", type=float, default=0.75)
    parser.add_argument("--maximum-import-kw", type=float, default=14.0)
    parser.add_argument(
        "--import-headroom-kw",
        type=float,
        default=2.0,
        help="maximum unused import allowance above measured grid demand (default: 2)",
    )
    parser.add_argument(
        "--maximum-export-kw",
        type=float,
        default=10.0,
        help="the inverter's rated export power: the most the export limit is ever raised to",
    )
    parser.add_argument(
        "--export-headroom-kw",
        type=float,
        default=1.0,
        help=(
            "most the export limit is held above what is actually being exported, so a "
            "sudden drop in house load cannot jump export past it (default: 1)"
        ),
    )
    parser.add_argument("--site-export-permission-kw", type=float, default=10.0)
    parser.add_argument("--increase-step-w", type=int, default=200)
    parser.add_argument("--reduction-step-w", type=int, default=500)
    parser.add_argument("--near-limit-reduction-w", type=int, default=1000)
    parser.add_argument("--emergency-reduction-w", type=int, default=2000)
    parser.add_argument("--control-settle-time", type=float, default=5.0)
    parser.add_argument("--control-activation-delay", type=float, default=5.0)
    parser.add_argument("--control-deactivation-delay", type=float, default=10.0)
    parser.add_argument("--import-activation-kw", type=float, default=1.0)
    parser.add_argument("--export-activation-kw", type=float, default=0.5)
    parser.add_argument("--minimum-write-interval", type=float, default=5.0)
    parser.add_argument("--control-journal", type=Path)
    parser.add_argument(
        "--export-control-validation",
        type=Path,
        help="use endpoint-specific evidence from this validation record",
    )
    parser.add_argument("--voltage-history-db", type=Path)
    parser.add_argument("--voltage-history-retention-days", type=int, default=30)
    parser.add_argument(
        "--hypervolt-enable",
        action="store_true",
        help=(
            "arbitrate battery-versus-EV charging priority with a Hypervolt charger "
            "(requires --dynamic-voltage-control)"
        ),
    )
    parser.add_argument(
        "--hypervolt-credentials",
        type=Path,
        help="refresh-token file written by hypervolt-login (default: <state dir>/hypervolt.json)",
    )
    parser.add_argument(
        "--ev-priority",
        choices=EV_PRIORITIES,
        default="battery",
        help=(
            "who gets the grid power left after the house: the battery and then the car "
            "(battery), the car and then the battery (ev), or both (balanced) (default: battery)"
        ),
    )
    parser.add_argument(
        "--battery-first-kw",
        type=CHARGE_ORDER_TYPES["battery_first_kw"],
        default=0.0,
        help="with --ev-priority battery, the battery comes first for up to this much and the "
        "car gets what is above it; 0.5 to 25, or 0 for no limit (default: 0)",
    )
    parser.add_argument(
        "--battery-first-until-percent",
        type=CHARGE_ORDER_TYPES["battery_first_until_percent"],
        default=100,
        help="with --ev-priority battery, the car comes first once the battery reaches this "
        "level, until it falls 5 points below; 10 to 100, 100 for never (default: 100)",
    )
    parser.add_argument(
        "--ev-first-kw",
        type=CHARGE_ORDER_TYPES["ev_first_kw"],
        default=0.0,
        help="with --ev-priority ev, the car comes first for up to this much and the battery "
        "gets what is above it; 1.5 to 25, or 0 for no limit (default: 0)",
    )
    parser.add_argument(
        "--ev-share-percent",
        type=CHARGE_ORDER_TYPES["ev_share_percent"],
        default=0,
        help="with --ev-priority balanced, the car's part of the power left after the house; "
        "10 to 90, or 0 to give it half of each change instead (default: 0)",
    )
    parser.add_argument(
        "--ev-minimum-voltage",
        type=float,
        default=207.0,
        help="Hypervolt's own low-voltage protection threshold, applied while it is charging "
        "or an Octopus charge is planned (default: 207)",
    )
    parser.add_argument(
        "--ev-maximum-voltage",
        type=float,
        default=253.0,
        help="Hypervolt's own high-voltage protection threshold, applied while it is charging "
        "or an Octopus charge is planned (default: 253)",
    )
    parser.add_argument("--ev-minimum-current", type=float, default=6.0, help="amps (default: 6)")
    parser.add_argument("--ev-maximum-current", type=float, default=32.0, help="amps (default: 32)")
    parser.add_argument(
        "--ev-stale-age",
        type=float,
        default=30.0,
        help="seconds before Hypervolt telemetry is treated as not charging (default: 30)",
    )
    parser.add_argument("--hypervolt-timeout", type=float, default=10.0)
    # Hidden: point at a different Hypervolt API deployment. Mainly exists so
    # end-to-end tests can redirect to a local fake_hypervolt.py instead of
    # the real cloud service.
    parser.add_argument(
        "--hypervolt-token-host", default="kc.prod.hypervolt.co.uk", help=argparse.SUPPRESS
    )
    parser.add_argument("--hypervolt-token-port", type=int, default=443, help=argparse.SUPPRESS)
    parser.add_argument(
        "--hypervolt-api-host", default="api.hypervolt.co.uk", help=argparse.SUPPRESS
    )
    parser.add_argument("--hypervolt-api-port", type=int, default=443, help=argparse.SUPPRESS)
    parser.add_argument("--hypervolt-insecure", action="store_true", help=argparse.SUPPRESS)
    parser.add_argument(
        "--octopus-enable",
        action="store_true",
        help=(
            "hold voltage inside the EV charger's limits during Intelligent Octopus planned "
            "charges (requires --dynamic-voltage-control)"
        ),
    )
    parser.add_argument(
        "--octopus-credentials",
        type=Path,
        help="API-key file written by octopus-login (default: <state dir>/octopus.json)",
    )
    parser.add_argument(
        "--octopus-lead-time",
        type=float,
        default=300.0,
        help="seconds before a planned charge to start holding the charger's limits (default: 300)",
    )
    parser.add_argument(
        "--octopus-interval",
        type=float,
        default=180.0,
        help="seconds between Octopus schedule refreshes (default: 180, minimum 60)",
    )
    parser.add_argument("--octopus-timeout", type=float, default=10.0)
    parser.add_argument(
        "--octopus-plan-file",
        type=Path,
        help=(
            "read Octopus's charge plan from this file, written by the Wattlark hub, instead of "
            "asking Octopus (the hub is then the only thing that talks to Octopus)"
        ),
    )
    # Hidden, like the Hypervolt overrides: end-to-end tests point these at
    # fake_octopus.py.
    parser.add_argument("--octopus-host", default="api.octopus.energy", help=argparse.SUPPRESS)
    parser.add_argument("--octopus-port", type=int, default=443, help=argparse.SUPPRESS)
    parser.add_argument("--octopus-insecure", action="store_true", help=argparse.SUPPRESS)
    parser.add_argument(
        "--csv", type=Path, help="append readings to CSV and restore its last six hours"
    )
    parser.add_argument(
        "--jsonl", type=Path, help="append readings to JSONL and restore its last six hours"
    )
    output = parser.add_mutually_exclusive_group()
    output.add_argument("--once", action="store_true", help="print one plain-text reading and exit")
    output.add_argument(
        "--stream-json",
        action="store_true",
        help="write one JSON object per sample for integrations",
    )
    parser.add_argument(
        "--skip-profile-check",
        action="store_true",
        help="continue even when the register map cannot be confirmed (values may be wrong)",
    )
    parser.add_argument("--no-colour", action="store_true", help="disable ANSI colours")
    return parser


def parse_args(argv: Sequence[str] | None = None) -> argparse.Namespace:
    parser = build_parser()
    return _validated(parser, parser.parse_args(argv))


def check_arguments(argv: Sequence[str]) -> argparse.Namespace:
    """Parse and validate exactly as solis-poll would, raising instead of exiting.

    solis-hub checks settings from the network with this before it restarts the
    poller, so the rules for what the poller accepts live in one place.
    """
    parser = build_parser(_CheckingParser)
    return _validated(parser, parser.parse_args(list(argv)))


def _validated(parser: argparse.ArgumentParser, args: argparse.Namespace) -> argparse.Namespace:
    if not is_valid_host(args.host):
        parser.error("--host must be an IP address or hostname for the inverter data logger")
    if not 1 <= args.port <= 65535:
        parser.error("--port must be between 1 and 65535")
    if not 0 <= args.slave <= 255:
        parser.error("--slave must be between 0 and 255")
    positive = (
        args.interval,
        args.slow_interval,
        args.timeout,
        args.inverter_max_kw,
        args.grid_max_kw,
    )
    # NaN compares false against every bound, so `value <= 0` let it through and
    # the first frame then died formatting a bar.
    if any(not math.isfinite(value) or value <= 0 for value in positive):
        parser.error("poll intervals, timeout and bar maximums must be finite and above zero")
    if args.idle_interval is not None:
        if not args.stream_json:
            parser.error("--idle-interval requires --stream-json")
        if not math.isfinite(args.idle_interval) or args.idle_interval < args.interval:
            parser.error("--idle-interval must be finite and no shorter than --interval")
    if args.csv and args.jsonl and args.csv.resolve() == args.jsonl.resolve():
        parser.error("--csv and --jsonl must name different files")
    if args.dynamic_export_control and not args.dynamic_voltage_control:
        parser.error("--dynamic-export-control requires --dynamic-voltage-control")
    if args.hypervolt_enable and not args.dynamic_voltage_control:
        parser.error("--hypervolt-enable requires --dynamic-voltage-control")
    if args.octopus_enable and not args.dynamic_voltage_control:
        parser.error("--octopus-enable requires --dynamic-voltage-control")
    # Octopus rate-limits per account; the plan changes on a scale of minutes.
    if not math.isfinite(args.octopus_interval) or args.octopus_interval < 60:
        parser.error("--octopus-interval must be finite and at least 60 seconds")
    if not math.isfinite(args.octopus_timeout) or args.octopus_timeout <= 0:
        parser.error("--octopus-timeout must be finite and above zero")
    if args.once and args.dynamic_voltage_control:
        parser.error("--dynamic-voltage-control cannot be combined with --once")
    try:
        # Endpoint-specific evidence is available only after constructing the
        # client identity. This pass validates every other control setting.
        dynamic_configuration(args, export_control_validated=True).validate()
    except ValueError as exc:
        parser.error(str(exc))
    if not math.isfinite(args.minimum_write_interval) or args.minimum_write_interval < 5:
        parser.error("--minimum-write-interval must be finite and at least 5 seconds")
    if not 1 <= args.voltage_history_retention_days <= 365:
        parser.error("--voltage-history-retention-days must be between 1 and 365")
    return args


def dynamic_configuration(
    args: argparse.Namespace,
    *,
    export_control_validated: bool = False,
) -> DynamicVoltageConfiguration:
    def watts(name: str) -> int:
        try:
            return round(getattr(args, name) * 1_000)
        except (ValueError, OverflowError):
            # Infinity, NaN, or a figure that becomes infinite in watts. A hub
            # expects a refusal here, and an OverflowError is not one.
            flag = "--" + name.replace("_", "-")
            raise ValueError(f"{flag} is not a usable number of kW") from None

    return DynamicVoltageConfiguration(
        enabled=args.dynamic_voltage_control,
        import_enabled=args.dynamic_import_control,
        export_enabled=args.dynamic_export_control,
        export_control_validated=export_control_validated,
        minimum_voltage_v=args.minimum_voltage,
        maximum_voltage_v=args.maximum_voltage,
        safety_margin_v=args.voltage_safety_margin,
        deadband_v=args.voltage_deadband,
        maximum_import_w=watts("maximum_import_kw"),
        import_headroom_w=watts("import_headroom_kw"),
        maximum_export_w=watts("maximum_export_kw"),
        export_headroom_w=watts("export_headroom_kw"),
        site_export_permission_w=watts("site_export_permission_kw"),
        increase_step_w=args.increase_step_w,
        reduction_step_w=args.reduction_step_w,
        near_limit_reduction_w=args.near_limit_reduction_w,
        emergency_reduction_w=args.emergency_reduction_w,
        settle_time_s=args.control_settle_time,
        activation_delay_s=args.control_activation_delay,
        deactivation_delay_s=args.control_deactivation_delay,
        import_activation_w=watts("import_activation_kw"),
        export_activation_w=watts("export_activation_kw"),
        hypervolt_enabled=args.hypervolt_enable,
        ev_minimum_voltage_v=args.ev_minimum_voltage,
        ev_maximum_voltage_v=args.ev_maximum_voltage,
        ev_minimum_current_a=args.ev_minimum_current,
        ev_maximum_current_a=args.ev_maximum_current,
        ev_stale_age_s=args.ev_stale_age,
        octopus_enabled=args.octopus_enable,
        octopus_lead_time_s=args.octopus_lead_time,
        **charge_order_values({key: getattr(args, key) for key in CHARGE_ORDER_FIELDS}),
    )


def _next_backoff_delay_s(attempt: int) -> float:
    """Exponential backoff shared by the Modbus and Hypervolt reconnect
    paths: 1, 2, 4, ... capped at 60 seconds."""
    return min(60.0, 2 ** min(attempt, 6))


def _interrupt(signal_number: int, _frame: object) -> NoReturn:
    """Route a termination signal through the same exit path as Ctrl-C.

    Without this the finally block never ran and the cursor stayed hidden in
    whatever shell had launched the dashboard.
    """
    raise KeyboardInterrupt(signal_number)


def default_control_state_dir() -> Path:
    if sys.platform == "darwin":
        return Path.home() / "Library" / "Application Support" / "SolisTools"
    return Path(os.environ.get("XDG_STATE_HOME", Path.home() / ".local" / "state")) / "solis-tools"


def main() -> int:
    args = parse_args()
    for name in ("SIGTERM", "SIGHUP"):
        if hasattr(signal, name):
            signal.signal(getattr(signal, name), _interrupt)
    graphs = not args.once and not args.stream_json
    dashboard = sys.stdout.isatty() and graphs
    palette = Palette(dashboard and not args.no_colour)
    client = SolisClient(args.host, args.port, args.slave, args.timeout)
    recorder: Recorder | None = None
    last_reading: Reading | None = None
    slow_metrics: SlowMetrics | None = None
    last_slow_poll = 0.0
    last_pv_today_poll = 0.0
    last_error: str | None = None
    connection_error = ""
    health = ConnectionHealth()
    started_at = time.time()
    history: deque[tuple[float, Reading]] = deque()
    history_graphs = HistoryGraphs()
    voltage_runtime: VoltageControlRuntime | None = None
    control_journal: Path | None = None
    reconnect_attempt = 0
    reconnect_not_before = 0.0
    redial = False
    hypervolt_link: HypervoltLink | None = None
    hypervolt_actuator: HypervoltCurrentActuator | None = None
    octopus_monitor: OctopusScheduleMonitor | None = None
    attention = AttentionChannel(sys.stdin if args.stream_json else None)

    try:
        recorder = Recorder(args.csv, args.jsonl)
        if graphs:
            history = recorder.load_history(started_at)
        if args.dynamic_voltage_control:
            state_dir = default_control_state_dir()
            device_key = hashlib.sha256(client.control_identity.encode()).hexdigest()[:24]
            control_journal = (
                args.control_journal or state_dir / f"voltage-control-{device_key}.json"
            )
        client.connect()
        device = client.identify(
            args.skip_profile_check,
            control_diagnostics=args.meter_voltage or args.dynamic_voltage_control,
        )
        if control_journal is not None:
            validation_path = args.export_control_validation or export_validation_path(
                state_dir, client.control_identity
            )
            try:
                validation = ExportControlValidation.load(
                    validation_path,
                    client.control_identity,
                )
            except ValueError:
                if args.dynamic_export_control:
                    raise
                logging.warning("Ignoring invalid export-control validation at %s", validation_path)
                validation = None
            configuration = dynamic_configuration(
                args,
                export_control_validated=validation is not None,
            )
            configuration.validate()
            if (
                args.control_journal is None
                and (state_dir / "voltage-control-journal.json").exists()
            ):
                raise ValueError(
                    "legacy unscoped control journal exists; verify its inverter and baseline "
                    "before migrating or archiving it"
                )
            if args.hypervolt_enable:
                hypervolt_credentials_path = (
                    args.hypervolt_credentials or state_dir / "hypervolt.json"
                )
                # The charger is one optional source among several: a failure
                # here is reported and retried, never allowed to stop the
                # inverter readings or voltage control.
                try:
                    hypervolt_credentials = HypervoltCredentials.load(hypervolt_credentials_path)
                except HypervoltError as exc:
                    warn(f"Hypervolt disabled for this run: {exc}")
                else:

                    def save_hypervolt_credentials(credentials: HypervoltCredentials) -> None:
                        try:
                            credentials.save(hypervolt_credentials_path)
                        except OSError as exc:
                            warn(
                                f"cannot save the new Hypervolt token: {exc}. Until that works, "
                                "a restart may need hypervolt-login again"
                            )
                            raise

                    hypervolt_client = HypervoltClient(
                        hypervolt_credentials,
                        timeout=args.hypervolt_timeout,
                        token_host=args.hypervolt_token_host,
                        token_port=args.hypervolt_token_port,
                        api_host=args.hypervolt_api_host,
                        api_port=args.hypervolt_api_port,
                        use_tls=not args.hypervolt_insecure,
                        on_credentials_changed=save_hypervolt_credentials,
                    )
                    hypervolt_actuator = HypervoltCurrentActuator(
                        hypervolt_client,
                        configuration.ev_minimum_current_a,
                        configuration.ev_maximum_current_a,
                        args.minimum_write_interval,
                    )
                    hypervolt_link = HypervoltLink(hypervolt_client, hypervolt_actuator)
            if args.octopus_enable and args.octopus_plan_file is not None:
                # The hub reads Octopus and writes the plan; nothing here
                # talks to Octopus or needs its key.
                octopus_monitor = OctopusScheduleMonitor(
                    HubPlanFile(args.octopus_plan_file),
                    interval_s=HUB_PLAN_INTERVAL_S,
                    lead_time_s=configuration.octopus_lead_time_s,
                )
                octopus_monitor.refresh()
                octopus_monitor.start()
            elif args.octopus_enable:
                # Like Hypervolt, optional: a failure is reported in the
                # schedule's error and retried, and never stops the readings.
                octopus_credentials_path = args.octopus_credentials or state_dir / "octopus.json"
                try:
                    octopus_credentials = OctopusCredentials.load(octopus_credentials_path)
                except OctopusError as exc:
                    warn(f"Octopus disabled for this run: {exc}")
                else:

                    def save_octopus_devices(credentials: OctopusCredentials) -> None:
                        try:
                            credentials.save(octopus_credentials_path)
                        except OSError as exc:
                            warn(f"cannot save Octopus's device list: {exc}")
                        else:
                            warn(
                                "Octopus devices are now "
                                + ", ".join(credentials.device_ids)
                                + "; saved for the next start"
                            )

                    octopus_monitor = OctopusScheduleMonitor(
                        OctopusClient(
                            octopus_credentials,
                            timeout=args.octopus_timeout,
                            host=args.octopus_host,
                            port=args.octopus_port,
                            use_tls=not args.octopus_insecure,
                            on_devices_changed=save_octopus_devices,
                        ),
                        interval_s=args.octopus_interval,
                        lead_time_s=configuration.octopus_lead_time_s,
                    )
                    # One synchronous fetch so the first sample has a plan.
                    # A refused key is published as the schedule's error and
                    # retried by the thread; until a fetch succeeds the
                    # controller simply has no window to tighten for.
                    try:
                        octopus_monitor.refresh()
                    except OctopusError as exc:
                        warn(f"cannot read the Octopus charge schedule yet, retrying: {exc}")
                        octopus_monitor.publish_error(str(exc))
                    octopus_monitor.start()
            voltage_runtime = VoltageControlRuntime(
                client,
                configuration,
                args.minimum_write_interval,
                control_journal,
                args.voltage_history_db or state_dir / "voltage-history.sqlite3",
                args.voltage_history_retention_days,
                hypervolt_actuator,
                octopus_monitor,
            )
        if dashboard:
            print("\033[?25l", end="")
        while True:
            poll_started = time.perf_counter()
            now_monotonic = time.monotonic()
            if hypervolt_link is not None:
                hypervolt_link.poll(now_monotonic)
            if now_monotonic < reconnect_not_before:
                # PyModbus dials the host again inside every read, so polling
                # through the backoff made a connect attempt every interval and
                # blocked for the connect timeout each time; the backoff was
                # only ever a message. Keep the display alive and wait it out.
                last_error = (
                    f"{connection_error}; reconnect backoff "
                    f"{reconnect_not_before - now_monotonic:.1f}s"
                )
            else:
                try:
                    if redial:
                        client.connect()
                        health.reconnects += 1
                        redial = False
                    slow_due = (
                        slow_metrics is None or now_monotonic - last_slow_poll >= args.slow_interval
                    )
                    pv_today_due = slow_due and (
                        slow_metrics is None
                        or now_monotonic - last_pv_today_poll >= PV_TODAY_INTERVAL_S
                    )
                    last_reading, slow_metrics = client.poll(
                        slow_metrics,
                        args.pv,
                        meter_voltage_enabled=args.meter_voltage or args.dynamic_voltage_control,
                        slow_due=slow_due,
                        pv_today_due=pv_today_due,
                    )
                    if slow_due:
                        last_slow_poll = now_monotonic
                    if pv_today_due:
                        last_pv_today_poll = now_monotonic
                    sampled_at = time.time()
                    health.succeeded(sampled_at, (time.perf_counter() - poll_started) * 1000)
                    reconnect_attempt = 0
                    reconnect_not_before = 0.0
                    last_error = None
                    if voltage_runtime:
                        voltage_runtime.update(last_reading, time.monotonic(), sampled_at)
                    if graphs:
                        # Only the terminal graphs read this. The menu-bar app
                        # keeps its own history, so retaining six hours here as
                        # well cost its poller about 11 MB for nothing.
                        history.append((sampled_at, for_history(last_reading)))
                        cutoff = sampled_at - HISTORY_SECONDS
                        while history and history[0][0] < cutoff:
                            history.popleft()
                    recorder.write(last_reading, health, datetime.now().astimezone())
                except (UnsupportedProfileError, RecordingError):
                    raise
                except ImplausibleReadingError as exc:
                    # Before the first good sample this means the register map is
                    # wrong, so stop rather than retry a decode that cannot work.
                    # Afterwards the map is proven and this is a corrupt frame:
                    # drop the sample and keep the connection.
                    if health.successful_polls == 0 and not args.skip_profile_check:
                        raise UnsupportedProfileError(
                            f"{exc}; this inverter may use an unsupported register map. "
                            "Re-run with --skip-profile-check to continue anyway."
                        ) from exc
                    last_error = f"implausible sample discarded: {exc}"
                    health.failed(rejected=True)
                    slow_metrics = None
                    if voltage_runtime:
                        voltage_runtime.communication_unavailable()
                except (ConnectionError, OSError, client.modbus_exception) as exc:
                    connection_error = last_error = str(exc)
                    health.failed()
                    slow_metrics = None
                    if voltage_runtime:
                        voltage_runtime.communication_unavailable()
                    client.close()
                    redial = True
                    if reconnect_attempt == 0:
                        # One dropped connection is redialled at once, or each
                        # would cost a second without voltage protection.
                        try:
                            client.connect()
                            health.reconnects += 1
                            redial = False
                        except (
                            ConnectionError,
                            OSError,
                            client.modbus_exception,
                        ) as reconnect_error:
                            last_error = f"{last_error}; reconnect failed: {reconnect_error}"
                    if redial:
                        # A logger that accepts a connection and then drops it is
                        # as much in trouble as one that refuses, and used to be
                        # dialled on every cycle. The dialling waits as well: a
                        # connection opened now could be closed as idle by the
                        # time the wait is over.
                        delay = _next_backoff_delay_s(max(0, reconnect_attempt - 1))
                        reconnect_not_before = time.monotonic() + delay
                        last_error = f"{last_error}; retrying in {delay:g}s"
                    reconnect_attempt += 1

            if last_reading is None:
                # The connection and identity block already succeeded, so a
                # failure here is transient far more often than terminal. Give
                # it a few attempts before declaring the inverter unreadable.
                if health.consecutive_failures >= STARTUP_ATTEMPTS:
                    fail(f"unable to obtain an inverter reading: {last_error}", 1)
                time.sleep(min(args.interval, 1.0))
                continue
            if args.once:
                print_once(last_reading, device, health)
                return 0
            if args.stream_json:
                idle = (
                    args.idle_interval is not None
                    and not attention.attention
                    and not (voltage_runtime and voltage_runtime.needs_fast_telemetry())
                )
                interval = args.idle_interval if idle else args.interval
                print_stream_json(
                    last_reading,
                    device,
                    health,
                    last_error,
                    voltage_runtime.stream_dict(time.monotonic()) if voltage_runtime else None,
                    {"interval_s": interval, "idle": idle},
                )
                attention.wait(interval)
                while attention.charge_order_requests:
                    request = attention.charge_order_requests.pop(0)
                    if voltage_runtime:
                        voltage_runtime.request_charge_order(request)
                continue
            output = render(
                last_reading,
                device,
                health,
                args,
                palette,
                last_error,
                history,
                started_at,
                history_graphs,
            )
            print(("\033[H\033[2J" if dashboard else "") + output, flush=True)
            time.sleep(args.interval)
    except KeyboardInterrupt:
        return 130
    except UnsupportedProfileError as exc:
        fail(str(exc), 1)
    except (RecordingError, ValueError, RuntimeError) as exc:
        fail(str(exc), 1)
    except OctopusError as exc:
        fail(f"cannot read the Octopus charge schedule: {exc}", 1)
    except (ConnectionError, OSError, client.modbus_exception) as exc:
        fail(f"cannot connect to {args.host}:{args.port}: {exc}", 1)
    finally:
        for name in ("SIGTERM", "SIGHUP"):
            if hasattr(signal, name):
                signal.signal(getattr(signal, name), signal.SIG_IGN)
        try:
            if voltage_runtime:
                messages = voltage_runtime.shutdown()
            elif control_journal is not None:
                messages = unrecovered_by_an_earlier_run(control_journal, client.control_identity)
            else:
                messages = []
            for message in messages:
                print(f"voltage control shutdown: {message}", file=sys.stderr)
        finally:
            client.close()
            if hypervolt_link is not None:
                hypervolt_link.close()
            if octopus_monitor is not None:
                octopus_monitor.stop()
            if recorder:
                recorder.close()
            if dashboard:
                print("\033[?25h", end="", flush=True)


if __name__ == "__main__":
    raise SystemExit(main())
