"""Comfort schedule (setbacks, early start, holds) and quiet fan hours."""

from datetime import datetime, timedelta, timezone
import unittest
from unittest.mock import AsyncMock, patch

from test_control import _CONTROL
import test_delivery as delivery
from test_delivery import HVACMode, NS, state

START = datetime(2030, 1, 14, 6, 0, tzinfo=timezone.utc)
EVENT = START + timedelta(minutes=60)


def resolve(schedule, minute=0, **kwargs):
    params = dict(
        schedule_state="off",
        next_event=EVENT,
        block_heat=None,
        block_cool=None,
        base_heat=67.0,
        base_cool=74.0,
        room=66.0,
        rates={},
        allow_heat=True,
        allow_cool=True,
    )
    params.update(kwargs)
    return schedule.resolve(START + timedelta(minutes=minute), **params)


class ComfortScheduleTests(unittest.TestCase):
    def setUp(self):
        self.schedule = _CONTROL.ComfortSchedule()

    def test_on_uses_normal_targets(self):
        result = resolve(self.schedule, schedule_state="on")
        self.assertEqual((result.heat, result.cool, result.period), (67, 74, "comfort"))

    def test_block_data_overrides_normal_targets(self):
        result = resolve(self.schedule, schedule_state="on", block_heat=69.0)
        self.assertEqual((result.heat, result.cool), (69, 74))
        self.assertIn("schedule block", result.reason)

    def test_off_applies_setbacks(self):
        result = resolve(self.schedule, room=66.5, next_event=None)
        self.assertEqual((result.heat, result.cool, result.period), (63, 78, "setback"))

    def test_unavailable_uses_normal_targets(self):
        result = resolve(self.schedule, schedule_state="unavailable")
        self.assertEqual((result.heat, result.cool, result.period), (67, 74, "unavailable"))

    def test_targets_never_cross(self):
        result = resolve(self.schedule, schedule_state="on", block_heat=75.0)
        self.assertEqual((result.heat, result.cool), (75, 76))

    def test_early_start_from_learned_rate(self):
        # 4°F short at 0.05°F/min: 80 min x 1.25 + 10 = 110 min before the event.
        rates = {"heat": (0.05, 1.0)}
        early = START + timedelta(minutes=-50)  # 110 min before EVENT
        result = self.schedule.resolve(
            early - timedelta(minutes=1), schedule_state="off", next_event=EVENT,
            block_heat=None, block_cool=None, base_heat=67.0, base_cool=74.0,
            room=63.0, rates=rates, allow_heat=True, allow_cool=True,
        )
        self.assertEqual(result.period, "setback")
        self.assertEqual(self.schedule.planned_start, early)
        result = self.schedule.resolve(
            early, schedule_state="off", next_event=EVENT,
            block_heat=None, block_cool=None, base_heat=67.0, base_cool=74.0,
            room=63.0, rates=rates, allow_heat=True, allow_cool=True,
        )
        self.assertEqual((result.heat, result.period), (67, "early_start"))

    def test_early_start_latches_as_the_room_warms(self):
        rates = {"heat": (0.05, 1.0)}
        self.assertEqual(resolve(self.schedule, 0, room=63.0, rates=rates).period, "early_start")
        # Almost there: the lead would now be tiny, but the start holds.
        result = resolve(self.schedule, 30, room=66.9, rates=rates)
        self.assertEqual((result.heat, result.period), (67, "early_start"))
        # The comfort period begins.
        self.assertEqual(resolve(self.schedule, 60, schedule_state="on",
                                 next_event=EVENT + timedelta(hours=8)).period, "comfort")
        self.assertIsNone(self.schedule.early_start_for)

    def test_low_confidence_uses_fallback_rate_and_cap(self):
        # 4°F at the 2°F/h fallback: 150 min + 10, capped at 120.
        result = resolve(self.schedule, -61, room=63.0, rates={"heat": (0.2, 0.1)})
        self.assertEqual(result.period, "setback")
        self.assertEqual(self.schedule.planned_start, EVENT - timedelta(minutes=120))
        self.assertEqual(resolve(self.schedule, -60, room=63.0).period, "early_start")

    def test_no_early_start_when_disabled_or_not_needed(self):
        disabled = _CONTROL.ComfortSchedule(
            _CONTROL.ScheduleSettings(early_start_max=timedelta(0))
        )
        self.assertEqual(resolve(disabled, 59, room=60.0).period, "setback")
        # Room already at the comfort target: nothing to start early for.
        self.assertEqual(resolve(self.schedule, 59, room=68.0).period, "setback")

    def test_early_start_for_cooling(self):
        result = resolve(self.schedule, 0, room=77.0, rates={"cool": (0.06, 1.0)})
        self.assertEqual((result.cool, result.period), (74, "early_start"))

    def test_heat_not_allowed_means_no_heat_early_start(self):
        result = resolve(self.schedule, 59, room=60.0, allow_heat=False)
        self.assertEqual(result.period, "setback")

    def test_hold_lasts_until_the_schedule_changes(self):
        self.schedule.set_hold(65.0, 77.0, schedule_state="off", next_event=EVENT)
        self.assertEqual(resolve(self.schedule, 10, room=66.0).heat, 65)
        result = resolve(self.schedule, 60, schedule_state="on",
                         next_event=EVENT + timedelta(hours=8))
        self.assertEqual((result.heat, result.period), (67, "comfort"))
        self.assertIsNone(self.schedule.hold)

    def test_hold_ends_at_next_event_even_if_state_looks_unchanged(self):
        self.schedule.set_hold(65.0, 77.0, schedule_state="off", next_event=EVENT)
        result = resolve(self.schedule, 61, room=66.5,
                         next_event=EVENT + timedelta(days=1))
        self.assertEqual(result.period, "setback")

    def test_hold_and_early_start_survive_a_restart(self):
        self.schedule.set_hold(65.0, 77.0, schedule_state="off", next_event=EVENT)
        restored = _CONTROL.ComfortSchedule()
        restored.restore(self.schedule.as_dict())
        self.assertEqual(resolve(restored, 10).period, "hold")
        resolve(self.schedule, 0, room=60.0)
        self.schedule.clear_hold()
        resolve(self.schedule, 0, room=60.0)
        restored = _CONTROL.ComfortSchedule()
        restored.restore(self.schedule.as_dict())
        self.assertEqual(restored.early_start_for, EVENT)
        self.assertEqual(resolve(restored, 40, room=66.9).period, "early_start")

    def test_parse_event_time(self):
        parse = _CONTROL.parse_event_time
        self.assertEqual(parse(EVENT), EVENT)
        self.assertEqual(parse(EVENT.isoformat()), EVENT)
        self.assertIsNone(parse("garbage"))
        self.assertIsNone(parse(None))
        self.assertIsNone(parse(datetime(2030, 1, 1)))  # naive


