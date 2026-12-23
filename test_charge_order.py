"""Who gets the grid power: the house, then the battery and the car in the
order --ev-priority gives.

The first half pins the rule and the voltage protection it must not touch. The
second half runs the whole monitor against the simulated plant of
test_simulated_plant.py, because the faults that mattered here only show over
many cycles: a car that is never raised, a battery that is never given its
power back, a command that is sent for ever.
"""

from __future__ import annotations

import json
import random
import tempfile
import time
import unittest
from collections import Counter
from collections.abc import Callable
from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import test_simulated_plant as simulated
from hypervolt_client import HypervoltState
from solis_poll import (
    HypervoltCurrentActuator,
    PollerArgumentError,
    Reading,
    VoltageControlRuntime,
    check_arguments,
    dynamic_configuration,
)
from voltage_control import (
    CHARGE_ORDER_FIELDS,
    ChargeSharing,
    ControlAction,
    ControlDecision,
    DynamicVoltageConfiguration,
    GridTelemetrySample,
    SharingSample,
    VoltageControlState,
    allocate_import_step,
)

BATTERY = {"ev_priority": "battery"}
CAR = {"ev_priority": "ev"}
# Every order that has a rule of its own, which is all but a plain "balanced".
ORDERS: dict[str, dict[str, Any]] = {
    "battery first": BATTERY,
    "car first": CAR,
    "battery up to 3 kW": {"ev_priority": "battery", "battery_first_kw": 3.0},
    "battery until 40%": {"ev_priority": "battery", "battery_first_until_percent": 40},
    "car up to 4 kW": {"ev_priority": "ev", "ev_first_kw": 4.0},
    "share of 50%": {"ev_priority": "balanced", "ev_share_percent": 50},
    "share of 90%": {"ev_priority": "balanced", "ev_share_percent": 90},
}
CEILING_W = 9_000


def configuration(**order: Any) -> DynamicVoltageConfiguration:
    base = DynamicVoltageConfiguration(enabled=True, hypervolt_enabled=True)
    return base.with_charge_order(order)


def random_order(dice: random.Random) -> dict[str, Any]:
    return {
        "ev_priority": dice.choice(["battery", "ev", "balanced"]),
        "battery_first_kw": dice.choice([0, 0.5, 3, 20]),
        "battery_first_until_percent": dice.choice([10, 50, 80, 100]),
        "ev_first_kw": dice.choice([0, 1.5, 4, 25]),
        "ev_share_percent": dice.choice([10, 30, 50, 90]),
    }


class ConfigurationTests(unittest.TestCase):
    def test_every_range_is_enforced_and_names_its_flag(self):
        for key, flag, good, bad in (
            ("battery_first_kw", "--battery-first-kw", (0, 0.5, 25), (0.4, 25.1, -1)),
            (
                "battery_first_until_percent",
                "--battery-first-until-percent",
                (10, 100),
                (0, 9, 101),
            ),
            ("ev_first_kw", "--ev-first-kw", (0, 1.5, 25), (1.4, 25.1, -1)),
            ("ev_share_percent", "--ev-share-percent", (0, 10, 90), (9, 91, -1)),
        ):
            for value in good:
                self.assertEqual(configuration(**{key: value}).charge_order()[key], value)
            for value in bad:
                with self.assertRaisesRegex(ValueError, flag):
                    configuration(**{key: value})

    def test_the_command_line_sets_the_same_fields(self):
        arguments = ["--host", "192.0.2.1"]
        defaults = dynamic_configuration(check_arguments(arguments))
        self.assertEqual(
            defaults.charge_order(),
            {
                "ev_priority": "battery",
                "battery_first_kw": 0,
                "battery_first_until_percent": 100,
                "ev_first_kw": 0,
                "ev_share_percent": 0,
            },
        )
        # fmt: off
        arguments += [
            "--ev-priority", "ev", "--battery-first-kw", "3", "--ev-first-kw", "4.5",
            "--battery-first-until-percent", "80", "--ev-share-percent", "30",
        ]
        # fmt: on
        self.assertEqual(
            dynamic_configuration(check_arguments(arguments)).charge_order(),
            {
                "ev_priority": "ev",
                "battery_first_kw": 3,
                "battery_first_until_percent": 80,
                "ev_first_kw": 4.5,
                "ev_share_percent": 30,
            },
        )
        for flag, value in (
            ("--battery-first-kw", "nan"),
            ("--ev-first-kw", "inf"),
            ("--battery-first-kw", "30"),
            ("--ev-share-percent", "50.5"),
            # Watts would be infinite, which is an OverflowError and not a
            # refusal unless something turns it into one.
            ("--battery-first-kw", "1e306"),
            ("--ev-first-kw", "1e306"),
            ("--maximum-import-kw", "1e306"),
            ("--import-headroom-kw", "inf"),
            ("--site-export-permission-kw", "nan"),
        ):
            with self.subTest(flag=flag, value=value):
                with self.assertRaisesRegex(PollerArgumentError, flag):
                    check_arguments(["--host", "192.0.2.1", flag, value])

    def test_a_limit_is_checked_before_it_is_rounded_to_watts(self):
        """0.0001 kW rounds to 0 W, which means no limit at all, so it was
        accepted, shown as set, and did nothing."""
        for key, values in (
            ("battery_first_kw", (0.0001, 1e-09, -0.0001, 0.4996, 25.0004)),
            ("ev_first_kw", (0.0001, 1e-09, -0.0001, 1.4996, 25.0004)),
        ):
            flag = "--" + key.replace("_", "-")
            for value in values:
                with self.subTest(key=key, value=value):
                    with self.assertRaisesRegex(PollerArgumentError, flag):
                        check_arguments(["--host", "192.0.2.1", f"{flag}={value!r}"])
                    with self.assertRaisesRegex(ValueError, flag):
                        configuration(**{key: value})


