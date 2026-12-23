"""Closed-loop dynamic grid-voltage control independent of Modbus and UI code."""

from __future__ import annotations

import contextlib
import errno
import fcntl
import hashlib
import json
import math
import os
import tempfile
from collections import deque
from collections.abc import Mapping, Sequence
from dataclasses import asdict, dataclass, replace
from enum import Enum
from pathlib import Path
from typing import Any, NamedTuple

# Hardware limits Hypervolt itself enforces; see hypervolt_client.py. Kept
# here too, duplicated rather than imported, because this module is
# deliberately transport-independent and must not import a cloud client.
HYPERVOLT_MIN_CURRENT_A = 6.0
HYPERVOLT_MAX_CURRENT_A = 32.0

# Who gets the grid power left after the house: "battery" and "ev" name the
# charger that comes first, "balanced" shares it. A closed, three-way choice,
# kept as plain strings, like `ControlDecision.mode`, rather than a str Enum,
# so the value serialises through `configuration_dict`'s blanket asdict() as an
# ordinary string without special-casing it there.
EV_PRIORITIES = ("battery", "ev", "balanced")

# The range of the limit on the charger in first place; 0 is no limit. A car
# cannot be held below 6 A, about 1.4 kW, so its limit starts above that.
FIRST_KW_MINIMUMS = {"battery_first_kw": 0.5, "ev_first_kw": 1.5}
FIRST_KW_MAXIMUM = 25.0

# The charge order as it is named on stdin and in the stream, with the
# configuration field each name sets. Only these can change on a running
# poller, so nothing sent to it can move a voltage limit.
CHARGE_ORDER_FIELDS = {
    "ev_priority": "ev_priority",
    "battery_first_kw": "battery_first_w",
    "battery_first_until_percent": "battery_first_until_percent",
    "ev_first_kw": "ev_first_w",
    "ev_share_percent": "ev_share_percent",
}


def _check_first_kw(key: str, kilowatts: float) -> None:
    # NaN and infinity get here too, and are inside no range.
    minimum_kw = FIRST_KW_MINIMUMS[key]
    if kilowatts and not minimum_kw <= kilowatts <= FIRST_KW_MAXIMUM:
        raise ValueError(
            f"--{key.replace('_', '-')} must be 0 for no limit, "
            f"or between {minimum_kw:g} and {FIRST_KW_MAXIMUM:g}"
        )


def charge_order_values(settings: Mapping[str, Any]) -> dict[str, Any]:
    """The charge order as configuration fields, from its names on the command
    line and on stdin. A limit in kW is checked before it is rounded to watts:
    0.0001 kW rounds to 0 W, which means no limit, and a figure near the largest
    a float can hold cannot be rounded at all."""
    values: dict[str, Any] = {}
    for key, value in settings.items():
        if key not in CHARGE_ORDER_FIELDS:
            raise ValueError(f"{key} is not part of the charge order")
        if key in FIRST_KW_MINIMUMS:
            _check_first_kw(key, value)
            value = round(value * 1_000)
        values[CHARGE_ORDER_FIELDS[key]] = value
    return values


class VoltageControlState(str, Enum):
    DISABLED = "Disabled"
    STANDBY = "Standby"
    GRID_CHARGING = "Grid charging"
    IMPORT_REGULATING = "Import regulating"
    EXPORTING = "Exporting"
    EXPORT_REGULATING = "Export regulating"
    EMERGENCY_LOW_VOLTAGE = "Emergency low voltage"
    EMERGENCY_HIGH_VOLTAGE = "Emergency high voltage"
    COMMUNICATION_UNAVAILABLE = "Communication unavailable"
    RECOVERING = "Recovery / observing"
    UNSUPPORTED = "Unsupported"
    SUSPENDED = "Suspended"


class ControlAction(str, Enum):
    DISABLED = "Disabled"
    STANDBY = "Standby"
    INCREASING = "Increasing"
    HOLDING = "Holding"
    REDUCING = "Reducing"
    EMERGENCY = "Emergency"
    SUSPENDED = "Suspended"


@dataclass(frozen=True)
class DynamicVoltageConfiguration:
    enabled: bool = False
    import_enabled: bool = True
    export_enabled: bool = False
    export_control_validated: bool = False
    minimum_voltage_v: float = 215.0
    maximum_voltage_v: float = 258.0
    safety_margin_v: float = 1.5
    deadband_v: float = 0.75
    maximum_import_w: int = 14_000
    maximum_export_w: int = 10_000
    # Export is only ever allowed this far above what is actually being
    # exported, so a sudden drop in house load can lift export by at most this
    # much before the limit binds, instead of jumping to a limit the house had
    # been hiding.
    export_headroom_w: int = 1_000
    site_export_permission_w: int = 10_000
    minimum_import_w: int = 1_000
    import_headroom_w: int = 2_000
    increase_step_w: int = 200
    reduction_step_w: int = 500
    near_limit_reduction_w: int = 1_000
    emergency_reduction_w: int = 2_000
    settle_time_s: float = 5.0
    activation_delay_s: float = 5.0
    deactivation_delay_s: float = 10.0
    import_activation_w: int = 1_000
    export_activation_w: int = 500
    fresh_age_s: float = 4.0
    stale_age_s: float = 6.0
    recovery_samples: int = 3
    filter_time_constant_s: float = 6.0
    hypervolt_enabled: bool = False
    ev_priority: str = "battery"
    # Each order has its own refinements, and one that belongs to another order
    # is kept and ignored. A limit shared by both orders would turn "battery
    # first for up to 3 kW" into "car first for up to 3 kW" on a switch.
    battery_first_w: int = 0  # 0 is no limit.
    battery_first_until_percent: int = 100  # 100 is always.
    ev_first_w: int = 0  # 0 is no limit.
    ev_share_percent: int = 0  # 0 is half of each change.
    # Hypervolt's PEN-fault protection opens the contactor when line-neutral
    # voltage stays above 253 V or below 207 V for five seconds (BS 7671
    # 722.411.4.1), then needs 30 s back inside the band before it resumes.
    ev_minimum_voltage_v: float = 207.0
    ev_maximum_voltage_v: float = 253.0
    ev_minimum_current_a: float = 6.0
    ev_maximum_current_a: float = 32.0
    ev_stale_age_s: float = 30.0
    # Octopus's plan says a charge is coming before the car draws anything, so
    # the band can tighten in advance. Without it the tighter band only arrives
    # once Hypervolt reports charging, which is too late when the voltage is
    # already over 253 V: the charger trips before it starts and never reports
    # charging at all.
    octopus_enabled: bool = False
    octopus_lead_time_s: float = 300.0

    def validate(self) -> None:
        numeric = (
            self.minimum_voltage_v,
            self.maximum_voltage_v,
            self.safety_margin_v,
            self.deadband_v,
            self.settle_time_s,
            self.activation_delay_s,
            self.deactivation_delay_s,
            self.fresh_age_s,
            self.stale_age_s,
            self.filter_time_constant_s,
            self.ev_minimum_voltage_v,
            self.ev_maximum_voltage_v,
            self.ev_minimum_current_a,
            self.ev_maximum_current_a,
            self.ev_stale_age_s,
            self.octopus_lead_time_s,
        )
        if any(not math.isfinite(value) for value in numeric):
            raise ValueError("dynamic-voltage settings must be finite")
        if not 180 <= self.minimum_voltage_v < self.maximum_voltage_v <= 280:
            raise ValueError("voltage limits must satisfy 180 <= minimum < maximum <= 280")
        if self.safety_margin_v <= 0 or self.deadband_v <= 0:
            raise ValueError("safety margin and deadband must be above zero")
        if (
            self.settle_time_s < 0
            or self.activation_delay_s < 0
            or self.deactivation_delay_s < 0
            or self.fresh_age_s < 0
            or self.stale_age_s <= 0
            or self.filter_time_constant_s <= 0
        ):
            raise ValueError("control timing settings must be non-negative")
        if self.minimum_voltage_v + self.safety_margin_v >= self.maximum_voltage_v:
            raise ValueError("the voltage safety margin leaves no operating range")
        if self.fresh_age_s > self.stale_age_s:
            raise ValueError("fresh telemetry age cannot exceed the stale threshold")
        powers = (
            self.maximum_import_w,
            self.maximum_export_w,
            self.export_headroom_w,
            self.site_export_permission_w,
            self.minimum_import_w,
            self.import_headroom_w,
            self.increase_step_w,
            self.reduction_step_w,
            self.near_limit_reduction_w,
            self.emergency_reduction_w,
            self.import_activation_w,
            self.export_activation_w,
        )
        if any(value < 0 for value in powers):
            raise ValueError("dynamic-voltage power settings cannot be negative")
        if any(
            value < 100
            for value in (
                self.increase_step_w,
                self.reduction_step_w,
                self.near_limit_reduction_w,
                self.emergency_reduction_w,
            )
        ):
            raise ValueError("control power steps must be at least 100 W")
        if self.maximum_import_w > 0xFFFF * 100 or self.maximum_export_w > 0xFFFF * 100:
            raise ValueError("controller power limits exceed uint16 register capacity")
        if not 1_000 <= self.minimum_import_w <= self.maximum_import_w:
            raise ValueError("minimum import must be at least 1 kW and no greater than maximum")
        if self.recovery_samples < 1:
            raise ValueError("recovery sample count must be at least one")
        if self.export_enabled and not self.export_control_validated:
            raise ValueError("dynamic export is blocked until this installation is validated")
        if self.ev_priority not in EV_PRIORITIES:
            raise ValueError(f"--ev-priority must be one of {', '.join(EV_PRIORITIES)}")
        for key in FIRST_KW_MINIMUMS:
            _check_first_kw(key, getattr(self, CHARGE_ORDER_FIELDS[key]) / 1_000)
        if not 10 <= self.battery_first_until_percent <= 100:
            raise ValueError("--battery-first-until-percent must be between 10 and 100")
        if self.ev_share_percent and not 10 <= self.ev_share_percent <= 90:
            raise ValueError("--ev-share-percent must be 0 for half of each change, or 10 to 90")
        if not 180 <= self.ev_minimum_voltage_v < self.ev_maximum_voltage_v <= 280:
            raise ValueError(
                "Hypervolt voltage limits must satisfy 180 <= minimum < maximum <= 280"
            )
        if self.ev_stale_age_s <= 0:
            raise ValueError("Hypervolt telemetry staleness age must be above zero")
        if not 0 <= self.octopus_lead_time_s <= 3_600:
            raise ValueError("Octopus lead time must be between 0 and 3600 seconds")
        if not (
            HYPERVOLT_MIN_CURRENT_A
            <= self.ev_minimum_current_a
            < self.ev_maximum_current_a
            <= HYPERVOLT_MAX_CURRENT_A
        ):
            raise ValueError(
                f"Hypervolt current limits must satisfy {HYPERVOLT_MIN_CURRENT_A:g} <= "
                f"minimum < maximum <= {HYPERVOLT_MAX_CURRENT_A:g}"
            )

    @property
    def import_target_v(self) -> float:
        return self.minimum_voltage_v + self.safety_margin_v

    @property
    def export_target_v(self) -> float:
        return self.maximum_voltage_v - self.safety_margin_v

    @property
    def effective_maximum_export_w(self) -> int:
        return min(self.maximum_export_w, self.site_export_permission_w)

    @property
    def halves_each_change(self) -> bool:
        """`balanced` without a share: the car's part is half of every change to
        the import limit, and nothing holds the result to a proportion."""
        return self.ev_priority == "balanced" and not self.ev_share_percent

    def charge_order(self) -> dict[str, Any]:
        """The charge order under the names used on stdin and in the stream."""
        return {
            key: getattr(self, field) / 1_000 if key.endswith("_kw") else getattr(self, field)
            for key, field in CHARGE_ORDER_FIELDS.items()
        }

    def with_charge_order(self, changes: Mapping[str, Any]) -> DynamicVoltageConfiguration:
        """A validated copy with some of the charge order changed."""
        changed = replace(self, **charge_order_values(changes))
        changed.validate()
        return changed

    def describe_charge_order(self) -> str:
        if self.ev_priority == "battery":
            text = "house, battery, car"
            if self.battery_first_w:
                text += f"; the battery first for up to {self.battery_first_w / 1_000:g} kW"
            if self.battery_first_until_percent < 100:
                text += (
                    f"; the car first once the battery reaches {self.battery_first_until_percent}%"
                )
            return text
        if self.ev_priority == "ev":
            text = "house, car, battery"
            if self.ev_first_w:
                text += f"; the car first for up to {self.ev_first_w / 1_000:g} kW"
            return text
        if self.ev_share_percent:
            return f"house, then {self.ev_share_percent}% of the rest to the car"
        return "house, then half of each change to the car"


