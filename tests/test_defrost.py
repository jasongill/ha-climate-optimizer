"""Defrost detection and hold, on a representative heat-pump defrost trace."""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
import unittest
from unittest.mock import AsyncMock, Mock, patch

from test_control import _CONTROL
from test_delivery import NS, HVACMode, state

DefrostTracker = _CONTROL.DefrostTracker
Controller = NS["VirtualClimateDevice"]

DAY = datetime(2030, 1, 15, tzinfo=timezone.utc)


def at(clock: str) -> datetime:
    hours, minutes, seconds = (int(part) for part in clock.split(":"))
    return DAY + timedelta(hours=hours, minutes=minutes, seconds=seconds)


# (time, defrost binary sensor, hvac_action, unit current_temperature) for a
# typical defrost: the unit reports idle/drying, its own reading drops about
# 12°F, then it recovers over about ten minutes after the defrost ends.
REAL_DEFROST = [
    ("03:02:55", False, "heating", 71),
    ("03:04:33", True, "heating", 71),
    ("03:05:36", True, "idle", 71),
    ("03:07:21", True, "drying", 71),
    ("03:08:59", True, "drying", 68),
    ("03:11:26", True, "drying", 64),
    ("03:14:14", True, "drying", 60),
    ("03:15:03", True, "idle", 60),
    ("03:15:59", False, "drying", 59),
    ("03:16:48", False, "idle", 59),
    ("03:17:09", False, "heating", 60),
    ("03:19:29", False, "heating", 63),
    ("03:22:39", False, "heating", 67),
    ("03:23:42", False, "heating", 68),
    ("03:24:38", False, "heating", 69),
    ("03:25:48", False, "heating", 70),
    ("03:26:51", False, "heating", 71),
]


def replay(tracker, rows, *, use_sensor: bool):
    """Feed rows plus 30-second ticks between them, like the control timer."""
    trace = []
    for (clock, sensor_on, action, unit), nxt in zip(rows, rows[1:] + [None]):
        now = at(clock)
        end = at(nxt[0]) if nxt else now + timedelta(seconds=1)
        while now < end:
            active = tracker.update(
                now,
                heating=True,
                sensor_on=sensor_on if use_sensor else None,
                hvac_action=action,
                unit_temp=unit,
            )
            trace.append((now, active, tracker.phase))
            now += timedelta(seconds=30)
    return trace


def window(trace):
    active = [now for now, is_active, _ in trace if is_active]
    return (active[0], active[-1]) if active else None


class DefrostTrackerTests(unittest.TestCase):
    def test_sensor_window_covers_defrost_and_coil_recovery(self):
        tracker = DefrostTracker()
        trace = replay(tracker, REAL_DEFROST, use_sensor=True)
        start, end = window(trace)
        self.assertEqual(start, at("03:04:33"))
        # The binary sensor clears at 03:15:59, but heat does not resume until
        # 03:17 and the unit reading recovers (>= 71 - 2) at 03:24:38.
        self.assertGreater(end, at("03:24:00"))
        self.assertLess(end, at("03:24:38"))
        self.assertEqual(tracker.count, 1)
        self.assertIsNone(tracker.phase)
        self.assertTrue(tracker.fan_boost(at("03:30:00")))
        self.assertFalse(tracker.fan_boost(at("03:35:00")))

    def test_hvac_action_fallback_debounces_then_holds_through_idle(self):
        tracker = DefrostTracker()
        trace = replay(tracker, REAL_DEFROST, use_sensor=False)
        start, end = window(trace)
        # Continuous drying from 03:07:21 is confirmed after the debounce.
        self.assertGreaterEqual(start, at("03:08:21"))
        self.assertLess(start, at("03:09:00"))
        self.assertGreater(end, at("03:24:00"))
        self.assertLess(end, at("03:24:38"))
        self.assertEqual(tracker.count, 1)
        self.assertEqual(tracker.source, "hvac_action")

    def test_drying_flash_at_normal_start_is_not_defrost(self):
        tracker = DefrostTracker()
        rows = [
            ("14:14:07", None, "off", 75),
            ("14:14:09", None, "drying", 75),
            ("14:14:10", None, "idle", 70),
            ("14:16:00", None, "heating", 70),
            ("14:20:00", None, "heating", 70),
        ]
        trace = replay(tracker, rows, use_sensor=False)
        self.assertIsNone(window(trace))
        self.assertEqual(tracker.count, 0)

    def test_recovery_is_capped_when_unit_reading_never_returns(self):
        tracker = DefrostTracker()
        rows = [
            ("03:00:00", False, "heating", 72),
            ("03:01:00", True, "drying", 60),
            ("03:10:00", False, "heating", 55),
            ("03:40:00", False, "heating", 55),
        ]
        trace = replay(tracker, rows, use_sensor=True)
        _, end = window(trace)
        self.assertLessEqual(end - at("03:10:00"), timedelta(minutes=15))
        self.assertIsNone(tracker.phase)

    def test_stuck_sensor_is_capped_and_ignored_until_it_clears(self):
        tracker = DefrostTracker()
        rows = [
            ("03:00:00", False, "heating", 72),
            ("03:01:00", True, "heating", 72),
            ("04:30:00", True, "heating", 72),
        ]
        trace = replay(tracker, rows, use_sensor=True)
        _, end = window(trace)
        # 20-minute defrost cap, then at most the recovery minimum.
        self.assertLess(end - at("03:01:00"), timedelta(minutes=23))
        self.assertEqual(tracker.count, 1)
        self.assertFalse(tracker.active)

    def test_fallback_stuck_idle_is_capped(self):
        tracker = DefrostTracker()
        rows = [
            ("03:00:00", None, "heating", 72),
            ("03:01:00", None, "drying", 65),
            ("03:03:00", None, "idle", 65),
            ("04:30:00", None, "idle", 65),
        ]
        trace = replay(tracker, rows, use_sensor=False)
        _, end = window(trace)
        self.assertLess(end - at("03:02:00"), timedelta(minutes=36))
        self.assertFalse(tracker.active)

    def test_leaving_heat_mode_clears_the_window(self):
        tracker = DefrostTracker()
        now = at("03:00:00")
        tracker.update(
            now, heating=True, sensor_on=True, hvac_action="drying", unit_temp=60
        )
        self.assertTrue(tracker.active)
        self.assertFalse(
            tracker.update(
                now, heating=False, sensor_on=True, hvac_action="off", unit_temp=60
            )
        )
        self.assertFalse(tracker.fan_boost(now))