class Bench:
    """A runtime with a charging car, and no inverter behind it."""

    def __init__(self, test: unittest.TestCase, limit_raw: int = 90, **order: Any):
        directory = tempfile.TemporaryDirectory()
        test.addCleanup(directory.cleanup)
        self.writes: list[int] = []
        self.limit_raw = limit_raw
        self.state = HypervoltState(
            charging=True, max_current_ma=32_000, true_milli_amps=32_000, connected=True
        )
        self.asked: list[int] = []
        # Off for a charger that has been asked and has not answered yet.
        self.charger_answers = True
        client = SimpleNamespace(
            modbus_exception=ConnectionError,
            read_peak_shaving_limit_raw=lambda: self.limit_raw,
            set_peak_shaving_limit_raw=self._write,
            read_export_limit_raw=lambda: 50,
            read_grid_meter=lambda: (230.0, -2.0, time.monotonic()),
            limit_retries=lambda retries: None,
        )
        car = SimpleNamespace(state=self.state, set_max_current_ma=self._ask)
        self.actuator = HypervoltCurrentActuator(car, 6, 32, 5)  # type: ignore[arg-type]
        self.runtime = VoltageControlRuntime(
            client,  # type: ignore[arg-type]
            configuration(**order),
            5,
            Path(directory.name) / "journal.json",
            None,
            30,
            self.actuator,
        )
        test.addCleanup(self.runtime.shutdown)

    def _write(self, raw: int) -> None:
        self.limit_raw = raw
        self.writes.append(raw)

    def _ask(self, milliamps: int) -> None:
        self.asked.append(milliamps)
        if not self.charger_answers:
            return
        self.state.max_current_ma = self.state.true_milli_amps = milliamps

    def events(self) -> list[str]:
        return [event["message"] for event in self.runtime.events]

    def step(
        self,
        now: float,
        *,
        volts: float = 240.0,
        import_kw: float = 8.0,
        battery_kw: float = 1.0,
        percent: int | None = 50,
        car_fresh: bool = True,
    ) -> ControlDecision:
        self.state.updated_monotonic = time.monotonic() if car_fresh else None
        return self.runtime.update(
            self.reading(volts=volts, import_kw=import_kw, battery_kw=battery_kw, percent=percent),
            now,
            time.time(),
        )

    @staticmethod
    def reading(
        *,
        volts: float = 240.0,
        import_kw: float = 8.0,
        battery_kw: float = 1.0,
        percent: int | None = 50,
    ) -> Reading:
        return Reading(
            voltage=volts,
            meter_voltage_v=volts,
            inverter_temperature_c=30,
            inverter_status_code=3,
            inverter_status="Generating",
            state_of_charge=percent,  # type: ignore[arg-type]
            house_load_kw=1,
            battery_kw=abs(battery_kw),
            battery_status="Charging"
            if battery_kw > 0
            else "Discharging"
            if battery_kw < 0
            else "Idle",
            grid_kw=-import_kw,
            grid_status="Importing",
        )

    def cut(
        self,
        now: float,
        delta_w: int,
        *,
        volts: float,
        car_ma: int,
        battery_w: int,
        house_w: int = 600,
        ceiling_raw: int = 160,
        emergency: bool = False,
        unconfirmed_a: float | None = None,
        asked_ago_s: float = 1.0,
    ) -> tuple[ControlDecision, ControlDecision, int]:
        """The decision before and after, and the car's limit after it.
        `unconfirmed_a` was asked of the charger `asked_ago_s` before."""
        self.runtime.import_actuator.last_commanded_raw = ceiling_raw
        self.actuator.last_write_monotonic = self.runtime.ev_emergency_at = None
        assert self.runtime.sharing is not None
        self.runtime.sharing.commanded_at = None if unconfirmed_a is None else now - asked_ago_s
        self.runtime.sharing.commanded_a = unconfirmed_a
        self.state.max_current_ma = car_ma
        decision = ControlDecision(
            VoltageControlState.IMPORT_REGULATING,
            ControlAction.EMERGENCY if emergency else ControlAction.REDUCING,
            "import",
            ceiling_raw * 100 + delta_w,
            volts,
            volts,
            "cut",
            emergency,
        )
        import_kw = (house_w + battery_w + car_ma / 1000 * volts) / 1000
        sample = GridTelemetrySample(now, volts, -import_kw, "Charging", ev_charging=True)
        after = self.runtime._allocate_ev_priority(decision, sample, now, battery_w)
        return decision, after, self.state.max_current_ma or 0


class CutTests(unittest.TestCase):
    """The voltage protection, which no charge order may weaken."""

    def cases(self, count: int) -> Any:
        dice = random.Random(3)
        for now in range(count):
            volts = dice.uniform(205, 255)
            yield (
                float(now),
                -dice.choice((100, 500, 1_000, 2_000, dice.randrange(100, 5_000, 100))),
                {
                    "volts": volts,
                    "car_ma": dice.randint(6_000, 32_000),
                    "battery_w": dice.randint(1, 9_000),
                    "house_w": dice.randint(0, 4_000),
                    "ceiling_raw": dice.randint(60, 160),
                },
            )

    def test_the_plain_orders_cut_the_car_exactly_as_the_split_says(self):
        for priority in ("battery", "ev"):
            bench = Bench(self, ev_priority=priority)
            for now, delta_w, case in self.cases(3_000):
                emergency = delta_w == -2_000
                *_, car_ma = bench.cut(now, delta_w, emergency=emergency, **case)
                volts, before_w = case["volts"], round(case["car_ma"] / 1000 * case["volts"])
                _, expected_w = allocate_import_step(
                    delta_w,
                    battery_w=case["battery_w"],
                    battery_min_w=0,
                    battery_max_w=14_000,
                    ev_w=before_w,
                    ev_min_w=round(6 * volts),
                    ev_max_w=round(32 * volts),
                    priority=priority,
                )
                expected_ma = (
                    case["car_ma"]
                    if expected_w == before_w
                    else min(32_000, max(6_000, round(expected_w / volts * 1000)))
                )
                self.assertEqual(car_ma, expected_ma, (priority, delta_w, case))

    def test_no_order_weakens_a_cut(self):
        dice = random.Random(5)
        bench = Bench(self)
        for now, delta_w, case in self.cases(6_000):
            bench.runtime.set_charge_order(random_order(dice))
            bench.runtime.sharing.level_reached = dice.random() < 0.5
            emergency = dice.random() < 0.3
            decision, after, car_ma = bench.cut(now, delta_w, emergency=emergency, **case)
            context = (bench.runtime.configuration.charge_order(), delta_w, emergency, case)
            # The import limit comes down by all of it, whoever gives way.
            self.assertEqual(after.desired_limit_w, decision.desired_limit_w, context)
            self.assertEqual(after.action, decision.action, context)
            given_w = (case["car_ma"] - car_ma) / 1000 * case["volts"]
            asked_w = 2_000 if emergency else -delta_w
            most_w = (case["car_ma"] - 6_000) / 1000 * case["volts"]
            self.assertGreaterEqual(given_w, 0, context)
            self.assertLessEqual(given_w, asked_w + 2, context)
            # What the battery cannot give, the car has to.
            self.assertGreaterEqual(given_w, min(most_w, asked_w - case["battery_w"]) - 2, context)

    def test_each_charger_gives_way_to_its_own_part(self):
        """1 kW off a 9 kW limit with 1 kW of house leaves 7 kW to share, so 3.5
        kW is the battery's. It has 4.16 kW and gives 660 W, the car the rest."""
        bench = Bench(self, **ORDERS["share of 50%"])
        *_, car_ma = bench.cut(
            0, -1_000, volts=240, car_ma=16_000, battery_w=4_160, house_w=1_000, ceiling_raw=90
        )
        self.assertEqual(car_ma, round(3_500 / 240 * 1_000))

    def test_a_cut_does_not_replace_a_lower_one_the_charger_has_not_confirmed(self):
        """A second cut is worked out from the limit the charger last reported.
        It asked for 14 A while the 6 A of the first was still on its way."""
        case = {"volts": 214.0, "car_ma": 16_000, "battery_w": 3_000}
        for unconfirmed_a, asked_ago_s, expected_ma in (
            (6.0, 1, 6_000),
            (15.0, 1, 13_664),
            (24.0, 1, 13_664),
            # It never arrived: what the charger reports is all there is to go by.
            (6.0, 20, 13_664),
        ):
            with self.subTest(unconfirmed_a=unconfirmed_a, asked_ago_s=asked_ago_s):
                bench = Bench(self)
                pending = {"unconfirmed_a": unconfirmed_a, "asked_ago_s": asked_ago_s}
                decision, after, car_ma = bench.cut(0, -500, **pending, **case)
                self.assertEqual(car_ma, expected_ma)
                self.assertEqual(len(bench.asked), 1)
                self.assertEqual(after.desired_limit_w, decision.desired_limit_w)
        # `balanced` without a share stays as it was.
        bench = Bench(self, ev_priority="balanced")
        *_, car_ma = bench.cut(0, -500, unconfirmed_a=6.0, **case)
        self.assertGreater(car_ma, 14_000)

    def test_a_limit_set_by_hand_after_the_command_was_confirmed_is_kept(self):
        """The next cut used to send the confirmed 10 A again for 20 s, and took
        5 kW from the car for a cut of 500 W. The car pauses while the charger
        confirms, so neither the split nor the charge order looks at that poll."""
        for name in ("battery first", "car first", "share of 50%"):
            for confirmed in (True, False):
                with self.subTest(order=name, confirmed=confirmed):
                    bench = Bench(self, limit_raw=140, **ORDERS[name])
                    bench.step(0)
                    bench.charger_answers = False
                    sample = GridTelemetrySample(1, 240.0, -8.0, "Charging", ev_charging=True)
                    self.assertTrue(bench.runtime._command_car(10_000, sample, 1))
                    if confirmed:
                        bench.state.max_current_ma = bench.state.true_milli_amps = 10_000
                    bench.state.charging = False
                    bench.step(2)
                    bench.state.charging = True
                    bench.state.max_current_ma = bench.state.true_milli_amps = 32_000
                    decision = bench.step(7, volts=214)
                    self.assertTrue(decision.emergency)
                    self.assertEqual(len(bench.asked), 2)
                    if confirmed:
                        # 2 kW off 32 A, or less where the battery gives some.
                        self.assertGreaterEqual(bench.asked[1], 32_000 - 2_000_000 / 214 - 1)
                    else:
                        self.assertEqual(bench.asked[1], 10_000)

    def test_an_old_limit_that_looks_like_a_newer_cut_does_not_confirm_it(self):
        """The charger is at 10 A with 16 A on its way when the voltage asks for
        9.6 A. It reports 10 A, then 16 A, and the 9.6 A is still to come."""
        sharing = ChargeSharing(configuration(), 6, 32)
        sharing.note_command(0, 16.0)
        sharing.note_limit(10.0)
        sharing.note_command(5, 9.6)
        sharing.note_limit(10.0)
        sharing.note_limit(16.0)
        self.assertEqual(sharing.unconfirmed_a(16.0, 8), 9.6)
        sharing.note_limit(9.0)
        self.assertIsNone(sharing.unconfirmed_a(32.0, 9))

    def test_a_cut_is_not_followed_by_a_raise_the_charger_has_no_time_for(self):
        for order in (BATTERY, CAR):
            with self.subTest(order):
                bench = Bench(self, limit_raw=140, **order)
                bench.state.max_current_ma = bench.state.true_milli_amps = 20_000
                bench.step(0, import_kw=6, battery_kw=0)
                bench.charger_answers = False
                bench.step(1, volts=214, import_kw=6, battery_kw=0)
                self.assertEqual(len(bench.asked), 1)
                for now in range(2, 21):
                    bench.step(now, import_kw=6, battery_kw=0)
                self.assertEqual(len(bench.asked), 1)

    def test_the_controller_reads_none_of_the_charge_order(self):
        bench = Bench(self)
        before = bench.runtime.controller.configuration
        bench.runtime.set_charge_order(ORDERS["share of 90%"])
        self.assertIs(bench.runtime.controller.configuration, before)
        self.assertEqual(bench.runtime.configuration.ev_share_percent, 90)

    def test_stale_charger_data_commands_nothing_and_the_ceiling_falls_at_once(self):
        for name, order in ORDERS.items():
            with self.subTest(name):
                bench = Bench(self, limit_raw=140)
                for now in range(30):
                    bench.step(now, import_kw=12, car_fresh=False)
                self.assertEqual(bench.asked, [])
                bench.writes.clear()
                # The order changes in the very second the voltage falls.
                bench.runtime.set_charge_order(order)
                decision = bench.step(30, volts=214, import_kw=12, car_fresh=False)
                self.assertTrue(decision.emergency)
                self.assertEqual(bench.writes, [100])
                self.assertEqual(bench.asked, [])

    def test_a_cut_of_the_car_is_logged_when_the_ceiling_cannot_fall(self):
        bench = Bench(self, limit_raw=10)
        bench.step(0, volts=214, import_kw=8)
        bench.step(6, volts=214, import_kw=6)
        self.assertEqual(len(bench.asked), 2)
        self.assertEqual(bench.writes, [])
        self.assertEqual(sum("EV current adjusted" in event for event in bench.events()), 2)


