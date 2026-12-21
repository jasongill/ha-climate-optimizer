"""Fan step-up when the room stalls short of target with the setpoint spent."""

from datetime import datetime, timedelta, timezone
import unittest
from unittest.mock import AsyncMock, patch

from test_control import _CONTROL
import test_delivery as delivery
from test_delivery import HVACMode, NS, state

START = datetime(2030, 1, 16, 3, 0, tzinfo=timezone.utc)


class FanStallBoostTests(unittest.TestCase):
    def setUp(self):
        self.boost = _CONTROL.FanStallBoost()

    def tick(self, minute, **kwargs):
        params = dict(
            mode="heat",
            room=66.0,
            target=67.0,
            push_exhausted=True,
            running=True,
            hold=False,
            max_level=2,
        )
        params.update(kwargs)
        return self.boost.update(START + timedelta(minutes=minute), **params)

    def test_first_step_after_thirty_stalled_minutes_then_every_ten(self):
        levels = [self.tick(m) for m in range(61)]
        self.assertEqual(levels[29], 0)  # a slow start is not a stall yet
        self.assertEqual(levels[30], 1)
        self.assertEqual(levels[39], 1)
        self.assertEqual(levels[40], 2)
        self.assertEqual(levels[60], 2)  # max_level reached
        self.assertIn("highest non-turbo", self.boost.reason)

    def test_no_step_while_the_setpoint_can_still_rise(self):
        for m in range(60):
            self.assertEqual(self.tick(m, push_exhausted=False), 0)

    def test_no_step_when_only_slightly_short(self):
        for m in range(60):
            self.assertEqual(self.tick(m, room=66.6), 0)

    def test_progress_restarts_the_watch(self):
        # 0.04°F a minute: 0.4°F per ten minutes counts as progress.
        for m in range(60):
            self.assertEqual(self.tick(m, room=64.0 + 0.04 * m), 0)

    def test_level_is_kept_until_target_then_dropped(self):
        for m in range(31):
            self.tick(m)
        self.assertEqual(self.tick(32, push_exhausted=False, room=66.4), 1)
        self.assertEqual(self.tick(33, room=67.0), 0)
        self.assertEqual(self.boost.reason, "room at target")

    def test_a_tick_without_the_unit_running_applies_nothing_but_keeps_the_level(self):
        for m in range(31):
            self.tick(m)
        self.assertEqual(self.tick(31, running=False), 0)
        self.assertEqual(self.tick(32), 1)

    def test_gap_in_updates_drops_the_level(self):
        for m in range(31):
            self.tick(m)
        self.assertEqual(self.tick(37), 0)  # 7 minutes without an update

    def test_defrost_holds_the_level_and_restarts_the_watch(self):
        for m in range(31):
            self.tick(m)
        for m in range(31, 36):
            self.assertEqual(self.tick(m, hold=True, room=64.0), 1)
        # After the defrost the watch starts over: no step before 46.
        after = [self.tick(m) for m in range(36, 47)]
        self.assertEqual(after[45 - 36], 1)
        self.assertEqual(after[46 - 36], 2)

    def test_cool_mirrors_heat(self):
        levels = [self.tick(m, mode="cool", room=76.0, target=75.0) for m in range(31)]
        self.assertEqual(levels[30], 1)
        self.assertEqual(self.tick(31, mode="cool", room=75.0, target=75.0), 0)

    def test_tier_boundary_flicker_keeps_the_fan_where_it_is(self):
        # A room sensor that reports in 0.18°F steps moves the error
        # across the 1°F tier boundary, so the natural tier flips between low
        # (2 levels below high) and medium (1 below). The fan should stay on high.
        for m in range(41):
            self.tick(m, room=66.02)
        for m in range(41, 80):
            flick = m % 3 == 0
            level = self.tick(m, room=65.84 if flick else 66.02,
                              max_level=1 if flick else 2)
            self.assertEqual(level, 1 if flick else 2)

    def test_brief_gate_drop_delays_but_does_not_restart_the_wait(self):
        # The correction lags its rising estimate for a few minutes at a
        # time. The room's stall clock keeps running.
        for m in range(25):
            self.assertEqual(self.tick(m), 0)
        for m in range(25, 33):
            self.assertEqual(self.tick(m, push_exhausted=False), 0)
        self.assertIn("can still rise", self.boost.reason)
        self.assertEqual(self.tick(33), 1)  # spent again, 33 stalled minutes

    def test_zero_max_level_never_steps(self):
        for m in range(40):
            self.assertEqual(self.tick(m, max_level=0), 0)


