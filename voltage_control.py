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
from collections.abc import Sequence
from dataclasses import asdict, dataclass, replace
from enum import Enum
from pathlib import Path
from typing import Any

# Hardware limits Hypervolt itself enforces; see hypervolt_client.py. Kept
# here too, duplicated rather than imported, because this module is
# deliberately transport-independent and must not import a cloud client.
HYPERVOLT_MIN_CURRENT_A = 6.0
HYPERVOLT_MAX_CURRENT_A = 32.0

# The priority arbitration between battery charging and EV charging is a
# closed, three-way choice, not an open enum: "battery" and "ev" each say
# which one is backed off first when import needs to be trimmed (and which
# one gets headroom back first once it doesn't); "balanced" splits a change
# between both. Kept as plain strings, like `ControlDecision.mode`, rather
# than a str Enum, so the value serialises through `configuration_dict`'s
# blanket asdict() as an ordinary string without special-casing it there.
EV_PRIORITIES = ("battery", "ev", "balanced")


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