class LevelTests(unittest.TestCase):
    """Who comes first by the battery's level."""

    def setUp(self) -> None:
        self.configuration = configuration(battery_first_until_percent=60)
        self.sharing = ChargeSharing(self.configuration, 6, 32)
        self.now = 0.0

    def hold(self, percent: int | None, seconds: int) -> str:
        for _ in range(seconds):
            self.sharing.note_level(percent, self.now)
            self.now += 1
        return self.sharing.first

    def test_it_hands_over_at_the_level_and_back_five_points_below(self):
        self.assertEqual(self.hold(59, 100), "battery")
        self.assertEqual(self.hold(60, 50), "battery")
        self.assertEqual(self.hold(60, 20), "ev")
        self.assertEqual(self.hold(56, 300), "ev")
        self.assertEqual(self.hold(55, 50), "ev")
        self.assertEqual(self.hold(55, 20), "battery")

    def test_a_level_that_reads_zero_for_half_a_minute_changes_nothing(self):
        self.assertEqual(self.hold(70, 5), "ev")
        self.assertEqual(self.hold(0, 30), "ev")
        self.assertEqual(self.hold(70, 5), "ev")
        self.assertEqual(self.hold(0, 40), "ev")

    def test_a_missing_level_leaves_whoever_is_first(self):
        self.assertEqual(self.hold(None, 200), "battery")
        self.assertEqual(self.hold(70, 1), "ev")
        self.assertEqual(self.hold(None, 200), "ev")
        self.sharing.configure(replace(self.configuration, battery_first_w=3_000))
        self.assertEqual(self.hold(None, 200), "ev")
        self.assertEqual(self.hold(57, 1), "battery")

    def test_a_live_change_is_judged_at_once(self):
        self.assertEqual(self.hold(58, 10), "battery")
        self.sharing.configure(replace(self.configuration, battery_first_until_percent=50))
        self.assertEqual(self.hold(58, 1), "ev")
        self.sharing.configure(replace(self.configuration, ev_priority="ev"))
        self.assertEqual(self.hold(20, 1), "ev")
        self.sharing.configure(self.configuration)
        self.assertEqual(self.sharing.first, "battery")

    def test_the_cars_own_limit_does_not_apply_once_the_level_is_reached(self):
        self.sharing.configure(replace(self.configuration, ev_first_w=4_000))
        self.assertEqual(self.hold(70, 1), "ev")
        self.assertEqual(self.sharing.reserve_w(9_000), 0)
        self.sharing.configure(replace(self.configuration, ev_priority="ev", ev_first_w=4_000))
        self.assertEqual(self.sharing.reserve_w(9_000), 5_000)

    def test_the_level_counts_while_no_car_is_charging(self):
        bench = Bench(self, battery_first_until_percent=60)
        bench.state.charging = False
        bench.step(0, percent=70)
        self.assertEqual(bench.runtime.stream_dict(0)["charge_order"]["first"], "ev")

    def test_the_stream_and_the_log_say_who_is_first_now(self):
        bench = Bench(self, battery_first_until_percent=60)
        bench.step(0, percent=50)
        self.assertEqual(bench.runtime.stream_dict(0)["charge_order"]["first"], "battery")
        for now in range(1, 70):
            bench.step(now, percent=61)
        order = bench.runtime.stream_dict(70)["charge_order"]
        self.assertEqual((order["ev_priority"], order["first"]), ("battery", "ev"))
        self.assertIn("the battery has reached 60%: the car comes first", bench.events())