class RecoveryHoldTests(unittest.TestCase):
    def test_defrost_pause_neither_boosts_nor_resets(self):
        recovery = _CONTROL.RecoveryCompensator()
        start = DAY
        params = dict(
            mode="heat",
            target=70.0,
            current=68.5,
            max_offset=3.0,
            delay_minutes=25.0,
            confirmed=True,
        )
        for minute in range(0, 20):
            recovery.update(start + timedelta(minutes=minute), **params)
        for minute in range(20, 40):  # a 20-minute defrost and recovery
            recovery.hold(start + timedelta(minutes=minute), "holding through defrost")
        self.assertEqual(recovery.reason, "holding through defrost")
        # Only 20 observed minutes so far: no boost yet, and no reset either.
        self.assertEqual(recovery.update(start + timedelta(minutes=40), **params), 0)
        self.assertEqual(recovery.update(start + timedelta(minutes=45), **params), 0.5)


class ControllerDefrostTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.now = datetime.now(timezone.utc)
        self.clock = 1000.0
        self.patches = [
            patch.dict(NS, monotonic=lambda: self.clock),
            patch.dict(
                NS,
                dt_util=SimpleNamespace(
                    utcnow=lambda: self.now,
                    parse_datetime=lambda s: datetime.fromisoformat(s) if s else None,
                ),
            ),
        ]
        for item in self.patches:
            item.start()
            self.addCleanup(item.stop)
        self.device = Controller(
            SimpleNamespace(entry_id="room_b", options={}),
            {
                "name": "Room B",
                "source_temp_sensor": "sensor.room",
                "downstream_climate": "climate.split",
                "defrost_sensor": "binary_sensor.defrost",
                "heat_target": 70,
                "cool_target": 75,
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
            "sensor.room": state("69.2"),
            "binary_sensor.defrost": state("off"),
        }
        self.device.hass = SimpleNamespace(
            states=SimpleNamespace(get=self.states.get),
            services=SimpleNamespace(async_call=AsyncMock()),
            async_create_task=Mock(side_effect=lambda coro: coro.close()),
        )
        self.device.async_write_ha_state = Mock()
        self.call = self.device.hass.services.async_call

    def split(self, **attrs):
        current = self.states["climate.split"]
        merged = {**current.attributes, **attrs}
        mode = merged.pop("mode", current.state)
        self.states["climate.split"] = state(mode, **merged)

    def room(self, value):
        self.states["sensor.room"] = state(str(value))

    def sent(self, service):
        return [c.args[2] for c in self.call.call_args_list if c.args[1] == service]

    async def tick(self, minutes=0.5):
        self.now += timedelta(minutes=minutes)
        self.clock += minutes * 60
        await self.device._async_control()

    async def test_defrost_holds_commands_then_boosts_fan_after_recovery(self):
        await self.tick()
        self.assertEqual(self.device._active_mode, HVACMode.HEAT)
        self.split(mode="heat", hvac_action="heating", current_temperature=72)
        for _ in range(6):
            await self.tick()
        self.assertEqual(self.device._last_fan_tier, "low")
        self.assertEqual(self.device._last_pushed_setpoint, 72)
        self.call.reset_mock()

        # Defrost: indoor fan stops, unit reading plunges, room falls 2°F.
        self.states["binary_sensor.defrost"] = state("on")
        self.split(hvac_action="drying", current_temperature=60)
        bias_before = self.device._ds_bias_ema
        for _ in range(20):
            self.room(68.0)
            await self.tick()
        self.assertTrue(self.device._defrost.active)
        self.assertEqual(self.sent("set_fan_mode"), [])
        self.assertEqual(self.sent("set_temperature"), [])
        self.assertEqual(self.device._ds_bias_ema, bias_before)
        self.assertIn("defrost", self.device._decision_reason)
        self.assertIn("holding", self.device._compute_short_status()[0])
        self.assertEqual(
            self.device.extra_state_attributes["defrost"]["phase"], "defrost"
        )

        # Defrost ends; heat resumes and the unit reading recovers.
        self.states["binary_sensor.defrost"] = state("off")
        self.split(hvac_action="heating", current_temperature=71)
        await self.tick()
        self.assertEqual(self.device._defrost.phase, "recovery")
        for _ in range(6):
            await self.tick()
        self.assertFalse(self.device._defrost.active)
        # Error 2°F is the medium tier; the post-defrost bump makes it high.
        self.assertEqual(self.sent("set_fan_mode")[-1]["fan_mode"], "high")
        self.assertIn("Post-defrost fan boost", self.device._decision_reason)

        # Ten minutes later the bump expires and the tier follows error again.
        for _ in range(22):
            await self.tick()
        self.assertEqual(self.device._last_fan_tier, "medium")

    async def test_stop_is_deferred_until_defrost_window_ends(self):
        await self.tick()
        self.split(mode="heat", hvac_action="heating", current_temperature=72)
        for _ in range(6):
            await self.tick()
        self.states["binary_sensor.defrost"] = state("on")
        self.split(hvac_action="drying", current_temperature=60)
        for _ in range(4):
            self.room(70.4)
            await self.tick()
        self.assertEqual(self.device._active_mode, HVACMode.HEAT)
        self.assertIn("holding until it ends", self.device._decision_reason)

    async def start_heating(self):
        await self.tick()
        self.split(mode="heat", hvac_action="heating", current_temperature=72)
        for _ in range(6):
            await self.tick()

    async def test_recovery_phase_lets_fan_follow_error(self):
        await self.start_heating()
        self.states["binary_sensor.defrost"] = state("on")
        self.split(hvac_action="drying", current_temperature=60)
        for _ in range(4):
            self.room(68.0)
            await self.tick()
        self.assertEqual(self.device._last_fan_tier, "low")
        self.states["binary_sensor.defrost"] = state("off")
        self.split(hvac_action="heating", current_temperature=62)
        self.room(68.0)
        await self.tick()
        self.assertEqual(self.device._defrost.phase, "recovery")
        self.assertEqual(self.device._last_fan_tier, "medium")
        self.assertIn("pausing recovery and learning", self.device._decision_reason)

    async def test_clear_overshoot_still_stops_during_defrost(self):
        await self.start_heating()
        self.states["binary_sensor.defrost"] = state("on")
        self.split(hvac_action="drying", current_temperature=60)
        for _ in range(4):
            self.room(70.6)
            await self.tick()
        self.assertIsNone(self.device._active_mode)

    async def test_target_change_breaks_the_defrost_hold(self):
        await self.start_heating()
        self.states["binary_sensor.defrost"] = state("on")
        self.split(hvac_action="drying", current_temperature=60)
        await self.tick()
        self.call.reset_mock()
        self.device._heat_target = 72
        self.room(69.2)
        await self.tick()
        self.assertTrue(self.device._defrost.active)
        self.assertNotEqual(self.device._last_pushed_setpoint, 72)
        self.assertTrue(self.sent("set_temperature"))

    async def test_indoor_guard_ignores_unit_reading_during_defrost(self):
        self.device._defrost.phase = "defrost"
        self.device._emergency_indoor_mode = None
        cold = state("heat", current_temperature=50)
        self.now += timedelta(seconds=5)
        self.assertIsNone(self.device._indoor_emergency_guard(cold))
        self.device._defrost.phase = None
        self.assertEqual(self.device._indoor_emergency_guard(cold), HVACMode.HEAT)


if __name__ == "__main__":
    unittest.main()