@dataclass(frozen=True)
class ExportControlValidation:
    """Evidence that the export actuator was tested and restored on one endpoint."""

    device_identity: str
    validated_at: str
    baseline_raw: int
    test_raw: int
    restored_raw: int
    observed_before_kw: float
    observed_limited_kw: float
    schema_version: int = 1
    register_address: int = 43074
    watts_per_raw_unit: int = 100

    @classmethod
    def load(cls, path: Path, device_identity: str) -> ExportControlValidation | None:
        try:
            value = json.loads(path.read_text(encoding="utf-8"))
        except FileNotFoundError:
            return None
        except (OSError, json.JSONDecodeError) as exc:
            raise ValueError(f"export-control validation record cannot be read: {exc}") from exc
        if not isinstance(value, dict):
            raise ValueError("export-control validation record must be a JSON object")
        try:
            validation = cls(**value)
        except (TypeError, ValueError) as exc:
            raise ValueError(f"export-control validation record is invalid: {exc}") from exc
        try:
            validation.validate(device_identity)
        except (TypeError, ValueError) as exc:
            raise ValueError(f"export-control validation record is invalid: {exc}") from exc
        return validation

    def validate(self, device_identity: str) -> None:
        integer_values = (
            self.schema_version,
            self.register_address,
            self.watts_per_raw_unit,
            self.baseline_raw,
            self.test_raw,
            self.restored_raw,
        )
        if any(type(value) is not int for value in integer_values):
            raise ValueError("export-control validation register values must be integers")
        if not isinstance(self.validated_at, str) or not self.validated_at.strip():
            raise ValueError("export-control validation timestamp is missing")
        if any(
            type(value) not in (int, float)
            for value in (self.observed_before_kw, self.observed_limited_kw)
        ):
            raise ValueError("export-control validation observations must be numbers")
        if self.schema_version != 1:
            raise ValueError("export-control validation schema is unsupported")
        if self.device_identity != device_identity:
            raise ValueError("export-control validation does not match this inverter endpoint")
        if self.register_address != 43074 or self.watts_per_raw_unit != 100:
            raise ValueError("export-control validation has the wrong register semantics")
        if not 0 <= self.test_raw < self.baseline_raw <= 0xFFFF:
            raise ValueError("export-control validation limits do not prove a reduction")
        if self.restored_raw != self.baseline_raw:
            raise ValueError("export-control validation does not prove baseline restoration")
        if not all(
            math.isfinite(value) for value in (self.observed_before_kw, self.observed_limited_kw)
        ):
            raise ValueError("export-control validation observations must be finite")
        if self.observed_limited_kw < 0:
            raise ValueError("export-control validation limited observation must be export")
        expected_limit_kw = self.test_raw * self.watts_per_raw_unit / 1_000
        if self.observed_before_kw <= expected_limit_kw:
            raise ValueError("export-control validation did not begin above the test limit")
        if self.observed_limited_kw > expected_limit_kw + 0.2:
            raise ValueError("export-control validation did not observe the requested limit")


def export_validation_path(state_directory: Path, device_identity: str) -> Path:
    device_key = hashlib.sha256(device_identity.encode()).hexdigest()[:24]
    return state_directory / f"export-control-validation-{device_key}.json"


@dataclass(frozen=True)
class GridTelemetrySample:
    monotonic_s: float
    raw_voltage_v: float
    grid_kw: float
    battery_status: str
    age_s: float = 0.0
    # Both default to "no EV" so every existing caller and test, which knows
    # nothing about Hypervolt, is unaffected: import regulation activates
    # exactly as it always has, and the voltage band never narrows.
    ev_charging: bool = False
    ev_power_w: float = 0.0
    # True while an Octopus planned charge (or its lead-in) covers this sample.
    ev_charge_window: bool = False


@dataclass(frozen=True)
class ControlDecision:
    state: VoltageControlState
    action: ControlAction
    mode: str | None
    desired_limit_w: int | None
    raw_voltage_v: float | None
    filtered_voltage_v: float | None
    reason: str
    emergency: bool = False
    # True when the reduction only trims import allowance nobody is using
    # down to measured demand. It is bookkeeping for the Solis register, not
    # a response to voltage, so it must never cost the car any current.
    allowance_trim: bool = False

    def stream_dict(self) -> dict[str, Any]:
        return {
            "state": self.state.value,
            "action": self.action.value,
            "mode": self.mode,
            "desired_limit_w": self.desired_limit_w,
            "raw_voltage_v": self.raw_voltage_v,
            "filtered_voltage_v": self.filtered_voltage_v,
            "reason": self.reason,
            "emergency": self.emergency,
        }