class RuleTests(unittest.TestCase):
    """The rule on its own, with one figure at a time."""

    def setUp(self) -> None:
        self.at = 0

    def first_move(self, *arguments: Any, **values: Any) -> float | None:
        moves = (move[0] for move in self.ticks(*arguments, **values) if move)
        return next(moves, None)

    def ticks(self, sharing: ChargeSharing, seconds: int, **values: Any) -> list[Any]:
        """The same poll once a second, under a 9 kW ceiling."""
        volts = values.pop("voltage_v", 240.0)
        given = {
            "ceiling_w": CEILING_W,
            "import_w": CEILING_W,
            "battery_w": 1_000,
            "filtered_voltage_v": volts,
            "clear_voltage_v": 217.25,
            "hold_voltage_v": 215.75,
            "sensitivity_v_per_kw": None,
            "limit_a": 16.0,
            "draw_a": 16.0,
            "settled": True,
            **values,
        }
        start = self.at
        self.at = start + seconds
        return [
            sharing.tick(SharingSample(now=now, voltage_v=volts, **given))
            for now in range(start, self.at)
        ]

    def test_an_unknown_draw_and_a_car_still_following_get_no_command(self):
        sharing = ChargeSharing(configuration(), 6, 32)
        sharing.note_command(0, 16)
        self.assertEqual(set(self.ticks(sharing, 19, draw_a=None)), {None})
        self.assertEqual(set(self.ticks(sharing, 1, draw_a=30.0)), {None})
        self.assertEqual(
            set(self.ticks(ChargeSharing(configuration(), 6, 32), 30, settled=False)), {None}
        )

    def test_a_command_the_charger_has_not_confirmed_is_neither_repeated_nor_replaced(self):
        """The limit it reports is still the one before, and the car's draw matches
        that, which used to pass for a car that had followed."""
        for asked_a, reported_a, values in (
            # The battery has been left with nothing: down to 6 A.
            (6.0, 32.0, {"battery_w": 0}),
            # Down to 8 A, with room to raise a car that is at 16 A.
            (8.0, 16.0, {"battery_w": 1_000, "import_w": 5_840}),
            # One amp up is within what counts as following the draw.
            (17.0, 16.0, {"battery_w": 1_000, "import_w": 5_840}),
            # Confirmed, and the car is still drawing what it did before.
            (8.0, 8.0, {"battery_w": 1_000, "import_w": 5_840, "draw_a": 16.0}),
        ):
            with self.subTest(asked_a=asked_a, reported_a=reported_a):
                self.setUp()
                values = {"limit_a": reported_a, "draw_a": reported_a, **values}
                sharing = ChargeSharing(configuration(), 6, 32)
                sharing.note_command(0, asked_a)
                sharing.note_limit(reported_a)
                self.assertEqual(set(self.ticks(sharing, 20, **values)), {None})
                # It may have been lost, so it is not waited for any longer.
                self.assertIsNotNone(self.first_move(sharing, 11, **values))

    def test_a_charger_that_has_followed_is_not_waited_for(self):
        """One that shows whole amps has followed a cut to 11.9 A at 11 A, and a
        car drawing 10.6 A of that has too."""
        sharing = ChargeSharing(configuration(), 6, 32)
        sharing.note_command(0, 11.9)
        values = {"limit_a": 11.0, "draw_a": 10.6, "battery_w": 1_000, "import_w": 4_544}
        self.assertEqual(self.first_move(sharing, 11, **values), 19)

    def test_a_raise_goes_by_the_voltage_now_when_it_is_the_lower(self):
        """The filter takes about ten seconds to show a sag. The car used to be
        raised by up to 2 kW into one."""
        spare = {"limit_a": 6.0, "draw_a": 6.0, "battery_w": 0, "import_w": 2_000}
        for volts, filtered_v, expected in (
            (215.6, 233.0, None),
            (216.5, 233.0, None),  # In the band, with no battery to take from.
            (218.25, 233.0, 8),  # A volt to spare: one step.
            (233.0, 215.6, None),
            (233.0, 218.25, 8),
            (233.0, 233.0, 14),
        ):
            with self.subTest(volts=volts, filtered_v=filtered_v):
                self.setUp()
                move = self.first_move(
                    ChargeSharing(configuration(**CAR), 6, 32),
                    15,
                    voltage_v=volts,
                    filtered_voltage_v=filtered_v,
                    **spare,
                )
                self.assertEqual(move, expected)

    def test_a_raise_is_sized_by_the_measured_response_of_the_supply(self):
        for v_per_kw, expected in ((None, 9), (1.0, 12), (0.1, 15), (5.0, 8)):
            with self.subTest(v_per_kw=v_per_kw):
                self.setUp()
                move = self.first_move(
                    ChargeSharing(configuration(**CAR), 6, 32),
                    15,
                    voltage_v=220.25,  # Three volts to spare.
                    sensitivity_v_per_kw=v_per_kw,
                    **{"limit_a": 6.0, "draw_a": 6.0, "battery_w": 0, "import_w": 2_000},
                )
                self.assertEqual(move, expected)

    def test_inside_the_voltage_band_power_only_moves_from_the_battery(self):
        """The controller holds the voltage between 215.75 and 217.25 V. A raise
        there has to leave the import where it is."""
        for name, expected, values in (
            ("500 W at a pinned import", 8, {"battery_w": 6_000}),
            ("an amp below it", 7, {"battery_w": 6_000, "import_w": 8_500}),
            ("a battery with too little to give", None, {"battery_w": 400}),
            ("no battery charging", None, {"battery_w": 0, "import_w": 3_000}),
            ("below the band", None, {"battery_w": 6_000, "voltage_v": 215.7}),
            ("the filter below it", None, {"battery_w": 6_000, "filtered_voltage_v": 215.7}),
        ):
            with self.subTest(name):
                self.setUp()
                move = self.first_move(
                    ChargeSharing(configuration(**CAR), 6, 32),
                    15,
                    **{"voltage_v": 216.5, "limit_a": 6.0, "draw_a": 6.0, **values},
                )
                self.assertEqual(move, expected)

    def test_a_battery_still_on_the_move_holds_a_raise(self):
        """What it takes now is not yet what it wants, so the room is not real."""
        sharing = ChargeSharing(configuration(), 6, 32)
        for second in range(30):
            moving = {"battery_w": 1_000 + 500 * (second % 2), "import_w": 5_840}
            self.assertEqual(self.ticks(sharing, 1, **moving), [None])
        self.assertEqual(self.first_move(sharing, 11, battery_w=1_000, import_w=5_840), 24)

    # A battery that wants 1 kW and a car at 14 A, with 4 kW of house or 1 kW.
    BUSY = {"limit_a": 14.0, "draw_a": 14.0, "battery_w": 1_000, "import_w": 8_360}
    QUIET = {**BUSY, "import_w": 5_360}

    def test_a_house_load_is_remembered_for_two_minutes(self):
        sharing = ChargeSharing(configuration(), 6, 32)
        self.assertIsNone(self.first_move(sharing, 30, **self.BUSY))
        self.assertIsNone(self.first_move(sharing, 119, **self.QUIET))
        self.assertEqual(self.first_move(sharing, 3, **self.QUIET), 22)

    def test_a_gap_in_the_readings_forgets_what_was_seen_before_it(self):
        sharing = ChargeSharing(configuration(), 6, 32)
        self.assertIsNone(self.first_move(sharing, 30, **self.BUSY))
        self.at += 31
        moves = self.ticks(sharing, 11, **self.QUIET)
        self.assertEqual(moves[:10], [None] * 10)
        self.assertEqual(moves[10][0], 22)

    def test_a_battery_that_wants_more_than_it_did_gets_it(self):
        """What it wanted is remembered while the import limit holds it back, and
        forgotten once it takes 600 W more than that."""
        for battery_w, expected in ((1_500, None), (3_000, 6)):
            with self.subTest(battery_w=battery_w):
                self.setUp()
                sharing = ChargeSharing(configuration(), 6, 32)
                room = {"battery_w": 1_000, "import_w": 8_400}
                self.assertIsNone(self.first_move(sharing, 20, **room))
                self.assertEqual(self.first_move(sharing, 6, battery_w=battery_w), expected)

    def test_a_passing_house_load_costs_the_car_nothing(self):
        """The lowest house load of the wait counts: a kettle that comes on in
        its last second does not take 2 kW from the car as well."""
        sharing = ChargeSharing(configuration(battery_first_kw=3), 6, 32)
        over = {"limit_a": 32.0, "draw_a": 32.0}
        self.assertIsNone(self.first_move(sharing, 5, battery_w=320, **over))
        self.assertEqual(self.first_move(sharing, 1, battery_w=-1_680, **over), 20)

    def test_a_battery_feeding_the_car_below_the_limit_gets_its_part_back(self):
        """The site is under its import limit only because the battery is
        discharging, so waiting for the limit to bind would wait for ever."""
        sharing = ChargeSharing(configuration(battery_first_until_percent=50), 6, 32)
        sharing.note_level(60, 0)
        values = {"limit_a": 21.0, "draw_a": 21.0, "battery_w": -2_000, "import_w": 8_000}
        self.assertEqual(self.first_move(sharing, 6, **values), 15)

    def test_the_last_amp_is_given_whatever_the_band(self):
        sharing = ChargeSharing(configuration(**ORDERS["share of 90%"]), 6, 32)
        values = {"limit_a": 31.0, "draw_a": 31.0, "battery_w": 5_000}
        move = self.first_move(sharing, 11, ceiling_w=23_000, import_w=14_000, **values)
        self.assertEqual(move, 32)

    def test_a_car_at_any_maximum_is_left_there(self):
        """24 A turned into watts and back is a hair under 24 A at one voltage in
        five. A car drawing the usual little over its limit was then sent 23 A
        and 24 A in turn, 160 times an hour."""
        for amps in range(7, 33):
            for half_volts in range(400, 520):
                self.setUp()
                move = self.first_move(
                    ChargeSharing(configuration(**CAR), 6, amps),
                    6,
                    voltage_v=half_volts / 2 + 0.1,
                    limit_a=float(amps),
                    draw_a=amps + 0.1,
                    import_w=8_000,
                )
                self.assertIsNone(move, (amps, half_volts / 2 + 0.1))

    def test_a_car_not_using_its_limit_is_not_raised(self):
        for order in ORDERS.values():
            sharing = ChargeSharing(configuration(**order), 6, 32)
            idle = self.ticks(sharing, 60, draw_a=10.0, import_w=3_000)
            self.assertEqual({move for move in idle if move and move[0] > 16}, set())

    def test_a_cut_is_one_command_straight_to_the_target(self):
        sharing = ChargeSharing(configuration(battery_first_kw=3), 6, 32)
        # 9 kW less the house's 1 kW and the battery's 3 kW is 5 kW, 20 A at 240 V.
        moves = self.ticks(sharing, 10, limit_a=32.0, draw_a=32.0, battery_w=320)
        self.assertEqual(moves[:5], [None] * 5)
        self.assertEqual(moves[5][0], 20)

    def test_what_a_charger_cannot_use_goes_to_the_other(self):
        """Battery first for up to 3 kW, and it takes only 1 kW: the car gets
        the rest, less the room that shows the battery has all it wants."""
        sharing = ChargeSharing(configuration(battery_first_kw=3), 6, 32)
        moves = self.ticks(sharing, 30, import_w=5_840, battery_w=1_000)
        self.assertEqual(next(move[0] for move in moves if move), 24)

    def test_the_level_and_the_limit_are_in_the_description(self):
        text = configuration(battery_first_kw=3, battery_first_until_percent=80)
        self.assertEqual(
            text.describe_charge_order(),
            "house, battery, car; the battery first for up to 3 kW; "
            "the car first once the battery reaches 80%",
        )


