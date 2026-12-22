from __future__ import annotations

import errno
import json
import os
import sqlite3
import tempfile
import time
import unittest
from dataclasses import replace
from datetime import datetime, timedelta
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from unittest.mock import patch

from hypervolt_client import HypervoltState
from solis_poll import (
    HypervoltCurrentActuator,
    HypervoltLink,
    ImportLimitActuator,
    Reading,
    VoltageControlRuntime,
    VoltageHistoryStore,
    WriteNotTaken,
    control_event,
)
from voltage_control import (
    ControlAction,
    ControllerJournal,
    DynamicVoltageConfiguration,
    DynamicVoltageController,
    ExportControlValidation,
    GridTelemetrySample,
    JournalError,
    OperatingStateDetector,
    VoltageControlState,
    VoltageFilter,
    allocate_import_step,
    export_validation_path,
)


def sample(
    now: float,
    voltage: float = 220.0,
    grid_kw: float = -2.0,
    battery_status: str = "Charging",
    age_s: float = 0.0,
    ev_charging: bool = False,
    ev_power_w: float = 0.0,
) -> GridTelemetrySample:
    return GridTelemetrySample(
        now, voltage, grid_kw, battery_status, age_s, ev_charging, ev_power_w
    )


class ConfigurationTests(unittest.TestCase):
    def test_export_requires_the_installation_validation_gate(self):
        configuration = DynamicVoltageConfiguration(enabled=True, export_enabled=True)
        with self.assertRaisesRegex(ValueError, "blocked"):
            configuration.validate()

    def test_site_permission_caps_the_dynamic_export_maximum(self):
        configuration = DynamicVoltageConfiguration(
            maximum_export_w=12_000, site_export_permission_w=10_000
        )
        self.assertEqual(configuration.effective_maximum_export_w, 10_000)