class VoltageFilter:
    """Time-aware EWMA that rebuilds cleanly after communications loss."""

    maximum_sample_step_v = 4.0

    def __init__(self, time_constant_s: float):
        self.time_constant_s = time_constant_s
        self.value: float | None = None
        self.updated_at: float | None = None

    def reset(self) -> None:
        self.value = None
        self.updated_at = None

    def update(self, value: float, now: float) -> float:
        if self.value is None or self.updated_at is None or now <= self.updated_at:
            self.value = value
        else:
            elapsed = now - self.updated_at
            alpha = 1 - math.exp(-elapsed / self.time_constant_s)
            # Raw voltage still drives emergency action. Winsorising only the
            # optimiser's filtered input prevents one corrupt-but-plausible
            # sample from moving its working target by tens of volts.
            bounded = min(
                self.value + self.maximum_sample_step_v,
                max(self.value - self.maximum_sample_step_v, value),
            )
            self.value += alpha * (bounded - self.value)
        self.updated_at = now
        return self.value


class OperatingStateDetector:
    """Debounce import/export activation and deactivation around noisy zero flow."""

    def __init__(self, configuration: DynamicVoltageConfiguration):
        self.configuration = configuration
        self.mode: str | None = None
        self.candidate: str | None = None
        self.candidate_since: float | None = None
        self.inactive_since: float | None = None
        # Set by the controller for each sample: the export limit is below the
        # captured baseline, so any lack of export is our own doing.
        self.export_curtailed = False
        # The same for import, after a cut made for the voltage.
        self.import_curtailed = False
        # Directions the runtime will not touch, because the household set a
        # limit outside the configured range.
        self.blocked_modes: frozenset[str] = frozenset()

    def reset(self) -> None:
        self.mode = None
        self.candidate = None
        self.candidate_since = None
        self.inactive_since = None

    def importing(self, sample: GridTelemetrySample) -> bool:
        """Whether an import this controller can do something about is flowing."""
        return (
            self.configuration.import_enabled
            and "import" not in self.blocked_modes
            and sample.grid_kw * -1_000 >= self.configuration.import_activation_w
            # A charging EV is, like a charging battery, an import driver this
            # controller can actually do something about (trim its current) —
            # unlike household base load, which neither can throttle. Gated on
            # hypervolt_enabled too, defensively, so a stray ev_charging=True
            # cannot matter while the feature is nominally off; with it off,
            # this is exactly the original battery-only condition.
            and (
                sample.battery_status == "Charging"
                or (self.configuration.hypervolt_enabled and sample.ev_charging)
            )
        )

    def _candidate(self, sample: GridTelemetrySample) -> str | None:
        if self.importing(sample):
            return "import"
        # A curtailed limit stays under control even with nothing flowing.
        # Cutting the limit stops the flow, and reading that as "it has ended"
        # used to restore the full baseline in one write, which put the voltage
        # straight back over the limit every few seconds. A flow that really is
        # there always comes first, so a held import limit can never hide an
        # export that needs regulating.
        if (
            self.configuration.export_enabled
            and self.configuration.export_control_validated
            and "export" not in self.blocked_modes
            and (
                sample.grid_kw * 1_000 >= self.configuration.export_activation_w
                or self.export_curtailed
            )
        ):
            return "export"
        if (
            self.import_curtailed
            and self.configuration.import_enabled
            and "import" not in self.blocked_modes
        ):
            return "import"
        return None

    def update(self, sample: GridTelemetrySample) -> str | None:
        candidate = self._candidate(sample)
        now = sample.monotonic_s
        if self.mode == "import" and self.import_curtailed and candidate == "export":
            # Nothing is importing; the mode only held a cut limit. Waiting out
            # the deactivation delay would leave a real export unregulated.
            self.mode = None
            self.inactive_since = None
        if self.mode in self.blocked_modes:
            self.mode = None
            self.inactive_since = None
        if self.mode is not None:
            if candidate == self.mode:
                self.inactive_since = None
                return self.mode
            if self.inactive_since is None:
                self.inactive_since = now
            if now - self.inactive_since < self.configuration.deactivation_delay_s:
                return self.mode
            self.mode = None
            self.inactive_since = None
            self.candidate = None
            self.candidate_since = None

        if candidate is None:
            self.candidate = None
            self.candidate_since = None
            return None
        if candidate != self.candidate:
            self.candidate = candidate
            self.candidate_since = now
            return None
        if self.candidate_since is None:
            self.candidate_since = now
            return None
        if now - self.candidate_since >= self.configuration.activation_delay_s:
            self.mode = candidate
            self.inactive_since = None
        return self.mode


@dataclass
class _SensitivityObservation:
    mode: str
    old_w: int
    new_w: int
    voltage_v: float
    commanded_at: float
    grid_kw: float