class BetweenActionsTests(unittest.TestCase):
    """What `VoltageControlRuntime` puts around the rule."""

    def raising(self, limit_a: float = 10.0, **order: Any) -> Bench:
        """A car in first place, below its maximum, with power to take."""
        bench = Bench(self, **{**CAR, **order})
        bench.state.max_current_ma = bench.state.true_milli_amps = round(limit_a * 1_000)
        return bench

    def test_nothing_but_an_ordinary_decision_moves_the_car(self):
        for name, moves, changes, age_s in (
            ("holding", True, {}, 0.0),
            ("an emergency at the other end", False, {"emergency": True}, 0.0),
            ("suspended", False, {"action": ControlAction.SUSPENDED}, 0.0),
            ("a stale reading", False, {}, 9.0),
            ("a voltage reduction", False, {"action": ControlAction.REDUCING}, 0.0),
            (
                "a trim that moves the register",
                False,
                {
                    "action": ControlAction.REDUCING,
                    "allowance_trim": True,
                    "desired_limit_w": 8_500,
                },
                0.0,
            ),
        ):
            with self.subTest(name):
                bench = self.raising()
                bench.step(0, car_fresh=False)
                bench.asked.clear()
                decision = ControlDecision(
                    VoltageControlState.IMPORT_REGULATING,
                    ControlAction.HOLDING,
                    "import",
                    9_000,
                    240.0,
                    240.0,
                    "",
                )
                reading = bench.reading(import_kw=8.95, battery_kw=4)
                for now in range(20, 40):
                    sample = GridTelemetrySample(now, 240.0, -8.95, "Charging", age_s=age_s)
                    bench.runtime._balance_ev_current(
                        replace(decision, **changes), reading, sample, now
                    )
                self.assertEqual(bool(bench.asked), moves)

    def test_the_car_and_the_import_limit_move_in_turn(self):
        """Each waits for the other to settle, or neither effect could be told
        from the other. The import limit is due to rise all the while."""
        bench = self.raising()
        times: list[tuple[int, str]] = []
        for now in range(120):
            writes, asked = len(bench.writes), len(bench.asked)
            bench.step(now, import_kw=bench.limit_raw / 10, battery_kw=4)
            times += [(now, "limit")] * (len(bench.writes) - writes)
            times += [(now, "car")] * (len(bench.asked) - asked)
        self.assertEqual({lever for _, lever in times}, {"limit", "car"})
        for (before, _), (after, lever) in zip(times, times[1:], strict=False):
            self.assertGreaterEqual(after - before, 5, (after, lever, times))

    def test_a_report_from_before_the_charger_could_follow_does_not_count(self):
        """It reports now and then. What it said a second after the command is
        what the car drew before it, though it may look like having followed."""
        bench = self.raising()
        start = time.monotonic()
        reading = bench.reading(import_kw=8.95, battery_kw=4)
        bench.state.updated_monotonic = start
        bench.runtime.update(reading, start, time.time())
        assert bench.runtime.sharing is not None
        bench.runtime.sharing.note_command(start, 10.5)
        bench.asked.clear()
        for second in range(1, 20):
            bench.state.updated_monotonic = start + 1
            bench.runtime.update(reading, start + second, time.time())
        self.assertEqual(bench.asked, [])

    def test_a_raise_does_not_count_what_the_battery_is_putting_in(self):
        """8.5 kW of import, 2.4 kW of it the car's. With the battery idle there
        is room for more. With 2 kW coming out of it there is none, although the
        site is as far below its limit."""
        for battery_kw, raised in ((0, True), (-2, False)):
            with self.subTest(battery_kw=battery_kw):
                bench = self.raising()
                for now in range(40):
                    bench.step(now, import_kw=8.5, battery_kw=battery_kw)
                self.assertEqual(bool(bench.asked), raised)

    def test_the_voltage_band_reaches_the_rule_the_right_way_up(self):
        """216.5 V is what the controller holds a weak supply at, not clear."""
        bench = self.raising()
        for now in range(40):
            bench.step(now, volts=216.5, import_kw=5, battery_kw=0)
        self.assertEqual(bench.asked, [])
        for now in range(40, 80):
            bench.step(now, volts=217.5, import_kw=5, battery_kw=0)
        self.assertNotEqual(bench.asked, [])