class QuietFanTests(unittest.TestCase):
    def setUp(self):
        self.quiet = _CONTROL.QuietFan()

    def tick(self, minute, **kwargs):
        params = dict(mode="heat", room=66.0, target=67.0, running=True,
                      hold=False, max_level=2)
        params.update(kwargs)
        return self.quiet.update(START + timedelta(minutes=minute), **params)

    def test_stays_quiet_while_the_room_keeps_up(self):
        for m in range(90):
            self.assertEqual(self.tick(m, room=66.5), 0)

    def test_steps_up_one_level_per_wait_when_falling_behind(self):
        levels = [self.tick(m) for m in range(91)]
        self.assertEqual(levels[29], 0)
        self.assertEqual(levels[30], 1)
        self.assertEqual(levels[59], 1)
        self.assertEqual(levels[60], 2)
        self.assertEqual(levels[90], 2)
        self.assertIn("highest allowed", self.quiet.reason)

    def test_progress_restarts_the_wait(self):
        for m in range(90):
            self.assertEqual(self.tick(m, room=63.0 + 0.02 * m), 0)

    def test_steps_back_down_after_recovery(self):
        for m in range(31):
            self.tick(m)
        self.assertEqual(self.quiet.level, 1)
        levels = [self.tick(m, room=66.6) for m in range(31, 62)]
        self.assertEqual(levels[0], 1)    # minute 31: recovered, waiting
        self.assertEqual(levels[29], 1)   # minute 60
        self.assertEqual(levels[30], 0)   # minute 61: thirty minutes later

    def test_defrost_and_not_running_keep_the_level(self):
        for m in range(31):
            self.tick(m)
        self.assertEqual(self.tick(32, hold=True), 1)
        self.assertEqual(self.tick(33, running=False), 1)

    def test_limit_of_zero_never_steps(self):
        for m in range(90):
            self.assertEqual(self.tick(m, max_level=0), 0)


FAN_MODES = ["auto", "mute", "low", "medium", "high", "turbo"]


class QuietControllerTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        delivery.DeliveryTests.setUp(self)
        self.device._heat_target = 67
        self.device._fan_tiers = [
            {"max_error": 1.0, "fan_mode": "low"},
            {"max_error": 3.0, "fan_mode": "medium"},
            {"max_error": 5.0, "fan_mode": "high"},
            {"max_error": 999.0, "fan_mode": "turbo"},
        ]
        self.device._async_send = AsyncMock()
        self.states["climate.split"] = state(
            "heat", temperature=70, current_temperature=66, hvac_action="heating",
            fan_mode="low", fan_modes=FAN_MODES, min_temp=60, max_temp=90,
        )
        self.device._quiet_schedule = "schedule.quiet"
        self.device._quiet_fan_mode = "mute"
        self.states["schedule.quiet"] = state("on")

    async def drive(self, minute, room=66.0):
        now = START + timedelta(minutes=minute)
        self.device._quiet_active = self.device._quiet_on()
        with patch.object(NS["dt_util"], "utcnow", return_value=now):
            reason = await self.device._async_drive_active(
                room, HVACMode.HEAT, self.states["climate.split"]
            )
        return self.device._async_send.call_args.args[3], reason

    async def test_quiet_hours_use_the_quiet_mode_even_with_a_large_error(self):
        fan, reason = await self.drive(0, room=62.0)
        self.assertEqual(fan, "mute")
        self.assertIn("Quiet fan hours: mute", reason)

    async def test_quiet_hours_off_use_the_tiers(self):
        self.states["schedule.quiet"] = state("off")
        fan, _ = await self.drive(0, room=62.0)
        self.assertEqual(fan, "high")

    async def test_steps_up_through_the_tiers_but_not_into_turbo(self):
        fans = [(await self.drive(m, room=64.0))[0] for m in range(121)]
        self.assertEqual(fans[29], "mute")
        self.assertEqual(fans[30], "low")
        self.assertEqual(fans[60], "medium")
        self.assertEqual(fans[90], "high")
        self.assertEqual(fans[120], "high")

    async def test_max_fan_mode_caps_the_ladder(self):
        self.device._quiet_max_fan_mode = "low"
        fans = [(await self.drive(m, room=64.0))[0] for m in range(91)]
        self.assertEqual(fans[90], "low")

    async def test_missing_quiet_mode_starts_at_the_lowest_tier(self):
        self.device._quiet_fan_mode = "silent"
        fan, _ = await self.drive(0, room=62.0)
        self.assertEqual(fan, "low")

    async def test_temporary_fan_limit_never_raises_the_quiet_mode(self):
        available = FAN_MODES
        with patch.object(type(self.device), "_fan_limit_active", return_value=True), \
                patch.object(type(self.device), "_fan_limit_mode_value", return_value="low"):
            self.assertEqual(self.device._cap_fan_mode("mute", available), "mute")
            self.assertEqual(self.device._cap_fan_mode("high", available), "low")

    async def test_easing_off_uses_the_quiet_mode(self):
        for m in range(31):
            await self.drive(m, room=64.0)
        self.assertEqual(self.device._quiet.level, 1)
        self.device._ease_off.active = True
        fan, _ = await self.drive(31, room=67.0)
        self.assertEqual(fan, "mute")

    async def test_defrost_keeps_the_last_fan(self):
        for m in range(31):
            await self.drive(m, room=64.0)
        last = self.device._last_fan_tier
        self.assertEqual(last, "low")
        self.device._defrost.phase = "defrost"
        self.device._defrost.update = lambda *a, **k: None
        for m in range(31, 70):
            fan, _ = await self.drive(m, room=63.0)
            self.assertEqual(fan, "low")
        self.assertEqual(self.device._quiet.level, 1)

    async def test_bias_correction_still_applies_in_quiet_hours(self):
        # A unit reading 12° high with its correction engaged: the setpoint
        # carries the correction while the fan stays quiet until its own wait.
        self.device._bias_comp.restore({
            "version": 1,
            "heat": {"estimate": 12.0, "engaged": True, "applied": 12.0},
            "cool": {"estimate": None, "engaged": False, "applied": 0.0},
        })
        self.states["climate.split"].attributes.update(temperature=82, current_temperature=78)
        fans = []
        for m in range(31):
            fan, reason = await self.drive(m, room=65.5)
            fans.append(fan)
            setpoint = self.device._async_send.call_args.args[2]
            self.assertGreaterEqual(setpoint, 67 + 12)
        self.assertEqual(fans[29], "mute")
        self.assertEqual(fans[30], "low")
        self.assertIn("unit-sensor correction", reason)

    async def test_attributes_report_quiet_state(self):
        await self.drive(0, room=62.0)
        quiet = self.device.extra_state_attributes["quiet_fan"]
        self.assertTrue(quiet["active"])
        self.assertEqual(quiet["ladder"], ["mute", "low", "medium", "high"])


