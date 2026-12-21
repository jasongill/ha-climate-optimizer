"""Per-device stall-tuning options for the unit-sensor correction and fan step-up."""

from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
import unittest

from test_control import _CONTROL
from test_delivery import NS

START = datetime(2030, 1, 15, 15, 0, tzinfo=timezone.utc)
Settings = _CONTROL.StallSettings
build = NS["_build_stall_settings"]


class SettingsParsingTests(unittest.TestCase):
    def test_no_options_means_built_in_behaviour(self):
        self.assertEqual(build({}), Settings())
        s = Settings()
        self.assertEqual(s.bias_cap, _CONTROL.BIAS_COMP_MAX)
        self.assertEqual(s.fast_shortfall, _CONTROL.BIAS_ENGAGE_SHORTFALL)
        self.assertEqual(s.fast_after, _CONTROL.BIAS_ENGAGE_AFTER)
        self.assertEqual(s.slow_shortfall, _CONTROL.BIAS_ENGAGE_SLOW_SHORTFALL)
        self.assertEqual(s.slow_after, _CONTROL.BIAS_ENGAGE_SLOW_AFTER)
        self.assertEqual(s.min_gain, _CONTROL.BIAS_ENGAGE_MAX_PROGRESS)
        self.assertEqual(s.fan_step_shortfall, _CONTROL.FAN_STALL_SHORTFALL)
        self.assertEqual(s.fan_step_first_after, _CONTROL.FAN_STALL_FIRST_AFTER)
        self.assertEqual(s.fan_step_after, _CONTROL.FAN_STALL_AFTER)

    def test_option_defaults_match_the_built_in_values(self):
        defaults = {key: default for key, default, *_ in NS["STALL_TUNING_FIELDS"]}
        self.assertEqual(build(defaults), Settings())

    def test_values_are_read_and_clamped(self):
        s = build({
            "bias_cap": 25,            # above the 19.5 maximum
            "bias_fast_shortfall": "1.5",
            "bias_fast_minutes": 2,    # below the 5-minute minimum
            "bias_slow_shortfall": "bad",
            "bias_slow_minutes": 45,
            "stall_min_gain": 0.2,
            "fan_step_enable": False,
            "fan_step_first_minutes": 20,
        })
        self.assertEqual(s.bias_cap, 19.5)
        self.assertEqual(s.fast_shortfall, 1.5)
        self.assertEqual(s.fast_after, timedelta(minutes=5))
        self.assertEqual(s.slow_shortfall, 0.5)
        self.assertEqual(s.slow_after, timedelta(minutes=45))
        self.assertEqual(s.min_gain, 0.2)
        self.assertFalse(s.fan_step_enabled)
        self.assertEqual(s.fan_step_first_after, timedelta(minutes=20))
        self.assertEqual(s.fan_step_after, timedelta(minutes=10))


