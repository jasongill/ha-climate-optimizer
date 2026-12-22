"""Exercise the real climate controller with lightweight HA boundary doubles.

The repository's tests run without Home Assistant installed. Strip only HA and
package imports, then execute the complete production module against doubles;
no controller methods are reimplemented here.
"""

from __future__ import annotations

import ast
import asyncio
from datetime import datetime, timedelta, timezone
from enum import Enum
import logging
from pathlib import Path
import runpy
from types import SimpleNamespace
import unittest
from unittest.mock import AsyncMock, Mock, patch

from test_control import _CONTROL

ROOT = Path(__file__).parents[1] / "custom_components" / "climate_optimizer"


class HVACMode(str, Enum):
    OFF = "off"
    HEAT_COOL = "heat_cool"
    HEAT = "heat"
    COOL = "cool"


class HVACAction(str, Enum):
    OFF = "off"
    IDLE = "idle"
    COOLING = "cooling"
    HEATING = "heating"


class ClimateEntity:
    async def async_added_to_hass(self):
        pass


class RestoreEntity:
    pass


NS = runpy.run_path(str(ROOT / "const.py"))
NS.update(
    __name__="delivery_test_climate",
    HVACMode=HVACMode,
    HVACAction=HVACAction,
    ClimateEntity=ClimateEntity,
    RestoreEntity=RestoreEntity,
    ClimateEntityFeature=SimpleNamespace(
        TARGET_TEMPERATURE_RANGE=1, FAN_MODE=2, TURN_ON=4, TURN_OFF=8,
        TARGET_TEMPERATURE=16,
    ),
    UnitOfTemperature=SimpleNamespace(FAHRENHEIT="°F"),
    DeviceInfo=dict,
    callback=lambda f: f,
    CONF_NAME="name",
    STATE_UNAVAILABLE="unavailable",
    STATE_UNKNOWN="unknown",
    dt_util=SimpleNamespace(
        utcnow=lambda: datetime.now(timezone.utc),
        parse_datetime=lambda s: datetime.fromisoformat(s) if s else None,
        as_local=lambda d: d,
    ),
)
for attr in (
    "FAN_MODE",
    "FAN_MODES",
    "HVAC_MODE",
    "MAX_TEMP",
    "MIN_TEMP",
    "TARGET_TEMP_STEP",
    "TEMPERATURE",
):
    NS["ATTR_" + attr] = attr.lower()
for name in (
    "BiasCompensator", "FanStallBoost", "StallSettings",
    "ComfortSchedule", "QuietFan", "QuietSettings", "ScheduleSettings",
    "parse_event_time", "EARLY_START_MIN_CONFIDENCE",
    "DefrostTracker",
    "EASE_OFF_OFFSET",
    "EaseOff",
    "ease_off_eligible",
    "RecoveryCompensator",
    "ThermalLearner",
    "TemperatureTracker",
    "confidence_aware_stop",
    "gentle_setpoint_offset",
):
    NS[name] = getattr(_CONTROL, name)
tree = ast.parse((ROOT / "climate.py").read_text())
tree.body = [
    node
    for node in tree.body
    if not (
        isinstance(node, ast.ImportFrom)
        and (node.level or (node.module or "").startswith("homeassistant"))
    )
]
exec(compile(tree, str(ROOT / "climate.py"), "exec"), NS)
Controller = NS["VirtualClimateDevice"]


def state(mode, **attributes):
    now = datetime.now(timezone.utc)
    return SimpleNamespace(
        state=mode, attributes=attributes, last_changed=now, last_updated=now
    )


class DeliveryTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.clock = 1000.0
        self.patch = patch.dict(NS, monotonic=lambda: self.clock)
        self.patch.start()
        self.addCleanup(self.patch.stop)
        self.device = Controller(
            SimpleNamespace(entry_id="room_a", options={}),
            {
                "name": "Room A",
                "source_temp_sensor": "sensor.room",
                "downstream_climate": "climate.split",
                "cool_target": 72,
            },
        )
        self.states = {
            "climate.split": state(
                "off",
                temperature=70,
                fan_mode="low",
                fan_modes=["low", "medium", "high"],
                min_temp=60,
                max_temp=90,
            ),
            "sensor.room": state("76"),
        }
        self.device.hass = SimpleNamespace(
            states=SimpleNamespace(get=self.states.get),
            services=SimpleNamespace(async_call=AsyncMock()),
            async_create_task=Mock(side_effect=lambda coro: coro.close()),
        )
        self.device.async_write_ha_state = Mock()
        self.call = self.device.hass.services.async_call

    async def command(self, current="off", desired="cool"):
        await self.device._async_command(
            "hvac_mode", current, desired, "set_hvac_mode", "hvac_mode"
        )

    async def test_temperature_controls_follow_selected_mode(self):
        features = NS["ClimateEntityFeature"]
        for mode, target in (
            (HVACMode.COOL, 72),
            (HVACMode.HEAT, self.device._heat_target),
            (HVACMode.HEAT_COOL, None),
            (HVACMode.OFF, None),
        ):
            with self.subTest(mode=mode):
                await self.device.async_set_hvac_mode(mode)
                single = mode in (HVACMode.HEAT, HVACMode.COOL)
                self.assertEqual(self.device.target_temperature, target)
                self.assertEqual(
                    bool(self.device.supported_features & features.TARGET_TEMPERATURE),
                    single,
                )
                self.assertEqual(
                    bool(self.device.supported_features & features.TARGET_TEMPERATURE_RANGE),
                    not single,
                )

    async def test_single_setpoint_edits_only_selected_target(self):
        await self.device.async_set_temperature(hvac_mode=HVACMode.HEAT, temperature=65)
        self.assertEqual((self.device._heat_target, self.device._cool_target), (65, 72))
        await self.device.async_set_hvac_mode(HVACMode.COOL)
        await self.device.async_set_temperature(temperature=75)
        self.assertEqual((self.device._heat_target, self.device._cool_target), (65, 75))
        await self.device.async_set_hvac_mode(HVACMode.HEAT_COOL)
        self.assertEqual(self.device.target_temperature_low, 65)
        self.assertEqual(self.device.target_temperature_high, 75)
        await self.device.async_set_temperature(target_temp_low=66, target_temp_high=76)
        self.assertEqual((self.device._heat_target, self.device._cool_target), (66, 76))

    async def test_targets_restore_in_single_and_legacy_range_modes(self):
        for mode in (HVACMode.HEAT, HVACMode.COOL, HVACMode.HEAT_COOL):
            with self.subTest(mode=mode):
                self.device._heat_target, self.device._cool_target = 65, 75
                attrs = self.device.extra_state_attributes
                if mode == HVACMode.HEAT_COOL:
                    attrs = {"target_temp_low": 65, "target_temp_high": 75}
                self.device._heat_target, self.device._cool_target = 62, 72
                self.device.async_get_last_state = AsyncMock(return_value=state(mode, **attrs))
                self.device.async_on_remove = Mock()
                with patch.dict(NS, {
                    "async_track_state_change_event": Mock(),
                    "async_track_time_interval": Mock(),
                    "async_dispatcher_connect": Mock(),
                    "fan_limit_signal": Mock(),
                }):
                    await self.device.async_added_to_hass()
                self.assertEqual((self.device._heat_target, self.device._cool_target), (65, 75))
                self.assertEqual(self.device._attr_hvac_mode, mode)

    async def test_lost_start_retries_without_virtual_toggle(self):
        await self.device._async_control()
        self.assertEqual(self.device._active_mode, HVACMode.COOL)
        self.assertEqual(self.device._attr_hvac_action, HVACAction.IDLE)
        self.assertIn(
            "requested; device still off", self.device._compute_short_status()[0]
        )
        original = self.call.call_count
        for _ in range(20):
            await self.device._async_control()
        self.assertEqual(self.call.call_count, original)
        self.clock += 30
        await self.device._async_control()
        modes = [c for c in self.call.call_args_list if c.args[1] == "set_hvac_mode"]
        self.assertEqual(len(modes), 2)
        self.states["climate.split"].state = "cool"
        await self.device._async_control()
        self.assertNotIn("hvac_mode", self.device._last_sent)
        self.assertEqual(self.device._attr_hvac_action, HVACAction.COOLING)

    async def test_backoff_caps_at_five_minutes(self):
        await self.command()
        for delay in (30, 60, 120, 240, 300, 300):
            before = self.call.call_count
            self.clock += delay - 1
            await self.command()
            self.assertEqual(self.call.call_count, before)
            self.clock += 1
            await self.command()
            self.assertEqual(self.call.call_count, before + 1)

    async def setpoint(self, current, desired):
        await self.device._async_command(
            "setpoint", current, desired, "set_temperature", "temperature"
        )

    async def test_setpoint_rounded_by_device_counts_as_confirmed(self):
        # A 0.6-step unit asked for 67.8 reports back a whole-degree 68.
        await self.setpoint(None, 67.8)
        self.assertEqual(self.call.call_count, 1)
        for _ in range(5):
            self.clock += 300
            await self.setpoint(68, 67.8)
        self.assertEqual(self.call.call_count, 1)
        self.assertNotIn("setpoint", self.device._last_sent)
        # A real miss is still corrected.
        self.clock += 300
        await self.setpoint(70, 67.8)
        self.assertEqual(self.call.call_count, 2)

    async def test_setpoint_one_degree_off_from_celsius_steps_counts_as_confirmed(self):
        # A unit storing 0.5 °C steps lands 80 °F on 26.5 °C and shows 79.
        await self.setpoint(None, 80)
        for reported in (79, 81, 80):
            self.clock += 300
            await self.setpoint(reported, 80)
        self.assertEqual(self.call.call_count, 1)
        self.assertNotIn("setpoint", self.device._last_sent)
        # Two degrees off is a real miss.
        self.clock += 300
        await self.setpoint(78, 80)
        self.assertEqual(self.call.call_count, 2)

    async def test_unconfirmed_setpoint_stops_after_attempt_cap(self):
        cap = NS["SETPOINT_MAX_ATTEMPTS"]
        await self.setpoint(72, 68)
        with self.assertLogs("delivery_test_climate", logging.WARNING) as logs:
            for _ in range(cap + 5):
                self.clock += 300
                await self.setpoint(72, 68)
        self.assertEqual(self.call.call_count, cap)
        self.assertEqual(sum("giving up" in line for line in logs.output), 1)
        # A new target starts over.
        await self.setpoint(72, 66)
        self.assertEqual(self.call.call_count, cap + 1)

    async def test_mode_retries_are_not_capped(self):
        await self.command()
        for _ in range(NS["SETPOINT_MAX_ATTEMPTS"] + 3):
            self.clock += 300
            await self.command()
        self.assertEqual(self.call.call_count, NS["SETPOINT_MAX_ATTEMPTS"] + 4)

    async def test_confirmation_then_external_off_reasserts_immediately(self):
        await self.command()
        await self.command(current="cool")
        await self.command()
        self.assertEqual(self.call.call_count, 2)
        self.assertEqual(self.device._command_attempts["hvac_mode"][1], 1)

    async def test_brief_disconnect_retries_even_if_recovered_before_task_runs(self):
        await self.device._async_control()
        self.call.reset_mock()
        self.device._async_state_changed(
            SimpleNamespace(
                data={"entity_id": "climate.split", "new_state": state("unavailable")}
            )
        )
        await self.device._async_control()
        self.assertTrue(
            any(c.args[1] == "set_hvac_mode" for c in self.call.call_args_list)
        )
        self.assertFalse(self.device._downstream_disconnected)

    async def test_service_exception_uses_same_backoff(self):
        self.call.side_effect = RuntimeError("connection lost")
        with self.assertLogs("delivery_test_climate", logging.ERROR):
            await self.command()
        self.call.side_effect = None
        await self.command()
        self.assertEqual(self.call.call_count, 1)
        self.clock += 30
        await self.command()
        self.assertEqual(self.call.call_count, 2)

    async def test_off_supersedes_pending_cool_and_retries(self):
        await self.command()
        self.states["climate.split"].state = "cool"
        await self.device.async_set_hvac_mode(HVACMode.OFF)
        self.assertEqual(self.device._last_sent["hvac_mode"], "off")
        before = self.call.call_count
        await self.device._async_control()
        self.assertEqual(self.call.call_count, before)
        self.clock += 30
        await self.device._async_control()
        self.assertEqual(self.call.call_count, before + 1)
        self.assertEqual(self.call.call_args.args[2]["hvac_mode"], "off")

    async def test_off_while_disconnected_is_reasserted_on_recovery(self):
        self.states["climate.split"].state = "unavailable"
        await self.device.async_set_hvac_mode(HVACMode.OFF)
        self.call.assert_not_called()
        self.states["climate.split"].state = "cool"
        await self.device._async_control()
        self.assertEqual(self.call.call_args.args[2]["hvac_mode"], "off")

    async def test_setpoint_and_fan_retries_are_independent(self):
        await self.device._async_send(
            self.states["climate.split"], HVACMode.COOL, 68, "high"
        )
        self.assertEqual(self.call.call_count, 3)
        self.states["climate.split"].state = "cool"
        self.states["climate.split"].attributes["fan_mode"] = "high"
        await self.device._async_send(
            self.states["climate.split"], HVACMode.COOL, 68, "high"
        )
        self.clock += 30
        await self.device._async_send(
            self.states["climate.split"], HVACMode.COOL, 68, "high"
        )
        self.assertEqual(self.call.call_count, 4)
        self.assertEqual(self.call.call_args.args[1], "set_temperature")

    async def test_learning_breaks_across_unconfirmed_operation(self):
        self.device._thermal_learner = Mock()
        await self.device._async_control()
        self.device._thermal_learner.reset_mock()
        self.device._thermal_learner.project.return_value = (76.0, 0.0)
        await self.device._async_control()
        self.device._thermal_learner.observe.assert_not_called()
        self.device._thermal_learner.reset_observation.assert_called_once()

    async def test_emergency_standby_retries_failed_stop(self):
        self.states["sensor.room"].state = "unavailable"
        self.states["climate.split"].state = "cool"
        await self.device._async_control()
        self.assertEqual(self.call.call_count, 1)
        self.clock += 30
        await self.device._async_control()
        self.assertEqual(self.call.call_count, 2)
        self.assertEqual(self.call.call_args.args[2]["hvac_mode"], "off")

    async def test_hung_service_releases_control_for_retry(self):
        async def hang(*args, **kwargs):
            await asyncio.Event().wait()

        self.call.side_effect = hang
        with patch.dict(NS, COMMAND_TIMEOUT_S=0.001):
            with self.assertLogs("delivery_test_climate", logging.ERROR):
                await self.command()
        self.call.side_effect = None
        self.clock += 30
        await self.command()
        self.assertEqual(self.call.call_count, 2)

    async def test_missing_device_does_not_claim_cooling(self):
        await self.device._async_control()
        self.states["climate.split"].state = "unavailable"
        await self.device._async_control()
        self.assertEqual(self.device._attr_hvac_action, HVACAction.IDLE)
        self.assertEqual(
            self.device._compute_short_status()[0], "Waiting for downstream device"
        )

    async def test_reconnect_does_not_bypass_minimum_cycle_hold(self):
        self.device._last_transition = datetime.now(timezone.utc) - timedelta(
            seconds=10
        )
        self.device._downstream_disconnected = True
        await self.device._async_control()
        self.call.assert_not_called()
        self.assertIsNone(self.device._active_mode)
        self.assertIn("Min cycle hold", self.device._decision_reason)

    async def test_unchanged_temperature_with_recent_report_keeps_control_running(self):
        room = self.states["sensor.room"]
        room.last_updated -= timedelta(hours=2)
        room.last_changed = room.last_updated
        room.last_reported = datetime.now(timezone.utc)
        await self.device._async_control()
        self.assertFalse(self.device._emergency_active)
        self.assertEqual(self.device._active_mode, HVACMode.COOL)

    async def test_missing_reports_trigger_stale_fallback(self):
        room = self.states["sensor.room"]
        room.last_reported = datetime.now(timezone.utc) - timedelta(hours=2)
        room.last_updated = room.last_reported
        room.last_changed = room.last_reported
        await self.device._async_control()
        self.assertIn("stale", self.device._decision_reason)
        self.assertIsNone(self.device._active_mode)

        # A repeated report, without a temperature change, restores control.
        room.last_reported = datetime.now(timezone.utc)
        await self.device._async_control()
        self.assertFalse(self.device._emergency_active)
        self.assertEqual(self.device._active_mode, HVACMode.COOL)

    async def test_recent_reports_do_not_bypass_stuck_value_protection(self):
        room = self.states["sensor.room"]
        room.last_reported = datetime.now(timezone.utc)
        room.last_changed -= timedelta(hours=13)
        await self.device._async_control()
        self.assertIn("stuck", self.device._decision_reason)
        self.assertIsNone(self.device._active_mode)

    async def test_legacy_state_without_report_timestamp_uses_last_updated(self):
        self.states["sensor.room"].last_updated -= timedelta(hours=2)
        await self.device._async_control()
        self.assertIn("stale", self.device._decision_reason)

    async def test_mode_setter_waits_for_inflight_control(self):
        await self.device._control_lock.acquire()
        task = asyncio.create_task(self.device.async_set_hvac_mode(HVACMode.OFF))
        await asyncio.sleep(0)
        self.assertFalse(task.done())
        self.assertNotEqual(self.device._attr_hvac_mode, HVACMode.OFF)
        self.device._control_lock.release()
        await task
        self.assertEqual(self.device._attr_hvac_mode, HVACMode.OFF)


if __name__ == "__main__":
    unittest.main()
