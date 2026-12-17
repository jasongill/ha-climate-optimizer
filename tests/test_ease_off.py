"""Ease off instead of stopping when outdoor weather needs long runs."""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
import unittest
from unittest.mock import AsyncMock, Mock, patch

from test_control import _CONTROL
from test_delivery import NS, HVACMode, state

EaseOff = _CONTROL.EaseOff
ease_off_eligible = _CONTROL.ease_off_eligible
Controller = NS["VirtualClimateDevice"]


class EaseOffHelperTests(unittest.TestCase):
    def test_eligibility_follows_per_mode_thresholds(self):
        self.assertTrue(ease_off_eligible("heat", 35, 40, 90))
        self.assertFalse(ease_off_eligible("heat", 45, 40, 90))
        self.assertTrue(ease_off_eligible("cool", 95, 40, 90))
        self.assertFalse(ease_off_eligible("cool", 85, 40, 90))
        self.assertFalse(ease_off_eligible("heat", None, 40, 90))
        self.assertFalse(ease_off_eligible("heat", float("nan"), 40, 90))

    def test_overshoot_limits(self):
        start = datetime(2026, 12, 17, tzinfo=timezone.utc)
        ease = EaseOff()
        self.assertEqual(
            ease.decide(start, cooling=False, current=70.1, target=70)[0], False
        )
        self.assertTrue(ease.active)
        # Half a degree past target always ends the cycle.
        self.assertTrue(ease.decide(start, cooling=False, current=70.5, target=70)[0])
        self.assertFalse(ease.active)
        # 0.3°F past target is tolerated for ten minutes, not longer.
        for minute in range(10):
            stop, _ = ease.decide(
                start + timedelta(minutes=minute), cooling=True, current=74.7, target=75
            )
            self.assertFalse(stop)
        stop, reason = ease.decide(
            start + timedelta(minutes=10), cooling=True, current=74.7, target=75
        )
        self.assertTrue(stop)
        self.assertIn("10 min", reason)

    def test_dropping_back_restarts_the_overshoot_timer(self):
        start = datetime(2026, 12, 17, tzinfo=timezone.utc)
        ease = EaseOff()
        ease.decide(start, cooling=False, current=70.3, target=70)
        ease.decide(start + timedelta(minutes=8), cooling=False, current=70.1, target=70)
        stop, _ = ease.decide(
            start + timedelta(minutes=12), cooling=False, current=70.3, target=70
        )
        self.assertFalse(stop)


class ControllerEaseOffTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.now = datetime.now(timezone.utc)
        self.clock = 1000.0
        for item in (
            patch.dict(NS, monotonic=lambda: self.clock),
            patch.dict(
                NS,
                dt_util=SimpleNamespace(
                    utcnow=lambda: self.now,
                    parse_datetime=lambda s: datetime.fromisoformat(s) if s else None,
                ),
            ),
        ):
            item.start()
            self.addCleanup(item.stop)

    def make(self, *, outdoor, room, **cfg):
        self.device = Controller(
            SimpleNamespace(entry_id="office", options={}),
            {
                "name": "Office",
                "source_temp_sensor": "sensor.room",
                "downstream_climate": "climate.split",
                "outdoor_temp_sensor": "sensor.outdoor",
                "heat_target": 70,
                "cool_target": 75,
                **cfg,
            },
        )
        self.states = {
            "climate.split": state(
                "off",
                temperature=72,
                fan_mode="low",
                fan_modes=["auto", "low", "medium", "high", "turbo"],
                min_temp=60,
                max_temp=90,
                target_temp_step=1,
            ),
            "sensor.room": state(str(room)),
            "sensor.outdoor": state(str(outdoor)),
        }
        self.device.hass = SimpleNamespace(
            states=SimpleNamespace(get=self.states.get),
            services=SimpleNamespace(async_call=AsyncMock()),
            async_create_task=Mock(side_effect=lambda coro: coro.close()),
        )
        self.device.async_write_ha_state = Mock()

    async def run_at(self, room, ticks=1):
        for _ in range(ticks):
            self.now += timedelta(seconds=30)
            sample = state(str(room))
            # Stamp samples on the test clock so the trend slope is real.
            sample.last_changed = sample.last_updated = self.now
            self.states["sensor.room"] = sample
            self.clock += 30
            await self.device._async_control()

    async def start(self, mode, room):
        await self.run_at(room)
        self.assertEqual(self.device._active_mode, mode)
        current = self.states["climate.split"]
        self.states["climate.split"] = state(
            mode.value, **{**current.attributes, "hvac_action": mode.value + "ing"}
        )
        await self.run_at(room, ticks=6)

    async def test_cold_weather_heat_eases_off_then_stops_past_half_degree(self):
        self.make(outdoor=30, room=69.2)
        await self.start(HVACMode.HEAT, 69.2)
        await self.run_at(70.1, ticks=4)
        self.assertEqual(self.device._active_mode, HVACMode.HEAT)
        self.assertTrue(self.device._ease_off.active)
        self.assertEqual(self.device._last_pushed_setpoint, 71)
        self.assertEqual(self.device._last_fan_tier, "low")
        self.assertIn("easing off", self.device._compute_short_status()[0])
        self.assertIn("Easing off", self.device._decision_reason)
        # Dropping back below target resumes the normal gentle offset.
        await self.run_at(69.8, ticks=4)
        self.assertFalse(self.device._ease_off.active)
        self.assertEqual(self.device._last_pushed_setpoint, 72)
        await self.run_at(70.6, ticks=4)
        self.assertIsNone(self.device._active_mode)

    async def test_mild_weather_still_stops_at_target(self):
        self.make(outdoor=55, room=69.2)
        await self.start(HVACMode.HEAT, 69.2)
        await self.run_at(70.1, ticks=4)
        self.assertIsNone(self.device._active_mode)
        self.assertFalse(self.device._ease_off.active)

    async def test_hot_weather_cool_eases_off_and_respects_unit_threshold(self):
        self.make(outdoor=95, room=75.8, ease_off_cool_above_outdoor=98)
        await self.start(HVACMode.COOL, 75.8)
        await self.run_at(74.9, ticks=4)
        self.assertIsNone(self.device._active_mode)  # 95 is under this unit's 98

        self.make(outdoor=95, room=75.8)
        await self.start(HVACMode.COOL, 75.8)
        await self.run_at(74.9, ticks=4)
        self.assertEqual(self.device._active_mode, HVACMode.COOL)
        self.assertEqual(self.device._last_pushed_setpoint, 74)
        # 0.3°F past target for ten minutes ends the cycle.
        await self.run_at(74.6, ticks=24)
        self.assertIsNone(self.device._active_mode)

    async def climb_with_confident_learner(self, outdoor):
        self.make(outdoor=outdoor, room=69.0)
        self.device._thermal_learner.restore(
            {
                "version": 1,
                "rates": {
                    key: {"rate": 0.05, "samples": 20}
                    for key in ("heat:low", "heat:low:outdoor_50", "heat:low:outdoor_30")
                },
            }
        )
        await self.start(HVACMode.HEAT, 69.0)
        for room in (69.3, 69.55, 69.8):
            await self.run_at(room, ticks=4)

    async def test_projected_early_stop_keeps_full_demand_in_cold_weather(self):
        # Mild weather: the confident projection stops the cycle early.
        await self.climb_with_confident_learner(outdoor=55)
        self.assertIsNone(self.device._active_mode)
        # Cold weather: no early stop, and no easing while still short.
        await self.climb_with_confident_learner(outdoor=30)
        self.assertEqual(self.device._active_mode, HVACMode.HEAT)
        self.assertFalse(self.device._ease_off.active)
        self.assertEqual(self.device._last_pushed_setpoint, 72)
        self.assertIn("projected stop ignored", self.device._decision_reason)

    async def test_post_defrost_boost_survives_in_cold_weather(self):
        self.make(outdoor=25, room=68.0, defrost_sensor="binary_sensor.defrost")
        self.states["binary_sensor.defrost"] = state("off")
        await self.start(HVACMode.HEAT, 68.0)
        self.states["binary_sensor.defrost"] = state("on")
        await self.run_at(68.0, ticks=4)
        self.states["binary_sensor.defrost"] = state("off")
        current = self.states["climate.split"]
        self.states["climate.split"] = state(
            "heat", **{**current.attributes, "current_temperature": 72}
        )
        await self.run_at(68.0, ticks=6)
        self.assertFalse(self.device._defrost.active)
        self.assertEqual(self.device._last_fan_tier, "high")

    async def test_no_outdoor_reading_means_normal_stop(self):
        self.make(outdoor="unavailable", room=69.2)
        await self.start(HVACMode.HEAT, 69.2)
        await self.run_at(70.1, ticks=4)
        self.assertIsNone(self.device._active_mode)


if __name__ == "__main__":
    unittest.main()