class LiveChangeTests(unittest.TestCase):
    """`charge-order` on a running poller."""

    def setUp(self) -> None:
        self.bench = Bench(self)
        self.bench.step(0)
        self.runtime = self.bench.runtime
        self.runtime.stream_dict(0)

    def test_several_settings_go_in_together(self):
        settle = self.runtime.controller.settle_until
        journal = json.dumps(self.runtime.journal_value)
        written = list(self.bench.writes)
        self.assertTrue(
            self.runtime.request_charge_order(
                "ev_priority=battery battery_first_kw=3 battery_first_until_percent=80"
            )
        )
        sent = self.runtime.stream_dict(1)
        self.assertEqual(
            sent["charge_order"],
            {
                "ev_priority": "battery",
                "battery_first_kw": 3,
                "battery_first_until_percent": 80,
                "ev_first_kw": 0,
                "ev_share_percent": 0,
                "first": "battery",
            },
        )
        self.assertEqual(sent["live_settings"], list(CHARGE_ORDER_FIELDS))
        # Sent again once, or a consumer that keeps the last keeps the old one.
        self.assertEqual(sent["configuration"]["battery_first_w"], 3_000)
        self.assertNotIn("configuration", self.runtime.stream_dict(2))
        self.assertIn("charge order changed", self.bench.events()[0])
        # And it touched nothing that belongs to the voltage.
        self.assertEqual(self.runtime.controller.settle_until, settle)
        self.assertEqual(json.dumps(self.runtime.journal_value), journal)
        self.assertEqual(self.bench.writes, written)

    def test_a_line_is_applied_whole_or_not_at_all(self):
        before = self.runtime.configuration
        for number, line in enumerate(
            (
                "",
                "maximum_import_kw=20",
                "ev_priority=ev minimum_voltage=180",
                "ev_priority=ev ev_priority=battery",
                "ev_priority=ev battery_first_kw=nan",
                "ev_priority=ev ev_first_kw=inf",
                "ev_priority=ev ev_first_kw=1.4",
                "ev_priority=ev ev_share_percent=50.5",
                "ev_priority=ev ev_share_percent",
                "ev_priority=ev battery_first_until_percent=5",
                "ev_priority=sideways",
            ),
            start=1,
        ):
            with self.subTest(line):
                self.assertFalse(self.runtime.request_charge_order(line))
                self.assertIs(self.runtime.configuration, before)
                refused = [e for e in self.bench.events() if e.startswith("charge order not")]
                self.assertEqual(len(refused), number)
        self.assertNotIn("configuration", self.runtime.stream_dict(1))

    def test_a_setting_of_another_order_is_kept(self):
        self.runtime.request_charge_order("battery_first_kw=3")
        self.assertTrue(self.runtime.set_ev_priority("ev"))
        self.assertEqual(self.runtime.sharing.reserve_w(9_000), 0)
        self.assertTrue(self.runtime.set_ev_priority("battery"))
        self.assertEqual(self.runtime.sharing.reserve_w(9_000), 3_000)
        self.assertFalse(self.runtime.set_ev_priority("battery"))

    def test_without_a_charger_the_order_is_null(self):
        with tempfile.TemporaryDirectory() as directory:
            runtime = VoltageControlRuntime(
                SimpleNamespace(),  # type: ignore[arg-type]
                DynamicVoltageConfiguration(enabled=True),
                5,
                Path(directory) / "journal.json",
                None,
                30,
            )
            self.assertIsNone(runtime.stream_dict(0)["charge_order"])
            runtime.shutdown()


# As in the hub's settings example: one write a minute.
SLOW = (
    *("--minimum-write-interval", "60", "--control-settle-time", "10"),
    *("--increase-step-w", "500", "--import-headroom-kw", "1.5"),
)
PACES: dict[str, tuple[str, ...]] = {"5 s": (), "60 s": SLOW}


def flags(order: dict[str, Any]) -> tuple[str, ...]:
    return tuple(
        word for key, value in order.items() for word in ("--" + key.replace("_", "-"), str(value))
    )


def switch(order: dict[str, Any]) -> str:
    """The older line, which is all a hub needs to change the order alone."""
    return f"ev-priority {order['ev_priority']}"


class PlantTestCase(simulated.HouseTestCase):
    def evening(
        self,
        order: dict[str, Any],
        seconds: float,
        *arguments: str,
        ceiling_kw: float = 8.0,
        car_limit_a: float = 6.0,
        **scenario: Any,
    ) -> tuple[simulated.Plant, list[dict[str, Any]]]:
        """A house with a battery and a car that both want all they can get."""
        self.setUp()
        given = {
            "base_v": lambda t: 240.0,
            "volts_per_kw": 0.5,
            "house_kw": lambda t: 0.6,
            "charge_kw": lambda t: 6.0,
            "car_a": lambda t: 32.0,
            "lag_s": 3.0,
            "car_follows_s": 2.0,
            **scenario,
        }
        plant = self.house(**given)
        raw = round(ceiling_kw * 10)
        plant.registers[simulated.IMPORT] = plant.limits[simulated.IMPORT] = raw
        plant.car_limit_a = car_limit_a
        result = self.run_for(
            plant,
            seconds,
            *("--interval", "1", "--maximum-import-kw", str(ceiling_kw)),
            *("--hypervolt-enable", *flags(order), *arguments),
        )
        self.assertEqual(result.code, 130, result.stderr)
        simulated.check_car(self, plant)
        return plant, result.samples

    def mean(self, samples: list[dict[str, Any]], key: str, start: float, end: float) -> float:
        values = [sample[key] for sample in samples if start <= sample["at"] < end]
        return sum(values) / len(values)

    def assert_reached(
        self,
        samples: list[dict[str, Any]],
        start: float,
        within_s: float,
        test: Callable[[dict[str, Any]], bool],
    ) -> None:
        """`test` comes true for good within `within_s` of `start`."""
        last = max((s["at"] for s in samples if s["at"] >= start and not test(s)), default=start)
        self.assertLessEqual(last - start, within_s)

    def commands(self, plant: simulated.Plant, start: float, end: float) -> list[float]:
        return [amps for at, amps in plant.car_commands if start <= at < end]


def car_has_it_all(sample: dict[str, Any]) -> bool:
    return bool(sample["car_kw"] > 6.7)


def battery_has_it_all(sample: dict[str, Any]) -> bool:
    return bool(sample["car_kw"] < 1.7)


