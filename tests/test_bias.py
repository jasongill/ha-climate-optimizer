"""Unit-sensor bias correction of the pushed setpoint."""

from datetime import datetime, timedelta, timezone
import unittest
from unittest.mock import AsyncMock, Mock, patch

from test_control import _CONTROL
import test_delivery as delivery
from test_delivery import HVACMode, NS, state

START = datetime(2030, 1, 15, 15, 0, tzinfo=timezone.utc)


class BiasCompensatorTests(unittest.TestCase):
    def setUp(self):
        self.comp = _CONTROL.BiasCompensator()

    def tick(self, minute, **kwargs):
        params = dict(
            mode="heat",
            room=65.2,
            target=67.0,
            unit_temp=73.0,
            unit_setpoint=70.0,
            unit_action="heating",
            eligible=True,
        )
        params.update(kwargs)
        return self.comp.update(START + timedelta(minutes=minute), **params)

    def test_unit_held_at_its_setpoint_short_of_target_engages(self):
        # Room A: the unit read 73 against its own
        # setpoint of 70 while the room sat near 65.
        outputs = [self.tick(m) for m in range(11)]
        self.assertEqual(outputs[9], 0)
        self.assertAlmostEqual(outputs[10], 7.8)
        self.assertTrue(self.comp.state("heat").engaged)

    def test_normal_start_near_the_deadband_does_not_engage(self):
        # Room B, a normal start: room 0.6-0.7 short at start,
        # unit within a degree of its setpoint throughout.
        for m in range(30):
            self.assertEqual(self.tick(m, room=69.3, target=70.0, unit_temp=72.0,
                                       unit_setpoint=72.0), 0)

    def test_room_that_is_recovering_does_not_engage(self):
        # Unit at its setpoint, but the room gains 0.05°F a minute.
        for m in range(60):
            self.assertEqual(self.tick(m, room=64.0 + 0.05 * m), 0)
        self.assertFalse(self.comp.state("heat").engaged)

    def test_short_bursts_that_keep_heating_are_left_alone(self):
        # Room C: 5-minute bursts, unit near its setpoint, off between.
        minute = 0
        for _ in range(8):
            for m in range(5):
                self.assertEqual(self.tick(minute + m, room=65.5), 0)
            minute += 20
        self.assertFalse(self.comp.state("heat").engaged)
        self.assertIsNotNone(self.comp.state("heat").estimate)

    def test_unit_still_demanding_or_room_near_target_does_not_engage(self):
        for m in range(60):
            self.assertEqual(self.tick(m, unit_temp=68.0), 0)
        for m in range(60, 120):
            self.assertEqual(self.tick(m, room=66.6), 0)  # 0.4°F short
        self.assertFalse(self.comp.state("heat").engaged)

    def test_small_shortfall_engages_only_after_thirty_minutes(self):
        # Room A on a cold evening: room 0.6-1.0°F short all
        # evening, unit at its own setpoint, the room not gaining.
        outputs = [self.tick(m, room=66.2) for m in range(31)]
        self.assertEqual(outputs[29], 0)
        self.assertAlmostEqual(outputs[30], 6.8)
        self.assertTrue(self.comp.state("heat").engaged)

    def test_normal_start_a_little_short_does_not_engage(self):
        # Room B, a normal start: 0.6-0.7°F short for about 14
        # minutes with the unit at its setpoint, then the room reaches target.
        for m in range(15):
            self.assertEqual(self.tick(m, room=69.35, target=70.0, unit_temp=72.0,
                                       unit_setpoint=72.0), 0)
        for m in range(15, 60):
            self.assertEqual(self.tick(m, room=70.0, target=70.0, unit_temp=72.0,
                                       unit_setpoint=72.0), 0)
        self.assertFalse(self.comp.state("heat").engaged)

    def test_dip_below_a_degree_keeps_the_slow_clock_but_resets_the_fast_one(self):
        # 1.2°F short for 8 minutes, 0.8°F for 3, 1.2°F again: the fast path
        # restarts, the slow path keeps counting from minute 0.
        rooms = [65.8] * 8 + [66.2] * 3 + [65.8] * 25
        outputs = [self.tick(m, room=r) for m, r in enumerate(rooms)]
        self.assertEqual(outputs[20], 0)   # fast clock restarted at 11
        self.assertNotEqual(outputs[21], 0)  # 10 minutes from 11

    def test_ineligible_readings_neither_sample_nor_engage(self):
        for m in range(30):
            self.assertEqual(self.tick(m, eligible=False), 0)
        self.assertIsNone(self.comp.state("heat").estimate)
        for m in range(30, 40):
            self.tick(m, unit_action="idle")
        self.assertIsNone(self.comp.state("heat").estimate)

    def test_median_ignores_a_post_defrost_dip(self):
        for m in range(20):
            self.tick(m)
        for m in range(20, 23):
            self.tick(m, unit_temp=67.0)
        self.assertAlmostEqual(self.comp.state("heat").estimate, 7.8)

    def test_cap_and_glitch_rejection(self):
        self.tick(0, unit_temp=95.0)
        self.assertEqual(len(self.comp.state("heat").samples), 0)
        # 84 - 65.2 = 18.8: under the 20°F glitch limit, over the 18°F cap.
        outputs = [self.tick(m, unit_temp=84.0, unit_setpoint=84.0) for m in range(1, 12)]
        self.assertEqual(outputs[-1], _CONTROL.BIAS_COMP_MAX)

    def test_cooling_uses_only_a_low_reading(self):
        low = dict(mode="cool", room=76.0, target=74.0, unit_setpoint=71.0,
                   unit_temp=70.0, unit_action="cooling")
        outputs = [self.tick(m, **low) for m in range(11)]
        self.assertAlmostEqual(outputs[-1], -6.0)
        self.assertEqual(self.comp.applied("heat"), 0)

        comp = _CONTROL.BiasCompensator()
        for m in range(30):
            out = comp.update(
                START + timedelta(minutes=m), mode="cool", room=76.0, target=74.0,
                unit_temp=80.0, unit_setpoint=80.0, unit_action="cooling",
                eligible=True,
            )
            self.assertEqual(out, 0)

    def test_engaged_value_moves_slowly_with_hysteresis(self):
        for m in range(11):
            self.tick(m)
        self.assertAlmostEqual(self.comp.applied("heat"), 7.8)
        for m in range(11, 60):
            out = self.tick(m, unit_temp=73.3)
        self.assertAlmostEqual(out, 7.8)
        trace = [self.tick(m, unit_temp=84.0) for m in range(60, 200)]
        changes = [i for i in range(1, len(trace)) if trace[i] != trace[i - 1]]
        for a, b in zip(changes, changes[1:]):
            self.assertGreaterEqual(b - a, 10)
        self.assertTrue(all(abs(trace[i] - trace[i - 1]) <= 1.0 + 1e-9 for i in range(1, len(trace))))
        # Capped at 18; the last fraction below the cap is inside hysteresis.
        self.assertLessEqual(max(trace), _CONTROL.BIAS_COMP_MAX)
        self.assertGreater(trace[-1], _CONTROL.BIAS_COMP_MAX - _CONTROL.BIAS_HYSTERESIS)

    def test_a_stop_breaks_the_pinned_interval(self):
        for m in range(8):
            self.tick(m)
        for m in range(15, 23):
            self.assertEqual(self.tick(m), 0)
        self.assertFalse(self.comp.state("heat").engaged)

    def test_restore_round_trip_and_rejection(self):
        for m in range(11):
            self.tick(m)
        saved = self.comp.as_dict()
        restored = _CONTROL.BiasCompensator()
        restored.restore(saved)
        self.assertAlmostEqual(restored.applied("heat"), 7.8)
        self.assertTrue(restored.state("heat").engaged)
        for bad in (
            None,
            {"version": 2, "heat": saved["heat"]},
            {"version": 1, "heat": {"estimate": "x", "engaged": True, "applied": 7}},
            {"version": 1, "heat": {"estimate": 7, "engaged": True, "applied": 40}},
            {"version": 1, "heat": {"estimate": 7, "engaged": True, "applied": -3}},
        ):
            comp = _CONTROL.BiasCompensator()
            comp.restore(bad)
            self.assertEqual(comp.applied("heat"), 0)
        comp = _CONTROL.BiasCompensator()
        comp.restore({"version": 1, "heat": {"estimate": 7, "engaged": False, "applied": 7}})
        self.assertEqual(comp.applied("heat"), 0)


class BiasControllerTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        delivery.DeliveryTests.setUp(self)
        self.device._heat_target = 67
        self.device._async_send = AsyncMock()
        self.states["climate.split"] = state(
            "heat",
            temperature=70,
            current_temperature=73,
            hvac_action="heating",
            fan_mode="low",
            fan_modes=["low", "medium", "high"],
            min_temp=60,
            max_temp=90,
        )

    async def drive(self, minute, room=65.2):
        now = START + timedelta(minutes=minute)
        with patch.object(NS["dt_util"], "utcnow", return_value=now):
            reason = await self.device._async_drive_active(
                room, HVACMode.HEAT, self.states["climate.split"]
            )
        return self.device._async_send.call_args.args[2], reason

    async def test_stalled_unit_gets_its_bias_added_to_the_setpoint(self):
        for minute in range(10):
            pushed, _ = await self.drive(minute)
            self.assertEqual(pushed, 70)  # 67 + 2.8 gentle offset
        pushed, reason = await self.drive(10)
        self.assertEqual(pushed, 78)  # + 7.8 correction
        self.assertIn("+7.8°F unit-sensor correction", reason)
        attrs = self.device.extra_state_attributes["unit_bias_compensation"]
        self.assertEqual(attrs["heat"]["applied"], 7.8)

    async def test_correction_survives_an_options_reload(self):
        for minute in range(11):
            await self.drive(minute)
        attrs = self.device.extra_state_attributes

        delivery.DeliveryTests.setUp(self)
        self.device._heat_target = 67
        self.device._async_send = AsyncMock()
        self.device.async_get_last_state = AsyncMock(
            return_value=state(HVACMode.HEAT_COOL, **attrs)
        )
        self.device.async_on_remove = Mock()
        with patch.dict(NS, {
            "async_track_state_change_event": Mock(),
            "async_track_time_interval": Mock(),
            "async_dispatcher_connect": Mock(),
            "fan_limit_signal": Mock(),
        }):
            await self.device.async_added_to_hass()
        self.states["climate.split"] = state(
            "heat", temperature=78, current_temperature=73, hvac_action="heating",
            fan_mode="low", fan_modes=["low"], min_temp=60, max_temp=90,
        )
        pushed, _ = await self.drive(20)
        self.assertEqual(pushed, 78)

    async def test_clamp_still_bounds_the_corrected_setpoint(self):
        self.states["climate.split"].attributes["max_temp"] = 75
        for minute in range(11):
            pushed, _ = await self.drive(minute)
        self.assertEqual(pushed, 75)


if __name__ == "__main__":
    unittest.main()