FAN_MODES = ["auto", "low", "medium", "high", "mute", "turbo"]


class FanStallControllerTests(unittest.IsolatedAsyncioTestCase):
    """A room 0.8-1.3°F short of 67 overnight, correction fully applied."""

    def setUp(self):
        delivery.DeliveryTests.setUp(self)
        self.device._heat_target = 67
        self.device._recovery_max_offset = 0.0
        self.device._async_send = AsyncMock()
        self.states["climate.split"] = state(
            "heat",
            temperature=82,
            current_temperature=81,
            hvac_action="heating",
            fan_mode="low",
            fan_modes=FAN_MODES,
            min_temp=60,
            max_temp=90,
        )

    def engage_bias(self, estimate=13.89):
        # Fully applied: nothing more for the correction to add.
        self.device._bias_comp.restore({
            "version": 1,
            "heat": {"estimate": estimate, "engaged": True, "applied": 13.9},
            "cool": {"estimate": None, "engaged": False, "applied": 0.0},
        })

    async def drive(self, minute, room=66.2):
        now = START + timedelta(minutes=minute)
        with patch.object(NS["dt_util"], "utcnow", return_value=now):
            reason = await self.device._async_drive_active(
                room, HVACMode.HEAT, self.states["climate.split"]
            )
        return self.device._async_send.call_args.args[3], reason

    async def test_capped_correction_steps_the_fan_up_but_not_into_turbo(self):
        self.engage_bias()
        fans = [(await self.drive(m))[0] for m in range(61)]
        self.assertEqual(fans[29], "low")
        self.assertEqual(fans[30], "medium")
        self.assertEqual(fans[40], "high")
        self.assertEqual(fans[60], "high")
        _, reason = await self.drive(61)
        self.assertIn("Stall fan step +2", reason)
        self.assertEqual(
            self.device.extra_state_attributes["fan_stall_boost"]["level"], 2
        )

    async def test_back_to_the_normal_tier_once_the_room_reaches_target(self):
        self.engage_bias()
        for m in range(41):
            await self.drive(m)
        fan, _ = await self.drive(41, room=67.0)
        self.assertEqual(fan, "low")

    async def test_correction_with_room_to_rise_leaves_the_fan_alone(self):
        # Estimate 13.9 but only 5 applied: the setpoint can still go up.
        self.device._bias_comp.restore({
            "version": 1,
            "heat": {"estimate": 13.89, "engaged": True, "applied": 5.0},
            "cool": {"estimate": None, "engaged": False, "applied": 0.0},
        })
        for m in range(40):
            fan, _ = await self.drive(m)
            self.assertEqual(fan, "low")

    async def test_unit_without_the_correction_keeps_its_tiers(self):
        # A unit without the correction engaged, room a little short.
        self.states["climate.split"].attributes.update(
            temperature=72, current_temperature=70
        )
        for m in range(60):
            fan, _ = await self.drive(m)
            self.assertEqual(fan, "low")

    async def test_recovery_must_be_near_its_maximum(self):
        self.engage_bias()
        self.device._recovery_max_offset = 2.0
        recovery = {"value": 1.0}

        def fake_update(now, **kwargs):
            self.device._recovery.applied = recovery["value"]
            return recovery["value"]

        with patch.object(self.device._recovery, "update", side_effect=fake_update):
            for m in range(40):
                fan, reason = await self.drive(m)
                self.assertEqual(fan, "low")
            self.assertIn("setpoint can still rise", reason)
            recovery["value"] = 1.6  # within 0.5 of the maximum counts as spent
            fan, _ = await self.drive(40)
        self.assertEqual(fan, "medium")

    async def test_setpoint_at_the_unit_limit_also_counts(self):
        self.states["climate.split"].attributes["max_temp"] = 70
        for m in range(31):
            fan, _ = await self.drive(m, room=65.5)
        self.assertEqual(fan, "high")  # error 1.5 picks medium; +1 is high


if __name__ == "__main__":
    unittest.main()