class CorrectionSettingsTests(unittest.TestCase):
    def tick(self, comp, minute, **kwargs):
        params = dict(mode="heat", room=65.2, target=67.0, unit_temp=73.0,
                      unit_setpoint=70.0, unit_action="heating", eligible=True)
        params.update(kwargs)
        return comp.update(START + timedelta(minutes=minute), **params)

    def test_lower_cap(self):
        comp = _CONTROL.BiasCompensator(Settings(bias_cap=5.0))
        outputs = [self.tick(comp, m) for m in range(11)]
        self.assertEqual(outputs[10], 5.0)

    def test_zero_cap_disables_the_correction(self):
        comp = _CONTROL.BiasCompensator(Settings(bias_cap=0.0))
        for m in range(60):
            self.assertEqual(self.tick(comp, m), 0)
        self.assertFalse(comp.state("heat").engaged)

    def test_faster_fast_rule(self):
        comp = _CONTROL.BiasCompensator(Settings(fast_after=timedelta(minutes=5)))
        outputs = [self.tick(comp, m) for m in range(6)]
        self.assertEqual(outputs[4], 0)
        self.assertNotEqual(outputs[5], 0)

    def test_raised_slow_shortfall_skips_a_small_stall(self):
        # 0.65°F short for an hour with the unit at its setpoint: the default
        # slow rule switches on at 30 minutes; a 0.75°F slow rule does not.
        small = dict(room=69.35, target=70.0, unit_temp=72.0, unit_setpoint=72.0)
        default = _CONTROL.BiasCompensator()
        self.assertNotEqual([self.tick(default, m, **small) for m in range(31)][30], 0)
        strict = _CONTROL.BiasCompensator(Settings(slow_shortfall=0.75))
        for m in range(60):
            self.assertEqual(self.tick(strict, m, **small), 0)

    def test_slow_rule_off_when_equal_to_the_fast_rule(self):
        comp = _CONTROL.BiasCompensator(Settings(slow_shortfall=1.0))
        for m in range(60):
            self.assertEqual(self.tick(comp, m, room=66.2), 0)  # 0.8°F short

    def test_larger_min_gain_treats_slow_progress_as_a_stall(self):
        # 0.04°F a minute: 0.4°F in 10 minutes is progress by default, not
        # with a 0.5°F minimum gain.
        rising = lambda m: 64.0 + 0.04 * m
        default = _CONTROL.BiasCompensator()
        for m in range(40):
            self.tick(default, m, room=rising(m))
        self.assertFalse(default.state("heat").engaged)
        loose = _CONTROL.BiasCompensator(Settings(min_gain=0.5))
        for m in range(40):
            self.tick(loose, m, room=rising(m))
        self.assertTrue(loose.state("heat").engaged)

    def test_zero_cap_then_back_starts_over(self):
        comp = _CONTROL.BiasCompensator()
        for m in range(11):
            self.tick(comp, m)
        self.assertTrue(comp.state("heat").engaged)
        saved = comp.as_dict()
        off = _CONTROL.BiasCompensator(Settings(bias_cap=0.0))
        off.restore(saved)
        self.assertEqual(self.tick(off, 12), 0)
        self.assertFalse(off.state("heat").engaged)
        back = _CONTROL.BiasCompensator()
        back.restore(off.as_dict())
        self.assertEqual(self.tick(back, 13, room=66.9), 0)  # must stall again
        self.assertFalse(back.state("heat").engaged)

    def test_restored_correction_above_a_lowered_cap_is_clamped(self):
        comp = _CONTROL.BiasCompensator(Settings(bias_cap=8.0))
        comp.restore({
            "version": 1,
            "heat": {"estimate": 14.0, "engaged": True, "applied": 14.0},
            "cool": {"estimate": None, "engaged": False, "applied": 0.0},
        })
        self.assertEqual(comp.applied("heat"), 8.0)


class FanStepSettingsTests(unittest.TestCase):
    def tick(self, boost, minute, **kwargs):
        params = dict(mode="heat", room=66.0, target=67.0, push_exhausted=True,
                      running=True, hold=False, max_level=2)
        params.update(kwargs)
        return boost.update(START + timedelta(minutes=minute), **params)

    def test_disabled_never_steps(self):
        boost = _CONTROL.FanStallBoost(Settings(fan_step_enabled=False))
        for m in range(120):
            self.assertEqual(self.tick(boost, m), 0)
        self.assertEqual(boost.reason, "disabled")

    def test_custom_waits(self):
        boost = _CONTROL.FanStallBoost(Settings(
            fan_step_first_after=timedelta(minutes=15),
            fan_step_after=timedelta(minutes=20),
        ))
        levels = [self.tick(boost, m) for m in range(36)]
        self.assertEqual(levels[14], 0)
        self.assertEqual(levels[15], 1)
        self.assertEqual(levels[34], 1)
        self.assertEqual(levels[35], 2)

    def test_custom_shortfall(self):
        boost = _CONTROL.FanStallBoost(Settings(fan_step_shortfall=1.5))
        for m in range(60):
            self.assertEqual(self.tick(boost, m), 0)  # only 1.0°F short


class ControllerOptionsTests(unittest.IsolatedAsyncioTestCase):
    async def test_options_reach_the_controller(self):
        device = NS["VirtualClimateDevice"](
            SimpleNamespace(entry_id="room_c", options={}),
            {
                "name": "Room C",
                "source_temp_sensor": "sensor.room",
                "downstream_climate": "climate.split",
                "bias_cap": 12,
                "bias_slow_minutes": 60,
                "fan_step_enable": False,
            },
        )
        self.assertEqual(device._bias_comp._s.bias_cap, 12.0)
        self.assertEqual(device._bias_comp._s.slow_after, timedelta(minutes=60))
        self.assertFalse(device._fan_stall._s.fan_step_enabled)


if __name__ == "__main__":
    unittest.main()