class DynamicVoltageController:
    """Discover the current safe power limit without assuming a fixed grid model."""

    import_ceiling_hysteresis_w = 500
    # Import this close to the commanded ceiling is being held down by it: the
    # inverter is charging the battery less, or discharging it, to stay under.
    import_pinned_margin_w = 300
    import_demand_reduction_delay_s = 30.0
    export_ceiling_hysteresis_w = 500
    export_demand_reduction_delay_s = 30.0
    # How long export stays under control after a voltage-driven cut with
    # nothing exporting, before the captured baseline may be restored.
    export_cut_hold_s = 600.0
    import_cut_hold_s = 600.0

    def __init__(self, configuration: DynamicVoltageConfiguration):
        configuration.validate()
        self.configuration = configuration
        self.filter = VoltageFilter(configuration.filter_time_constant_s)
        self.detector = OperatingStateDetector(configuration)
        self.decision = ControlDecision(
            VoltageControlState.DISABLED
            if not configuration.enabled
            else VoltageControlState.STANDBY,
            ControlAction.DISABLED if not configuration.enabled else ControlAction.STANDBY,
            None,
            None,
            None,
            None,
            "dynamic voltage control is disabled" if not configuration.enabled else "observing",
        )
        self.settle_until = 0.0
        self.recovering = False
        self.recovery_count = 0
        self.sensitivity_v_per_kw: float | None = None
        self.sensitivity_updated_at: float | None = None
        self.pending_observation: _SensitivityObservation | None = None
        self.import_demand_ceiling_w: int | None = None
        self.import_activation_peak_w = 0
        self.import_controlled_demand_w = 0
        self.import_manual_bias_w = 0
        self.import_lower_ceiling_candidate_w: int | None = None
        self.import_lower_ceiling_since: float | None = None
        self.import_cut_at: float | None = None
        self.import_emergency_at: float | None = None
        self.export_cut_at: float | None = None
        self.export_ceiling_ready = False
        self.export_lower_since: float | None = None
        # The most either limit may be raised to. The runtime lowers these to a
        # limit the household has set and while a conservative hold applies.
        self.import_maximum_w = configuration.maximum_import_w
        self.export_maximum_w = configuration.effective_maximum_export_w
        # The band the last evaluated sample was held to, for the stream.
        self.voltage_bounds_v = (configuration.minimum_voltage_v, configuration.maximum_voltage_v)

    def _reset_import_demand_tracking(self) -> None:
        self.import_demand_ceiling_w = None
        self.import_activation_peak_w = 0
        self.import_controlled_demand_w = 0
        self.import_manual_bias_w = 0
        self.import_lower_ceiling_candidate_w = None
        self.import_lower_ceiling_since = None

    def note_recovered_cut(self, mode: str, now: float) -> None:
        """A limit an earlier run left reduced. Why it was reduced is not
        recorded, so assume the voltage and return it in steps."""
        if mode == "import":
            self.import_cut_at = now
        else:
            self.export_cut_at = now

    def holds_cut(self, mode: str, now: float) -> bool:
        """Whether a cut made for the voltage is recent enough that the limit
        must come back in steps rather than in one write."""
        cut_at, hold_s = (
            (self.import_cut_at, self.import_cut_hold_s)
            if mode == "import"
            else (self.export_cut_at, self.export_cut_hold_s)
        )
        return cut_at is not None and now - cut_at < hold_s

    def _reset_export_tracking(self) -> None:
        self.export_ceiling_ready = False
        self.export_lower_since = None

    def ev_limits_apply(self, sample: GridTelemetrySample) -> bool:
        """Whether the charger's tighter band governs this sample: the car is
        confirmed charging, or Octopus has a charge planned for now. Each
        signal counts only while its own feature is enabled."""
        c = self.configuration
        return (c.hypervolt_enabled and sample.ev_charging) or (
            c.octopus_enabled and sample.ev_charge_window
        )

    def _voltage_bounds(self, sample: GridTelemetrySample) -> tuple[float, float]:
        """The operating band for this sample: the general band, tightened to
        Hypervolt's own protection thresholds while it is charging or an
        Octopus charge is planned. Whichever bound is tighter always wins
        regardless of which device reports it, so enabling either integration
        can only narrow the safe range, never widen it. The general band
        returns by itself on the first sample after the window, because
        nothing here is stored.
        """
        c = self.configuration
        if not self.ev_limits_apply(sample):
            return c.minimum_voltage_v, c.maximum_voltage_v
        return (
            max(c.minimum_voltage_v, c.ev_minimum_voltage_v),
            min(c.maximum_voltage_v, c.ev_maximum_voltage_v),
        )

    def emergency_mode(self, sample: GridTelemetrySample) -> str | None:
        """The direction whose limit this sample calls to be cut at once."""
        minimum_v, maximum_v = self._voltage_bounds(sample)
        if sample.raw_voltage_v <= minimum_v and self.detector.importing(sample):
            return "import"
        if sample.raw_voltage_v >= maximum_v and self.detector._candidate(sample) == "export":
            return "export"
        return None

    def adopt_external_limit(
        self,
        mode: str,
        limit_w: int,
        sample: GridTelemetrySample,
    ) -> ControlDecision:
        """Continue safely from a limit changed outside this controller."""
        self.pending_observation = None
        self.settle_until = sample.monotonic_s + self.configuration.settle_time_s
        filtered = self.filter.value if self.filter.value is not None else sample.raw_voltage_v
        if mode == "import":
            measured_import_w = max(0, round(-sample.grid_kw * 1_000))
            self.import_controlled_demand_w = 0
            # Only ever extra room. A limit lowered while the import was still
            # high once gave a negative bias, and as the import followed the new
            # limit down that trimmed the household's own value to the floor.
            self.import_manual_bias_w = max(
                0, limit_w - (measured_import_w + self.configuration.import_headroom_w)
            )
            self.import_maximum_w = min(self.import_maximum_w, limit_w)
            self.import_demand_ceiling_w = limit_w
            self.import_activation_peak_w = measured_import_w
            self.import_lower_ceiling_candidate_w = None
            self.import_lower_ceiling_since = None
        else:
            self.export_maximum_w = min(self.export_maximum_w, limit_w)
        self.decision = self._hold(
            mode,
            limit_w,
            sample,
            filtered,
            f"manual {mode} limit adopted as the new baseline",
        )
        return self.decision

    def communication_unavailable(self) -> ControlDecision:
        self.recovering = True
        self.recovery_count = 0
        self.filter.reset()
        self.detector.reset()
        self.pending_observation = None
        self.decision = ControlDecision(
            VoltageControlState.COMMUNICATION_UNAVAILABLE,
            ControlAction.SUSPENDED,
            None,
            None,
            None,
            None,
            "telemetry is unavailable; optimisation writes are frozen",
        )
        return self.decision

    def command_applied(
        self,
        mode: str,
        old_w: int,
        new_w: int,
        voltage_v: float,
        now: float,
        grid_kw: float | None = None,
    ) -> None:
        self.settle_until = now + self.configuration.settle_time_s
        if old_w != new_w and grid_kw is not None:
            self.pending_observation = _SensitivityObservation(
                mode, old_w, new_w, voltage_v, now, grid_kw
            )

    def expect_car_to_rise(self) -> None:
        """The car has been given more current. The rise in import to come is the
        car's own demand, not demand this controller released by raising the
        import limit, so none of it may be counted as such."""
        self.import_controlled_demand_w = 0
        self.pending_observation = None

    def _update_sensitivity(self, sample: GridTelemetrySample) -> None:
        if (
            self.sensitivity_updated_at is not None
            and sample.monotonic_s - self.sensitivity_updated_at > 300
        ):
            self.sensitivity_v_per_kw = None
            self.sensitivity_updated_at = None
        pending = self.pending_observation
        if pending is not None and (
            self.detector._candidate(sample) != pending.mode
            or sample.age_s > self.configuration.fresh_age_s
            or sample.monotonic_s - pending.commanded_at > 60
        ):
            self.pending_observation = None
            return
        if (
            pending is None
            or sample.monotonic_s < pending.commanded_at + self.configuration.settle_time_s
        ):
            return
        delta_kw = sample.grid_kw - pending.grid_kw
        delta_voltage = sample.raw_voltage_v - pending.voltage_v
        if pending.mode == "import":
            limit_delta_w = pending.new_w - pending.old_w
            import_delta_w = round(-delta_kw * 1_000)
            if limit_delta_w * import_delta_w > 0:
                attributable_w = min(abs(limit_delta_w), abs(import_delta_w))
                self.import_controlled_demand_w += (
                    attributable_w if limit_delta_w > 0 else -attributable_w
                )
        expected_direction = (pending.new_w - pending.old_w) * (
            -1 if pending.mode == "import" else 1
        )
        if (
            abs(delta_kw) >= 0.1
            and delta_kw * expected_direction > 0
            and delta_voltage * delta_kw > 0
        ):
            observed = delta_voltage / delta_kw
            if 0.01 <= observed <= 25:
                self.sensitivity_v_per_kw = (
                    observed
                    if self.sensitivity_v_per_kw is None
                    else 0.7 * self.sensitivity_v_per_kw + 0.3 * observed
                )
                self.sensitivity_updated_at = sample.monotonic_s
        self.pending_observation = None

    def _increase_step(self, voltage_headroom_v: float) -> int:
        step = self.configuration.increase_step_w
        if self.sensitivity_v_per_kw:
            adaptive = int((voltage_headroom_v / self.sensitivity_v_per_kw) * 500)
            step = min(step, max(100, adaptive))
        return max(100, (step // 100) * 100)

    def evaluate(
        self,
        sample: GridTelemetrySample,
        current_import_w: int,
        current_export_w: int,
        export_baseline_w: int | None = None,
        import_baseline_w: int | None = None,
    ) -> ControlDecision:
        """The baselines are the limits the actuators restore when control
        releases; below one, after a cut made for the voltage, that direction is
        held under control and ramps back up in normal increase steps instead of
        being released."""
        configuration = self.configuration
        if not configuration.enabled:
            return self.decision
        now = sample.monotonic_s
        if export_baseline_w is not None and current_export_w >= min(
            export_baseline_w, self.export_maximum_w
        ):
            self.export_cut_at = None
        if import_baseline_w is not None and current_import_w >= min(
            import_baseline_w, self.import_maximum_w
        ):
            self.import_cut_at = None
        self.detector.export_curtailed = export_baseline_w is not None and self.holds_cut(
            "export", now
        )
        self.detector.import_curtailed = import_baseline_w is not None and self.holds_cut(
            "import", now
        )
        if sample.age_s > configuration.stale_age_s:
            return self.communication_unavailable()

        filtered = self.filter.update(sample.raw_voltage_v, sample.monotonic_s)
        self._update_sensitivity(sample)
        immediate_mode = self.detector._candidate(sample)
        importing = self.detector.importing(sample)
        minimum_voltage_v, maximum_voltage_v = self._voltage_bounds(sample)
        self.voltage_bounds_v = (minimum_voltage_v, maximum_voltage_v)
        if importing and self.import_demand_ceiling_w is None:
            self.import_activation_peak_w = max(
                self.import_activation_peak_w,
                max(0, round(-sample.grid_kw * 1_000)),
            )
        if importing and sample.raw_voltage_v <= minimum_voltage_v:
            self.decision = self._evaluate_import(sample, filtered, current_import_w)
            return self.decision
        if immediate_mode == "export" and sample.raw_voltage_v >= maximum_voltage_v:
            self.decision = self._evaluate_export(sample, filtered, current_export_w)
            return self.decision
        if self.recovering:
            self.recovery_count = (
                self.recovery_count + 1 if sample.age_s <= configuration.fresh_age_s else 0
            )
            if self.recovery_count < configuration.recovery_samples:
                self.decision = ControlDecision(
                    VoltageControlState.RECOVERING,
                    ControlAction.SUSPENDED,
                    None,
                    None,
                    sample.raw_voltage_v,
                    filtered,
                    f"observing fresh telemetry ({self.recovery_count}/{configuration.recovery_samples})",
                )
                return self.decision
            self.recovering = False
            self.detector.reset()

        mode = self.detector.update(sample)
        if mode is None:
            candidate = self.detector.candidate
            if candidate != "import":
                self._reset_import_demand_tracking()
            if candidate != "export":
                self._reset_export_tracking()
            state = (
                VoltageControlState.GRID_CHARGING
                if candidate == "import"
                else VoltageControlState.EXPORTING
                if candidate == "export"
                else VoltageControlState.STANDBY
            )
            reason = (
                "waiting for activation delay" if candidate else "no sustained controllable flow"
            )
            self.decision = ControlDecision(
                state,
                ControlAction.STANDBY,
                candidate,
                None,
                sample.raw_voltage_v,
                filtered,
                reason,
            )
            return self.decision

        if immediate_mode != mode:
            current_w = current_import_w if mode == "import" else current_export_w
            self.decision = self._hold(
                mode,
                current_w,
                sample,
                filtered,
                "operating condition ended; waiting for deactivation delay",
            )
            return self.decision

        if mode == "import":
            self._reset_export_tracking()
            if importing:
                decision = self._evaluate_import(sample, filtered, current_import_w)
            else:
                self._reset_import_demand_tracking()
                decision = self._return_cut_import(sample, filtered, current_import_w)
        else:
            self._reset_import_demand_tracking()
            decision = self._evaluate_export(sample, filtered, current_export_w)
        self.decision = decision
        return decision

    def _return_cut_import(
        self, sample: GridTelemetrySample, filtered: float, current_w: int
    ) -> ControlDecision:
        """Raise a cut import limit in steps while nothing is importing.

        Usually nothing is importing because of the cut, so the demand says
        nothing about how much the site wants, and it is not cut any further:
        the limit is not what is holding the voltage down.
        """
        c = self.configuration
        clear_v = self._voltage_bounds(sample)[0] + c.safety_margin_v + c.deadband_v
        waiting = None
        if min(filtered, sample.raw_voltage_v) <= clear_v:
            waiting = "import limit stays reduced until the voltage recovers"
        elif sample.age_s > c.fresh_age_s:
            waiting = "telemetry is not fresh enough to increase"
        elif sample.monotonic_s < self.settle_until:
            waiting = "waiting for the previous change to settle"
        if waiting is not None:
            return self._hold("import", current_w, sample, filtered, waiting)
        return replace(
            self._normal_decision(
                "import",
                min(self.import_maximum_w, current_w + self._increase_step(filtered - clear_v)),
                sample,
                filtered,
                ControlAction.INCREASING,
            ),
            reason="returning the import limit in steps after a voltage cut",
        )

    def _evaluate_import(
        self, sample: GridTelemetrySample, filtered: float, current_w: int
    ) -> ControlDecision:
        c = self.configuration
        minimum_voltage_v, _ = self._voltage_bounds(sample)
        import_target_v = minimum_voltage_v + c.safety_margin_v
        measured_import_w = max(0, round(-sample.grid_kw * 1_000))
        if measured_import_w >= current_w - self.import_pinned_margin_w:
            # Demand is clipped by the ceiling, so none of the import is
            # demand the controller merely released: the site wants at least
            # this much and probably more. Discounting it here held the
            # ceiling at 10 kW with the voltage 11 V clear of the target and
            # the battery throttled to nothing, because the discount had
            # grown to the whole of the headroom.
            self.import_controlled_demand_w = 0
        measured_ceiling_w = max(
            c.minimum_import_w,
            min(
                self.import_maximum_w,
                round(measured_import_w - self.import_controlled_demand_w)
                + c.import_headroom_w
                + self.import_manual_bias_w,
            ),
        )
        if self.import_demand_ceiling_w is None:
            self.import_demand_ceiling_w = max(
                c.minimum_import_w,
                min(
                    self.import_maximum_w,
                    self.import_activation_peak_w + c.import_headroom_w,
                ),
            )
        elif sample.age_s <= c.fresh_age_s:
            pending_import_response = (
                self.pending_observation is not None and self.pending_observation.mode == "import"
            )
            ceiling_delta_w = measured_ceiling_w - self.import_demand_ceiling_w
            if ceiling_delta_w >= self.import_ceiling_hysteresis_w and not pending_import_response:
                self.import_demand_ceiling_w = measured_ceiling_w
                self.import_lower_ceiling_candidate_w = None
                self.import_lower_ceiling_since = None
            elif pending_import_response:
                # Do not treat the demand response to our own command as a
                # sustained household-demand reduction.
                self.import_lower_ceiling_candidate_w = None
                self.import_lower_ceiling_since = None
            elif ceiling_delta_w <= -self.import_ceiling_hysteresis_w:
                if (
                    self.import_lower_ceiling_candidate_w is None
                    or abs(measured_ceiling_w - self.import_lower_ceiling_candidate_w)
                    >= self.import_ceiling_hysteresis_w
                ):
                    self.import_lower_ceiling_candidate_w = measured_ceiling_w
                    self.import_lower_ceiling_since = sample.monotonic_s
                elif (
                    self.import_lower_ceiling_since is not None
                    and sample.monotonic_s - self.import_lower_ceiling_since
                    >= self.import_demand_reduction_delay_s
                ):
                    self.import_demand_ceiling_w = measured_ceiling_w
                    self.import_lower_ceiling_candidate_w = None
                    self.import_lower_ceiling_since = None
            else:
                self.import_lower_ceiling_candidate_w = None
                self.import_lower_ceiling_since = None
        demand_ceiling_w = min(self.import_demand_ceiling_w, self.import_maximum_w)
        if sample.raw_voltage_v <= minimum_voltage_v:
            # What is really being imported, not what the limit would allow: a
            # limit well above the import can be cut several times over without
            # moving the voltage. While the inverter is still following the last
            # cut the measurement is on its way down, so counting from it again
            # would drive the limit to the floor; the limit itself is used then.
            responding = (
                self.import_emergency_at is not None
                and sample.monotonic_s - self.import_emergency_at < c.settle_time_s
            )
            base_w = current_w if responding else min(current_w, measured_import_w)
            if not responding:
                self.import_emergency_at = sample.monotonic_s
            self.import_cut_at = sample.monotonic_s
            desired = min(
                current_w,
                max(c.minimum_import_w, base_w - c.emergency_reduction_w),
            )
            return ControlDecision(
                VoltageControlState.EMERGENCY_LOW_VOLTAGE,
                ControlAction.EMERGENCY,
                "import",
                desired,
                sample.raw_voltage_v,
                filtered,
                "raw PCC voltage reached the absolute minimum",
                True,
            )
        if filtered < import_target_v - c.deadband_v:
            reduction = (
                c.near_limit_reduction_w
                if sample.raw_voltage_v <= minimum_voltage_v + c.deadband_v
                else c.reduction_step_w
            )
            self.import_cut_at = sample.monotonic_s
            desired = min(current_w, max(c.minimum_import_w, current_w - reduction))
            return self._normal_decision(
                "import", desired, sample, filtered, ControlAction.REDUCING
            )
        if current_w > demand_ceiling_w:
            return ControlDecision(
                VoltageControlState.IMPORT_REGULATING,
                ControlAction.REDUCING,
                "import",
                demand_ceiling_w,
                sample.raw_voltage_v,
                filtered,
                f"trimming unused allowance to {c.import_headroom_w / 1_000:g} kW "
                "above measured import",
                allowance_trim=True,
            )
        if filtered > import_target_v + c.deadband_v:
            if sample.age_s > c.fresh_age_s:
                return self._hold(
                    "import",
                    current_w,
                    sample,
                    filtered,
                    "telemetry is not fresh enough to increase",
                )
            if sample.monotonic_s < self.settle_until:
                return self._hold(
                    "import",
                    current_w,
                    sample,
                    filtered,
                    "waiting for the previous change to settle",
                )
            headroom = filtered - (import_target_v + c.deadband_v)
            desired = min(demand_ceiling_w, current_w + self._increase_step(headroom))
            if desired == current_w:
                return self._hold(
                    "import",
                    current_w,
                    sample,
                    filtered,
                    # Not the demand's doing: the household's own limit is one of
                    # these, and nobody would look for it under another name.
                    f"maximum permitted import of {self.import_maximum_w / 1_000:g} kW reached"
                    if current_w >= self.import_maximum_w
                    else f"{c.import_headroom_w / 1_000:g} kW demand headroom reached",
                )
            return self._normal_decision(
                "import", desired, sample, filtered, ControlAction.INCREASING
            )
        return self._hold(
            "import", current_w, sample, filtered, "voltage is inside the import deadband"
        )

    def _evaluate_export(
        self, sample: GridTelemetrySample, filtered: float, current_w: int
    ) -> ControlDecision:
        c = self.configuration
        _, maximum_voltage_v = self._voltage_bounds(sample)
        export_target_v = maximum_voltage_v - c.safety_margin_v
        # What is really being exported, not what the limit would allow. The
        # house absorbs part of the generation, so the limit is routinely far
        # above the export and cutting it by a step then changes nothing.
        measured_export_w = max(0, round(sample.grid_kw * 1_000))
        ceiling_w = min(self.export_maximum_w, measured_export_w + c.export_headroom_w)
        if sample.raw_voltage_v >= maximum_voltage_v:
            self.export_cut_at = sample.monotonic_s
            self.export_lower_since = None
            desired = max(0, min(current_w, measured_export_w) - c.emergency_reduction_w)
            return ControlDecision(
                VoltageControlState.EMERGENCY_HIGH_VOLTAGE,
                ControlAction.EMERGENCY,
                "export",
                desired,
                sample.raw_voltage_v,
                filtered,
                "raw PCC voltage reached the absolute maximum",
                True,
            )
        if filtered > export_target_v + c.deadband_v:
            reduction = (
                c.near_limit_reduction_w
                if sample.raw_voltage_v >= maximum_voltage_v - c.deadband_v
                else c.reduction_step_w
            )
            self.export_cut_at = sample.monotonic_s
            self.export_lower_since = None
            desired = max(0, min(current_w, ceiling_w) - reduction)
            return self._normal_decision(
                "export", desired, sample, filtered, ControlAction.REDUCING
            )
        # An allowance well above what is being exported is a jump waiting for
        # the house load to drop: bring it down to the real export plus the
        # headroom. The first evaluation after activation does it at once; later
        # falls must persist, so passing house load does not make the limit
        # chase every dip.
        excess_w = current_w - ceiling_w
        if excess_w > 0:
            if not self.export_ceiling_ready:
                self.export_ceiling_ready = True
                self.export_lower_since = None
                return self._trim_export(ceiling_w, sample, filtered)
            if excess_w >= self.export_ceiling_hysteresis_w:
                if self.export_lower_since is None:
                    self.export_lower_since = sample.monotonic_s
                elif (
                    sample.monotonic_s - self.export_lower_since
                    >= self.export_demand_reduction_delay_s
                ):
                    self.export_lower_since = None
                    return self._trim_export(ceiling_w, sample, filtered)
            else:
                self.export_lower_since = None
        else:
            self.export_ceiling_ready = True
            self.export_lower_since = None
        if filtered < export_target_v - c.deadband_v:
            if sample.age_s > c.fresh_age_s:
                return self._hold(
                    "export",
                    current_w,
                    sample,
                    filtered,
                    "telemetry is not fresh enough to increase",
                )
            if sample.monotonic_s < self.settle_until:
                return self._hold(
                    "export",
                    current_w,
                    sample,
                    filtered,
                    "waiting for the previous change to settle",
                )
            if excess_w > 0:
                # Raising a limit the export is not touching changes nothing
                # now and only widens the jump a load drop would cause.
                return self._hold(
                    "export",
                    current_w,
                    sample,
                    filtered,
                    f"export limit is not binding ({measured_export_w / 1_000:.1f} kW "
                    "exported); not raising it",
                )
            headroom = (export_target_v - c.deadband_v) - filtered
            desired = min(
                self.export_maximum_w,
                current_w + self._increase_step(headroom),
            )
            if desired == current_w:
                return self._hold(
                    "export", current_w, sample, filtered, "maximum permitted export reached"
                )
            return self._normal_decision(
                "export", desired, sample, filtered, ControlAction.INCREASING
            )
        return self._hold(
            "export", current_w, sample, filtered, "voltage is inside the export deadband"
        )

    def _trim_export(
        self, ceiling_w: int, sample: GridTelemetrySample, filtered: float
    ) -> ControlDecision:
        c = self.configuration
        return ControlDecision(
            VoltageControlState.EXPORT_REGULATING,
            ControlAction.REDUCING,
            "export",
            ceiling_w,
            sample.raw_voltage_v,
            filtered,
            f"trimming unused export allowance to {c.export_headroom_w / 1_000:g} kW "
            "above measured export",
        )

    @staticmethod
    def _state(mode: str) -> VoltageControlState:
        return (
            VoltageControlState.IMPORT_REGULATING
            if mode == "import"
            else VoltageControlState.EXPORT_REGULATING
        )

    def _normal_decision(
        self,
        mode: str,
        desired_w: int,
        sample: GridTelemetrySample,
        filtered: float,
        action: ControlAction,
    ) -> ControlDecision:
        return ControlDecision(
            self._state(mode),
            action,
            mode,
            desired_w,
            sample.raw_voltage_v,
            filtered,
            f"{action.value.lower()} {mode} allowance",
        )

    def _hold(
        self,
        mode: str,
        current_w: int,
        sample: GridTelemetrySample,
        filtered: float,
        reason: str,
    ) -> ControlDecision:
        return ControlDecision(
            self._state(mode),
            ControlAction.HOLDING,
            mode,
            current_w,
            sample.raw_voltage_v,
            filtered,
            reason,
        )


def allocate_import_step(
    delta_w: float,
    *,
    battery_w: int,
    battery_min_w: int,
    battery_max_w: int,
    ev_w: int,
    ev_min_w: int,
    ev_max_w: int,
    priority: str,
) -> tuple[int, int]:
    """Split a change to the site's import ceiling between the battery's
    charging limit and the EV's charging current, in watts, honouring each
    side's own floor and ceiling.

    `delta_w` is negative to cut import, positive to restore it — this is the
    watt change DynamicVoltageController already decided to make to the
    Solis import register, computed exactly as it always has been, with no
    knowledge of Hypervolt. This function only decides which of the two
    controllable consumers absorbs that change.

    `priority` names who is protected here, which is not always the charge
    order: `ChargeSharing.cut_floor_w` expresses every order but the plain
    "balanced" as "ev" with a floor under the battery.

    Under "battery" priority the EV is the flexible resource: it absorbs a
    cut first, down to `ev_min_w`, and — deliberately symmetrically — also
    absorbs a restore first, up to `ev_max_w`, before the battery's own
    ceiling moves at all. "ev" priority is the mirror image, with the battery
    charging limit as the flexible side. Either way, whichever side is
    already at its own limit spills the remainder onto the other rather than
    leaving it unapplied. "balanced" splits `delta_w` evenly between both
    sides up front, then spills any leftover — because one side hit its own
    limit — onto whichever side still has room.

    Both returned values are rounded to whole watts; everything in between is
    kept as float so repeated small steps do not accumulate rounding error.
    """

    def move(current: float, minimum: int, maximum: int, amount: float) -> tuple[float, float]:
        new_value = min(maximum, max(minimum, current + amount))
        return new_value, new_value - current

    if priority not in EV_PRIORITIES:
        raise ValueError(f"priority must be one of {', '.join(EV_PRIORITIES)}")

    if priority in ("battery", "ev"):
        if priority == "battery":
            first = (ev_w, ev_min_w, ev_max_w)
            second = (battery_w, battery_min_w, battery_max_w)
        else:
            first = (battery_w, battery_min_w, battery_max_w)
            second = (ev_w, ev_min_w, ev_max_w)
        new_first, absorbed = move(*first, delta_w)
        new_second, _ = move(*second, delta_w - absorbed)
        battery_result, ev_result = (
            (new_second, new_first) if priority == "battery" else (new_first, new_second)
        )
    else:
        new_battery, battery_absorbed = move(battery_w, battery_min_w, battery_max_w, delta_w / 2)
        new_ev, ev_absorbed = move(ev_w, ev_min_w, ev_max_w, delta_w / 2)
        leftover = delta_w - battery_absorbed - ev_absorbed
        new_battery, extra = move(new_battery, battery_min_w, battery_max_w, leftover)
        new_ev, _ = move(new_ev, ev_min_w, ev_max_w, leftover - extra)
        battery_result, ev_result = new_battery, new_ev
    return round(battery_result), round(ev_result)


class SharingSample(NamedTuple):
    """What `ChargeSharing.tick` is told about one poll."""

    now: float
    ceiling_w: float
    import_w: float
    # Positive while charging, negative while discharging.
    battery_w: float
    voltage_v: float
    filtered_voltage_v: float
    # Above the first the voltage is clear; below the second nothing is raised.
    clear_voltage_v: float
    hold_voltage_v: float
    sensitivity_v_per_kw: float | None
    limit_a: float
    # None when the charger has not reported since it followed the last command.
    draw_a: float | None
    settled: bool


class _SharingPoint(NamedTuple):
    at: float
    house_w: float
    headroom_w: float
    battery_w: float


class _CarTarget(NamedTuple):
    car_w: float
    # How far the car may be from it before it is worth a command.
    band_w: float
    # The battery's part behind this target.
    reserve_w: float


class ChargeSharing:
    """Works out the car's current from the charge order.

    The import limit caps the whole site and the inverter gives the battery
    whatever the house and the car leave under it, so the car's current is the
    one lever that shares the power out. The first charger gets everything it
    can use, and the second what is left.

    This is a rule and nothing else: it reads measurements, never writes, and
    never changes a cut to the import limit. The car is raised only into room
    that has been measured, or against a battery measured above its part, and
    never because the limit is about to be raised.
    """

    # Import this close to the ceiling is being held down by it, so what the
    # battery takes says nothing about what it wants.
    PINNED_W = 300
    # Room left above what the battery wants, more than PINNED_W so that the
    # battery is seen to have all it wants.
    WANT_MARGIN_W = 500
    # Kept from the car when the battery has no part, so that ordinary noise in
    # the house load does not start a discharge.
    SPARE_W = 250
    BAND_W = 200
    # Wider where the battery follows the car: both ends of the split move.
    SHARE_BAND_W = 450
    STEP_W = 500
    # The inverter gives way over some seconds. A larger raise put the site
    # 1.6 kW over its limit for that long.
    MAX_RAISE_W = 2_000
    # Long enough to remember a kettle, so the car is not raised between boils.
    HOUSE_MEMORY_S = 120.0
    # How long the charger may take to follow a command before its limit is
    # judged by what the car draws anyway.
    FOLLOW_S = 20.0
    FOLLOWING_A = 1.2
    GAP_S = 30.0
    STEADY_BATTERY_W = 300
    WANT_GROWN_W = 600
    LEVEL_HYSTERESIS_PERCENT = 5
    # A level that read 0% for half a minute once handed the order over twice.
    LEVEL_HOLD_S = 60.0
    UNKNOWN_V_PER_KW = 2.0

    def __init__(
        self, configuration: DynamicVoltageConfiguration, minimum_a: float, maximum_a: float
    ):
        self.configuration = configuration
        self.minimum_a = minimum_a
        self.maximum_a = maximum_a
        self.cut_hold_s = configuration.settle_time_s
        self.raise_hold_s = 2 * configuration.settle_time_s
        # Whether the battery has reached the level at which the car comes first.
        self.level_reached = False
        self.level_judged = False
        self.level_differs_since: float | None = None
        self.commanded_at: float | None = None
        # None once the charger has confirmed it: a limit that differs after that
        # was set by hand, and is not the one from before the command.
        self.commanded_a: float | None = None
        # Whether the limit reported now may be from before an earlier command.
        self.overtook = False
        self.holding_since: float | None = None
        self.points: deque[_SharingPoint] = deque()
        # What the battery takes when nothing holds it back, once seen.
        self.battery_wants_w: float | None = None

    def configure(self, configuration: DynamicVoltageConfiguration) -> None:
        """Take a new charge order. What the house uses and what the battery
        wants have not changed, so both are kept."""
        self.configuration = configuration
        self.level_judged = False
        self.level_differs_since = None
        if not self._hands_over_at_a_level():
            self.level_reached = False

    def note_command(self, now: float, amps: float) -> None:
        """The car has been given another current: both waits start again."""
        self.commanded_at = now
        self.overtook = self.commanded_a is not None
        self.commanded_a = amps
        self.holding_since = None

    def note_limit(self, limit_a: float) -> None:
        """Take the limit the charger reports from every poll, because the one
        that confirms a command may come while nothing else is looked at."""
        if self.commanded_a is None:
            return
        if not self._reports(limit_a, self.commanded_a):
            self.overtook = False
        elif not self.overtook:
            # With a raise and then a small cut on their way, the limit from
            # before both looks like the cut. It counts once another was seen.
            self.commanded_a = None

    @staticmethod
    def _reports(limit_a: float, commanded_a: float) -> bool:
        """Less than an amp, the smallest command, but room for a charger that
        rounds a cut down to whole amps."""
        return abs(limit_a - commanded_a) < 1

    def _hands_over_at_a_level(self) -> bool:
        c = self.configuration
        return c.ev_priority == "battery" and c.battery_first_until_percent < 100

    def note_level(self, percent: float | None, now: float) -> None:
        """Take the battery's level from every poll, car or no car. One that is
        missing leaves whoever is first where they are."""
        if not self._hands_over_at_a_level() or percent is None or not 0 <= percent <= 100:
            return
        until = self.configuration.battery_first_until_percent
        if not self.level_judged:
            self.level_judged = True
            self.level_reached = percent >= until
            return
        reached = (
            percent > until - self.LEVEL_HYSTERESIS_PERCENT
            if self.level_reached
            else percent >= until
        )
        if reached == self.level_reached:
            self.level_differs_since = None
        elif self.level_differs_since is None:
            self.level_differs_since = now
        elif now - self.level_differs_since >= self.LEVEL_HOLD_S:
            self.level_reached = reached
            self.level_differs_since = None

    @property
    def first(self) -> str:
        """Who comes first now, which a battery level can change."""
        if self.configuration.ev_priority == "battery" and self.level_reached:
            return "ev"
        return self.configuration.ev_priority

    def reserve_w(self, available_w: float) -> float:
        """The battery's guaranteed part of the power left after the house."""
        c = self.configuration
        available_w = max(0.0, available_w)
        if self.first == "balanced":
            return available_w * (100 - c.ev_share_percent) / 100
        if self.first == "battery":
            return c.battery_first_w or math.inf
        # The car's limit belongs to its own order. It does not apply once the
        # battery has reached its level: no screen shows it there.
        if c.ev_priority == "ev" and c.ev_first_w:
            return max(0.0, available_w - c.ev_first_w)
        return 0.0

    def cut_floor_w(self, battery_w: float, available_after_w: float) -> int:
        """What a cut may not take from the battery while the car has any to give."""
        return round(min(battery_w, self.reserve_w(available_after_w)))

    def _target(self, sample: SharingSample, house_w: float, pinned: bool) -> _CarTarget:
        available_w = sample.ceiling_w - house_w
        reserve_w = self.reserve_w(available_w)
        wants_w = self.battery_wants_w if pinned else sample.battery_w
        band_w: float = self.BAND_W
        if wants_w is not None and reserve_w > 0 and wants_w <= reserve_w:
            # The battery cannot use all of its part, so the car gets the rest.
            car_w = available_w - wants_w - self.WANT_MARGIN_W
            reserve_w = wants_w
        elif reserve_w == math.inf:
            # Everything is the battery's until it is known what it wants.
            car_w = 0.0
        elif self.configuration.ev_priority == "ev" and reserve_w == 0:
            car_w = available_w
            band_w = 0.0  # This one only climbs, so it cannot hunt.
        else:
            car_w = available_w - max(reserve_w, self.SPARE_W)
            band_w = self.SHARE_BAND_W
        volts = sample.voltage_v
        car_w = min(self.maximum_a * volts, max(self.minimum_a * volts, car_w))
        return _CarTarget(car_w, band_w, reserve_w)

    def unconfirmed_a(self, limit_a: float, now: float) -> float | None:
        """The last command, while the charger may still be taking it and has not
        yet reported it as its limit."""
        if (
            self.commanded_at is None
            or self.commanded_a is None
            or now - self.commanded_at >= self.FOLLOW_S
            or self._reports(limit_a, self.commanded_a)
        ):
            return None
        return self.commanded_a

    def _following(self, sample: SharingSample) -> bool:
        """Whether the last command is still on its way. Until the charger
        confirms it, the limit it reports is the one before, and a car drawing
        that has not followed anything: the command would be sent again, or a cut
        replaced by a raise the charger never had time to make room for."""
        if self.commanded_at is None or sample.now - self.commanded_at >= self.FOLLOW_S:
            return False
        return (
            self.unconfirmed_a(sample.limit_a, sample.now) is not None
            or sample.draw_a is None
            or abs(sample.draw_a - sample.limit_a) > self.FOLLOWING_A
        )

    def tick(self, sample: SharingSample) -> tuple[float, str] | None:
        """The current the car should be given now and why, or None to leave it."""
        if not sample.settled:
            return None
        now = sample.now
        if self._following(sample):
            return None
        draw_a = sample.limit_a if sample.draw_a is None else sample.draw_a
        draw_w = draw_a * sample.voltage_v
        headroom_w = sample.ceiling_w - sample.import_w
        pinned = headroom_w < self.PINNED_W
        if self.points and now - self.points[-1].at > self.GAP_S:
            self.points.clear()
            self.holding_since = None
            self.battery_wants_w = None
        if self.holding_since is None:
            self.holding_since = now
        self.points.append(
            _SharingPoint(
                now, sample.import_w - draw_w - sample.battery_w, headroom_w, sample.battery_w
            )
        )
        while now - self.points[0].at > self.HOUSE_MEMORY_S:
            self.points.popleft()
        recent = [
            point
            for point in self.points
            if point.at >= max(self.holding_since, now - self.raise_hold_s)
        ]
        lasted_s = now - self.holding_since
        steady = all(
            abs(point.battery_w - sample.battery_w) < self.STEADY_BATTERY_W for point in recent
        )
        if pinned:
            if (
                self.battery_wants_w is not None
                and sample.battery_w > self.battery_wants_w + self.WANT_GROWN_W
            ):
                self.battery_wants_w = None
        elif (
            lasted_s >= self.raise_hold_s
            and steady
            and all(point.headroom_w >= self.PINNED_W for point in recent)
        ):
            self.battery_wants_w = sample.battery_w

        if lasted_s >= self.cut_hold_s and sample.limit_a > self.minimum_a:
            amps = self._lowered(sample, recent, draw_w, pinned)
            if amps is not None:
                return amps, "leaving the battery its part"
        if (
            lasted_s >= self.raise_hold_s
            and sample.limit_a < self.maximum_a
            # A car not using what it has cannot use more.
            and sample.limit_a - draw_a <= self.FOLLOWING_A
            and (pinned or steady)
        ):
            amps = self._raised(sample, recent, pinned)
            if amps is not None:
                return amps, "giving the car its part"
        return None

    @staticmethod
    def _whole_amps(watts: float, volts: float) -> int:
        """A charger that rounds down would never show a smaller step, and the
        same command would be sent for ever. The margin is for the division:
        24 A turned into watts and back can come to a hair under 24, and the car
        was then sent 23 A and 24 A in turn."""
        return math.floor(watts / volts + 0.02)

    def _lowered(
        self, sample: SharingSample, recent: Sequence[_SharingPoint], draw_w: float, pinned: bool
    ) -> float | None:
        """One command, straight to the target. The lowest house load counts, so
        that a passing one does not cost the car anything."""
        since = sample.now - self.cut_hold_s
        house_w = min(point.house_w for point in recent if point.at >= since)
        target = self._target(sample, house_w, pinned)
        car_w = target.car_w
        if self.configuration.ev_priority == "ev":
            # The battery covers a house load that comes on top of a car in
            # first place; the car keeps what it was promised.
            car_w = max(car_w, self.configuration.ev_first_w or self.maximum_a * sample.voltage_v)
        amps = max(self.minimum_a, self._whole_amps(car_w, sample.voltage_v))
        return amps if draw_w - car_w > target.band_w and amps < sample.limit_a else None

    def _raised(
        self, sample: SharingSample, recent: Sequence[_SharingPoint], pinned: bool
    ) -> float | None:
        """A step up, no larger than the voltage and the inverter can follow."""
        volts = sample.voltage_v
        limit_w = sample.limit_a * volts
        points = recent if self.configuration.ev_priority == "ev" else self.points
        target = self._target(sample, max(point.house_w for point in points), pinned)
        wish_w = target.car_w - limit_w
        # The last amp to the maximum is worth a command, whatever the band.
        if wish_w < min(target.band_w, self.maximum_a * volts - limit_w - 1):
            return None
        # The filter takes about ten seconds to show a sag. A raise sized by it
        # alone turned a sag the site could stand into an emergency.
        measured_v = min(sample.filtered_voltage_v, volts)
        if measured_v > sample.clear_voltage_v:
            spare_v = measured_v - sample.clear_voltage_v
            step_w = spare_v / (sample.sensitivity_v_per_kw or self.UNKNOWN_V_PER_KW) * 500
            wish_w = min(wish_w, self.MAX_RAISE_W, max(self.STEP_W, step_w))
        elif (
            measured_v < sample.hold_voltage_v or sample.battery_w - target.reserve_w < self.STEP_W
        ):
            return None
        else:
            # The voltage controller holds the voltage in this band for as long
            # as the voltage limits the import, so waiting for it to clear would
            # be waiting for ever. The battery has power that is the car's, and
            # moving it from one to the other leaves the import as it is.
            wish_w = min(wish_w, self.STEP_W if pinned else volts)
        amps = min(self.maximum_a, self._whole_amps(limit_w + wish_w, volts))
        return amps if amps > sample.limit_a else None


class JournalError(Exception):
    """The recovery record could not be read from or written to its disk.

    Deliberately not an OSError: a full disk used to be handled as a lost
    connection to the inverter, which dropped a healthy session on every poll
    and hid the real cause.
    """


class ControllerJournal:
    """Small crash-recovery record; it contains configuration state, not telemetry."""

    # Blocks kept back on the journal's disk. Every limit change needs a journal
    # record first, so without them a disk filled by anything else would stop
    # the voltage being protected.
    SPARE_BYTES = 8_192

    def __init__(self, path: Path, device_identity: str | None = None):
        self.path = path
        self.device_identity = device_identity or str(path.resolve())
        self.lock_descriptor: int | None = None

    def acquire_lock(self) -> None:
        directory = Path(tempfile.gettempdir()) / f"solis-control-{os.getuid()}"
        key = hashlib.sha256(self.device_identity.encode()).hexdigest()
        try:
            directory.mkdir(mode=0o700, exist_ok=True)
            descriptor = os.open(directory / f"{key}.lock", os.O_CREAT | os.O_RDWR, 0o600)
        except OSError as exc:
            raise JournalError(f"the controller lock cannot be created: {exc}") from exc
        try:
            fcntl.flock(descriptor, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError:
            os.close(descriptor)
            raise RuntimeError("another controller already owns this inverter") from None
        self.lock_descriptor = descriptor

    def close(self) -> None:
        if self.lock_descriptor is not None:
            os.close(self.lock_descriptor)
            self.lock_descriptor = None

    def load(self) -> dict[str, Any] | None:
        try:
            value = json.loads(self.path.read_text(encoding="utf-8"))
        except FileNotFoundError:
            return None
        except OSError as exc:
            raise JournalError(f"the recovery journal cannot be read: {exc}") from exc
        if not isinstance(value, dict) or value.get("device_identity") != self.device_identity:
            raise ValueError("control journal identity is missing or does not match this inverter")
        return value

    @property
    def spare_path(self) -> Path:
        return self.path.with_suffix(self.path.suffix + ".spare")

    def write(self, value: dict[str, Any]) -> None:
        try:
            try:
                self._write(value)
            except OSError as exc:
                if exc.errno not in (errno.ENOSPC, errno.EDQUOT) or not self.spare_path.exists():
                    raise
                # Give the kept blocks up to this record. Replacing the journal
                # frees as many again, so the spare can usually be put back.
                self.spare_path.unlink()
                self._write(value)
        except OSError as exc:
            raise JournalError(f"the recovery journal cannot be written: {exc}") from exc
        self._reserve()

    def _write(self, value: dict[str, Any]) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
        temporary = self.path.with_suffix(self.path.suffix + ".tmp")
        descriptor = os.open(temporary, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        with os.fdopen(descriptor, "w", encoding="utf-8") as destination:
            json.dump(value, destination, sort_keys=True)
            destination.flush()
            os.fsync(destination.fileno())
        os.replace(temporary, self.path)
        descriptor = os.open(self.path.parent, os.O_RDONLY)
        try:
            os.fsync(descriptor)
        finally:
            os.close(descriptor)

    def _reserve(self) -> None:
        if self.spare_path.exists():
            return
        try:
            descriptor = os.open(self.spare_path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
            try:
                written = os.write(descriptor, os.urandom(self.SPARE_BYTES))
                os.fsync(descriptor)
            finally:
                os.close(descriptor)
            if written < self.SPARE_BYTES:
                self.spare_path.unlink()
        except OSError:
            # Only a reserve: the journal itself has just been written.
            with contextlib.suppress(OSError):
                self.spare_path.unlink()

    def start(
        self,
        session_id: str,
        baseline_import_raw: int,
        baseline_export_raw: int,
        last_import_raw: int,
        last_export_raw: int,
        timestamp: str,
        /,  # So that `extra` can replace any of these.
        **extra: Any,
    ) -> dict[str, Any]:
        value: dict[str, Any] = {
            "device_identity": self.device_identity,
            "session_id": session_id,
            "clean_shutdown": False,
            "baseline_import_raw": baseline_import_raw,
            "baseline_export_raw": baseline_export_raw,
            "last_commanded_import_raw": last_import_raw,
            "last_commanded_export_raw": last_export_raw,
            "import_control_was_active": False,
            "export_control_was_active": False,
            "timestamp": timestamp,
            **extra,
        }
        self.write(value)
        return value

    @staticmethod
    def _set_unsettled(value: dict[str, Any], mode: str, raws: Sequence[int]) -> None:
        """Values sent earlier that may still turn up in the register. Without
        them a restart would take one for a limit set by the household."""
        if raws:
            value[f"unsettled_{mode}_raws"] = list(raws)
        else:
            value.pop(f"unsettled_{mode}_raws", None)

    def update_command(
        self,
        value: dict[str, Any],
        mode: str,
        raw: int,
        timestamp: str,
        unsettled: Sequence[int] = (),
    ) -> None:
        value.pop(f"pending_{mode}_raw", None)
        self._set_unsettled(value, mode, unsettled)
        value[f"last_commanded_{mode}_raw"] = raw
        value[f"{mode}_control_was_active"] = True
        value["timestamp"] = timestamp
        self.write(value)

    def adopt_external(self, value: dict[str, Any], mode: str, raw: int, timestamp: str) -> None:
        value.pop(f"pending_{mode}_raw", None)
        value[f"baseline_{mode}_raw"] = raw
        value[f"last_commanded_{mode}_raw"] = raw
        value[f"household_{mode}_raw"] = raw
        value["timestamp"] = timestamp
        self.write(value)

    def prepare_command(
        self,
        value: dict[str, Any],
        mode: str,
        raw: int,
        voltage_cut: bool = False,
        unsettled: Sequence[int] = (),
    ) -> None:
        """Record a write that is about to be sent. `value` changes only once
        the record is on disk, because without one nothing is sent."""
        record = {
            **value,
            f"pending_{mode}_raw": raw,
            f"{mode}_voltage_cut": voltage_cut,
            "clean_shutdown": False,
        }
        self._set_unsettled(record, mode, unsettled)
        self.write(record)
        value.update(record)
        self._set_unsettled(value, mode, unsettled)

    def mark_clean(self, value: dict[str, Any], timestamp: str) -> None:
        value["clean_shutdown"] = True
        value["timestamp"] = timestamp
        self.write(value)


def configuration_dict(configuration: DynamicVoltageConfiguration) -> dict[str, Any]:
    return asdict(configuration)