class ExportControlValidationTests(unittest.TestCase):
    def evidence(self, **changes: object) -> dict[str, object]:
        value: dict[str, object] = {
            "device_identity": "inverter.local:502/1",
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
        value.update(changes)
        return value

    def test_matching_restored_evidence_enables_export(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "validation.json"
            path.write_text(json.dumps(self.evidence()), encoding="utf-8")
            validation = ExportControlValidation.load(path, "inverter.local:502/1")
        self.assertIsNotNone(validation)
        self.assertEqual(validation.test_raw, 30)

    def test_missing_evidence_keeps_export_disabled(self):
        with tempfile.TemporaryDirectory() as directory:
            validation = ExportControlValidation.load(
                Path(directory) / "missing.json", "inverter.local:502/1"
            )
        self.assertIsNone(validation)

    def test_mismatched_endpoint_and_unrestored_baseline_fail_closed(self):
        for evidence, message in (
            (self.evidence(), "does not match"),
            (self.evidence(restored_raw=30), "restoration"),
        ):
            with self.subTest(message=message), tempfile.TemporaryDirectory() as directory:
                path = Path(directory) / "validation.json"
                path.write_text(json.dumps(evidence), encoding="utf-8")
                identity = (
                    "other-inverter.local:502/1"
                    if message == "does not match"
                    else "inverter.local:502/1"
                )
                with self.assertRaisesRegex(ValueError, message):
                    ExportControlValidation.load(path, identity)

    def test_evidence_path_is_stable_and_scoped_to_endpoint(self):
        state = Path("state")
        first = export_validation_path(state, "inverter.local:502/1")
        second = export_validation_path(state, "other-inverter.local:502/1")
        self.assertEqual(first, export_validation_path(state, "inverter.local:502/1"))
        self.assertNotEqual(first, second)


class FilterAndStateTests(unittest.TestCase):
    def test_filter_moves_towards_new_samples_and_can_be_reset(self):
        voltage_filter = VoltageFilter(6)
        self.assertEqual(voltage_filter.update(220, 0), 220)
        filtered = voltage_filter.update(226, 6)
        self.assertGreater(filtered, 220)
        self.assertLess(filtered, 226)
        voltage_filter.reset()
        self.assertEqual(voltage_filter.update(215, 20), 215)

    def test_household_import_does_not_activate_without_battery_charging(self):
        configuration = DynamicVoltageConfiguration(enabled=True, activation_delay_s=1)
        detector = OperatingStateDetector(configuration)
        self.assertIsNone(detector.update(sample(0, battery_status="Idle")))
        self.assertIsNone(detector.update(sample(2, battery_status="Idle")))

    def test_sustained_grid_charging_activates_and_brief_transient_does_not(self):
        configuration = DynamicVoltageConfiguration(enabled=True, activation_delay_s=5)
        detector = OperatingStateDetector(configuration)
        self.assertIsNone(detector.update(sample(0)))
        self.assertIsNone(detector.update(sample(4)))
        self.assertEqual(detector.update(sample(5)), "import")

        detector.reset()
        self.assertIsNone(detector.update(sample(10)))
        self.assertIsNone(detector.update(sample(12, grid_kw=0, battery_status="Idle")))
        self.assertIsNone(detector.update(sample(20)))

    def test_deactivation_delay_prevents_zero_crossing_flap(self):
        configuration = DynamicVoltageConfiguration(
            enabled=True, activation_delay_s=0, deactivation_delay_s=10
        )
        detector = OperatingStateDetector(configuration)
        detector.update(sample(0))
        self.assertEqual(detector.update(sample(0)), "import")
        self.assertEqual(detector.update(sample(1, grid_kw=0)), "import")
        self.assertEqual(detector.update(sample(10, grid_kw=0)), "import")
        self.assertIsNone(detector.update(sample(11, grid_kw=0)))

    def test_deactivation_hysteresis_cannot_increase_power(self):
        configuration = DynamicVoltageConfiguration(
            enabled=True,
            activation_delay_s=0,
            deactivation_delay_s=10,
            filter_time_constant_s=0.01,
        )
        controller = DynamicVoltageController(configuration)
        controller.evaluate(sample(0, voltage=225), 10_000, 5_000)
        controller.evaluate(sample(0, voltage=225), 10_000, 5_000)
        decision = controller.evaluate(
            sample(1, voltage=225, grid_kw=0, battery_status="Idle"), 10_000, 5_000
        )
        self.assertEqual(decision.action, ControlAction.HOLDING)
        self.assertIn("deactivation delay", decision.reason)


class EvActivationAndBoundsTests(unittest.TestCase):
    def test_ev_charging_alone_activates_import_when_hypervolt_is_enabled(self):
        configuration = DynamicVoltageConfiguration(
            enabled=True, hypervolt_enabled=True, activation_delay_s=0
        )
        detector = OperatingStateDetector(configuration)
        detector.update(sample(0, battery_status="Idle", ev_charging=True))
        self.assertEqual(
            detector.update(sample(0, battery_status="Idle", ev_charging=True)), "import"
        )

    def test_ev_charging_is_ignored_for_activation_while_hypervolt_is_disabled(self):
        """A stray ev_charging=True must not matter until the feature is on."""
        configuration = DynamicVoltageConfiguration(enabled=True, activation_delay_s=0)
        detector = OperatingStateDetector(configuration)
        detector.update(sample(0, battery_status="Idle", ev_charging=True))
        self.assertIsNone(detector.update(sample(0, battery_status="Idle", ev_charging=True)))

    def test_ev_charging_narrows_the_emergency_threshold(self):
        configuration = DynamicVoltageConfiguration(
            enabled=True,
            hypervolt_enabled=True,
            minimum_voltage_v=210,
            ev_minimum_voltage_v=216,
            activation_delay_s=0,
            filter_time_constant_s=0.01,
        )
        controller = DynamicVoltageController(configuration)
        # 213 V is inside the general band (>= 210) but outside the tighter
        # EV band (< 216), so only the EV-charging sample must trip emergency.
        decision = controller.evaluate(
            sample(0, voltage=213, battery_status="Idle", ev_charging=False), 10_000, 0
        )
        self.assertNotEqual(decision.state, VoltageControlState.EMERGENCY_LOW_VOLTAGE)

        controller = DynamicVoltageController(configuration)
        decision = controller.evaluate(
            sample(0, voltage=213, battery_status="Idle", ev_charging=True), 10_000, 0
        )
        self.assertEqual(decision.state, VoltageControlState.EMERGENCY_LOW_VOLTAGE)

    def test_ev_bounds_never_widen_the_general_band(self):
        """Whichever bound is tighter always wins, from either side."""
        configuration = DynamicVoltageConfiguration(
            enabled=True,
            hypervolt_enabled=True,
            minimum_voltage_v=215,
            maximum_voltage_v=258,
            ev_minimum_voltage_v=180,  # deliberately looser than the general band
            ev_maximum_voltage_v=280,
            activation_delay_s=0,
            filter_time_constant_s=0.01,
        )
        controller = DynamicVoltageController(configuration)
        decision = controller.evaluate(
            sample(0, voltage=214, battery_status="Idle", ev_charging=True), 10_000, 0
        )
        self.assertEqual(decision.state, VoltageControlState.EMERGENCY_LOW_VOLTAGE)

    def test_configuration_rejects_nonsense_ev_settings(self):
        with self.assertRaisesRegex(ValueError, "Hypervolt voltage limits"):
            DynamicVoltageConfiguration(
                ev_minimum_voltage_v=260, ev_maximum_voltage_v=250
            ).validate()
        with self.assertRaisesRegex(ValueError, "Hypervolt current limits"):
            DynamicVoltageConfiguration(ev_minimum_current_a=40).validate()
        with self.assertRaisesRegex(ValueError, "ev-priority"):
            DynamicVoltageConfiguration(ev_priority="whichever").validate()


class OctopusChargeWindowTests(unittest.TestCase):
    """A planned Octopus charge holds the band to the charger's limits before
    the car draws anything, and the general band returns once it ends."""

    @staticmethod
    def exporting(now: float, voltage: float, window: bool) -> GridTelemetrySample:
        return GridTelemetrySample(now, voltage, 3.0, "Idle", 0.0, ev_charge_window=window)

    @staticmethod
    def configuration(**overrides: object) -> DynamicVoltageConfiguration:
        values: dict[str, object] = {
            "enabled": True,
            "export_enabled": True,
            "export_control_validated": True,
            "octopus_enabled": True,
            "activation_delay_s": 0,
            "settle_time_s": 0,
            "filter_time_constant_s": 0.01,
        }
        values.update(overrides)
        return DynamicVoltageConfiguration(**values)  # type: ignore[arg-type]

    def test_a_planned_charge_makes_254_v_an_emergency(self):
        """254 V is inside the general 258 V ceiling but over the 253 V at
        which Hypervolt trips, the export-window failure this exists for."""
        controller = DynamicVoltageController(self.configuration())
        decision = controller.evaluate(self.exporting(0, 254, window=False), 0, 5_000)
        self.assertNotEqual(decision.state, VoltageControlState.EMERGENCY_HIGH_VOLTAGE)

        controller = DynamicVoltageController(self.configuration())
        decision = controller.evaluate(self.exporting(0, 254, window=True), 0, 5_000)
        self.assertEqual(decision.state, VoltageControlState.EMERGENCY_HIGH_VOLTAGE)
        # 3 kW is being exported, so the emergency cuts from that, not from the
        # 5 kW limit above it.
        self.assertEqual(decision.desired_limit_w, 1_000)
        self.assertEqual(controller.voltage_bounds_v, (215.0, 253.0))

    def test_the_window_is_ignored_while_octopus_is_disabled(self):
        controller = DynamicVoltageController(self.configuration(octopus_enabled=False))
        decision = controller.evaluate(self.exporting(0, 254, window=True), 0, 5_000)
        self.assertNotEqual(decision.state, VoltageControlState.EMERGENCY_HIGH_VOLTAGE)
        self.assertEqual(controller.voltage_bounds_v, (215.0, 258.0))

    def test_the_general_band_returns_after_the_window(self):
        controller = DynamicVoltageController(self.configuration())
        controller.evaluate(self.exporting(0, 252.6, window=True), 0, 5_000)
        during = controller.evaluate(self.exporting(1, 252.6, window=True), 0, 5_000)
        self.assertEqual(during.action, ControlAction.REDUCING)

        after = controller.evaluate(self.exporting(2, 252.6, window=False), 0, 3_500)
        self.assertEqual(controller.voltage_bounds_v, (215.0, 258.0))
        self.assertEqual(after.action, ControlAction.INCREASING)

    def test_hypervolt_defaults_match_its_pen_protection(self):
        configuration = DynamicVoltageConfiguration()
        self.assertEqual(
            (configuration.ev_minimum_voltage_v, configuration.ev_maximum_voltage_v),
            (207.0, 253.0),
        )

    def test_lead_time_is_bounded(self):
        with self.assertRaisesRegex(ValueError, "lead time"):
            DynamicVoltageConfiguration(octopus_lead_time_s=-1).validate()
        with self.assertRaisesRegex(ValueError, "finite"):
            DynamicVoltageConfiguration(octopus_lead_time_s=float("nan")).validate()


class AllocateImportStepTests(unittest.TestCase):
    bounds = {
        "battery_min_w": 1_000,
        "battery_max_w": 14_000,
        "ev_min_w": 1_380,
        "ev_max_w": 7_360,
    }

    def test_battery_priority_cuts_the_ev_first(self):
        battery_w, ev_w = allocate_import_step(
            -500, battery_w=10_000, ev_w=5_000, priority="battery", **self.bounds
        )
        self.assertEqual(battery_w, 10_000)
        self.assertEqual(ev_w, 4_500)

    def test_battery_priority_spills_to_battery_once_the_ev_hits_its_floor(self):
        battery_w, ev_w = allocate_import_step(
            -2_000, battery_w=10_000, ev_w=1_500, priority="battery", **self.bounds
        )
        self.assertEqual(ev_w, 1_380)  # floor, not fully absorbed
        self.assertEqual(battery_w, 10_000 - (2_000 - (1_500 - 1_380)))

    def test_ev_priority_cuts_the_battery_first(self):
        battery_w, ev_w = allocate_import_step(
            -500, battery_w=10_000, ev_w=5_000, priority="ev", **self.bounds
        )
        self.assertEqual(battery_w, 9_500)
        self.assertEqual(ev_w, 5_000)

    def test_ev_priority_spills_to_ev_once_the_battery_hits_its_floor(self):
        battery_w, ev_w = allocate_import_step(
            -2_000, battery_w=1_200, ev_w=5_000, priority="ev", **self.bounds
        )
        self.assertEqual(battery_w, 1_000)  # floor
        self.assertEqual(ev_w, 5_000 - (2_000 - 200))

    def test_balanced_splits_evenly_when_both_have_room(self):
        battery_w, ev_w = allocate_import_step(
            -1_000, battery_w=10_000, ev_w=5_000, priority="balanced", **self.bounds
        )
        self.assertEqual(battery_w, 9_500)
        self.assertEqual(ev_w, 4_500)

    def test_balanced_spills_the_limited_sides_share_onto_the_other(self):
        battery_w, ev_w = allocate_import_step(
            -1_000, battery_w=10_000, ev_w=1_400, priority="balanced", **self.bounds
        )
        self.assertEqual(ev_w, 1_380)  # floor; only 20 W of its 500 W share absorbed
        self.assertEqual(battery_w, 10_000 - (500 + 480))

    def test_restores_favour_the_same_side_a_cut_would_have(self):
        """Symmetric by design: the flexible resource recovers first too."""
        battery_w, ev_w = allocate_import_step(
            300, battery_w=10_000, ev_w=1_380, priority="battery", **self.bounds
        )
        self.assertEqual(battery_w, 10_000)
        self.assertEqual(ev_w, 1_680)

        battery_w, ev_w = allocate_import_step(
            300, battery_w=1_000, ev_w=5_000, priority="ev", **self.bounds
        )
        self.assertEqual(battery_w, 1_300)
        self.assertEqual(ev_w, 5_000)

    def test_nothing_left_to_give_holds_both_sides_at_their_limits(self):
        battery_w, ev_w = allocate_import_step(
            -5_000, battery_w=1_000, ev_w=1_380, priority="balanced", **self.bounds
        )
        self.assertEqual((battery_w, ev_w), (1_000, 1_380))

    def test_an_unknown_priority_is_rejected(self):
        with self.assertRaises(ValueError):
            allocate_import_step(
                -100, battery_w=5_000, ev_w=5_000, priority="whichever", **self.bounds
            )


class ControllerTests(unittest.TestCase):
    def controller(self, **changes: object) -> DynamicVoltageController:
        values = {
            "enabled": True,
            "activation_delay_s": 0,
            "settle_time_s": 5,
            "filter_time_constant_s": 0.01,
        }
        values.update(changes)
        return DynamicVoltageController(DynamicVoltageConfiguration(**values))

    def activated_decision(
        self,
        controller: DynamicVoltageController,
        current_w: int,
        voltage: float,
        now: float = 0,
    ):
        importing = sample(now, voltage, grid_kw=-current_w / 1_000)
        controller.evaluate(importing, current_w, 5_000)
        return controller.evaluate(importing, current_w, 5_000)

    def test_import_increases_holds_reduces_and_never_exceeds_maximum(self):
        controller = self.controller()
        decision = self.activated_decision(controller, 10_000, 220)
        self.assertEqual(decision.action, ControlAction.INCREASING)
        self.assertEqual(decision.desired_limit_w, 10_200)

        controller = self.controller()
        decision = self.activated_decision(controller, 10_000, 216.5)
        self.assertEqual(decision.action, ControlAction.HOLDING)

        controller = self.controller()
        decision = self.activated_decision(controller, 10_000, 215.6)
        self.assertEqual(decision.action, ControlAction.REDUCING)

        controller = self.controller(maximum_import_w=14_000)
        decision = self.activated_decision(controller, 14_000, 230)
        self.assertEqual(decision.desired_limit_w, 14_000)

    def test_import_allowance_rises_while_import_is_pinned_at_it(self):
        """Seen live: import sat at a 10 kW ceiling, the voltage was 11 V clear
        of the target, and the ceiling was trimmed rather than raised because
        demand the controller had released was discounted to nothing."""
        controller = self.controller(maximum_import_w=22_000, import_headroom_w=2_000)
        initial = sample(0, voltage=220, grid_kw=-12)
        controller.evaluate(initial, 10_000, 5_000)
        increase = controller.evaluate(initial, 10_000, 5_000)
        self.assertEqual(increase.desired_limit_w, 10_200)

        controller.command_applied("import", 10_000, 14_000, 220, 0, -12)
        controller.evaluate(sample(10, voltage=220, grid_kw=-14), 14_000, 5_000)
        self.assertEqual(controller.import_controlled_demand_w, 0)
        at_ceiling = controller.evaluate(sample(20, voltage=220, grid_kw=-14), 14_000, 5_000)
        self.assertEqual(at_ceiling.action, ControlAction.INCREASING)
        self.assertGreater(at_ceiling.desired_limit_w, 14_000)

    def test_released_demand_below_the_ceiling_still_does_not_ratchet_it(self):
        controller = self.controller(maximum_import_w=22_000, import_headroom_w=2_000)
        initial = sample(0, voltage=220, grid_kw=-12)
        controller.evaluate(initial, 14_000, 5_000)
        controller.evaluate(initial, 14_000, 5_000)
        controller.import_controlled_demand_w = 1_000
        held = controller.evaluate(sample(10, voltage=220, grid_kw=-13), 14_000, 5_000)
        self.assertEqual(controller.import_controlled_demand_w, 1_000)
        self.assertEqual(held.action, ControlAction.HOLDING)
        self.assertEqual(held.desired_limit_w, 14_000)

    def test_import_ceiling_uses_peak_during_activation_delay(self):
        controller = self.controller(
            maximum_import_w=22_000,
            import_headroom_w=2_000,
            activation_delay_s=5,
        )
        controller.evaluate(sample(0, voltage=220, grid_kw=-12), 10_000, 5_000)
        controller.evaluate(sample(3, voltage=220, grid_kw=-10), 10_000, 5_000)
        decision = controller.evaluate(sample(5, voltage=220, grid_kw=-11), 14_000, 5_000)
        self.assertEqual(decision.action, ControlAction.HOLDING)
        self.assertEqual(decision.desired_limit_w, 14_000)

    def test_unused_import_allowance_is_trimmed_to_session_ceiling(self):
        controller = self.controller(maximum_import_w=22_000, import_headroom_w=2_000)
        reported = sample(0, voltage=220, grid_kw=-12)
        controller.evaluate(reported, 22_000, 5_000)
        decision = controller.evaluate(reported, 22_000, 5_000)
        self.assertEqual(decision.action, ControlAction.REDUCING)
        self.assertEqual(decision.desired_limit_w, 14_000)
        self.assertIn("above measured import", decision.reason)

    def test_import_ceiling_tracks_falling_and_rising_external_demand(self):
        controller = self.controller(maximum_import_w=22_000, import_headroom_w=2_000)
        initial = sample(0, voltage=220, grid_kw=-12)
        controller.evaluate(initial, 10_000, 5_000)
        controller.evaluate(initial, 10_000, 5_000)
        self.assertEqual(controller.import_demand_ceiling_w, 14_000)

        falling = controller.evaluate(sample(10, voltage=220, grid_kw=-8), 14_000, 5_000)
        self.assertEqual(falling.action, ControlAction.HOLDING)
        controller.evaluate(sample(39, voltage=220, grid_kw=-8), 14_000, 5_000)
        falling = controller.evaluate(sample(40, voltage=220, grid_kw=-8), 14_000, 5_000)
        self.assertEqual(falling.action, ControlAction.REDUCING)
        self.assertEqual(falling.desired_limit_w, 10_000)
        self.assertEqual(controller.import_demand_ceiling_w, 10_000)

        rising = controller.evaluate(sample(41, voltage=220, grid_kw=-11), 10_000, 5_000)
        self.assertEqual(rising.desired_limit_w, 10_200)
        self.assertEqual(controller.import_demand_ceiling_w, 13_000)

    def test_manual_import_limit_reanchors_headroom_and_is_never_exceeded(self):
        controller = self.controller(
            maximum_import_w=22_000,
            import_headroom_w=2_000,
            settle_time_s=5,
        )
        active = sample(0, voltage=220, grid_kw=-13)
        controller.evaluate(active, 13_000, 5_000)
        controller.evaluate(active, 13_000, 5_000)

        adopted = controller.adopt_external_limit(
            "import", 16_000, sample(1, voltage=220, grid_kw=-13)
        )
        self.assertEqual(adopted.action, ControlAction.HOLDING)
        self.assertEqual(controller.import_demand_ceiling_w, 16_000)
        held = controller.evaluate(sample(6, voltage=220, grid_kw=-13), 16_000, 5_000)
        self.assertEqual(held.action, ControlAction.HOLDING)
        self.assertEqual(held.desired_limit_w, 16_000)

        # The household chose 16 kW. Demand for more used to take it to 16.2.
        more = controller.evaluate(sample(7, voltage=220, grid_kw=-15.9), 16_000, 5_000)
        self.assertEqual(more.action, ControlAction.HOLDING)
        self.assertEqual(more.desired_limit_w, 16_000)
        self.assertEqual(more.reason, "maximum permitted import of 16 kW reached")
        self.assertEqual(controller.import_demand_ceiling_w, 16_000)

    def test_import_ceiling_excludes_demand_released_by_its_own_command(self):
        controller = self.controller(
            maximum_import_w=22_000,
            import_headroom_w=2_000,
            settle_time_s=5,
        )
        # Import well under the ceiling, so it is not being held down by it.
        initial = sample(0, voltage=220, grid_kw=-12)
        controller.evaluate(initial, 13_000, 5_000)
        controller.evaluate(initial, 13_000, 5_000)
        controller.command_applied("import", 13_000, 13_200, 220, 0, -12)

        controller.evaluate(sample(1, voltage=220, grid_kw=-12.2), 13_200, 5_000)
        self.assertEqual(controller.import_demand_ceiling_w, 14_000)
        controller.evaluate(sample(5, voltage=220, grid_kw=-12.2), 13_200, 5_000)
        self.assertEqual(controller.import_controlled_demand_w, 200)
        self.assertEqual(controller.import_demand_ceiling_w, 14_000)

    def test_raw_boundary_causes_immediate_emergency_reduction(self):
        controller = DynamicVoltageController(DynamicVoltageConfiguration(enabled=True))
        decision = controller.evaluate(sample(0, 215, grid_kw=-9), 10_000, 5_000)
        self.assertEqual(decision.state, VoltageControlState.EMERGENCY_LOW_VOLTAGE)
        self.assertTrue(decision.emergency)
        # 2 kW off what is imported, so the first cut already moves the voltage.
        self.assertEqual(decision.desired_limit_w, 7_000)

    def test_an_emergency_cut_counts_from_the_import_only_until_the_inverter_follows(self):
        controller = DynamicVoltageController(DynamicVoltageConfiguration(enabled=True))
        first = controller.evaluate(sample(0, 214, grid_kw=-9), 14_000, 5_000)
        self.assertEqual(first.desired_limit_w, 7_000)
        # Half a second on the import is still falling towards 7 kW. Counting
        # from it, or from a dip below the limit, would race to the floor.
        falling = controller.evaluate(sample(0.5, 214, grid_kw=-4), 7_000, 5_000)
        self.assertEqual(falling.desired_limit_w, 5_000)
        settled = controller.evaluate(sample(6, 214, grid_kw=-4), 5_000, 5_000)
        self.assertEqual(settled.desired_limit_w, 2_000)

    def test_settle_suppresses_increases_but_not_safety_reductions(self):
        controller = self.controller()
        self.activated_decision(controller, 10_000, 218)
        controller.command_applied("import", 10_000, 10_200, 218, 0)
        decision = controller.evaluate(sample(1, 218, grid_kw=-10.2), 10_200, 5_000)
        self.assertEqual(decision.action, ControlAction.HOLDING)
        decision = controller.evaluate(sample(2, 215.5, grid_kw=-10.2), 10_200, 5_000)
        self.assertEqual(decision.action, ControlAction.REDUCING)

    def test_stale_telemetry_never_increases_and_loss_requires_recovery_samples(self):
        controller = self.controller()
        self.activated_decision(controller, 10_000, 220)
        decision = controller.evaluate(sample(1, 220, age_s=5), 10_000, 5_000)
        self.assertEqual(decision.action, ControlAction.HOLDING)
        decision = controller.evaluate(sample(2, 220, age_s=7), 10_000, 5_000)
        self.assertEqual(decision.state, VoltageControlState.COMMUNICATION_UNAVAILABLE)
        self.assertEqual(
            controller.evaluate(sample(3), 10_000, 5_000).state, VoltageControlState.RECOVERING
        )
        self.assertEqual(
            controller.evaluate(sample(4), 10_000, 5_000).state, VoltageControlState.RECOVERING
        )
        self.assertNotEqual(
            controller.evaluate(sample(5), 10_000, 5_000).state, VoltageControlState.RECOVERING
        )

    def test_recent_voltage_response_updates_but_does_not_replace_safety(self):
        controller = self.controller(settle_time_s=1)
        self.activated_decision(controller, 10_000, 220)
        controller.command_applied("import", 10_000, 12_000, 220, 0, -2)
        controller.evaluate(sample(1, 216, grid_kw=-4), 12_000, 5_000)
        self.assertAlmostEqual(controller.sensitivity_v_per_kw or 0, 2.0)
        emergency = controller.evaluate(sample(2, 214.9), 12_000, 5_000)
        self.assertTrue(emergency.emergency)

    def test_export_controller_is_symmetric_but_requires_validation(self):
        controller = self.controller(
            import_enabled=False,
            export_enabled=True,
            export_control_validated=True,
            maximum_export_w=12_000,
            site_export_permission_w=10_000,
        )
        exporting = sample(0, voltage=250, grid_kw=5, battery_status="Idle")
        controller.evaluate(exporting, 10_000, 5_000)
        increase = controller.evaluate(exporting, 10_000, 5_000)
        self.assertEqual(increase.action, ControlAction.INCREASING)
        self.assertEqual(increase.desired_limit_w, 5_200)

        emergency = controller.evaluate(
            sample(1, voltage=258, grid_kw=5, battery_status="Idle"), 10_000, 5_000
        )
        self.assertEqual(emergency.state, VoltageControlState.EMERGENCY_HIGH_VOLTAGE)
        self.assertEqual(emergency.desired_limit_w, 3_000)

    def export_controller(self, **changes: object) -> DynamicVoltageController:
        controller = self.controller(
            import_enabled=False,
            export_enabled=True,
            export_control_validated=True,
            settle_time_s=0,
            **changes,
        )
        # The first evaluation only starts the activation timer.
        controller.evaluate(sample(0, voltage=245, grid_kw=3, battery_status="Idle"), 0, 8_000)
        return controller

    def test_export_limit_is_trimmed_to_real_export_plus_headroom(self):
        """The house was absorbing most of the generation, so an 8 kW limit was
        never binding; a sudden drop in house load then jumped export to 8 kW,
        over the voltage limit, and the inverter tripped."""
        controller = self.export_controller()
        decision = controller.evaluate(
            sample(1, voltage=245, grid_kw=3, battery_status="Idle"), 0, 8_000
        )
        self.assertEqual(decision.action, ControlAction.REDUCING)
        self.assertEqual(decision.desired_limit_w, 4_000)
        self.assertIn("unused export allowance", decision.reason)

    def test_the_export_headroom_is_configurable(self):
        controller = self.export_controller(export_headroom_w=2_500)
        decision = controller.evaluate(
            sample(1, voltage=245, grid_kw=3, battery_status="Idle"), 0, 8_000
        )
        self.assertEqual(decision.desired_limit_w, 5_500)

    def test_export_limit_never_exceeds_the_inverter_rating(self):
        controller = self.export_controller(maximum_export_w=10_000, export_headroom_w=4_000)
        decision = controller.evaluate(
            sample(1, voltage=245, grid_kw=9, battery_status="Idle"), 0, 10_000
        )
        self.assertNotEqual(decision.action, ControlAction.INCREASING)
        self.assertLessEqual(decision.desired_limit_w or 0, 10_000)

    def test_an_unused_export_limit_is_not_raised_and_a_later_fall_is_trimmed(self):
        controller = self.export_controller()
        controller.evaluate(sample(1, voltage=245, grid_kw=3, battery_status="Idle"), 0, 8_000)
        # Voltage has plenty of room, but the export is nowhere near 6 kW.
        held = controller.evaluate(
            sample(2, voltage=245, grid_kw=3, battery_status="Idle"), 0, 6_000
        )
        self.assertEqual(held.action, ControlAction.HOLDING)
        self.assertIn("not binding", held.reason)
        # Only once the excess has persisted does the limit follow it down.
        still = controller.evaluate(
            sample(31, voltage=245, grid_kw=3, battery_status="Idle"), 0, 6_000
        )
        self.assertEqual(still.action, ControlAction.HOLDING)
        trimmed = controller.evaluate(
            sample(33, voltage=245, grid_kw=3, battery_status="Idle"), 0, 6_000
        )
        self.assertEqual(trimmed.action, ControlAction.REDUCING)
        self.assertEqual(trimmed.desired_limit_w, 4_000)

    def test_a_binding_export_limit_still_climbs_when_the_voltage_allows(self):
        controller = self.export_controller()
        controller.evaluate(sample(1, voltage=245, grid_kw=3, battery_status="Idle"), 0, 8_000)
        decision = controller.evaluate(
            sample(2, voltage=245, grid_kw=4, battery_status="Idle"), 0, 4_000
        )
        self.assertEqual(decision.action, ControlAction.INCREASING)
        self.assertGreater(decision.desired_limit_w or 0, 4_000)

    def test_an_export_emergency_cuts_from_what_is_exported(self):
        """From an 8 kW limit with 3 kW exported, a 2 kW step used to leave the
        limit at 6 kW and the export untouched, so it took several cycles of
        8, 6, 4 kW before anything actually fell."""
        controller = self.export_controller()
        emergency = controller.evaluate(
            sample(1, voltage=259, grid_kw=3, battery_status="Idle"), 0, 8_000
        )
        self.assertEqual(emergency.state, VoltageControlState.EMERGENCY_HIGH_VOLTAGE)
        self.assertEqual(emergency.desired_limit_w, 1_000)

    def test_a_voltage_cut_holds_export_control_only_for_a_bounded_time(self):
        controller = self.export_controller()
        controller.evaluate(sample(1, voltage=259, grid_kw=3, battery_status="Idle"), 0, 8_000)
        idle = sample(2, voltage=245, grid_kw=0, battery_status="Idle")
        controller.evaluate(idle, 0, 1_000, export_baseline_w=8_000)
        self.assertEqual(controller.detector._candidate(idle), "export")
        late = sample(700, voltage=245, grid_kw=0, battery_status="Idle")
        controller.evaluate(late, 0, 1_000, export_baseline_w=8_000)
        self.assertIsNone(controller.detector._candidate(late))


class FakeClient:
    modbus_exception = ConnectionError

    def __init__(self):
        self.raw = 100
        self.export_raw = 50
        self.writes: list[int] = []
        self.meter_voltage: float | None = 220.0
        self.meter_reads = 0
        self.link_up = True

    def read_grid_meter(self) -> tuple[float | None, float, float]:
        if not self.link_up:
            raise ConnectionError("no answer")
        self.meter_reads += 1
        return self.meter_voltage, -2.0, time.monotonic()

    def limit_retries(self, retries: int) -> None:
        pass

    def read_peak_shaving_limit_raw(self) -> int:
        return self.raw

    def set_peak_shaving_limit_raw(self, value: int) -> None:
        self.raw = value
        self.writes.append(value)

    def read_export_limit_raw(self) -> int:
        return self.export_raw

    def set_export_limit_raw(self, value: int, *, installation_validated: bool) -> None:
        if not installation_validated:
            raise PermissionError
        self.export_raw = value


def reading(grid_kw: float, battery_status: str) -> Reading:
    return Reading(
        voltage=220,
        meter_voltage_v=220,
        inverter_temperature_c=30,
        inverter_status_code=3,
        inverter_status="Generating",
        state_of_charge=50,
        house_load_kw=1,
        battery_kw=2,
        battery_status=battery_status,
        grid_kw=grid_kw,
        grid_status="Importing" if grid_kw < 0 else "Idle",
    )


class ActuatorAndPersistenceTests(unittest.TestCase):
    def test_quantisation_never_exceeds_bounds(self):
        client = FakeClient()
        actuator = ImportLimitActuator(client, 1_040, 13_960, 5)  # type: ignore[arg-type]
        actuator.capture()
        actuator.command(14_000, 0)
        self.assertEqual(client.raw, 139)
        actuator.command(0, 5)
        self.assertEqual(client.raw, 11)

    def test_sensitivity_expires_without_another_command(self):
        controller = DynamicVoltageController(DynamicVoltageConfiguration(enabled=True))
        controller.sensitivity_v_per_kw = 2
        controller.sensitivity_updated_at = 0
        controller._update_sensitivity(sample(1_000))
        self.assertIsNone(controller.sensitivity_v_per_kw)

    def test_ambiguous_write_reconciles_before_another_command(self):
        client = FakeClient()
        actuator = ImportLimitActuator(client, 1_000, 14_000, 5)  # type: ignore[arg-type]
        actuator.capture()
        with patch.object(
            client,
            "read_peak_shaving_limit_raw",
            side_effect=[100, ConnectionError("lost reply")],
        ):
            with self.assertRaises(ConnectionError):
                actuator.command(9_000, 0)
        self.assertEqual(actuator.uncertain_raw, 90)
        self.assertFalse(actuator.command(9_000, 1)[0])
        self.assertIsNone(actuator.uncertain_raw)
        self.assertEqual(client.writes, [90])

    def test_two_unanswered_writes_are_both_remembered_as_ours(self):
        """The first of them arrived and the second did not. Remembering only
        the last made the first look like a limit set by the household."""
        client = FakeClient()
        actuator = ImportLimitActuator(client, 1_000, 14_000, 5)  # type: ignore[arg-type]
        actuator.capture()
        with patch.object(
            client, "read_peak_shaving_limit_raw", side_effect=ConnectionError("no answer")
        ):
            with self.assertRaises(ConnectionError):
                actuator.command(8_000, 0, emergency=True)
            with patch.object(client, "set_peak_shaving_limit_raw", side_effect=ConnectionError):
                with self.assertRaises(ConnectionError):
                    actuator.command(6_000, 1, emergency=True)
        self.assertEqual(client.raw, 80)
        self.assertIsNone(actuator.synchronise_external(500))
        self.assertEqual((actuator.baseline_raw, actuator.commanded_w), (100, 8_000))
        self.assertEqual(actuator.restore(501), (True, "captured baseline restored"))
        self.assertEqual(client.raw, 100)
        self.assertFalse(actuator.outstanding)
        # And from here on 6 kW is the household's to set.
        client.raw = 60
        self.assertEqual(actuator.synchronise_external(502), (100, 60))

    def test_a_later_shallower_cut_does_not_take_back_a_deeper_one(self):
        client = FakeClient()
        actuator = ImportLimitActuator(client, 1_000, 14_000, 5)  # type: ignore[arg-type]
        actuator.capture()
        with patch.object(client, "read_peak_shaving_limit_raw", return_value=100):
            for watts, now in ((6_000, 0.0), (8_000, 0.5)):
                with self.assertRaises(WriteNotTaken):
                    actuator.command(watts, now, emergency=True)
        self.assertEqual(client.writes, [60, 60])

    def test_an_emergency_asks_again_past_a_bound_the_inverter_stopped_at(self):
        """The bound is only a guess: the household may have set that value in
        between, and five minutes is too long to go without a cut."""
        client = FakeClient()
        actuator = ImportLimitActuator(client, 1_000, 14_000, 5)  # type: ignore[arg-type]
        actuator.capture()
        with patch.object(client, "read_peak_shaving_limit_raw", return_value=80):
            self.assertTrue(actuator.command(6_000, 0, emergency=True)[0])
        client.raw = 80
        self.assertFalse(actuator.command(6_000, 5, emergency=True)[0])
        self.assertTrue(actuator.command(6_000, 16, emergency=True)[0])
        self.assertEqual(client.writes, [60, 60])

    def test_a_stop_while_a_write_is_being_settled_leaves_it_outstanding(self):
        client = FakeClient()
        actuator = ImportLimitActuator(client, 1_000, 14_000, 5)  # type: ignore[arg-type]
        actuator.capture()
        with patch.object(
            client, "read_peak_shaving_limit_raw", side_effect=[100, ConnectionError("lost")]
        ):
            with self.assertRaises(ConnectionError):
                actuator.command(8_000, 0)

        def stopped(_: int) -> None:
            raise KeyboardInterrupt  # SIGTERM during the journal's fsync.

        actuator.after_write = stopped
        with self.assertRaises(KeyboardInterrupt):
            actuator.synchronise_external(1)
        self.assertTrue(actuator.outstanding)

    def test_a_stop_at_the_end_of_start_up_keeps_the_limit_owed(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "journal.json"
            ControllerJournal(path).start("killed", 140, 50, 60, 50, "killed")
            client = FakeClient()
            client.raw = 60

            def runtime() -> VoltageControlRuntime:
                return VoltageControlRuntime(
                    client, DynamicVoltageConfiguration(enabled=True), 5, path, None, 30
                )  # type: ignore[arg-type]

            stopping = runtime()
            start = stopping.journal.start

            def stopped(*arguments: Any, **extra: Any) -> None:
                stopping.journal_value = start(*arguments, **extra)
                raise KeyboardInterrupt  # SIGTERM just after the record.

            with patch.object(stopping.journal, "start", stopped):
                with self.assertRaises(KeyboardInterrupt):
                    stopping.initialise(reading(0, "Idle"), 0)
            self.assertIn("baseline restoration deferred", stopping.shutdown()[0])

            following = runtime()
            following.initialise(reading(0, "Idle"), 0)
            # Not (60, 60): our own cut as the household's limit, for good.
            actuator = following.import_actuator
            self.assertEqual((actuator.baseline_raw, actuator.household_raw), (140, None))
            following.shutdown()
            self.assertEqual(client.raw, 140)

    def test_a_restart_remembers_every_value_that_may_still_arrive(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "journal.json"
            sent = {"unsettled_import_raws": [80], "pending_import_raw": 60}
            ControllerJournal(path).start(
                "old", 100, 50, 100, 50, "old", **sent, import_voltage_cut=True
            )
            client = FakeClient()
            client.raw = 80  # The first of the two arrived.
            for _ in range(2):  # The first of these is killed before it writes.
                runtime = VoltageControlRuntime(
                    client, DynamicVoltageConfiguration(enabled=True), 5, path, None, 30
                )  # type: ignore[arg-type]
                runtime.initialise(reading(0, "Idle"), 0)
                self.assertEqual(runtime.import_actuator.baseline_raw, 100)
                self.assertTrue(runtime.controller.holds_cut("import", 1))
                runtime.journal.close()
            runtime.shutdown()
            self.assertEqual(client.raw, 100)

    def test_stopping_before_the_limits_are_read_says_what_is_still_owed(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "journal.json"
            ControllerJournal(path).start("old", 100, 50, 60, 50, "old")
            before = path.read_bytes()
            messages = VoltageControlRuntime(
                FakeClient(),  # type: ignore[arg-type]
                DynamicVoltageConfiguration(enabled=True),
                5,
                path,
                None,
                30,
            ).shutdown()
            self.assertEqual(len(messages), 1)
            self.assertIn("import: baseline restoration deferred", messages[0])
            self.assertIn("return it to 10 kW", messages[0])
            self.assertEqual(path.read_bytes(), before)

    def test_an_export_limit_behind_a_locked_gate_stays_owed(self):
        """Without the validation record nothing may write it, and starting
        again used to record the reduced limit as the household's."""
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "journal.json"
            ControllerJournal(path).start("old", 100, 50, 100, 10, "old")
            client = FakeClient()
            client.export_raw = 10

            def run(validated: bool) -> list[str]:
                runtime = VoltageControlRuntime(
                    client,  # type: ignore[arg-type]
                    DynamicVoltageConfiguration(
                        enabled=True, export_enabled=validated, export_control_validated=validated
                    ),
                    5,
                    path,
                    None,
                    30,
                )
                runtime.update(reading(0, "Idle"), time.monotonic(), time.time())
                return runtime.shutdown()

            for _ in range(2):
                self.assertIn("export: baseline restoration deferred", run(False)[0])
                self.assertEqual(client.export_raw, 10)
            run(True)
            self.assertEqual(client.export_raw, 50)
            self.assertEqual(run(False), [])

    def test_no_thread_for_a_sign_in_is_not_the_end_of_the_monitor(self):
        client: Any = SimpleNamespace(state=HypervoltState())
        actuator = HypervoltCurrentActuator(client, 6, 32, 5)
        link = HypervoltLink(client, actuator)
        with patch("threading.Thread.start", side_effect=RuntimeError("can't start")):
            link.poll(0)
            link.poll(0.5)
        self.assertFalse(link.connecting)
        self.assertIn("can't start", actuator.last_error or "")
        self.assertGreaterEqual(link.not_before, 1)

    def test_expired_voltage_during_capture_prevents_recovery_write(self):
        # Start-up only reads; the restore waits for a voltage it can judge.
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "journal.json"
            ControllerJournal(path).start("old", 100, 50, 90, 50, "old")
            client = FakeClient()
            client.raw = 90
            runtime = VoltageControlRuntime(
                client, DynamicVoltageConfiguration(enabled=True), 5, path, None, 30
            )  # type: ignore[arg-type]
            runtime.last_meter_monotonic = time.monotonic() - 8
            runtime.initialise(reading(0, "Idle"), time.monotonic())
            self.assertEqual(client.writes, [])
            client.link_up = False
            messages = runtime.shutdown()
            self.assertEqual(client.writes, [])
            self.assertIn("baseline restoration failed", messages[0])

    def test_sensitivity_ignores_limit_changes_without_measured_power_response(self):
        controller = DynamicVoltageController(
            DynamicVoltageConfiguration(enabled=True, settle_time_s=1)
        )
        controller.command_applied("import", 10_000, 12_000, 220, 0, -2)
        controller._update_sensitivity(sample(2, 218, grid_kw=-2))
        self.assertIsNone(controller.sensitivity_v_per_kw)

    def test_journal_rejects_wrong_device_and_concurrent_owner(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "journal.json"
            first = ControllerJournal(path)
            first.start("session", 100, 50, 90, 50, "now")
            with self.assertRaisesRegex(ValueError, "identity"):
                ControllerJournal(path, "different-inverter").load()
            first.acquire_lock()
            try:
                with self.assertRaisesRegex(RuntimeError, "already owns"):
                    ControllerJournal(path).acquire_lock()
            finally:
                first.close()
            second = ControllerJournal(path)
            second.acquire_lock()
            second.close()

    def test_stale_meter_blocks_initialisation_even_with_fresh_envelope(self):
        with tempfile.TemporaryDirectory() as directory:
            client = FakeClient()
            runtime = VoltageControlRuntime(
                client,
                DynamicVoltageConfiguration(enabled=True),
                5,
                Path(directory) / "journal.json",
                None,
                30,
            )  # type: ignore[arg-type]
            stale = replace(reading(0, "Idle"), meter_sample_monotonic=time.monotonic() - 7)
            decision = runtime.update(stale, time.monotonic(), time.time())
            self.assertEqual(decision.state, VoltageControlState.COMMUNICATION_UNAVAILABLE)
            self.assertFalse(runtime.initialised)
            self.assertEqual(client.writes, [])
            self.assertIsNone(runtime.stream_dict(time.monotonic())["daily_summary"])
            runtime.shutdown()

    def test_shutdown_during_communication_loss_retains_recovery_journal(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "journal.json"
            client = FakeClient()
            runtime = VoltageControlRuntime(
                client, DynamicVoltageConfiguration(enabled=True), 5, path, None, 30
            )  # type: ignore[arg-type]
            runtime.update(reading(0, "Idle"), time.monotonic(), time.time())
            runtime.import_actuator.command(9_000, time.monotonic())
            runtime.communication_unavailable()
            runtime.last_meter_monotonic = None
            client.link_up = False
            messages = runtime.shutdown()
            self.assertEqual(client.raw, 90)
            # The hub looks for these words to report the limit as not restored.
            self.assertIn("baseline restoration failed", messages[0])
            self.assertFalse(ControllerJournal(path).load()["clean_shutdown"])

    def test_accepted_write_lost_response_is_recovered_after_crash(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "journal.json"
            client = FakeClient()
            runtime = VoltageControlRuntime(
                client, DynamicVoltageConfiguration(enabled=True), 5, path, None, 30
            )  # type: ignore[arg-type]
            runtime.update(reading(0, "Idle"), time.monotonic(), time.time())
            with patch.object(
                client,
                "read_peak_shaving_limit_raw",
                side_effect=[100, ConnectionError("lost reply")],
            ):
                with self.assertRaises(ConnectionError):
                    runtime.import_actuator.command(9_000, time.monotonic())
            self.assertEqual(client.raw, 90)
            self.assertEqual(ControllerJournal(path).load()["pending_import_raw"], 90)
            self.assertEqual(runtime.import_actuator.total_write_count, 1)
            runtime.journal.close()  # A crashed process releases the operating-system lock.
            recovered = VoltageControlRuntime(
                client, DynamicVoltageConfiguration(enabled=True), 5, path, None, 30
            )  # type: ignore[arg-type]
            recovered.update(reading(0, "Idle"), time.monotonic(), time.time())
            self.assertEqual(client.raw, 100)
            recovered.shutdown()

    def test_crash_before_transmission_and_active_baseline_ceiling(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "journal.json"
            journal = ControllerJournal(path)
            value = journal.start("old", 100, 50, 90, 50, "old")
            journal.prepare_command(value, "import", 80)
            client = FakeClient()
            client.raw = 90
            runtime = VoltageControlRuntime(
                client, DynamicVoltageConfiguration(enabled=True), 5, path, None, 30
            )  # type: ignore[arg-type]
            runtime.update(reading(-2, "Charging"), time.monotonic(), time.time())
            self.assertEqual(client.raw, 90)
            self.assertEqual(runtime.import_actuator.maximum_w, 10_000)
            runtime.import_actuator.command(14_000, time.monotonic())
            self.assertEqual(client.raw, 100)
            runtime.shutdown()

    def test_history_batches_transactions_and_flushes_on_close(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "history.sqlite3"
            store = VoltageHistoryStore(path)
            decision = DynamicVoltageController(DynamicVoltageConfiguration()).decision
            store.record_sample(60, 220, -2, 10_000, decision)
            store.record_sample(62, 218, -3, 9_500, decision)
            observer = sqlite3.connect(path)
            self.assertEqual(
                observer.execute("SELECT sample_count FROM voltage_minutes").fetchone()[0], 1
            )
            store.close()
            self.assertEqual(
                observer.execute("SELECT sample_count FROM voltage_minutes").fetchone()[0], 2
            )
            observer.close()

    @staticmethod
    def read_only(path: Path) -> sqlite3.Connection:
        """As the Wattlark hub opens it to serve the control history."""
        return sqlite3.connect(f"file:{path}?mode=ro", uri=True, timeout=0.1)

    def record_minutes(self, store: VoltageHistoryStore, *minutes: int) -> None:
        decision = DynamicVoltageController(DynamicVoltageConfiguration()).decision
        for minute in minutes:
            store.record_sample(minute * 60, 220, -2, 10_000, decision)

    def test_history_writes_do_not_wait_for_the_disk_or_a_reader(self):
        """Each commit took four syncs on the control loop's thread."""
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "history.sqlite3"
            store = VoltageHistoryStore(path)
            query = store.connection.execute
            self.assertEqual(query("PRAGMA journal_mode").fetchone(), ("wal",))
            self.assertEqual(query("PRAGMA synchronous").fetchone(), (1,))  # NORMAL
            self.assertEqual(query("PRAGMA busy_timeout").fetchone(), (1000,))
            self.record_minutes(store, 1, 2)
            count = "SELECT count(*) FROM voltage_minutes"
            reader = self.read_only(path)
            reader.execute("BEGIN")
            self.assertEqual(reader.execute(count).fetchone(), (2,))
            started = time.monotonic()
            self.record_minutes(store, 3, 4)
            self.assertLess(time.monotonic() - started, 0.5)
            reader.close()
            for name in ("history.sqlite3", "history.sqlite3-wal", "history.sqlite3-shm"):
                self.assertEqual(oct(path.with_name(name).stat().st_mode)[-3:], "600", name)
            other = self.read_only(path)
            self.assertEqual(other.execute(count).fetchone(), (4,))
            other.close()
            store.close()
            after = self.read_only(path)
            self.assertEqual(after.execute(count).fetchone(), (4,))
            after.close()

    def test_an_older_history_is_carried_over_even_while_it_is_being_read(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "history.sqlite3"
            store = VoltageHistoryStore(path)
            self.record_minutes(store, 1, 2)
            store.close()
            old = sqlite3.connect(path)
            self.assertEqual(old.execute("PRAGMA journal_mode=DELETE").fetchone(), ("delete",))
            old.close()

            reader = self.read_only(path)
            reader.execute("BEGIN")
            reader.execute("SELECT count(*) FROM voltage_minutes").fetchone()
            started = time.monotonic()
            store = VoltageHistoryStore(path)
            self.assertLess(time.monotonic() - started, 0.5)
            # Without the new mode, the old one keeps its own guarantees.
            self.assertEqual(
                store.connection.execute("PRAGMA synchronous").fetchone(), (2,)
            )  # FULL
            reader.close()
            self.record_minutes(store, 3)
            store.close()

            store = VoltageHistoryStore(path)
            query = store.connection.execute
            self.assertEqual(query("PRAGMA journal_mode").fetchone(), ("wal",))
            self.assertEqual(query("SELECT count(*) FROM voltage_minutes").fetchone(), (3,))
            store.close()

    def test_the_daily_summary_starts_at_midnight_on_clock_change_days(self):
        """The offset at the time of asking was used for midnight as well."""
        previous = os.environ.get("TZ")

        def restore() -> None:
            os.environ.pop("TZ", None)
            if previous is not None:
                os.environ["TZ"] = previous
            time.tzset()

        self.addCleanup(restore)
        os.environ["TZ"] = "Europe/London"
        time.tzset()
        decision = DynamicVoltageController(DynamicVoltageConfiguration()).decision
        for name, day in (
            ("clocks go back", datetime(2026, 10, 25)),
            ("clocks go forward", datetime(2027, 3, 28)),
            ("ordinary", datetime(2026, 6, 10)),
        ):
            with self.subTest(name), tempfile.TemporaryDirectory() as directory:
                store = VoltageHistoryStore(Path(directory) / "history.sqlite3")
                for when, voltage in (
                    (day - timedelta(minutes=1), 199.0),
                    (day, 201.0),
                    (day + timedelta(minutes=30), 251.0),
                    (day + timedelta(hours=12), 240.0),
                ):
                    store.record_sample(when.timestamp(), voltage, -1, 10_000, decision)
                summary = store.daily_summary((day + timedelta(hours=13)).astimezone())
                store.close()
                self.assertEqual(summary["lowest_voltage_v"], 201.0)
                self.assertEqual(summary["highest_voltage_v"], 251.0)

    def test_import_actuator_scales_deduplicates_rate_limits_and_restores(self):
        client = FakeClient()
        actuator = ImportLimitActuator(client, 1_000, 14_000, 5)  # type: ignore[arg-type]
        actuator.capture()
        self.assertEqual(actuator.commanded_w, 10_000)
        self.assertEqual(actuator.command(10_200, 0), (True, "write acknowledged"))
        self.assertFalse(actuator.command(10_200, 1)[0])
        self.assertFalse(actuator.command(10_400, 1)[0])
        self.assertTrue(actuator.command(10_400, 1, emergency=True)[0])
        self.assertEqual(actuator.restore(2), (True, "captured baseline restored"))
        self.assertEqual(client.writes, [102, 104, 100])

    def test_actuator_adopts_external_change_before_a_controller_write(self):
        client = FakeClient()
        actuator = ImportLimitActuator(client, 1_000, 22_000, 5)  # type: ignore[arg-type]
        actuator.capture()
        client.raw = 160
        changed, message = actuator.command(12_000, 10)
        self.assertFalse(changed)
        self.assertIn("manual limit change adopted", message)
        self.assertEqual(actuator.consume_external_change(), (100, 160))
        self.assertEqual(actuator.baseline_raw, 160)
        self.assertEqual(actuator.commanded_w, 16_000)
        self.assertEqual(client.writes, [])

    def test_runtime_adopts_manual_limit_and_never_raises_it(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "journal.json"
            client = FakeClient()
            runtime = VoltageControlRuntime(
                client,
                DynamicVoltageConfiguration(
                    enabled=True,
                    maximum_import_w=22_000,
                    activation_delay_s=0,
                    settle_time_s=0,
                    filter_time_constant_s=0.01,
                ),
                5,
                path,
                None,
                30,
            )  # type: ignore[arg-type]
            sampled_at = time.time()
            runtime.update(reading(-13, "Charging"), 1, sampled_at)
            runtime.update(reading(-13, "Charging"), 1, sampled_at)

            client.raw = 160
            adopted = runtime.update(reading(-13, "Charging"), 6, sampled_at)
            self.assertEqual(adopted.action, ControlAction.HOLDING)
            self.assertIn("adopted as new baseline", runtime.events[0]["message"])
            self.assertEqual(runtime.import_actuator.baseline_raw, 160)
            journal = ControllerJournal(path).load()
            self.assertEqual(journal["baseline_import_raw"], 160)  # type: ignore[index]
            self.assertEqual(journal["last_commanded_import_raw"], 160)  # type: ignore[index]

            # This used to be taken on to 16.2 kW, above the household's choice.
            continued = runtime.update(reading(-15.9, "Charging"), 12, sampled_at)
            self.assertEqual(continued.action, ControlAction.HOLDING)
            low = replace(reading(-15.9, "Charging"), meter_voltage_v=215.5)
            runtime.update(low, 18, sampled_at)
            reduced = runtime.update(low, 24, sampled_at)
            self.assertEqual(reduced.action, ControlAction.REDUCING)
            self.assertEqual(client.writes, [102, 150])
            runtime.shutdown()
            self.assertEqual(client.raw, 160)
            self.assertEqual(client.writes, [102, 150, 160])

    def test_stream_sends_configuration_once_and_events_only_when_changed(self):
        with tempfile.TemporaryDirectory() as directory:
            client = FakeClient()
            runtime = VoltageControlRuntime(
                client,
                DynamicVoltageConfiguration(
                    enabled=True,
                    maximum_import_w=22_000,
                    activation_delay_s=0,
                    settle_time_s=0,
                    filter_time_constant_s=0.01,
                ),
                5,
                Path(directory) / "journal.json",
                None,
                30,
            )  # type: ignore[arg-type]
            self.assertFalse(runtime.needs_fast_telemetry())
            sampled_at = time.time()
            runtime.update(reading(-13, "Charging"), 1, sampled_at)
            self.assertTrue(runtime.needs_fast_telemetry())

            first = runtime.stream_dict(1)
            self.assertIn("configuration", first)
            self.assertEqual(first["recent_events"], list(runtime.events))

            second = runtime.stream_dict(2)
            self.assertNotIn("configuration", second)
            self.assertNotIn("recent_events", second)

            # A step that writes is an event; a sample with nothing new is not.
            runtime.update(reading(-13, "Charging"), 6, sampled_at)
            self.assertEqual(runtime.stream_dict(6)["recent_events"][0]["limit_delta_w"], 200)
            self.assertNotIn("recent_events", runtime.stream_dict(7))
            client.raw = 160
            runtime.update(reading(-13, "Charging"), 12, sampled_at)
            third = runtime.stream_dict(12)
            self.assertNotIn("configuration", third)
            self.assertIn("adopted as new baseline", third["recent_events"][0]["message"])
            self.assertNotIn("recent_events", runtime.stream_dict(13))
            runtime.shutdown()

    def test_suppressed_proposal_is_holding_and_not_an_activity_event(self):
        with tempfile.TemporaryDirectory() as directory:
            client = FakeClient()
            runtime = VoltageControlRuntime(
                client,
                DynamicVoltageConfiguration(
                    enabled=True,
                    maximum_import_w=22_000,
                    activation_delay_s=0,
                    settle_time_s=0,
                    filter_time_constant_s=0.01,
                ),
                60,
                Path(directory) / "journal.json",
                None,
                30,
            )  # type: ignore[arg-type]
            sampled_at = time.time()
            runtime.update(reading(-13, "Charging"), 1, sampled_at)
            runtime.update(reading(-13, "Charging"), 1, sampled_at)
            event_count = len(runtime.events)

            blocked = runtime.update(reading(-13, "Charging"), 2, sampled_at)
            self.assertEqual(blocked.action, ControlAction.HOLDING)
            self.assertIn("write-rate guard active", blocked.reason)
            self.assertEqual(len(runtime.events), event_count)
            runtime.shutdown()

    def test_emergency_export_cut_ramps_back_instead_of_restoring_the_baseline(self):
        """Replays the live loop: an emergency cut export to zero, the flow
        stopped because of that cut, and the actuator restored the full
        baseline, which pushed the voltage straight back over the limit."""
        configuration = DynamicVoltageConfiguration(
            enabled=True,
            import_enabled=False,
            export_enabled=True,
            export_control_validated=True,
            activation_delay_s=0,
            deactivation_delay_s=0,
            settle_time_s=0,
            filter_time_constant_s=0.01,
        )
        with tempfile.TemporaryDirectory() as directory:
            client = FakeClient()
            runtime = VoltageControlRuntime(
                client, configuration, 0, Path(directory) / "journal.json", None, 30
            )  # type: ignore[arg-type]
            clock = [time.monotonic()]

            def step(grid_kw: float, voltage: float) -> int:
                clock[0] += 2
                exporting = replace(
                    reading(grid_kw, "Idle"),
                    meter_voltage_v=voltage,
                    meter_sample_monotonic=time.monotonic(),
                )
                runtime.update(exporting, clock[0], time.time())
                return client.export_raw

            for grid_kw in (5, 3, 1, 0):
                step(grid_kw, 259)
            self.assertEqual(client.export_raw, 0)

            ramp = [step(0, 250) for _ in range(3)]
            self.assertEqual(runtime.controller.decision.mode, "export")
            # One increase step (200 W, raw 2) at a time, never the 5 kW baseline.
            self.assertEqual(ramp, sorted(ramp))
            self.assertGreater(ramp[-1], 0)
            self.assertLessEqual(ramp[-1], 4)
            runtime.shutdown()
        # Stopping the monitor still hands the inverter back its own limit.
        self.assertEqual(client.export_raw, 50)

    def test_restore_does_not_overwrite_an_external_change(self):
        client = FakeClient()
        actuator = ImportLimitActuator(client, 1_000, 14_000, 5)  # type: ignore[arg-type]
        actuator.capture()
        actuator.command(9_000, 0)
        client.raw = 110
        changed, message = actuator.restore(10)
        self.assertFalse(changed)
        self.assertIn("external modification", message)
        self.assertEqual(client.raw, 110)

    def test_minute_history_aggregates_and_records_events(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "history.sqlite3"
            store = VoltageHistoryStore(path)
            controller = DynamicVoltageController(DynamicVoltageConfiguration())
            decision = controller.decision
            store.record_sample(60, 220, -2, 10_000, decision)
            store.record_sample(62, 218, -3, 9_500, decision)
            event = control_event(
                __import__("datetime").datetime.now().astimezone(), decision, -3, 9_500, 10_000
            )
            store.record_event(event)
            store.close()
            database = sqlite3.connect(path)
            row = database.execute(
                "SELECT voltage_min, voltage_max, sample_count FROM voltage_minutes"
            ).fetchone()
            events = database.execute("SELECT count(*) FROM voltage_events").fetchone()
            database.close()
            self.assertEqual(row, (218.0, 220.0, 2))
            self.assertEqual(events, (1,))
            self.assertEqual(event["previous_limit_w"], 10_000)
            self.assertEqual(event["limit_delta_w"], -500)

    def test_crash_journal_round_trips_and_marks_clean(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "journal.json"
            journal = ControllerJournal(path)
            value = journal.start("session", 140, 50, 100, 50, "start")
            journal.update_command(value, "import", 90, "changed")
            recovered = journal.load()
            self.assertEqual(recovered["last_commanded_import_raw"], 90)  # type: ignore[index]
            self.assertFalse(recovered["clean_shutdown"])  # type: ignore[index]
            journal.adopt_external(value, "import", 160, "manual")
            recovered = journal.load()
            self.assertEqual(recovered["baseline_import_raw"], 160)  # type: ignore[index]
            self.assertEqual(recovered["last_commanded_import_raw"], 160)  # type: ignore[index]
            journal.mark_clean(value, "stopped")
            self.assertTrue(journal.load()["clean_shutdown"])  # type: ignore[index]

    def test_the_journal_gives_up_its_spare_blocks_on_a_full_disk(self):
        with tempfile.TemporaryDirectory() as directory:
            journal = ControllerJournal(Path(directory) / "journal.json")
            value = journal.start("session", 140, 50, 100, 50, "start")
            self.assertEqual(journal.spare_path.stat().st_size, journal.SPARE_BYTES)
            write = journal._write

            def full_until_the_spare_goes(record: dict[str, Any]) -> None:
                if journal.spare_path.exists():
                    raise OSError(errno.ENOSPC, "No space left on device")
                write(record)

            with patch.object(journal, "_write", full_until_the_spare_goes):
                journal.prepare_command(value, "import", 80)
            self.assertEqual(journal.load()["pending_import_raw"], 80)  # type: ignore[index]
            self.assertTrue(journal.spare_path.exists(), "nothing is left for the next one")

    def test_a_record_that_cannot_be_written_leaves_no_pending_command(self):
        with tempfile.TemporaryDirectory() as directory:
            journal = ControllerJournal(Path(directory) / "journal.json")
            value = journal.start("session", 140, 50, 100, 50, "start")
            with patch.object(journal, "_write", side_effect=OSError(errno.EIO, "bad disk")):
                with self.assertRaisesRegex(JournalError, "bad disk"):
                    journal.prepare_command(value, "import", 80)
            self.assertNotIn("pending_import_raw", value)
            self.assertNotIsInstance(JournalError(""), OSError)

    def test_unclean_idle_restart_restores_owned_import_limit(self):
        with tempfile.TemporaryDirectory() as directory:
            journal_path = Path(directory) / "journal.json"
            ControllerJournal(journal_path).start("old", 140, 50, 90, 50, "old")
            client = FakeClient()
            client.raw = 90
            runtime = VoltageControlRuntime(  # type: ignore[arg-type]
                client,
                DynamicVoltageConfiguration(enabled=True),
                5,
                journal_path,
                None,
                30,
            )
            runtime.update(reading(0, "Idle"), time.monotonic(), time.time())
            self.assertEqual(client.raw, 140)
            self.assertIn("restored import baseline", runtime.recovery_note or "")
            runtime.shutdown()

    def test_unclean_active_restart_keeps_conservative_limit(self):
        with tempfile.TemporaryDirectory() as directory:
            journal_path = Path(directory) / "journal.json"
            ControllerJournal(journal_path).start("old", 140, 50, 90, 50, "old")
            client = FakeClient()
            client.raw = 90
            runtime = VoltageControlRuntime(  # type: ignore[arg-type]
                client,
                DynamicVoltageConfiguration(enabled=True),
                5,
                journal_path,
                None,
                30,
            )
            runtime.update(reading(-2, "Charging"), time.monotonic(), time.time())
            self.assertEqual(client.raw, 90)
            self.assertEqual(runtime.import_actuator.baseline_raw, 140)
            self.assertIn("resumed conservative import", runtime.recovery_note or "")
            runtime.shutdown()

    def test_the_conservative_limit_is_lifted_once_the_hold_has_passed(self):
        """Seen live: every restart was unclean, and the ceiling stayed at the
        16.5 kW baseline for the whole run although 23 kW was allowed."""
        with tempfile.TemporaryDirectory() as directory:
            journal_path = Path(directory) / "journal.json"
            ControllerJournal(journal_path).start("old", 140, 50, 90, 50, "old")
            client = FakeClient()
            client.raw = 90
            configuration = DynamicVoltageConfiguration(enabled=True)
            runtime = VoltageControlRuntime(  # type: ignore[arg-type]
                client, configuration, 5, journal_path, None, 30
            )
            configured_maximum_w = runtime.import_actuator.maximum_w
            with patch("solis_poll.CONSERVATIVE_HOLD_S", 60.0):
                started = time.monotonic()
                runtime.update(reading(-2, "Charging"), started, time.time())
                self.assertEqual(runtime.import_actuator.maximum_w, 14_000)
                runtime.update(reading(-2, "Charging"), started + 30, time.time())
                self.assertEqual(runtime.import_actuator.maximum_w, 14_000)
                runtime.update(reading(-2, "Charging"), started + 61, time.time())
            self.assertEqual(runtime.import_actuator.maximum_w, configured_maximum_w)
            self.assertIn("lifted", runtime.recovery_note or "")
            runtime.shutdown()

    def test_shutdown_asks_for_a_voltage_when_the_last_one_has_expired(self):
        with tempfile.TemporaryDirectory() as directory:
            client = FakeClient()
            client.raw = 140
            runtime = VoltageControlRuntime(  # type: ignore[arg-type]
                client,
                DynamicVoltageConfiguration(enabled=True),
                5,
                Path(directory) / "journal.json",
                None,
                30,
            )
            runtime.update(reading(-2, "Charging"), time.monotonic(), time.time())
            runtime.import_actuator.command(9_000, time.monotonic())
            # A poll cycle on a slow logger outlasts the 4 s freshness window.
            assert runtime.last_meter_monotonic is not None
            runtime.last_meter_monotonic -= 10
            messages = runtime.shutdown()
            self.assertEqual(client.meter_reads, 1)
            self.assertEqual(client.writes, [90, 140])
            self.assertEqual(messages, ["import: captured baseline restored"])

    def charging_car(self, directory: str, limit_raw: int, **changes: Any):
        """A runtime with a car drawing 32 A; (inverter, currents asked for, step)."""
        client = FakeClient()
        client.raw = limit_raw
        asked: list[int] = []
        state = HypervoltState(
            charging=True, max_current_ma=32_000, true_milli_amps=32_000, connected=True
        )

        def set_max_current_ma(milliamps: int) -> None:
            asked.append(milliamps)
            state.max_current_ma = state.true_milli_amps = milliamps

        car = SimpleNamespace(state=state, set_max_current_ma=set_max_current_ma)
        runtime = VoltageControlRuntime(
            client,  # type: ignore[arg-type]
            DynamicVoltageConfiguration(enabled=True, hypervolt_enabled=True, **changes),
            5,
            Path(directory) / "journal.json",
            None,
            30,
            HypervoltCurrentActuator(car, 6, 32, 5),  # type: ignore[arg-type]
        )
        self.addCleanup(runtime.shutdown)

        def step(now: float, voltage: float, grid_kw: float, battery: str = "Idle"):
            state.updated_monotonic = time.monotonic()
            return runtime.update(
                replace(reading(grid_kw, battery), meter_voltage_v=voltage), now, time.time()
            )

        return client, asked, step

    def test_an_emergency_still_cuts_the_car_with_the_ceiling_at_its_floor(self):
        """The ceiling has nothing left to give, the car draws 7 kW, and it
        used to keep every amp because the ceiling did not change."""
        with tempfile.TemporaryDirectory() as directory:
            client, asked, step = self.charging_car(directory, 10)
            step(0, 214, -7.5)
            self.assertEqual(client.writes, [])
            self.assertEqual(len(asked), 1)
            # 2 kW at 214 V is 9.3 A.
            self.assertAlmostEqual(asked[0], 32_000 - 9_346, delta=10)
            # The charger takes seconds to follow, so half-second polls must not
            # each take another 9 A.
            for now in (0.5, 1, 2, 4.5):
                step(now, 214, -7.5)
            self.assertEqual(len(asked), 1)
            step(5.5, 214, -5.5)
            self.assertEqual(len(asked), 2)
            # It climbs back only once the voltage is clear of the target.
            step(12, 216, -3.5)
            self.assertEqual(len(asked), 2)

    def test_a_deep_ceiling_cut_costs_the_car_only_the_emergency_step(self):
        """14 kW down to 5.5 kW is 8.5 kW off the ceiling, 2 kW off the import."""
        with tempfile.TemporaryDirectory() as directory:
            client, asked, step = self.charging_car(directory, 140)
            step(0, 214, -7.5)
            self.assertEqual(client.writes, [55])
            self.assertAlmostEqual(asked[0], 32_000 - 9_346, delta=10)

    def test_ev_priority_changes_on_the_running_poller(self):
        with tempfile.TemporaryDirectory() as directory:
            client = FakeClient()
            client.raw = 140
            runtime = VoltageControlRuntime(  # type: ignore[arg-type]
                client,
                DynamicVoltageConfiguration(enabled=True, ev_priority="battery"),
                5,
                Path(directory) / "journal.json",
                None,
                30,
            )
            self.assertTrue(runtime.set_ev_priority("ev"))
            self.assertEqual(runtime.configuration.ev_priority, "ev")
            self.assertEqual(runtime.configuration_payload["ev_priority"], "ev")
            self.assertFalse(runtime.set_ev_priority("ev"))
            self.assertFalse(runtime.set_ev_priority("nonsense"))
            self.assertEqual(runtime.configuration.ev_priority, "ev")
            runtime.shutdown()


if __name__ == "__main__":
    unittest.main()