class OrderTests(PlantTestCase):
    """Each of these used to take minutes, or never happen."""

    # A ceiling the voltage holds: 226 V less a volt for every kW.
    WEAK: dict[str, Any] = {
        "ceiling_kw": 16.0,
        "base_v": lambda t: 226.0,
        "volts_per_kw": 1.0,
        "charge_kw": lambda t: 9.0,
    }

    def test_a_switch_to_the_battery_takes_the_power_back_from_the_car(self):
        """A battery squeezed to nothing does not report charging, so nothing was
        protected and the car kept it all."""
        for pace, arguments in PACES.items():
            with self.subTest(pace):
                lines = [(600.0, switch(BATTERY))]
                plant, samples = self.evening(CAR, 900, *arguments, car_limit_a=32, lines=lines)
                self.assertLess(self.mean(samples, "battery_kw", 400, 600), 0.1)
                self.assert_reached(samples, 600, 60, battery_has_it_all)
                self.assertGreater(self.mean(samples, "battery_kw", 700, 900), 5.8)
                self.assertEqual(self.commands(plant, 600, 900), [6])

    def test_a_switch_to_the_car_works_while_the_voltage_holds_the_ceiling(self):
        """The controller holds the voltage in a band that the car used to wait
        to see it leave."""
        for (pace, arguments), within_s in zip(PACES.items(), (300, 800), strict=True):
            with self.subTest(pace):
                lines = [(600.0, switch(CAR))]
                _, samples = self.evening(
                    BATTERY, 700 + within_s, *arguments, lines=lines, **self.WEAK
                )
                self.assertLess(self.mean(samples, "car_kw", 500, 600), 1.7)
                self.assert_reached(samples, 600, within_s, car_has_it_all)

    def test_spare_power_reaches_the_car_whoever_is_first(self):
        for order in (BATTERY, CAR):
            for (pace, arguments), within_s in zip(PACES.items(), (330, 900), strict=True):
                with self.subTest(order=order, pace=pace):
                    _, samples = self.evening(
                        order,
                        within_s + 200,
                        *arguments,
                        ceiling_kw=16,
                        charge_kw=lambda t: 4.0,
                    )
                    self.assert_reached(samples, 0, within_s, car_has_it_all)
                    self.assertGreater(self.mean(samples, "battery_kw", within_s, 9e9), 3.8)

    def test_a_car_plugged_in_part_way_does_not_keep_the_batterys_power(self):
        for pace, arguments in PACES.items():
            with self.subTest(pace):
                _, samples = self.evening(
                    BATTERY,
                    700,
                    *arguments,
                    car_limit_a=32,
                    car_a=lambda t: 32.0 if t > 300 else 0.0,
                )
                self.assert_reached(samples, 300, 60, battery_has_it_all)
                self.assertGreater(self.mean(samples, "battery_kw", 400, 700), 5.8)

    def test_a_small_ceiling_does_not_discharge_the_battery_into_the_second_car(self):
        for pace, arguments in PACES.items():
            with self.subTest(pace):
                _, samples = self.evening(BATTERY, 900, *arguments, ceiling_kw=5, car_limit_a=32)
                # Before the first command the inverter holds the site under the
                # ceiling the only way it can.
                self.assertGreater(min(s["battery_kw"] for s in samples if s["at"] > 60), -0.1)
                self.assertGreater(self.mean(samples, "battery_kw", 300, 900), 2.5)

    def test_a_house_peak_does_not_cut_a_car_in_first_place(self):
        plant, samples = self.evening(
            CAR,
            900,
            car_limit_a=32,
            house_kw=lambda t: 3.6 if 400 < t < 600 else 0.6,
        )
        self.assertEqual(plant.car_commands, [])
        self.assertGreater(min(s["car_kw"] for s in samples if s["at"] > 60), 7.2)

    def test_a_raise_never_starts_a_discharge(self):
        """5 kW less the house is 4.4 kW, 19 A at the plant's 230 V. A car in
        first place is raised that far and no further."""
        for pace, arguments in PACES.items():
            with self.subTest(pace):
                plant, samples = self.evening(CAR, 900, *arguments, ceiling_kw=5)
                self.assertGreater(min(s["battery_kw"] for s in samples if s["at"] > 60), -0.1)
                self.assertEqual(max(amps for _, amps in plant.car_commands), 19)

    def test_a_raise_does_not_push_a_slow_inverter_over_the_ceiling(self):
        """The inverter takes seconds to give way. Without a cap on one raise the
        site went 1.6 kW over its limit."""
        _, samples = self.evening(CAR, 400, lag_s=4.0, charge_kw=lambda t: 9.0)
        self.assertLess(max(s["import_kw"] for s in samples) - 8.0, 1.0)
        self.assertTrue(car_has_it_all(samples[-1]))

    def test_a_sag_the_site_can_stand_is_not_made_an_emergency(self):
        """The supply falls until the car's 6 A leave 216.9 V, 1.9 V above the
        minimum, just before the car is due a raise of up to 2 kW."""
        present_kw = 0.6 + 6 * 0.23
        for sags_at in range(34, 41):
            with self.subTest(sags_at=sags_at):
                plant, samples = self.evening(
                    CAR,
                    100,
                    ceiling_kw=14,
                    volts_per_kw=1.6,
                    charge_kw=lambda t: 0.0,
                    car_a=lambda t: 32.0 if t > 30 else 0.0,
                    base_v=lambda t, at=sags_at: 238.0 if t < at else 216.9 + 1.6 * present_kw,
                )
                self.assertEqual(self.commands(plant, 0, sags_at), [])
                self.assertEqual([s["at"] for s in samples if s["action"] == "Emergency"], [])

    def test_the_write_interval_holds_for_the_car(self):
        """A switch to the car takes several commands, each due well before the
        minute is up. Only an emergency may send one sooner."""
        plant, samples = self.evening(BATTERY, 700, *SLOW, lines=[(300.0, switch(CAR))])
        self.assertNotIn("Emergency", {sample["action"] for sample in samples})
        times = [at for at, _ in plant.car_commands]
        self.assertGreater(len(times), 2)
        self.assertGreaterEqual(min(b - a for a, b in zip(times, times[1:], strict=False)), 60)

    def test_of_two_lines_in_one_poll_the_later_stands(self):
        lines = [(100.0, switch(CAR)), (100.0, "charge-order ev_priority=balanced"), (100.0, "x")]
        lines.append((100.0, "charge-order ev_priority=battery battery_first_kw=3"))
        _, samples = self.evening(CAR, 130, lines=lines)
        order = samples[-1]["charge_order"]
        self.assertEqual((order["ev_priority"], order["battery_first_kw"]), ("battery", 3))

    def test_a_register_below_the_floor_is_no_limit_with_import_control_off(self):
        """With import control off nothing here wrote it. Taken at its word, 0 W
        left a car at its minimum for good."""
        for order in (BATTERY, CAR):
            with self.subTest(order):
                given: dict[str, Any] = {"ceiling_kw": 0, "charge_kw": lambda t: 0.0}
                allowed = ("--maximum-import-kw", "9")
                off = "--no-dynamic-import-control"
                plant, _ = self.evening(order, 600, *allowed, off, **given)
                self.assertEqual(plant.writes, [])
                self.assertEqual(plant.car_limit_a, 32)
                # With it on, that is a limit the household has set.
                plant, _ = self.evening(order, 600, *allowed, **given)
                self.assertEqual((plant.writes, plant.car_commands), ([], []))

    def test_an_import_limit_between_two_register_steps_does_not_hold_the_car(self):
        """The demand ceiling is in watts and the register in steps of 100. The
        trim that rounds to nothing was decided on every cycle, and the car was
        only considered on the others."""
        bench = Bench(self, limit_raw=90)
        bench.state.max_current_ma = bench.state.true_milli_amps = 10_000
        for now in range(60):
            # Not before regulation has begun, or it could rise while there is
            # no decision to trim.
            bench.step(now, import_kw=6.96, battery_kw=3, car_fresh=now >= 10)
        self.assertIn("trimming unused allowance", bench.runtime.controller.decision.reason)
        self.assertEqual(bench.writes, [])
        self.assertEqual(bench.asked[:1], [16_000])