class NoScheduleTests(unittest.IsolatedAsyncioTestCase):
    """With no schedule picked, commands and targets are exactly as before."""

    def setUp(self):
        delivery.DeliveryTests.setUp(self)

    async def test_attributes_and_targets_are_unchanged(self):
        attrs = self.device.extra_state_attributes
        self.assertIsNone(attrs["comfort_schedule_state"])
        self.assertIsNone(attrs["quiet_fan"])
        self.assertEqual(self.device.target_temperature_high, 72)
        self.assertNotIn("Schedule:", attrs["decision_reason"])

    async def restart(self, saved_attrs, cfg_heat=67, cfg_cool=72):
        device = delivery.Controller(
            delivery.SimpleNamespace(entry_id="room_a", options={}),
            {
                "name": "Room A",
                "source_temp_sensor": "sensor.room",
                "downstream_climate": "climate.split",
                "heat_target": cfg_heat,
                "cool_target": cfg_cool,
            },
        )
        device.hass = self.device.hass
        device.async_write_ha_state = delivery.Mock()
        device.async_get_last_state = AsyncMock(return_value=state("heat_cool", **saved_attrs))
        device.async_on_remove = delivery.Mock()
        with patch.dict(NS, {
            "async_track_state_change_event": delivery.Mock(),
            "async_track_time_interval": delivery.Mock(),
            "async_dispatcher_connect": delivery.Mock(),
            "fan_limit_signal": delivery.Mock(),
        }):
            await device.async_added_to_hass()
        return device

    async def test_restart_keeps_thermostat_targets(self):
        self.device._configured_targets = [67.0, 72.0]
        self.device._heat_target, self.device._cool_target = 66, 75
        device = await self.restart(self.device.extra_state_attributes)
        self.assertEqual((device._heat_target, device._cool_target), (66, 75))

    async def test_options_edit_wins_over_restored_targets(self):
        self.device._configured_targets = [67.0, 72.0]
        self.device._heat_target, self.device._cool_target = 66, 75
        device = await self.restart(
            self.device.extra_state_attributes, cfg_heat=68, cfg_cool=74
        )
        self.assertEqual((device._heat_target, device._cool_target), (68, 74))

    async def test_older_state_without_configured_targets_restores_as_before(self):
        attrs = dict(self.device.extra_state_attributes)
        attrs.pop("configured_targets")
        attrs.update(heat_target=66, cool_target=75)
        device = await self.restart(attrs, cfg_heat=68, cfg_cool=74)
        self.assertEqual((device._heat_target, device._cool_target), (66, 75))

    async def test_fan_ranking_is_the_tier_order(self):
        available = ["low", "medium", "high"]
        self.assertEqual(self.device._fan_ranking(available), ["low", "medium", "high"])

    async def test_quiet_mode_alone_changes_nothing(self):
        # A quiet mode without a quiet schedule is ignored.
        self.device._quiet_fan_mode = "mute"
        available = ["mute", "low", "medium", "high"]
        self.assertEqual(self.device._fan_ranking(available), ["low", "medium", "high"])


class ComfortControllerTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        delivery.DeliveryTests.setUp(self)
        self.device._heat_target = 67
        self.device._comfort_schedule = "schedule.comfort"
        # The room sensor's timestamps are real time, so the clock is too.
        self.now = datetime.now(timezone.utc)
        self.later = self.now + timedelta(hours=8)
        self.states["schedule.comfort"] = state("off", next_event=self.later)

    async def control(self):
        with patch.object(NS["dt_util"], "utcnow", return_value=self.now):
            await self.device._async_control()

    async def test_setback_keeps_a_warm_room_idle(self):
        # Room 76 with a normal cool target of 72: comfort hours would cool,
        # but the 4°F setback makes the threshold 76.5.
        await self.control()
        self.assertIsNone(self.device._active_mode)
        self.assertEqual(self.device.target_temperature_high, 76)
        self.assertEqual(self.device._cool_target, 72)
        self.assertIn("setback", self.device.extra_state_attributes["decision_reason"])

    async def test_comfort_hours_cool(self):
        self.states["schedule.comfort"] = state("on", next_event=self.later)
        await self.control()
        self.assertEqual(self.device._active_mode, HVACMode.COOL)

    async def test_early_start_cools_before_comfort_hours(self):
        # 4°F above 72 at the 2°F/h fallback: lead capped at 120 minutes.
        self.states["schedule.comfort"] = state("off", next_event=self.now + timedelta(minutes=90))
        await self.control()
        self.assertEqual(self.device._active_mode, HVACMode.COOL)
        state_attr = self.device.extra_state_attributes["comfort_schedule_state"]
        self.assertEqual(state_attr["period"], "early_start")

    async def test_early_start_times_each_fan_tier_separately(self):
        # Tiers: low to 1°, medium to 3°, high to 5°. A 4° gap runs 1° on
        # high, 2° on medium and 1° on low: 10 + 40 + 25 = 75 minutes.
        self.device._thermal_learner.restore({
            "version": 1,
            "rates": {
                "heat:high": {"rate": 0.1, "samples": 20},
                "heat:medium": {"rate": 0.05, "samples": 20},
                "heat:low": {"rate": 0.04, "samples": 20},
            },
            "post_stop": {},
        })
        rate, confidence = self.device._approach_rate("heat", 4.0, None)
        self.assertAlmostEqual(rate, 4.0 / 75.0)
        self.assertEqual(confidence, 1.0)

    async def test_thin_outdoor_bucket_does_not_hide_a_learned_rate(self):
        self.device._thermal_learner.restore({
            "version": 1,
            "rates": {
                "heat:low": {"rate": 0.04, "samples": 50},
                "heat:low:outdoor_30": {"rate": 0.2, "samples": 2},
            },
            "post_stop": {},
        })
        learner = self.device._thermal_learner
        self.assertEqual(learner.learned_rate("heat", "low", 35.0), (0.04, 1.0))
        self.assertEqual(learner.learned_rate("heat", "low", None), (0.04, 1.0))
        self.assertEqual(learner.learned_rate("cool", "low", 35.0), (None, 0.0))

    async def test_early_start_without_learning_uses_the_fallback(self):
        rate, _ = self.device._approach_rate("heat", 4.0, None)
        self.assertAlmostEqual(rate, 2.0 / 60.0)
        self.assertEqual(self.device._approach_rate("heat", 0.0, None), (None, 0.0))

    async def test_manual_change_in_setback_is_a_hold(self):
        await self.control()
        await self.device.async_set_temperature(target_temp_low=65, target_temp_high=77)
        self.assertEqual((self.device._heat_target, self.device._cool_target), (67, 72))
        self.assertEqual(self.device.target_temperature_high, 77)
        await self.control()
        self.assertEqual(self.device.target_temperature_high, 77)
        self.assertEqual(self.device._schedule.period, "hold")
        # Comfort hours begin: the hold ends and the normal targets apply.
        self.states["schedule.comfort"] = state("on", next_event=self.later)
        await self.control()
        self.assertEqual(self.device.target_temperature_high, 72)
        self.assertIsNone(self.device._schedule.hold)

    async def test_manual_change_in_comfort_hours_edits_the_normal_targets(self):
        self.states["schedule.comfort"] = state("on", next_event=self.later)
        await self.control()
        await self.device.async_set_temperature(target_temp_low=66, target_temp_high=75)
        self.assertEqual((self.device._heat_target, self.device._cool_target), (66, 75))
        self.assertIsNone(self.device._schedule.hold)

    async def test_unavailable_schedule_uses_normal_targets(self):
        self.states["schedule.comfort"] = state("unavailable")
        await self.control()
        self.assertEqual(self.device._active_mode, HVACMode.COOL)
        self.assertEqual(self.device.target_temperature_high, 72)

    async def test_hold_survives_restore(self):
        await self.control()
        await self.device.async_set_temperature(target_temp_low=65, target_temp_high=77)
        attrs = self.device.extra_state_attributes
        restored = delivery.Controller(
            delivery.SimpleNamespace(entry_id="room_a", options={}),
            {
                "name": "Room A",
                "source_temp_sensor": "sensor.room",
                "downstream_climate": "climate.split",
                "heat_target": 67,
                "cool_target": 72,
                "comfort_schedule": "schedule.comfort",
            },
        )
        restored._schedule.restore(attrs["comfort_schedule_state"])
        self.assertIsNotNone(restored._schedule.hold)
        self.assertEqual(restored._schedule.hold["cool"], 77)


if __name__ == "__main__":
    unittest.main()
