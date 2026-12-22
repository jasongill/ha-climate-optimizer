"""The entity offers the native_* temperature API on Home Assistant 2026.11+.

Older Home Assistant versions get the original property names instead. Each
test builds the production module against a ClimateEntity double with or
without the native API.
"""

import ast
import unittest
from types import SimpleNamespace
from unittest.mock import Mock

import test_delivery as delivery
from test_delivery import HVACMode, NS, ROOT, state

OLD = (
    "current_temperature",
    "target_temperature",
    "target_temperature_low",
    "target_temperature_high",
    "_attr_temperature_unit",
)
NEW = (
    "native_current_temperature",
    "native_target_temperature",
    "native_target_temperature_low",
    "native_target_temperature_high",
    "_attr_native_temperature_unit",
)


class NativeClimateEntity:
    """Stand-in for the 2026.11+ base class: it defines the native API."""

    native_current_temperature = None

    async def async_added_to_hass(self):
        pass


def build(native: bool):
    namespace = dict(NS)
    namespace["ClimateEntity"] = NativeClimateEntity if native else delivery.ClimateEntity
    tree = ast.parse((ROOT / "climate.py").read_text())
    tree.body = [
        node
        for node in tree.body
        if not (
            isinstance(node, ast.ImportFrom)
            and (node.level or (node.module or "").startswith("homeassistant"))
        )
    ]
    exec(compile(tree, str(ROOT / "climate.py"), "exec"), namespace)
    return namespace["VirtualClimateDevice"]


def device(cls):
    dev = cls(
        SimpleNamespace(entry_id="room_a", options={}),
        {
            "name": "Room A",
            "source_temp_sensor": "sensor.room",
            "downstream_climate": "climate.split",
            "heat_target": 66,
            "cool_target": 74,
        },
    )
    states = {"sensor.room": state("70.5")}
    dev.hass = SimpleNamespace(states=SimpleNamespace(get=states.get))
    dev.async_write_ha_state = Mock()
    return dev


class NativeApiTests(unittest.IsolatedAsyncioTestCase):
    async def test_new_home_assistant_sees_only_native_members(self):
        cls = build(native=True)
        own = vars(cls)
        for name in NEW:
            self.assertIn(name, own)
        for name in OLD:
            self.assertNotIn(name, own)
        self.assertEqual(cls._attr_native_temperature_unit, "°F")

    async def test_native_values(self):
        dev = device(build(native=True))
        self.assertEqual(dev.native_current_temperature, 70.5)
        self.assertEqual(dev.native_target_temperature_low, 66)
        self.assertEqual(dev.native_target_temperature_high, 74)
        self.assertIsNone(dev.native_target_temperature)
        dev._attr_hvac_mode = HVACMode.HEAT
        self.assertEqual(dev.native_target_temperature, 66)
        dev._attr_hvac_mode = HVACMode.COOL
        self.assertEqual(dev.native_target_temperature, 74)

    async def test_older_home_assistant_keeps_the_original_names(self):
        cls = build(native=False)
        own = vars(cls)
        for name in OLD:
            self.assertIn(name, own)
        for name in NEW:
            self.assertNotIn(name, own)
        dev = device(cls)
        self.assertEqual(dev.current_temperature, 70.5)
        self.assertEqual(dev.target_temperature_high, 74)


class DeviceLookupTests(unittest.IsolatedAsyncioTestCase):
    async def added(self, registry):
        dev = device(build(native=True))
        dev._area_id = "area_a"
        dev.async_get_last_state = delivery.AsyncMock(return_value=None)
        dev.async_on_remove = Mock()
        dev.hass.async_create_task = Mock(side_effect=lambda coro: coro.close())
        patches = {
            "async_track_state_change_event": Mock(),
            "async_track_time_interval": Mock(),
            "async_dispatcher_connect": Mock(),
            "fan_limit_signal": Mock(),
            "dr": SimpleNamespace(async_get=lambda hass: registry),
        }
        # The class was built from a copy of NS, so patch its globals directly.
        glb = type(dev).async_added_to_hass.__globals__
        saved = {k: glb.get(k) for k in patches}
        glb.update(patches)
        try:
            await dev.async_added_to_hass()
        finally:
            glb.update(saved)
        return dev

    async def test_uses_lookup_by_identifier_when_available(self):
        entry = SimpleNamespace(id="dev1", area_id=None)
        registry = SimpleNamespace(
            async_get_device_by_identifier=Mock(return_value=entry),
            async_get_device=Mock(side_effect=AssertionError("deprecated call")),
            async_update_device=Mock(),
        )
        await self.added(registry)
        registry.async_get_device_by_identifier.assert_called_once_with(
            ("climate_optimizer", "room_a"), "room_a"
        )
        registry.async_update_device.assert_called_once_with("dev1", area_id="area_a")

    async def test_falls_back_on_older_home_assistant(self):
        entry = SimpleNamespace(id="dev1", area_id=None)
        registry = SimpleNamespace(
            async_get_device=Mock(return_value=entry),
            async_update_device=Mock(),
        )
        await self.added(registry)
        registry.async_get_device.assert_called_once_with(
            identifiers={("climate_optimizer", "room_a")}
        )
        registry.async_update_device.assert_called_once_with("dev1", area_id="area_a")


if __name__ == "__main__":
    unittest.main()