class SettingTests(PlantTestCase):
    """Each setting gives the split it names, and then leaves the car alone."""

    # (order, ceiling, battery kW, car kW). The house takes 0.6 kW, the battery
    # wants 6 and the car 7.36.
    SPLITS = (
        (ORDERS["battery up to 3 kW"], 9, 3.4, 5.0),
        (ORDERS["battery up to 3 kW"], 5, 3.0, 1.4),
        (ORDERS["battery up to 3 kW"], 4, 2.0, 1.4),
        (ORDERS["car up to 4 kW"], 9, 4.6, 3.8),
        (ORDERS["car up to 4 kW"], 4, 0.0, 3.4),
        (ORDERS["battery until 40%"], 9, 1.2, 7.2),
        (ORDERS["share of 50%"], 9, 4.4, 4.0),
        (ORDERS["share of 50%"], 5, 2.4, 2.0),
        ({"ev_priority": "balanced", "ev_share_percent": 10}, 9, 6.0, 2.0),
        (ORDERS["share of 90%"], 9, 1.0, 7.3),
    )

    def test_each_setting_reaches_its_split(self):
        for order, ceiling_kw, battery_kw, car_kw in self.SPLITS:
            with self.subTest(order=order, ceiling_kw=ceiling_kw):
                _, samples = self.evening(order, 900, ceiling_kw=ceiling_kw, car_limit_a=16)
                self.assertAlmostEqual(self.mean(samples, "car_kw", 600, 900), car_kw, delta=0.6)
                self.assertAlmostEqual(
                    self.mean(samples, "battery_kw", 600, 900), battery_kw, delta=0.6
                )

    CHARGERS: dict[str, dict[str, Any]] = {
        "rounds down to whole amps": {"car_whole_amps": True},
        "nine seconds late": {"car_follows_s": 9.0},
        "draws a little over its limit": {"car_over_a": 0.1},
        "a car that takes 10 A": {"car_a": lambda t: 10.0},
    }

    def test_a_quiet_house_settles_and_no_more_commands_are_sent(self):
        dice = random.Random(1)
        noise = [dice.gauss(0, 0.05) for _ in range(2_000)]
        for name, charger in self.CHARGERS.items():
            for order_name, order in ORDERS.items():
                with self.subTest(charger=name, order=order_name):
                    plant, _ = self.evening(
                        order,
                        1_200,
                        ceiling_kw=9,
                        car_limit_a=16,
                        house_kw=lambda t: 0.6 + noise[int(t)],
                        **charger,
                    )
                    self.assertEqual(self.commands(plant, 600, 1_200), [])
                    self.assertTrue(
                        all(amps == int(amps) for _, amps in plant.car_commands),
                        plant.car_commands,
                    )

    def test_a_smaller_maximum_is_not_hunted_around(self):
        """`test_a_car_at_any_maximum_is_left_there`, over the whole monitor."""
        for maximum_a in (12, 21, 24):
            with self.subTest(maximum_a=maximum_a):
                plant, _ = self.evening(
                    CAR,
                    1_200,
                    *("--ev-maximum-current", str(maximum_a)),
                    ceiling_kw=14,
                    car_limit_a=maximum_a,
                    car_over_a=0.1,
                    base_v=lambda t: 226.0 + (t // 20 % 40) / 10,
                )
                self.assertEqual(plant.car_commands, [])

    def test_stale_charger_data_leaves_the_car_alone(self):
        for name, order in ORDERS.items():
            with self.subTest(name):
                plant, _ = self.evening(
                    order,
                    500,
                    car_limit_a=20,
                    ceiling_kw=9,
                    car_silent=lambda t: t > 100,
                    lines=[(200.0, "ev-priority battery"), (300.0, "ev-priority ev")],
                )
                self.assertEqual(self.commands(plant, 131, 500), [])


class BalancedTests(PlantTestCase):
    """`balanced` without a share is what it was before there were shares."""

    # Recorded from the version before this rule: what the car was asked for,
    # what the import limit was set to, and how many cycles took each action.
    # fmt: off
    RECORDED: dict[str, dict[str, Any]] = {
        "5 s": {
            "car": [
                (3, 11.35), (201, 11.58), (207, 11.81), (700, 7.15), (706, 7.38), (711, 7.84),
                (717, 8.3), (723, 8.75), (728, 9.21), (734, 9.67), (740, 10.13), (745, 10.59),
                (751, 10.82), (757, 11.05), (901, 6.4), (1101, 6.63), (1106, 7.08), (1112,
                7.53), (1118, 7.99), (1123, 8.44), (1129, 8.89), (1135, 9.35), (1140, 9.8),
                (1146, 10.26), (1152, 10.72), (1157, 11.18), (1163, 11.63), (1169, 12.09),
                (1174, 12.55), (1180, 13.01), (1186, 13.46), (1191, 13.69), (1197, 13.93),
                (1203, 14.16), (1300, 14.38), (1306, 14.84), (1312, 15.75), (1317, 16.66),
                (1323, 17.57), (1329, 18.48), (1334, 19.4), (1340, 20.31), (1346, 20.34), (1351,
                20.38), (1357, 20.41), (1362, 20.44), (1368, 20.47), (1373, 20.5), (1400,
                21.43), (1406, 21.89), (1411, 22.35), (1417, 22.81), (1600, 23.27), (1606,
                24.18), (1612, 25.1), (1617, 26.02), (1623, 26.48), (1629, 26.95), (2100,
                18.62), (2108, 19.08), (2114, 20.0), (2120, 20.91), (2125, 21.83), (2131,
                22.75), (2137, 23.21), (2142, 23.67), (2301, 24.13), (2307, 24.36),
            ],
            "limit": [
                (3, 70), (202, 71), (207, 72), (700, 52), (706, 53), (711, 55), (717, 57), (723,
                59), (728, 61), (734, 63), (740, 65), (745, 67), (751, 68), (757, 69), (901,
                35), (1101, 36), (1107, 38), (1112, 40), (1118, 42), (1124, 44), (1129, 46),
                (1135, 48), (1140, 50), (1146, 52), (1152, 54), (1157, 56), (1163, 58), (1169,
                60), (1174, 62), (1180, 64), (1186, 66), (1191, 67), (1197, 68), (1203, 69),
                (1300, 70), (1306, 72), (1312, 74), (1317, 76), (1323, 78), (1329, 80), (1334,
                82), (1340, 84), (1376, 64), (1400, 66), (1406, 67), (1411, 68), (1417, 69),
                (1600, 70), (1606, 72), (1612, 74), (1617, 76), (1623, 77), (1629, 78), (2100,
                58), (2108, 59), (2114, 61), (2120, 63), (2125, 65), (2131, 67), (2137, 68),
                (2142, 69), (2301, 70), (2307, 71), (2401, 160),
            ],
            "cycles": {"Emergency": 4, "Holding": 2090, "Increasing": 58, "Reducing": 1, "Standby": 4},
        },
        "60 s": {
            "car": [
                (3, 11.35), (201, 11.58), (901, 6.92), (1101, 7.15), (1161, 8.28), (1221, 9.42),
                (1281, 10.56), (1351, 10.69), (1411, 12.98), (1471, 15.27), (1531, 16.65),
                (1591, 17.11), (1651, 17.27), (1711, 17.73), (2301, 18.88),
            ],
            "limit": [
                (3, 70), (202, 71), (901, 37), (1101, 38), (1161, 43), (1221, 48), (1281, 53),
                (1341, 47), (1401, 52), (1461, 57), (1521, 62), (1581, 64), (1641, 62), (1701,
                67), (1761, 68), (2301, 73), (2401, 160),
            ],
            "cycles": {"Emergency": 2, "Holding": 2141, "Increasing": 12, "Reducing": 2, "Standby": 4},
        },
    }
    # fmt: on

    def record(self, arguments: tuple[str, ...]) -> dict[str, Any]:
        plant, samples = self.evening(
            {"ev_priority": "balanced"},
            2_400,
            *arguments,
            ceiling_kw=16,
            car_limit_a=16,
            base_v=lambda t: 220.5 if 900 < t < 1_100 else 224.0,
            volts_per_kw=1.0,
            house_kw=lambda t: 2.8 if t % 700 < 200 else 0.8,
            charge_kw=lambda t: 7.0 if t % 1_700 < 1_300 else 0.0,
        )
        return {
            "car": [(round(at), round(amps, 2)) for at, amps in plant.car_commands],
            "limit": [(round(write.at), write.value) for write in plant.writes],
            "cycles": dict(Counter(sample["action"] for sample in samples)),
        }

    def test_the_commands_and_cycles_are_those_of_the_version_before(self):
        self.maxDiff = None
        for pace, arguments in PACES.items():
            with self.subTest(pace):
                self.assertEqual(self.record(arguments), self.RECORDED[pace])


if __name__ == "__main__":
    unittest.main()
