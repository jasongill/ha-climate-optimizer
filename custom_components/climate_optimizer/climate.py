"""Virtual climate entity that drives a downstream climate device."""

from __future__ import annotations

import asyncio
import logging
import math
import re
from datetime import datetime, timedelta
from time import monotonic
from typing import Any

from homeassistant.components.climate import (
    ATTR_FAN_MODE,
    ATTR_FAN_MODES,
    ATTR_HVAC_MODE,
    ATTR_MAX_TEMP,
    ATTR_MIN_TEMP,
    ATTR_TARGET_TEMP_STEP,
    ClimateEntity,
    ClimateEntityFeature,
    HVACAction,
    HVACMode,
)
from homeassistant.config_entries import ConfigEntry
from homeassistant.const import (
    ATTR_TEMPERATURE,
    CONF_NAME,
    STATE_UNAVAILABLE,
    STATE_UNKNOWN,
    UnitOfTemperature,
)
from homeassistant.core import Event, HomeAssistant, State, callback
from homeassistant.helpers import device_registry as dr
from homeassistant.helpers.device_registry import DeviceInfo
from homeassistant.helpers.dispatcher import async_dispatcher_connect
from homeassistant.helpers.entity_platform import AddEntitiesCallback
from homeassistant.helpers.event import (
    async_track_state_change_event,
    async_track_time_interval,
)
from homeassistant.helpers.restore_state import RestoreEntity
from homeassistant.util import dt as dt_util

from .const import (
    CONF_AREA_ID,
    CONF_COOL_TARGET,
    CONF_DEADBAND,
    CONF_DEFROST_SENSOR,
    CONF_EASE_OFF_COOL_ABOVE_OUTDOOR,
    CONF_EASE_OFF_HEAT_BELOW_OUTDOOR,
    CONF_DOWNSTREAM_CLIMATE,
    CONF_EMERGENCY_COOL_ABOVE_INDOOR,
    CONF_EMERGENCY_COOL_ABOVE_OUTDOOR,
    CONF_EMERGENCY_COOL_SETPOINT,
    CONF_EMERGENCY_ENABLE,
    CONF_EMERGENCY_FAN_MODE,
    CONF_EMERGENCY_HEAT_BELOW_INDOOR,
    CONF_EMERGENCY_HEAT_BELOW_OUTDOOR,
    CONF_EMERGENCY_HEAT_SETPOINT,
    CONF_EMERGENCY_INDOOR_ENABLE,
    CONF_FAN_LIMIT_MODE,
    CONF_FAN_LIMIT_UNTIL,
    CONF_HEAT_TARGET,
    CONF_MIN_CYCLE_TIME,
    CONF_OUTDOOR_TEMP_SENSOR,
    CONF_RECOVERY_DELAY,
    CONF_RECOVERY_MAX_OFFSET,
    CONF_ROOM_SENSOR_STALE_MINUTES,
    CONF_ROOM_SENSOR_STUCK_HOURS,
    CONF_SETTLING_TIME,
    CONF_SETPOINT_OFFSET,
    CONF_SOURCE_HUMIDITY_SENSOR,
    CONF_SOURCE_TEMP_SENSOR,
    CONF_START_MEASUREMENT_DELAY,
    CONF_TICK_INTERVAL,
    DEFAULT_COOL_TARGET,
    DEFAULT_DEADBAND,
    DEFAULT_EASE_OFF_COOL_ABOVE_OUTDOOR,
    DEFAULT_EASE_OFF_HEAT_BELOW_OUTDOOR,
    DEFAULT_EMERGENCY_COOL_ABOVE_INDOOR,
    DEFAULT_EMERGENCY_COOL_ABOVE_OUTDOOR,
    DEFAULT_EMERGENCY_COOL_SETPOINT,
    DEFAULT_EMERGENCY_ENABLE,
    DEFAULT_EMERGENCY_FAN_MODE,
    DEFAULT_EMERGENCY_HEAT_BELOW_INDOOR,
    DEFAULT_EMERGENCY_HEAT_BELOW_OUTDOOR,
    DEFAULT_EMERGENCY_HEAT_SETPOINT,
    DEFAULT_EMERGENCY_INDOOR_ENABLE,
    DEFAULT_HEAT_TARGET,
    DEFAULT_MIN_CYCLE_TIME,
    DEFAULT_RECOVERY_DELAY,
    DEFAULT_RECOVERY_MAX_OFFSET,
    DEFAULT_ROOM_SENSOR_STALE_MINUTES,
    DEFAULT_ROOM_SENSOR_STUCK_HOURS,
    DEFAULT_SETTLING_TIME,
    DEFAULT_SETPOINT_OFFSET,
    DEFAULT_START_MEASUREMENT_DELAY,
    DEFAULT_TICK_INTERVAL,
    DOMAIN,
    EMERGENCY_INDOOR_HYSTERESIS,
    FAN_TIER_KEYS,
    CONF_BIAS_CAP,
    CONF_BIAS_FAST_MINUTES,
    CONF_BIAS_FAST_SHORTFALL,
    CONF_BIAS_SLOW_MINUTES,
    CONF_BIAS_SLOW_SHORTFALL,
    CONF_FAN_STEP_ENABLE,
    CONF_FAN_STEP_FIRST_MINUTES,
    CONF_FAN_STEP_NEXT_MINUTES,
    CONF_FAN_STEP_SHORTFALL,
    CONF_STALL_MIN_GAIN,
    DEFAULT_FAN_STEP_ENABLE,
    STALL_TUNING_FIELDS,
    CONF_COMFORT_SCHEDULE,
    CONF_EARLY_START_FALLBACK_RATE,
    CONF_EARLY_START_MAX_MINUTES,
    CONF_QUIET_FAN_MODE,
    CONF_QUIET_MAX_FAN_MODE,
    CONF_QUIET_SCHEDULE,
    CONF_QUIET_SHORTFALL,
    CONF_QUIET_STEP_MINUTES,
    CONF_SCHEDULE_COOL_SETBACK,
    CONF_SCHEDULE_HEAT_SETBACK,
    SCHEDULE_DATA_COOL_TARGET,
    SCHEDULE_DATA_HEAT_TARGET,
    SCHEDULE_NUMBER_FIELDS,
)
from .control import (
    EASE_OFF_OFFSET,
    BiasCompensator,
    ComfortSchedule,
    DefrostTracker,
    EARLY_START_MIN_CONFIDENCE,
    EaseOff,
    FanStallBoost,
    QuietFan,
    QuietSettings,
    ScheduleSettings,
    StallSettings,
    RecoveryCompensator,
    ThermalLearner,
    TemperatureTracker,
    confidence_aware_stop,
    ease_off_eligible,
    gentle_setpoint_offset,
    parse_event_time,
)
from .fan_limit import fan_limit_signal

_LOGGER = logging.getLogger(__name__)

CYCLE_HISTORY = 4
COMMAND_RETRY_BASE_S = 30
COMMAND_RETRY_MAX_S = 300
COMMAND_TIMEOUT_S = 30
# A device may report its setpoint rounded to whole degrees even when it
# advertises a finer step, and a unit that stores its setpoint in 0.5 °C steps
# lands up to 1 °F either side of a °F request (80 → 26.5 °C → 79.7, shown as
# 79). A numeric setpoint within this many degrees of the request counts as
# confirmed.
SETPOINT_CONFIRM_TOLERANCE = 1.0
# After the integration starts, a room sensor whose integration has not loaded
# yet reads unavailable for a few seconds. Do not treat that as a lost sensor.
EMERGENCY_STARTUP_GRACE_S = 120
# The unit's own reading is a poor indoor guard when the outdoor temperature
# makes the requested mode implausible: a unit that was heating reads high from
# its warm coil long after it stops. With an outdoor reading, the indoor guard
# may cool only at or above this outdoor temperature, and heat only at or below
# the second one.
EMERGENCY_GUARD_COOL_MIN_OUTDOOR = 65.0
EMERGENCY_GUARD_HEAT_MAX_OUTDOOR = 80.0
# Setpoint writes that never confirm stop after this many attempts; a new
# desired value starts over. Mode changes keep retrying, since a unit left off
# matters, but a setpoint that lands a fraction off does not.
SETPOINT_MAX_ATTEMPTS = 10

# Downstream temperature bias: the minisplit's own sensor often disagrees
# with the actual room because of mounting height, discharge air, or lag.
# The EMA below is a diagnostic. The setpoint correction uses
# BiasCompensator (control.py), which filters running samples separately and
# engages only on a unit that has been held at its own setpoint short of
# target.
BIAS_EMA_ALPHA = 0.2
# Aux/Midea minisplits often only refresh their reported current_temperature
# on a write (mode change, setpoint change), so the value can be hours
# stale. We declare the downstream sensor STALE — and stop feeding it into
# the bias EMA — when it has been unchanged for BIAS_STALE_AFTER_S while
# the room sensor has moved by more than BIAS_STALE_ROOM_DELTA °F. The
# same staleness check keeps frozen readings out of the setpoint correction.
BIAS_STALE_AFTER_S = 10 * 60
BIAS_STALE_ROOM_DELTA = 1.0


async def async_setup_entry(
    hass: HomeAssistant,
    entry: ConfigEntry,
    async_add_entities: AddEntitiesCallback,
) -> None:
    """Set up the virtual climate entity for a config entry."""
    merged = {**entry.data, **entry.options}
    async_add_entities([VirtualClimateDevice(entry, merged)])


def _as_float_attr(value: Any) -> float | None:
    """Coerce a HA state value or attribute to float, tolerating sentinels."""
    if value is None or value in ("", STATE_UNAVAILABLE, STATE_UNKNOWN):
        return None
    try:
        return float(value)
    except (ValueError, TypeError):
        return None


def _as_float(state: State | None) -> float | None:
    """Coerce the .state of a HA State object to float."""
    return _as_float_attr(state.state if state is not None else None)


def _build_stall_settings(cfg: dict[str, Any]) -> StallSettings:
    """Read the stall-tuning options, clamped to their allowed ranges."""
    values: dict[str, float] = {}
    for key, default, low, high in STALL_TUNING_FIELDS:
        try:
            value = float(cfg.get(key, default))
        except (TypeError, ValueError):
            value = float(default)
        if not math.isfinite(value):
            value = float(default)
        values[key] = min(high, max(low, value))
    return StallSettings(
        bias_cap=values[CONF_BIAS_CAP],
        fast_shortfall=values[CONF_BIAS_FAST_SHORTFALL],
        fast_after=timedelta(minutes=values[CONF_BIAS_FAST_MINUTES]),
        slow_shortfall=values[CONF_BIAS_SLOW_SHORTFALL],
        slow_after=timedelta(minutes=values[CONF_BIAS_SLOW_MINUTES]),
        min_gain=values[CONF_STALL_MIN_GAIN],
        fan_step_enabled=bool(cfg.get(CONF_FAN_STEP_ENABLE, DEFAULT_FAN_STEP_ENABLE)),
        fan_step_shortfall=values[CONF_FAN_STEP_SHORTFALL],
        fan_step_first_after=timedelta(minutes=values[CONF_FAN_STEP_FIRST_MINUTES]),
        fan_step_after=timedelta(minutes=values[CONF_FAN_STEP_NEXT_MINUTES]),
    )


def _schedule_numbers(cfg: dict[str, Any]) -> dict[str, float]:
    """Read the schedule options, clamped to their allowed ranges."""
    values: dict[str, float] = {}
    for key, default, low, high in SCHEDULE_NUMBER_FIELDS:
        try:
            value = float(cfg.get(key, default))
        except (TypeError, ValueError):
            value = float(default)
        if not math.isfinite(value):
            value = float(default)
        values[key] = min(high, max(low, value))
    return values


def _build_schedule_settings(cfg: dict[str, Any]) -> ScheduleSettings:
    values = _schedule_numbers(cfg)
    return ScheduleSettings(
        heat_setback=values[CONF_SCHEDULE_HEAT_SETBACK],
        cool_setback=values[CONF_SCHEDULE_COOL_SETBACK],
        early_start_max=timedelta(minutes=values[CONF_EARLY_START_MAX_MINUTES]),
        fallback_rate=values[CONF_EARLY_START_FALLBACK_RATE] / 60.0,
    )


def _build_quiet_settings(cfg: dict[str, Any], min_gain: float) -> QuietSettings:
    values = _schedule_numbers(cfg)
    return QuietSettings(
        shortfall=values[CONF_QUIET_SHORTFALL],
        step_after=timedelta(minutes=values[CONF_QUIET_STEP_MINUTES]),
        min_gain=min_gain,
    )


def _optional_str(cfg: dict[str, Any], key: str) -> str | None:
    value = cfg.get(key)
    if value is None:
        return None
    value = str(value).strip()
    return value or None


def _build_fan_tiers(cfg: dict[str, Any]) -> list[dict[str, Any]]:
    """Read the flat tier fields from config, sorted by ascending max_error."""
    tiers: list[dict[str, Any]] = []
    for err_key, err_default, mode_key, mode_default in FAN_TIER_KEYS:
        mode = str(cfg.get(mode_key, mode_default)).strip()
        if not mode:
            continue
        tiers.append(
            {
                "max_error": float(cfg.get(err_key, err_default)),
                "fan_mode": mode,
            }
        )
    tiers.sort(key=lambda t: t["max_error"])
    return tiers


# Home Assistant 2026.11 renamed the climate temperature members to native_*
# and deprecates the old names (they stop working in 2027.11). Provide only
# the set this Home Assistant expects, so older versions keep working and newer
# ones see no deprecated member.
_NATIVE_TEMPERATURE_API = hasattr(ClimateEntity, "native_current_temperature")


class VirtualClimateDevice(ClimateEntity, RestoreEntity):
    """Virtual climate entity that drives a downstream unit from a room sensor."""

    if _NATIVE_TEMPERATURE_API:
        _attr_native_temperature_unit = UnitOfTemperature.FAHRENHEIT
    else:
        _attr_temperature_unit = UnitOfTemperature.FAHRENHEIT
    _attr_hvac_modes = [
        HVACMode.OFF,
        HVACMode.HEAT_COOL,
        HVACMode.HEAT,
        HVACMode.COOL,
    ]
    _attr_supported_features = (
        ClimateEntityFeature.FAN_MODE
        | ClimateEntityFeature.TURN_ON
        | ClimateEntityFeature.TURN_OFF
    )
    _attr_should_poll = False

    def __init__(self, entry: ConfigEntry, cfg: dict[str, Any]) -> None:
        self._entry = entry
        self._entry_id = entry.entry_id
        self._control_lock = asyncio.Lock()

        self._attr_name = cfg[CONF_NAME]
        self._attr_unique_id = f"{entry.entry_id}_virtual_climate"
        self._attr_device_info = DeviceInfo(
            identifiers={(DOMAIN, entry.entry_id)},
            name=cfg[CONF_NAME],
            manufacturer="Climate Optimizer",
            model="Virtual Climate Device",
        )
        self._area_id: str | None = cfg.get(CONF_AREA_ID)

        self._source_temp: str = cfg[CONF_SOURCE_TEMP_SENSOR]
        self._source_humidity: str | None = cfg.get(CONF_SOURCE_HUMIDITY_SENSOR)
        self._downstream: str = cfg[CONF_DOWNSTREAM_CLIMATE]
        self._outdoor_sensor: str | None = cfg.get(CONF_OUTDOOR_TEMP_SENSOR)
        self._defrost_sensor: str | None = cfg.get(CONF_DEFROST_SENSOR)
        self._defrost = DefrostTracker()
        self._last_drive_key: tuple[HVACMode, float] | None = None
        self._ease_off = EaseOff()
        self._ease_off_heat_below = float(
            cfg.get(
                CONF_EASE_OFF_HEAT_BELOW_OUTDOOR, DEFAULT_EASE_OFF_HEAT_BELOW_OUTDOOR
            )
        )
        self._ease_off_cool_above = float(
            cfg.get(
                CONF_EASE_OFF_COOL_ABOVE_OUTDOOR, DEFAULT_EASE_OFF_COOL_ABOVE_OUTDOOR
            )
        )

        self._heat_target = float(cfg.get(CONF_HEAT_TARGET, DEFAULT_HEAT_TARGET))
        self._cool_target = float(cfg.get(CONF_COOL_TARGET, DEFAULT_COOL_TARGET))
        # The targets saved in the options, to tell an options edit from a
        # restart when restoring.
        self._configured_targets = [self._heat_target, self._cool_target]
        self._deadband = float(cfg.get(CONF_DEADBAND, DEFAULT_DEADBAND))
        self._offset = float(cfg.get(CONF_SETPOINT_OFFSET, DEFAULT_SETPOINT_OFFSET))
        self._recovery = RecoveryCompensator()
        self._recovery_max_offset = min(
            6.0,
            max(
                0.0,
                float(cfg.get(CONF_RECOVERY_MAX_OFFSET, DEFAULT_RECOVERY_MAX_OFFSET)),
            ),
        )
        self._recovery_delay = max(
            10, int(cfg.get(CONF_RECOVERY_DELAY, DEFAULT_RECOVERY_DELAY))
        )
        self._min_cycle = int(cfg.get(CONF_MIN_CYCLE_TIME, DEFAULT_MIN_CYCLE_TIME))
        self._settling_time = int(cfg.get(CONF_SETTLING_TIME, DEFAULT_SETTLING_TIME))
        self._tick_interval = int(cfg.get(CONF_TICK_INTERVAL, DEFAULT_TICK_INTERVAL))
        # Skip the stop-threshold check for this many seconds after a cycle
        # starts. The downstream unit's blower can blast hot/cold air past a
        # nearby room sensor and spike its reading 3-5°F within the first
        # 1-2 minutes, which would otherwise trip stop_at instantly and shut
        # the cycle down before the room mass actually moves. Default 120s
        # lands just past the typical sensor peak.
        self._start_measurement_delay = int(
            cfg.get(CONF_START_MEASUREMENT_DELAY, DEFAULT_START_MEASUREMENT_DELAY)
        )
        self._room_sensor_stale_s = (
            int(
                cfg.get(
                    CONF_ROOM_SENSOR_STALE_MINUTES, DEFAULT_ROOM_SENSOR_STALE_MINUTES
                )
            )
            * 60
        )
        self._room_sensor_stuck_s = (
            int(cfg.get(CONF_ROOM_SENSOR_STUCK_HOURS, DEFAULT_ROOM_SENSOR_STUCK_HOURS))
            * 3600
        )
        self._fan_tiers = _build_fan_tiers(cfg)

        self._emergency_enable = bool(
            cfg.get(CONF_EMERGENCY_ENABLE, DEFAULT_EMERGENCY_ENABLE)
        )
        self._emergency_heat_below = float(
            cfg.get(
                CONF_EMERGENCY_HEAT_BELOW_OUTDOOR, DEFAULT_EMERGENCY_HEAT_BELOW_OUTDOOR
            )
        )
        self._emergency_cool_above = float(
            cfg.get(
                CONF_EMERGENCY_COOL_ABOVE_OUTDOOR, DEFAULT_EMERGENCY_COOL_ABOVE_OUTDOOR
            )
        )
        self._emergency_heat_setpoint = float(
            cfg.get(CONF_EMERGENCY_HEAT_SETPOINT, DEFAULT_EMERGENCY_HEAT_SETPOINT)
        )
        self._emergency_cool_setpoint = float(
            cfg.get(CONF_EMERGENCY_COOL_SETPOINT, DEFAULT_EMERGENCY_COOL_SETPOINT)
        )
        self._emergency_fan_mode = str(
            cfg.get(CONF_EMERGENCY_FAN_MODE, DEFAULT_EMERGENCY_FAN_MODE)
        )

        self._emergency_indoor_enable = bool(
            cfg.get(CONF_EMERGENCY_INDOOR_ENABLE, DEFAULT_EMERGENCY_INDOOR_ENABLE)
        )
        self._emergency_heat_below_indoor = float(
            cfg.get(CONF_EMERGENCY_HEAT_BELOW_INDOOR, DEFAULT_EMERGENCY_HEAT_BELOW_INDOOR)
        )
        self._emergency_cool_above_indoor = float(
            cfg.get(CONF_EMERGENCY_COOL_ABOVE_INDOOR, DEFAULT_EMERGENCY_COOL_ABOVE_INDOOR)
        )
        self._emergency_indoor_mode: HVACMode | None = None

        self._attr_hvac_mode = HVACMode.HEAT_COOL
        self._attr_hvac_action = HVACAction.IDLE
        self._attr_fan_mode: str | None = None

        self._active_mode: HVACMode | None = None
        self._emergency_active = False
        self._last_transition: datetime | None = None
        self._settle_until: datetime | None = None
        self._last_sent: dict[str, Any] = {}
        self._command_attempts: dict[str, tuple[float, int]] = {}
        self._downstream_disconnected = False
        self._temperature_tracker = TemperatureTracker()
        self._thermal_learner = ThermalLearner()
        self._learning_confidence = 0.0
        self._filtered_room_temp: float | None = None
        self._room_temp_slope: float | None = None
        self._projected_room_temp: float | None = None
        self._settling_exit_reason: str | None = None

        # Recent starts are exposed for diagnostics and future replay tuning.
        self._cycle_starts: dict[HVACMode, list[datetime]] = {
            HVACMode.HEAT: [],
            HVACMode.COOL: [],
        }

        # Smoothed delta between the downstream unit's sensor and the
        # room sensor. Persists across cycles since it's a property of
        # the install, not the room dynamics.
        self._ds_bias_ema: float | None = None
        self._stall_settings = _build_stall_settings(cfg)
        self._started_at: datetime | None = None
        self._bias_comp = BiasCompensator(self._stall_settings)
        self._fan_stall = FanStallBoost(self._stall_settings)

        # Optional schedules. Without them the effective targets are the
        # normal targets and the fan follows the tiers, as before.
        self._comfort_schedule: str | None = _optional_str(cfg, CONF_COMFORT_SCHEDULE)
        self._schedule = ComfortSchedule(_build_schedule_settings(cfg))
        self._sched_heat = self._heat_target
        self._sched_cool = self._cool_target
        self._quiet_schedule: str | None = _optional_str(cfg, CONF_QUIET_SCHEDULE)
        self._quiet_fan_mode: str | None = _optional_str(cfg, CONF_QUIET_FAN_MODE)
        self._quiet_max_fan_mode: str | None = _optional_str(
            cfg, CONF_QUIET_MAX_FAN_MODE
        )
        self._quiet = QuietFan(
            _build_quiet_settings(cfg, self._stall_settings.min_gain)
        )
        self._quiet_active = False
        self._quiet_ladder: list[str] = []

        # Staleness tracking for the downstream sensor — many minisplit
        # platforms only refresh on write events, so we have to detect
        # frozen values explicitly.
        self._ds_last_value: float | None = None
        self._ds_last_change_at: datetime | None = None
        self._ds_last_change_room_temp: float | None = None
        self._ds_stale: bool = False

        self._decision_reason = "Starting up"
        self._last_room_temp: float | None = None
        self._last_error: float | None = None
        self._last_pushed_setpoint: float | None = None
        self._last_fan_tier: str | None = None

    # ------------------------------------------------------------------ lifecycle

    async def async_added_to_hass(self) -> None:
        await super().async_added_to_hass()
        self._started_at = dt_util.utcnow()

        last_state = await self.async_get_last_state()
        if last_state is not None:
            attrs = last_state.attributes
            low = attrs.get("heat_target", attrs.get("target_temp_low"))
            high = attrs.get("cool_target", attrs.get("target_temp_high"))
            saved = attrs.get("configured_targets")
            if saved is not None and saved != self._configured_targets:
                # The targets were edited in the options since the last state
                # was saved: the new options win over the restored values.
                low = high = None
            try:
                if low is not None and high is not None:
                    low_f = float(low)
                    high_f = float(high)
                    if low_f < high_f:
                        self._heat_target = low_f
                        self._cool_target = high_f
            except (ValueError, TypeError):
                _LOGGER.debug("Could not restore target temps from %s/%s", low, high)
            if last_state.state in (
                HVACMode.OFF,
                HVACMode.HEAT_COOL,
                HVACMode.HEAT,
                HVACMode.COOL,
            ):
                self._attr_hvac_mode = HVACMode(last_state.state)
            last_transition_str = attrs.get("last_transition")
            if last_transition_str:
                parsed = dt_util.parse_datetime(last_transition_str)
                if parsed is not None:
                    self._last_transition = parsed

            # Preserve the downstream sensor diagnostic across restarts. Old
            # overshoot values are intentionally not restored: this controller
            # never banks temperature past target.
            restored_bias = _as_float_attr(attrs.get("downstream_sensor_bias"))
            if restored_bias is not None:
                self._ds_bias_ema = restored_bias
            # The correction must survive an options reload: dropping it
            # would let a high-reading unit stop short again.
            self._bias_comp.restore(attrs.get("unit_bias_compensation"))
            self._thermal_learner.restore(attrs.get("thermal_learning"))
            if self._comfort_schedule:
                self._schedule.restore(attrs.get("comfort_schedule_state"))

        self._sched_heat, self._sched_cool = self._heat_target, self._cool_target

        tracked = [self._source_temp, self._downstream]
        if self._source_humidity:
            tracked.append(self._source_humidity)
        if self._outdoor_sensor:
            tracked.append(self._outdoor_sensor)
        if self._defrost_sensor:
            tracked.append(self._defrost_sensor)
        for schedule in (self._comfort_schedule, self._quiet_schedule):
            if schedule and schedule not in tracked:
                tracked.append(schedule)

        self.async_on_remove(
            async_track_state_change_event(
                self.hass, tracked, self._async_state_changed
            )
        )
        self.async_on_remove(
            async_track_time_interval(
                self.hass,
                self._async_tick,
                timedelta(seconds=self._tick_interval),
            )
        )
        self.async_on_remove(
            async_dispatcher_connect(
                self.hass,
                fan_limit_signal(self._entry_id),
                self._async_fan_limit_updated,
            )
        )

        if self._area_id:
            dev_reg = dr.async_get(self.hass)
            lookup = getattr(dev_reg, "async_get_device_by_identifier", None)
            if lookup is not None:
                # Home Assistant 2026.8+; async_get_device stops working in 2027.8.
                device = lookup((DOMAIN, self._entry_id), self._entry_id)
            else:
                device = dev_reg.async_get_device(
                    identifiers={(DOMAIN, self._entry_id)}
                )
            if device is not None and device.area_id != self._area_id:
                dev_reg.async_update_device(device.id, area_id=self._area_id)

        self.hass.async_create_task(self._async_control())

    # ------------------------------------------------------------------ properties

    @property
    def supported_features(self) -> ClimateEntityFeature:
        """Expose a single setpoint for heat/cool and a range otherwise."""
        temperature_feature = (
            ClimateEntityFeature.TARGET_TEMPERATURE
            if self._attr_hvac_mode in (HVACMode.HEAT, HVACMode.COOL)
            else ClimateEntityFeature.TARGET_TEMPERATURE_RANGE
        )
        return self._attr_supported_features | temperature_feature

    def _single_target(self) -> float | None:
        """The setpoint for the selected single-temperature mode."""
        if self._attr_hvac_mode == HVACMode.HEAT:
            return self._eff_heat
        if self._attr_hvac_mode == HVACMode.COOL:
            return self._eff_cool
        return None

    def _room_temperature(self) -> float | None:
        return _as_float(self.hass.states.get(self._source_temp))

    # Temperatures are reported in °F; Home Assistant converts them for display.
    if _NATIVE_TEMPERATURE_API:

        @property
        def native_target_temperature(self) -> float | None:
            return self._single_target()

        @property
        def native_current_temperature(self) -> float | None:
            return self._room_temperature()

        @property
        def native_target_temperature_low(self) -> float:
            return self._eff_heat

        @property
        def native_target_temperature_high(self) -> float:
            return self._eff_cool

    else:

        @property
        def target_temperature(self) -> float | None:
            return self._single_target()

        @property
        def current_temperature(self) -> float | None:
            return self._room_temperature()

        @property
        def target_temperature_low(self) -> float:
            return self._eff_heat

        @property
        def target_temperature_high(self) -> float:
            return self._eff_cool

    @property
    def current_humidity(self) -> float | None:
        if not self._source_humidity:
            return None
        return _as_float(self.hass.states.get(self._source_humidity))

    @property
    def min_temp(self) -> float:
        return self._downstream_limits()[0]

    @property
    def max_temp(self) -> float:
        return self._downstream_limits()[1]

    @property
    def fan_modes(self) -> list[str] | None:
        ds = self.hass.states.get(self._downstream)
        return ds.attributes.get(ATTR_FAN_MODES) if ds is not None else None

    def _compute_short_status(self) -> tuple[str, str]:
        """Return (status_text, mdi_icon) for the companion sensor.

        Designed to fit on a single dashboard line. Order matters: most
        specific / most actionable conditions win. All inputs are already
        tracked on self, so this is a pure derivation.
        """
        ds = self.hass.states.get(self._downstream)
        if ds is None or ds.state in (STATE_UNAVAILABLE, STATE_UNKNOWN):
            return "Waiting for downstream device", "mdi:lan-disconnect"
        expected = (
            self._active_mode.value
            if self._active_mode and self._attr_hvac_mode != HVACMode.OFF
            else "off"
        )
        if ds.state != expected:
            requested = {"cool": "Cooling", "heat": "Heating", "off": "Off"}[expected]
            return f"{requested} requested; device still {ds.state}", "mdi:timer-sand"
        if self._attr_hvac_mode == HVACMode.OFF:
            return "Off", "mdi:power"
        if self._emergency_active:
            return "Emergency (sensor lost)", "mdi:alert"

        room = self._last_room_temp
        if room is None:
            return "Waiting for room sensor", "mdi:thermometer-off"

        reason = self._decision_reason or ""
        if reason.startswith("Min cycle hold"):
            m = re.search(r"(\d+)s remain", reason)
            text = (
                f"Holding {m.group(1)}s (compressor protection)"
                if m
                else "Holding (compressor protection)"
            )
            return text, "mdi:timer-sand"

        if reason.startswith("SETTLING"):
            remaining = self._settling_remaining_s()
            return (
                f"Mixing air {remaining}s — demand satisfied",
                "mdi:timer-sand",
            )

        active = self._active_mode
        if active == HVACMode.HEAT and self._defrost.active:
            phase = "defrosting" if self._defrost.phase == "defrost" else "recovering"
            return (
                f"Heating → {self._eff_heat:.0f}°F (unit {phase}; holding)",
                "mdi:snowflake-melt",
            )
        if active in (HVACMode.HEAT, HVACMode.COOL):
            if active == HVACMode.HEAT:
                target = self._eff_heat
                bits = [f"Heating → {target:.0f}°F"]
                icon = "mdi:fire"
            else:
                target = self._eff_cool
                bits = [f"Cooling → {target:.0f}°F"]
                icon = "mdi:snowflake"
            settle_remaining = self._start_settle_remaining_s()
            if settle_remaining > 0:
                bits.append(f"(settling sensor {settle_remaining}s)")
                icon = "mdi:timer-sand-paused"
            extras: list[str] = []
            if self._ease_off.active:
                extras.append("easing off")
            if self._fan_limit_active():
                extras.append(f"fan ≤ {self._fan_limit_mode_value()}")
            if self._quiet_active and self._quiet_ladder:
                extras.append("quiet fan")
            period = self._schedule_label()
            if period:
                extras.append(period)
            if self._ds_stale:
                extras.append("ds sensor stale")
            if extras:
                bits.append("(" + ", ".join(extras) + ")")
                # Stalled-and-pushing gets a distinctive icon so it stands
                # out from a normal cycle on the dashboard; easing off alone
                # is the opposite, a deliberately gentle run.
                icon = (
                    "mdi:speedometer-slow"
                    if extras == ["easing off"]
                    or set(extras) <= {"easing off", "quiet fan", "setback",
                                       "early start", "hold"}
                    else "mdi:rocket-launch"
                )
            return " ".join(bits), icon

        # Idle inside the deadband — show how close we are to either edge
        # so the user can see the system is "watching" rather than asleep.
        near = 1.0
        period = self._schedule_label()
        suffix = f" ({period})" if period else ""
        if room <= self._eff_heat + near:
            gap = room - self._eff_heat
            return (
                f"Idle, {gap:+.1f}°F from heat start{suffix}",
                "mdi:thermometer-chevron-down",
            )
        if room >= self._eff_cool - near:
            gap = room - self._eff_cool
            return (
                f"Idle, {gap:+.1f}°F from cool start{suffix}",
                "mdi:thermometer-chevron-up",
            )

        return f"Idle{suffix}", "mdi:thermometer-check"

    @property
    def short_status(self) -> str:
        return self._compute_short_status()[0]

    @property
    def short_status_icon(self) -> str:
        return self._compute_short_status()[1]

    @property
    def extra_state_attributes(self) -> dict[str, Any]:
        status_text, status_icon = self._compute_short_status()
        return {
            "short_status": status_text,
            "short_status_icon": status_icon,
            "decision_reason": self._decision_reason + self._schedule_note(),
            "active_mode": self._active_mode.value if self._active_mode else None,
            "room_temperature": self._last_room_temp,
            "heat_target": self._heat_target,
            "cool_target": self._cool_target,
            "configured_targets": list(self._configured_targets),
            "effective_heat_target": self._eff_heat,
            "effective_cool_target": self._eff_cool,
            "comfort_schedule": self._comfort_schedule,
            "comfort_schedule_state": (
                self._schedule.as_dict() if self._comfort_schedule else None
            ),
            "quiet_schedule": self._quiet_schedule,
            "quiet_fan": (
                {
                    "active": self._quiet_active,
                    "fan_mode": self._quiet_fan_mode,
                    "max_fan_mode": self._quiet_max_fan_mode,
                    "ladder": list(self._quiet_ladder),
                    **self._quiet.as_dict(),
                }
                if self._quiet_schedule
                else None
            ),
            "deadband": self._deadband,
            "settling_time": self._settling_time,
            "settling_remaining_seconds": self._settling_remaining_s(),
            "settling_exit_reason": self._settling_exit_reason,
            "error_from_band": self._last_error,
            "filtered_room_temperature": self._filtered_room_temp,
            "room_temperature_slope_per_minute": (
                round(self._room_temp_slope, 4)
                if self._room_temp_slope is not None
                else None
            ),
            "projected_room_temperature_5m": self._projected_room_temp,
            "thermal_learning_confidence": round(self._learning_confidence, 2),
            "thermal_learning": self._thermal_learner.as_dict(),
            "pushed_setpoint": self._last_pushed_setpoint,
            "active_fan_tier": self._last_fan_tier,
            "setpoint_offset": self._offset,
            "recovery_max_offset": self._recovery_max_offset,
            "recovery_offset": round(self._recovery.applied, 2),
            "recovery_reason": self._recovery.reason,
            "fan_tiers": self._fan_tiers,
            "source_temp_sensor": self._source_temp,
            "source_humidity_sensor": self._source_humidity,
            "downstream_climate": self._downstream,
            "outdoor_temp_sensor": self._outdoor_sensor,
            "defrost_sensor": self._defrost_sensor,
            "defrost": self._defrost.as_dict(dt_util.utcnow()),
            "ease_off_active": self._ease_off.active,
            "ease_off_heat_below_outdoor": self._ease_off_heat_below,
            "ease_off_cool_above_outdoor": self._ease_off_cool_above,
            "emergency_enabled": self._emergency_enable,
            "emergency_active": self._emergency_active,
            "emergency_indoor_enabled": self._emergency_indoor_enable,
            "emergency_heat_below_indoor": self._emergency_heat_below_indoor,
            "emergency_cool_above_indoor": self._emergency_cool_above_indoor,
            "last_transition": self._last_transition.isoformat()
            if self._last_transition
            else None,
            "last_sent": dict(self._last_sent),
            "command_attempts": {
                key: count for key, (_, count) in self._command_attempts.items()
            },
            "fan_limit_mode": (
                self._fan_limit_mode_value() if self._fan_limit_active() else None
            ),
            "fan_limit_until": (
                self._fan_limit_until_value().isoformat()
                if self._fan_limit_active() and self._fan_limit_until_value()
                else None
            ),
            "fan_limit_remaining_minutes": self._fan_limit_remaining_minutes(),
            "downstream_sensor_bias": (
                round(self._ds_bias_ema, 2) if self._ds_bias_ema is not None else None
            ),
            "downstream_sensor_stale": self._ds_stale,
            "unit_bias_compensation": self._bias_comp.as_dict(),
            "fan_stall_boost": self._fan_stall.as_dict(),
            "downstream_sensor_age_s": (
                int((dt_util.utcnow() - self._ds_last_change_at).total_seconds())
                if self._ds_last_change_at
                else None
            ),
            "recent_heat_starts": [
                t.isoformat() for t in self._cycle_starts[HVACMode.HEAT]
            ],
            "recent_cool_starts": [
                t.isoformat() for t in self._cycle_starts[HVACMode.COOL]
            ],
        }

    # ------------------------------------------------------------------ user commands

    async def async_set_temperature(self, **kwargs: Any) -> None:
        low = kwargs.get("target_temp_low")
        high = kwargs.get("target_temp_high")
        single = kwargs.get(ATTR_TEMPERATURE)
        hvac_mode = kwargs.get(ATTR_HVAC_MODE)
        effective_mode = hvac_mode or self._attr_hvac_mode

        # Compute proposed targets without mutating self yet — that way an
        # invalid range leaves the entity in its previous good state.
        new_heat = self._eff_heat
        new_cool = self._eff_cool
        if low is not None:
            new_heat = float(low)
        if high is not None:
            new_cool = float(high)
        if single is not None and low is None and high is None:
            if effective_mode == HVACMode.HEAT:
                new_heat = float(single)
            elif effective_mode == HVACMode.COOL:
                new_cool = float(single)
            else:
                mid = float(single)
                half = (new_cool - new_heat) / 2 or 2.5
                new_heat = mid - half
                new_cool = mid + half

        if new_heat >= new_cool:
            _LOGGER.warning(
                "Invalid target range (heat %.1f >= cool %.1f), ignoring",
                new_heat,
                new_cool,
            )
            return

        if (
            new_heat != self._eff_heat
            or new_cool != self._eff_cool
            or (hvac_mode is not None and hvac_mode != self._attr_hvac_mode)
        ):
            self._recovery.reset("targets or mode changed")
        if hvac_mode is not None:
            self._attr_hvac_mode = hvac_mode
        if self._schedule_overrides_base():
            # Outside plain comfort hours a manual change is a hold until the
            # schedule next changes; the normal targets stay as they are.
            state = self.hass.states.get(self._comfort_schedule)
            self._schedule.set_hold(
                new_heat,
                new_cool,
                schedule_state=state.state if state is not None else None,
                next_event=self._schedule_next_event(state),
            )
        else:
            self._heat_target = new_heat
            self._cool_target = new_cool
        self._sched_heat = new_heat
        self._sched_cool = new_cool

        self.async_write_ha_state()
        await self._async_control()

    async def async_set_hvac_mode(self, hvac_mode: HVACMode) -> None:
        async with self._control_lock:
            if hvac_mode != self._attr_hvac_mode:
                self._recovery.reset("mode changed")
            self._attr_hvac_mode = hvac_mode
            if hvac_mode == HVACMode.OFF:
                await self._async_stop_downstream()
                self._active_mode = None
                self._attr_hvac_action = HVACAction.OFF
            elif (
                self._active_mode == HVACMode.COOL and hvac_mode == HVACMode.HEAT
            ) or (self._active_mode == HVACMode.HEAT and hvac_mode == HVACMode.COOL):
                await self._async_stop_downstream()
                self._active_mode = None
            self.async_write_ha_state()
            await self._async_control_locked()

    async def async_set_fan_mode(self, fan_mode: str) -> None:
        ds_state = self.hass.states.get(self._downstream)
        available = ds_state.attributes.get(ATTR_FAN_MODES) or [] if ds_state else []
        fan_mode = self._cap_fan_mode(fan_mode, available)
        await self.hass.services.async_call(
            "climate",
            "set_fan_mode",
            {"entity_id": self._downstream, "fan_mode": fan_mode},
            blocking=False,
        )
        self._attr_fan_mode = fan_mode
        self.async_write_ha_state()

    async def async_turn_off(self) -> None:
        await self.async_set_hvac_mode(HVACMode.OFF)

    async def async_turn_on(self) -> None:
        await self.async_set_hvac_mode(HVACMode.HEAT_COOL)

    # ------------------------------------------------------------------ event hooks

    @callback
    def _async_state_changed(self, event: Event) -> None:
        if event.data.get("entity_id") == self._downstream:
            state = event.data.get("new_state")
            if state is None or state.state in (STATE_UNAVAILABLE, STATE_UNKNOWN):
                self._downstream_disconnected = True
                self._thermal_learner.reset_observation()
        self.hass.async_create_task(self._async_control())

    @callback
    def _async_fan_limit_updated(self) -> None:
        """Apply a dashboard fan-limit change without reloading the entity."""
        self.hass.async_create_task(self._async_control())

    async def _async_tick(self, _now: datetime) -> None:
        await self._async_control()

    # ------------------------------------------------------------------ control core

    async def _async_control(self) -> None:
        """Serialize control passes triggered by state changes and the timer."""
        async with self._control_lock:
            await self._async_control_locked()

    async def _async_control_locked(self) -> None:
        """Run one control pass while holding the control lock."""
        ds_state = self.hass.states.get(self._downstream)
        if ds_state is None or ds_state.state in (STATE_UNAVAILABLE, STATE_UNKNOWN):
            self._downstream_disconnected = True
            self._emergency_indoor_mode = None
            self._recovery.reset("downstream unavailable")
            self._thermal_learner.reset_observation()
            self._attr_hvac_action = HVACAction.IDLE
            self._decision_reason = (
                f"Downstream climate {self._downstream} unavailable; holding"
            )
            _LOGGER.warning(
                "Downstream climate %s unavailable; skipping tick", self._downstream
            )
            self.async_write_ha_state()
            return

        if self._downstream_disconnected:
            self._last_sent.clear()
            self._command_attempts.clear()
            self._downstream_disconnected = False

        if self._attr_hvac_mode == HVACMode.OFF:
            self._emergency_indoor_mode = None
            await self._async_stop_downstream()
            self._thermal_learner.reset_observation()
            self._defrost.reset()
            self._decision_reason = "Virtual device is OFF"
            self._attr_hvac_action = HVACAction.OFF
            self.async_write_ha_state()
            return

        allow_heat = self._attr_hvac_mode in (HVACMode.HEAT_COOL, HVACMode.HEAT)
        allow_cool = self._attr_hvac_mode in (HVACMode.HEAT_COOL, HVACMode.COOL)

        # Track defrost before anything consumes the unit's readings: the
        # indoor coil runs cold in reverse cycle, so the unit sensor, room
        # trend and delivered heat are all temporarily meaningless.
        self._defrost.update(
            dt_util.utcnow(),
            heating=ds_state.state == HVACMode.HEAT.value,
            sensor_on=self._defrost_sensor_on(),
            hvac_action=ds_state.attributes.get("hvac_action"),
            unit_temp=_as_float_attr(ds_state.attributes.get("current_temperature")),
        )

        room_temp = self._room_temperature()
        self._last_room_temp = room_temp

        # Treat the room sensor as lost if it has no value, hasn't reported
        # in over an hour (integration down), or has been reporting the
        # exact same value for 12+ hours (sensor likely offline but the
        # integration is still echoing the last reading — X-Sense does this).
        sensor_issue: str | None = None
        if room_temp is None:
            sensor_issue = "unavailable"
        else:
            room_state = self.hass.states.get(self._source_temp)
            if room_state is not None:
                now_utc = dt_util.utcnow()
                if self._room_sensor_stale_s > 0:
                    # Identical readings refresh last_reported, not last_updated.
                    # Keep the latter as a fallback for older HA State objects.
                    last_reported = getattr(
                        room_state, "last_reported", room_state.last_updated
                    )
                    age = (now_utc - last_reported).total_seconds()
                    if age > self._room_sensor_stale_s:
                        sensor_issue = f"stale (no report for >{self._room_sensor_stale_s // 60}min)"
                if sensor_issue is None and self._room_sensor_stuck_s > 0:
                    stuck_age = (now_utc - room_state.last_changed).total_seconds()
                    if stuck_age > self._room_sensor_stuck_s:
                        sensor_issue = f"stuck (value unchanged for >{self._room_sensor_stuck_s // 3600}h)"

        if sensor_issue == "unavailable" and self._started_at is not None:
            since_start = (dt_util.utcnow() - self._started_at).total_seconds()
            if 0 <= since_start < EMERGENCY_STARTUP_GRACE_S:
                # Sensors load in any order after a restart; leave the
                # downstream as it is until the room sensor has had a chance.
                self._decision_reason = (
                    f"Waiting for room sensor {self._source_temp} after startup "
                    f"({EMERGENCY_STARTUP_GRACE_S - int(since_start)}s before "
                    "emergency fallback); downstream unchanged."
                )
                self.async_write_ha_state()
                return

        if sensor_issue is not None:
            self._recovery.reset("room sensor " + sensor_issue)
            self._thermal_learner.reset_observation()
            await self._async_handle_room_sensor_lost(
                ds_state, allow_heat, allow_cool, sensor_issue=sensor_issue
            )
            return

        self._emergency_active = False
        self._emergency_indoor_mode = None

        # Keep a short, de-duplicated history from the real room sensor.  The
        # median filters single-sample spikes and the fitted slope lets us stop
        # before a lagging remote sensor carries the room through the target.
        room_state = self.hass.states.get(self._source_temp)
        if room_state is not None:
            self._temperature_tracker.add(room_state.last_changed, room_temp)
        estimate = self._temperature_tracker.estimate()
        control_temp = estimate.filtered if estimate is not None else room_temp
        self._filtered_room_temp = round(control_temp, 2)
        self._room_temp_slope = (
            estimate.slope_per_minute if estimate is not None else None
        )
        self._projected_room_temp = round(
            estimate.projected_5m if estimate is not None else control_temp, 2
        )
        now = dt_util.utcnow()
        outdoor_temp = self._outdoor_temperature()
        self._update_effective_targets(
            now, control_temp, outdoor_temp, allow_heat, allow_cool
        )
        self._quiet_active = self._quiet_on()
        expected = self._active_mode.value if self._active_mode else "off"
        if self._defrost.active:
            # Defrost and coil recovery say nothing about delivered heat.
            self._thermal_learner.reset_observation()
        elif ds_state.state == expected:
            self._thermal_learner.observe(
                now,
                control_temp,
                self._active_mode.value if self._active_mode else None,
                ds_state.attributes.get(ATTR_FAN_MODE) if self._active_mode else None,
                outdoor_temp,
            )
        else:
            # Do not bridge an unconfirmed interval with a later valid sample.
            self._thermal_learner.reset_observation()

        desired: HVACMode | None = self._active_mode
        transition_reason: str | None = None

        if desired is None:
            # Idle: decide whether to start a cycle.
            settling_remaining = self._settling_remaining_s()
            if allow_cool and control_temp > self._eff_cool + self._deadband:
                if settling_remaining:
                    self._settle_until = None
                    self._settling_exit_reason = (
                        f"cooling demand returned at {control_temp:.1f}°F, above "
                        f"{self._eff_cool + self._deadband:.1f}°F threshold"
                    )
                desired = HVACMode.COOL
                transition_reason = (
                    f"Starting COOL: filtered room {control_temp:.1f}°F > "
                    "cool_target + deadband "
                    f"({self._eff_cool:.1f} + {self._deadband:.1f} = "
                    f"{self._eff_cool + self._deadband:.1f}°F)"
                )
            elif allow_heat and control_temp < self._eff_heat - self._deadband:
                if settling_remaining:
                    self._settle_until = None
                    self._settling_exit_reason = (
                        f"heating demand returned at {control_temp:.1f}°F, below "
                        f"{self._eff_heat - self._deadband:.1f}°F threshold"
                    )
                desired = HVACMode.HEAT
                transition_reason = (
                    f"Starting HEAT: filtered room {control_temp:.1f}°F < "
                    "heat_target − deadband "
                    f"({self._eff_heat:.1f} − {self._deadband:.1f} = "
                    f"{self._eff_heat - self._deadband:.1f}°F)"
                )
            elif settling_remaining:
                self._decision_reason = (
                    f"SETTLING: mixing room air for up to {settling_remaining}s; "
                    "heating and cooling demand remain satisfied"
                )
            else:
                self._decision_reason = (
                    f"IDLE: filtered room {control_temp:.1f}°F is inside target band "
                    f"{self._eff_heat:.1f}–{self._eff_cool:.1f}°F "
                    f"(start thresholds <{self._eff_heat - self._deadband:.1f} "
                    f"or >{self._eff_cool + self._deadband:.1f})"
                )
        elif desired in (HVACMode.HEAT, HVACMode.COOL):
            # Running: use trajectory-aware cutoff.  We never deliberately
            # bank heat/cold beyond the target merely to lengthen an off
            # period; that behavior was the main source of large sawteeth.
            # The one exception is ease-off in extreme weather, which keeps
            # a gentle run going and is bounded to 0.5°F past target.
            stop_at = (
                self._eff_cool if desired == HVACMode.COOL else self._eff_heat
            )
            projected, self._learning_confidence = self._thermal_learner.project(
                current=control_temp,
                mode=desired.value,
                fan_mode=self._last_fan_tier,
                live_slope=estimate.slope_per_minute if estimate is not None else None,
                outdoor_temperature=outdoor_temp,
            )
            self._projected_room_temp = round(projected, 2)
            stopped, stop_reason = confidence_aware_stop(
                cooling=desired == HVACMode.COOL,
                current=control_temp,
                projected=projected,
                target=stop_at,
                confidence=self._learning_confidence,
                slope_per_minute=(
                    estimate.slope_per_minute if estimate is not None else None
                ),
            )
            if stopped and ease_off_eligible(
                desired.value,
                outdoor_temp,
                self._ease_off_heat_below,
                self._ease_off_cool_above,
            ):
                # Extreme weather: the unit needs long runs to hold target,
                # so stopping here only starts a sawtooth. Lower demand and
                # keep running unless the room runs clearly past target.
                measured_reached = (
                    control_temp <= stop_at
                    if desired == HVACMode.COOL
                    else control_temp >= stop_at
                )
                if not measured_reached or self._start_settle_remaining_s() > 0:
                    # Only the projection says stop (or the start-up plume
                    # may be fooling the sensor): keep normal demand rather
                    # than cut it while the room is still short.
                    stopped, ease_reason = False, "projected stop ignored"
                    self._ease_off.reset()
                else:
                    stopped, ease_reason = self._ease_off.decide(
                        now,
                        cooling=desired == HVACMode.COOL,
                        current=control_temp,
                        target=stop_at,
                    )
                if not self._ease_off.active and not stopped:
                    transition_reason = (
                        f"{desired.value.upper()}: projected stop ignored in "
                        f"ease-off weather (outdoor {outdoor_temp:.0f}°F); "
                        "continuing until the room reaches target"
                    )
                elif stopped:
                    stop_reason = ease_reason
                else:
                    transition_reason = (
                        f"{desired.value.upper()}: reached {stop_at:.1f}°F with "
                        f"outdoor {outdoor_temp:.0f}°F beyond the ease-off "
                        f"threshold; {ease_reason}"
                    )
            elif not stopped:
                # Back below target (or outdoor no longer qualifies with the
                # room short of target): resume normal demand.
                self._ease_off.reset()
            # Suppress the stop check during the post-start sensor-settle
            # window: the downstream blower can spike a nearby room sensor
            # 3-5°F within the first minute or two of running, which would
            # otherwise satisfy stop_at instantly and shut the cycle down
            # before the room mass actually moves.
            settle_remaining = self._start_settle_remaining_s()
            clearly_past = (
                control_temp <= stop_at - 0.5
                if desired == HVACMode.COOL
                else control_temp >= stop_at + 0.5
            )
            if stopped and self._defrost.active and not clearly_past:
                # Cold coil air can swing the room sensor either way; make no
                # marginal stop decision until heat is delivered again.
                stopped = False
                transition_reason = (
                    f"{desired.value.upper()}: stop condition met during "
                    "defrost or coil recovery; holding until it ends"
                )
            if stopped and settle_remaining > 0:
                stopped = False
                transition_reason = (
                    f"{desired.value.upper()}: projected room "
                    f"{projected:.1f}°F has reached stop {stop_at:.1f}°F, "
                    "but holding for "
                    f"{settle_remaining}s of sensor-settle window "
                    f"({self._start_measurement_delay}s)"
                )
            if stopped:
                transition_reason = (
                    f"Ending {desired.value.upper()}: filtered room "
                    f"{control_temp:.1f}°F, projected {projected:.1f}°F "
                    f"reached stop {stop_at:.1f}°F ({stop_reason})"
                )
                desired = None

        # Minimum cycle time gate — only blocks turning ON (idle → active or
        # switching between active modes). Turning OFF is always allowed.
        remaining = self._transition_hold_remaining(desired)
        if remaining:
            transition_reason = (
                f"Min cycle hold: wanted to start {desired.value} but "
                f"{remaining}s remain of min_cycle_time ({self._min_cycle}s)"
            )
            desired = self._active_mode
            # The idle-branch early return below would otherwise leave
            # decision_reason stale; surface the hold reason now.
            if desired is None:
                self._decision_reason = transition_reason

        if desired != self._active_mode:
            if self._active_mode is None and desired is not None:
                self._record_cycle_start(desired)
            self._active_mode = desired
            self._last_transition = dt_util.utcnow()
            if desired is None:
                await self._async_stop_downstream()
                self._settle_until = dt_util.utcnow() + timedelta(
                    seconds=self._settling_time
                )
                self._settling_exit_reason = None
                self._attr_hvac_action = HVACAction.IDLE
                self._last_error = 0.0
                self._last_pushed_setpoint = None
                self._last_fan_tier = None
                self._fan_stall.reset("stopped")
                self._quiet.reset("idle")
                self._decision_reason = (
                    f"{transition_reason or 'Stopped'}. "
                    f"Will settle for {self._settling_time}s."
                )
                self.async_write_ha_state()
                return

        if self._active_mode is None:
            self._attr_hvac_action = HVACAction.IDLE
            self._learning_confidence = 0.0
            self._last_error = 0.0
            self._last_pushed_setpoint = None
            self._last_fan_tier = None
            self._fan_stall.reset("off")
            self._quiet.reset("idle")
            await self._async_stop_downstream()
            if ds_state.state != "off":
                self._decision_reason = (
                    f"OFF requested; downstream still {ds_state.state}. "
                    f"{self._decision_reason}"
                )
            self.async_write_ha_state()
            return

        reason = await self._async_drive_active(
            control_temp, self._active_mode, ds_state
        )
        self._decision_reason = (
            f"{transition_reason}. {reason}" if transition_reason else reason
        )
        self._report_requested_action(self._active_mode)
        self.async_write_ha_state()

    # ------------------------------------------------------------------ cycle tracking

    def _start_settle_remaining_s(self) -> int:
        """Seconds left in the post-start sensor-settle window, or 0."""
        if (
            self._active_mode not in (HVACMode.HEAT, HVACMode.COOL)
            or self._last_transition is None
            or self._start_measurement_delay <= 0
        ):
            return 0
        elapsed = (dt_util.utcnow() - self._last_transition).total_seconds()
        remaining = self._start_measurement_delay - elapsed
        return int(remaining) if remaining > 0 else 0

    def _record_cycle_start(self, mode: HVACMode) -> None:
        """Log a cycle start and reset per-cycle actuator state."""
        self._recovery.reset("new cycle")
        if mode not in self._cycle_starts:
            return
        now = dt_util.utcnow()
        history = self._cycle_starts[mode]
        history.append(now)
        if len(history) > CYCLE_HISTORY:
            del history[:-CYCLE_HISTORY]

    # ------------------------------------------------------------------ room sensor lost

    def _indoor_emergency_guard(self, ds_state: State) -> HVACMode | None:
        """Use the unit reading only as a coarse guard, never as room feedback."""
        if self._defrost.active:
            # The unit reading plunges with the cold coil; keep the last
            # decision rather than react to it.
            return self._emergency_indoor_mode
        indoor = _as_float_attr(ds_state.attributes.get("current_temperature"))
        reported = getattr(ds_state, "last_reported", ds_state.last_updated)
        age = (dt_util.utcnow() - reported).total_seconds()
        if (
            not self._emergency_indoor_enable
            or indoor is None
            or not math.isfinite(indoor)
            or age < 0
            or age > DEFAULT_ROOM_SENSOR_STALE_MINUTES * 60
        ):
            self._emergency_indoor_mode = None
            return None

        heat_below = self._emergency_heat_below_indoor
        cool_above = self._emergency_cool_above_indoor
        if indoor <= heat_below:
            self._emergency_indoor_mode = HVACMode.HEAT
        elif indoor >= cool_above:
            self._emergency_indoor_mode = HVACMode.COOL
        elif (
            self._emergency_indoor_mode == HVACMode.HEAT
            and indoor >= heat_below + EMERGENCY_INDOOR_HYSTERESIS
        ) or (
            self._emergency_indoor_mode == HVACMode.COOL
            and indoor <= cool_above - EMERGENCY_INDOOR_HYSTERESIS
        ):
            self._emergency_indoor_mode = None
        return self._emergency_indoor_mode

    async def _async_handle_room_sensor_lost(
        self,
        ds_state: State,
        allow_heat: bool,
        allow_cool: bool,
        sensor_issue: str = "unavailable",
    ) -> None:
        """Emergency fallback when the room sensor is unavailable, stale, or stuck."""
        was_emergency = self._emergency_active

        if not self._emergency_enable:
            self._emergency_indoor_mode = None
            if not was_emergency and self._active_mode is not None:
                _LOGGER.warning(
                    "Source temp sensor %s %s and emergency mode "
                    "disabled; turning downstream off",
                    self._source_temp,
                    sensor_issue,
                )
            await self._async_go_idle()
            self._decision_reason = (
                f"Room sensor {self._source_temp} {sensor_issue} and emergency "
                "mode is disabled; downstream turned off for safety."
            )
            self.async_write_ha_state()
            return

        outdoor_temp = self._outdoor_temperature()

        desired: HVACMode | None = None
        guard_mode = self._indoor_emergency_guard(ds_state)
        trigger = ""
        if (
            guard_mode is not None
            and outdoor_temp is not None
            and math.isfinite(outdoor_temp)
            and (
                (
                    guard_mode == HVACMode.COOL
                    and outdoor_temp < EMERGENCY_GUARD_COOL_MIN_OUTDOOR
                )
                or (
                    guard_mode == HVACMode.HEAT
                    and outdoor_temp > EMERGENCY_GUARD_HEAT_MAX_OUTDOOR
                )
            )
        ):
            # The unit's reading disagrees with the weather (e.g. a warm coil
            # after heating); fall back to the outdoor thresholds alone.
            trigger = (
                f"unit indoor reading ignored ({guard_mode.value} implausible at "
                f"{outdoor_temp:.1f}°F outdoor); "
            )
            guard_mode = None
        if guard_mode is not None:
            # An indoor guard takes priority even if the outdoor sensor disagrees.
            # Never command the opposite mode when the selected mode forbids it.
            indoor = float(ds_state.attributes["current_temperature"])
            trigger = f"unit indoor safety guard ({indoor:.1f}°F; reading may be biased)"
            if (guard_mode == HVACMode.HEAT and allow_heat) or (
                guard_mode == HVACMode.COOL and allow_cool
            ):
                desired = guard_mode
            else:
                trigger += "; required mode is not enabled"
        elif outdoor_temp is not None and math.isfinite(outdoor_temp):
            if allow_heat and outdoor_temp < self._emergency_heat_below:
                desired = HVACMode.HEAT
            elif allow_cool and outdoor_temp > self._emergency_cool_above:
                desired = HVACMode.COOL
            trigger += f"outdoor fallback ({outdoor_temp:.1f}°F)"

        if desired is None:
            if not was_emergency:
                _LOGGER.warning(
                    "Source temp sensor %s %s; emergency conditions "
                    "not met (outdoor=%s), turning downstream off",
                    self._source_temp,
                    sensor_issue,
                    outdoor_temp,
                )
            await self._async_go_idle()
            outdoor_str = (
                f"{outdoor_temp:.1f}°F" if outdoor_temp is not None else "unavailable"
            )
            self._decision_reason = (
                f"EMERGENCY STANDBY: room sensor {self._source_temp} "
                f"{sensor_issue}, outdoor {outdoor_str}. "
                f"{trigger or 'No usable emergency trigger'}; downstream off."
            )
            self.async_write_ha_state()
            return

        # Apply min-cycle gate to emergency transitions too — only on turn-on.
        remaining = self._transition_hold_remaining(desired)
        if remaining:
            # Do not continue the opposite mode during a safety-driven reversal.
            await self._async_go_idle()
            self._decision_reason = (
                f"Min cycle hold: {trigger} requests {desired.value}, "
                f"but {remaining}s remain of min_cycle_time ({self._min_cycle}s)."
            )
            self.async_write_ha_state()
            return

        if desired != self._active_mode:
            self._active_mode = desired
            self._last_transition = dt_util.utcnow()

        self._emergency_active = True
        if not was_emergency:
            _LOGGER.warning(
                "EMERGENCY mode active: room sensor %s %s, "
                "outdoor=%.1f, driving downstream in %s",
                self._source_temp,
                sensor_issue,
                outdoor_temp if outdoor_temp is not None else float("nan"),
                desired,
            )

        setpoint = (
            self._emergency_cool_setpoint
            if desired == HVACMode.COOL
            else self._emergency_heat_setpoint
        )
        await self._async_send(ds_state, desired, setpoint, self._emergency_fan_mode)

        self._last_error = None
        self._last_pushed_setpoint = setpoint
        self._last_fan_tier = self._emergency_fan_mode

        self._decision_reason = (
            f"EMERGENCY {desired.value.upper()}: room sensor "
            f"{self._source_temp} {sensor_issue}; {trigger}. "
            "Driving downstream at fixed emergency setpoint."
        )

        emergency_reason = self._decision_reason
        self._report_requested_action(desired)
        if self._decision_reason != emergency_reason:
            self._decision_reason = emergency_reason + " " + self._decision_reason
        self.async_write_ha_state()

    # ------------------------------------------------------------------ downstream drive

    async def _async_drive_active(
        self, room_temp: float, mode: HVACMode, ds_state: State
    ) -> str:
        """Compute and send a normal (sensor-driven) downstream command."""
        ds_min, ds_max, ds_step = self._downstream_limits(ds_state)

        # ---- Bias EMA: track how much the unit's own sensor disagrees
        # with the room sensor for diagnostics only.
        # Skip the EMA update when the downstream sensor is stale
        # (frozen value while the room has clearly moved).
        now = dt_util.utcnow()
        ds_current = _as_float_attr(ds_state.attributes.get("current_temperature"))
        ds_stale = False
        if ds_current is not None:
            if self._ds_last_value is None or ds_current != self._ds_last_value:
                # Fresh value — record and clear staleness.
                self._ds_last_value = ds_current
                self._ds_last_change_at = now
                self._ds_last_change_room_temp = room_temp
            else:
                # Same value as last time — check if it's been stuck
                # while the room moved meaningfully.
                age = (
                    (now - self._ds_last_change_at).total_seconds()
                    if self._ds_last_change_at
                    else 0.0
                )
                baseline = self._ds_last_change_room_temp
                room_delta = abs(room_temp - baseline) if baseline is not None else 0.0
                if age > BIAS_STALE_AFTER_S and room_delta > BIAS_STALE_ROOM_DELTA:
                    ds_stale = True

            if not ds_stale and not self._defrost.active:
                raw_bias = ds_current - room_temp
                if self._ds_bias_ema is None:
                    self._ds_bias_ema = raw_bias
                else:
                    self._ds_bias_ema = (
                        BIAS_EMA_ALPHA * raw_bias
                        + (1 - BIAS_EMA_ALPHA) * self._ds_bias_ema
                    )
        self._ds_stale = ds_stale

        easing = self._ease_off.active
        if mode == HVACMode.COOL:
            error = max(0.0, room_temp - self._eff_cool)
            active_offset = gentle_setpoint_offset(error, self._offset)
            if easing:
                active_offset = min(active_offset, EASE_OFF_OFFSET)
            raw_setpoint = self._eff_cool - active_offset
        else:
            error = max(0.0, self._eff_heat - room_temp)
            active_offset = gentle_setpoint_offset(error, self._offset)
            if easing:
                active_offset = min(active_offset, EASE_OFF_OFFSET)
            raw_setpoint = self._eff_heat + active_offset

        # Correct for a unit sensor that misreads the room, so the unit's own
        # thermostat sees the room's real shortfall. Only running, fresh,
        # non-defrost readings after the start settle count.
        target = self._eff_cool if mode == HVACMode.COOL else self._eff_heat
        bias_adjust = self._bias_comp.update(
            now,
            mode=mode.value,
            room=room_temp,
            target=target,
            unit_temp=ds_current,
            unit_setpoint=_as_float_attr(ds_state.attributes.get(ATTR_TEMPERATURE)),
            unit_action=ds_state.attributes.get("hvac_action"),
            eligible=(
                not ds_stale
                and not self._defrost.active
                and ds_state.state == mode.value
                and self._start_settle_remaining_s() == 0
            ),
        )
        raw_setpoint += bias_adjust

        # Only observe confirmed normal operation after the startup settle
        # window. Clip the accumulator to actuator headroom to avoid windup.
        headroom = (
            raw_setpoint - ds_min if mode == HVACMode.COOL else ds_max - raw_setpoint
        )
        defrost_hold = self._defrost.active
        if defrost_hold:
            # A defrost is a pause, not a shortfall: neither count it toward
            # a boost nor reset what was already earned.
            recovery = self._recovery.hold(now, "holding through defrost")
        else:
            recovery = self._recovery.update(
                now,
                mode=mode.value,
                target=target,
                current=room_temp,
                max_offset=min(self._recovery_max_offset, max(0.0, headroom)),
                delay_minutes=self._recovery_delay,
                confirmed=(
                    ds_state.state == mode.value
                    and self._start_settle_remaining_s() == 0
                ),
            )
        raw_setpoint += -recovery if mode == HVACMode.COOL else recovery
        setpoint = self._clamp(raw_setpoint, ds_min, ds_max, ds_step)
        available_fan = ds_state.attributes.get(ATTR_FAN_MODES) or []

        ladder = self._build_quiet_ladder(available_fan) if self._quiet_active else []
        self._quiet_ladder = ladder
        quiet = bool(ladder)
        if quiet:
            # Quiet hours: the quietest fan, raised one level at a time only
            # while the room falls behind. This replaces the tiers, the stall
            # step-up and the post-defrost boost; the setpoint levers (offset,
            # unit-sensor correction, recovery) still work as usual.
            fan_boost = False
            stall_level = 0
            self._fan_stall.reset("quiet hours")
            quiet_level = self._quiet.update(
                now,
                mode=mode.value,
                room=room_temp,
                target=target,
                running=(
                    ds_state.state == mode.value
                    and self._start_settle_remaining_s() == 0
                ),
                hold=defrost_hold,
                max_level=len(ladder) - 1,
            )
            fan_mode = ladder[0] if easing else ladder[quiet_level]
        else:
            if self._quiet.level or self._quiet.reason != "idle":
                self._quiet.reset("idle")
            fan_boost = not defrost_hold and not easing and self._defrost.fan_boost(now)
            fan_error = 0.0 if easing else error
            # When the setpoint can rise no further and the room has stalled short
            # of target, airflow is the remaining lever: step the fan up, never
            # into turbo. The push is spent when the engaged unit-sensor correction
            # is fully applied with recovery within 0.5°F of its maximum (it moves
            # in small steps with room progress), or at the unit limit.
            at_limit = setpoint >= ds_max if mode == HVACMode.HEAT else setpoint <= ds_min
            push_exhausted = not easing and (
                at_limit
                or (
                    self._bias_comp.exhausted(mode.value)
                    and self._recovery.applied >= self._recovery_max_offset - 0.5
                )
            )
            stall_level = self._fan_stall.update(
                now,
                mode=mode.value,
                room=room_temp,
                target=target,
                push_exhausted=push_exhausted,
                running=(
                    ds_state.state == mode.value
                    and self._start_settle_remaining_s() == 0
                ),
                hold=defrost_hold,
                max_level=self._fan_steps_below_turbo(fan_error, available_fan),
            )
            # Easing off runs the lowest tier: the room is at target and the aim
            # is the gentlest continuous output, not recovery.
            fan_mode = self._pick_fan_mode(
                fan_error,
                available_fan,
                tier_bump=max(1 if fan_boost else 0, stall_level),
            )
        drive_key = (
            mode,
            self._eff_cool if mode == HVACMode.COOL else self._eff_heat,
        )
        if (
            self._defrost.phase == "defrost"
            and self._last_pushed_setpoint is not None
            and self._last_drive_key == drive_key
        ):
            # The indoor fan is stopped and the room drop is not the room's:
            # keep the pre-defrost command instead of escalating mid-defrost.
            # Coil recovery is excluded so heat ramps as soon as it resumes,
            # and a target or mode change always takes effect.
            setpoint = self._last_pushed_setpoint
            fan_mode = self._last_fan_tier or fan_mode
        fan_mode = self._cap_fan_mode(fan_mode, available_fan)
        self._last_drive_key = drive_key

        self._last_error = error
        self._last_pushed_setpoint = setpoint
        self._last_fan_tier = fan_mode

        await self._async_send(ds_state, mode, setpoint, fan_mode)

        if mode == HVACMode.COOL:
            target_label = f"cool_target {self._eff_cool:.1f}°F"
            stop_label = f"will stop at {self._eff_cool:.1f}°F"
            offset_sign = "−"
        else:
            target_label = f"heat_target {self._eff_heat:.1f}°F"
            stop_label = f"will stop at {self._eff_heat:.1f}°F"
            offset_sign = "+"

        bias_note = ""
        if self._ds_bias_ema is not None:
            stale_marker = " STALE" if self._ds_stale else ""
            bias_note = (
                f" Unit sensor bias {self._ds_bias_ema:+.1f}°F{stale_marker};"
                f" setpoint correction {bias_adjust:+.1f}°F"
                f" ({self._bias_comp.reason})."
            )
        elif ds_current is None:
            bias_note = " Unit sensor not reported."
        trend_note = ""
        if self._room_temp_slope is not None:
            trend_note = (
                f" Trend {self._room_temp_slope:+.3f}°F/min; "
                f"5m projection {self._projected_room_temp:.1f}°F."
            )
        limit_note = (
            f" Temporary fan limit: ≤{self._fan_limit_mode_value()}."
            if self._fan_limit_active()
            else ""
        )
        if defrost_hold:
            stage = (
                "in progress" if self._defrost.phase == "defrost" else "coil recovery"
            )
            held = (
                "holding setpoint, fan, recovery and learning"
                if stage == "in progress"
                else "pausing recovery and learning"
            )
            limit_note += f" Unit defrost ({stage}): {held}."
        elif fan_boost:
            limit_note += " Post-defrost fan boost (+1 tier)."
        if quiet:
            limit_note += (
                f" Quiet fan hours: {fan_mode} (level {self._quiet.level} of "
                f"{len(ladder) - 1}; {self._quiet.reason})."
            )
        if stall_level or self._fan_stall.reason.startswith("watching"):
            limit_note += f" Stall fan step +{stall_level} ({self._fan_stall.reason})."
        if easing:
            limit_note += (
                " Easing off (extreme outdoor temperature): reduced offset and"
                " lowest fan instead of stopping."
            )

        return (
            f"{mode.value.upper()}ING: room {room_temp:.1f}°F, {target_label}, "
            f"error {error:.1f}°F. Pushing downstream setpoint to "
            f"{setpoint:.0f}°F (target {offset_sign} {active_offset:.1f}°F "
            f"gentle offset {bias_adjust:+.1f}°F unit-sensor correction, "
            f"clamped to {ds_min:.0f}–{ds_max:.0f}). "
            f"Recovery {offset_sign}{recovery:.1f}°F ({self._recovery.reason}). "
            f"Fan tier: {fan_mode or 'n/a'}.{bias_note}{trend_note}"
            f"{limit_note} {stop_label}."
        )

    async def _async_send(
        self,
        ds_state: State,
        mode: HVACMode,
        setpoint: float,
        fan_mode: str | None,
    ) -> None:
        """Send hvac_mode/setpoint/fan_mode to the downstream, deduped."""
        await self._async_command(
            "hvac_mode", ds_state.state, mode.value, "set_hvac_mode", "hvac_mode"
        )
        await self._async_command(
            "setpoint",
            ds_state.attributes.get(ATTR_TEMPERATURE),
            setpoint,
            "set_temperature",
            "temperature",
        )
        available_fan = ds_state.attributes.get(ATTR_FAN_MODES) or []
        if fan_mode and fan_mode not in available_fan:
            fan_mode = available_fan[0] if available_fan else None
        if fan_mode:
            await self._async_command(
                "fan_mode",
                ds_state.attributes.get(ATTR_FAN_MODE),
                fan_mode,
                "set_fan_mode",
                "fan_mode",
            )
            self._attr_fan_mode = fan_mode

    async def _async_command(
        self, key: str, current: Any, desired: Any, service: str, field: str
    ) -> None:
        """Send an attempt, retaining failures for bounded retry on later ticks."""
        if not self._should_send(key, current, desired):
            return
        previous = self._command_attempts.get(key, (0.0, 0))[1]
        count = previous + 1 if self._last_sent.get(key) == desired else 1
        # Record before yielding so errors and delayed acknowledgments cannot
        # cause a tight retry loop. A service return is not device confirmation.
        self._last_sent[key] = desired
        self._command_attempts[key] = (monotonic(), count)
        if count > 1:
            _LOGGER.warning(
                "Downstream %s has not confirmed %s=%s; retry attempt %s",
                self._downstream,
                key,
                desired,
                count,
            )
        try:
            await asyncio.wait_for(
                self.hass.services.async_call(
                    "climate",
                    service,
                    {"entity_id": self._downstream, field: desired},
                    blocking=True,
                ),
                timeout=COMMAND_TIMEOUT_S,
            )
        except Exception:
            _LOGGER.exception(
                "Downstream %s command %s=%s failed; will retry",
                self._downstream,
                key,
                desired,
            )

    def _report_requested_action(self, mode: HVACMode) -> None:
        """Distinguish requested operation from downstream mode confirmation."""
        state = self.hass.states.get(self._downstream)
        if state is None or state.state != mode.value:
            actual = state.state if state is not None else "unavailable"
            self._attr_hvac_action = HVACAction.IDLE
            self._decision_reason = (
                f"{mode.value.upper()} requested; downstream still {actual}. "
                "Waiting for confirmation; unconfirmed commands retry automatically."
            )
            return
        self._attr_hvac_action = (
            HVACAction.COOLING if mode == HVACMode.COOL else HVACAction.HEATING
        )

    async def _async_go_idle(self) -> None:
        """Stop downstream and clear active state."""
        await self._async_stop_downstream()
        if self._active_mode is not None or self._emergency_active:
            self._active_mode = None
            self._emergency_active = False
            self._last_transition = dt_util.utcnow()
        self._attr_hvac_action = HVACAction.IDLE
        self._last_error = 0.0
        self._last_pushed_setpoint = None
        self._last_fan_tier = None

    async def _async_stop_downstream(self) -> None:
        self._recovery.reset("stopped")
        self._ease_off.reset()
        # Discard superseded actuator requests, but preserve an outstanding OFF
        # attempt so repeated idle ticks respect its backoff.
        for key in ("setpoint", "fan_mode"):
            self._last_sent.pop(key, None)
            self._command_attempts.pop(key, None)
        state = self.hass.states.get(self._downstream)
        if state is None or state.state in (STATE_UNAVAILABLE, STATE_UNKNOWN):
            self._downstream_disconnected = True
            return
        await self._async_command(
            "hvac_mode", state.state, "off", "set_hvac_mode", "hvac_mode"
        )

    # ------------------------------------------------------------------ schedules

    @property
    def _eff_heat(self) -> float:
        """Heat target in force now: the normal one unless a schedule applies."""
        return self._sched_heat if self._comfort_schedule else self._heat_target

    @property
    def _eff_cool(self) -> float:
        """Cool target in force now: the normal one unless a schedule applies."""
        return self._sched_cool if self._comfort_schedule else self._cool_target

    def _schedule_note(self) -> str:
        """Schedule context appended to the decision reason."""
        if not self._comfort_schedule:
            return ""
        note = (
            f" Schedule: {self._schedule.reason}; targets "
            f"{self._eff_heat:.1f}–{self._eff_cool:.1f}°F"
        )
        if self._schedule.planned_start is not None and self._schedule.period == "setback":
            local = dt_util.as_local(self._schedule.planned_start)
            note += f"; early start planned at {local.strftime('%H:%M')}"
        return note + "."

    def _schedule_label(self) -> str:
        """Short label for a schedule period that changes the targets."""
        if not self._comfort_schedule:
            return ""
        return {
            "setback": "setback",
            "early_start": "early start",
            "hold": "hold",
        }.get(self._schedule.period, "")

    def _schedule_overrides_base(self) -> bool:
        """Whether the current targets come from the schedule, not the normal ones."""
        if not self._comfort_schedule:
            return False
        state = self.hass.states.get(self._comfort_schedule)
        if state is None or state.state not in ("on", "off"):
            return False
        if state.state == "off" or self._schedule.hold is not None:
            return True
        heat, cool = self._schedule_block_targets(state)
        return heat is not None or cool is not None

    @staticmethod
    def _schedule_next_event(state: State | None) -> datetime | None:
        if state is None:
            return None
        return parse_event_time(state.attributes.get("next_event"))

    @staticmethod
    def _schedule_block_targets(state: State) -> tuple[float | None, float | None]:
        """Heat and cool targets from the active block's data, if any."""
        heat = _as_float_attr(state.attributes.get(SCHEDULE_DATA_HEAT_TARGET))
        cool = _as_float_attr(state.attributes.get(SCHEDULE_DATA_COOL_TARGET))
        heat = heat if heat is not None and math.isfinite(heat) else None
        cool = cool if cool is not None and math.isfinite(cool) else None
        return heat, cool

    def _update_effective_targets(
        self,
        now: datetime,
        room: float | None,
        outdoor: float | None,
        allow_heat: bool,
        allow_cool: bool,
    ) -> None:
        """Set this tick's heat and cool targets from the comfort schedule."""
        if not self._comfort_schedule:
            return
        state = self.hass.states.get(self._comfort_schedule)
        schedule_state = state.state if state is not None else None
        block_heat = block_cool = None
        if state is not None and schedule_state == "on":
            block_heat, block_cool = self._schedule_block_targets(state)
        rates = {}
        if room is not None:
            for mode, gap in (
                ("heat", self._heat_target - room),
                ("cool", room - self._cool_target),
            ):
                rates[mode] = self._approach_rate(mode, gap, outdoor)
        result = self._schedule.resolve(
            now,
            schedule_state=schedule_state,
            next_event=self._schedule_next_event(state),
            block_heat=block_heat,
            block_cool=block_cool,
            base_heat=self._heat_target,
            base_cool=self._cool_target,
            room=room,
            rates=rates,
            allow_heat=allow_heat,
            allow_cool=allow_cool,
        )
        heat, cool = result.heat, result.cool
        if heat != self._sched_heat or cool != self._sched_cool:
            self._recovery.reset("schedule changed targets")
        self._sched_heat, self._sched_cool = heat, cool

    def _approach_rate(
        self, mode: str, gap: float, outdoor: float | None
    ) -> tuple[float | None, float]:
        """Average rate (°F per minute) to close a gap on the normal fan tiers.

        A run starts on the tier for the whole gap and drops to lower tiers as
        it closes, so each tier's share of the gap is timed at that tier's
        learned rate, or at the fallback rate where too little is learned.
        Early start never runs on the quiet fan.
        """
        if gap <= 0:
            return None, 0.0
        fallback = self._schedule.settings.fallback_rate
        minutes = 0.0
        lower = 0.0
        for tier in self._fan_tiers:
            upper = min(gap, float(tier["max_error"]))
            if upper > lower:
                rate, confidence = self._thermal_learner.learned_rate(
                    mode, tier["fan_mode"], outdoor
                )
                if rate is None or confidence < EARLY_START_MIN_CONFIDENCE:
                    rate = fallback
                minutes += (upper - lower) / rate
                lower = upper
            if lower >= gap:
                break
        if lower < gap:
            minutes += (gap - lower) / fallback
        return gap / minutes, 1.0

    def _quiet_on(self) -> bool:
        if not self._quiet_schedule:
            return False
        state = self.hass.states.get(self._quiet_schedule)
        return state is not None and state.state == "on"

    def _fan_ranking(self, available: list[str]) -> list[str]:
        """Available fan modes from quietest to strongest.

        The tier modes in tier order; a configured quiet mode that is not a
        tier mode goes below them all.
        """
        ranked = list(
            dict.fromkeys(
                t["fan_mode"] for t in self._fan_tiers if t["fan_mode"] in available
            )
        )
        quiet = self._quiet_fan_mode
        if self._quiet_schedule and quiet and quiet in available and quiet not in ranked:
            ranked.insert(0, quiet)
        return ranked

    def _build_quiet_ladder(self, available: list[str]) -> list[str]:
        """Fan modes allowed in quiet hours, quietest first."""
        ranked = self._fan_ranking(available)
        if not ranked:
            return []
        start = 0
        if self._quiet_fan_mode in ranked:
            start = ranked.index(self._quiet_fan_mode)
        if self._quiet_max_fan_mode in ranked:
            end = ranked.index(self._quiet_max_fan_mode)
        else:
            non_turbo = [i for i, m in enumerate(ranked) if m.lower() != "turbo"]
            end = non_turbo[-1] if non_turbo else len(ranked) - 1
        end = max(start, end)
        return ranked[start : end + 1]

    # ------------------------------------------------------------------ helpers

    def _defrost_sensor_on(self) -> bool | None:
        """Return the configured defrost sensor, or None to use hvac_action."""
        if not self._defrost_sensor:
            return None
        state = self.hass.states.get(self._defrost_sensor)
        if state is None or state.state not in ("on", "off"):
            return None
        return state.state == "on"

    def _outdoor_temperature(self) -> float | None:
        """Return the optional outdoor sensor value when usable."""
        if not self._outdoor_sensor:
            return None
        return _as_float(self.hass.states.get(self._outdoor_sensor))

    def _transition_hold_remaining(self, desired: HVACMode | None) -> int:
        """Return seconds remaining before a mode transition may start."""
        if (
            desired is None
            or desired == self._active_mode
            or self._last_transition is None
        ):
            return 0
        elapsed = (dt_util.utcnow() - self._last_transition).total_seconds()
        return max(0, math.ceil(self._min_cycle - elapsed))

    def _settling_remaining_s(self) -> int:
        """Return seconds left in the post-shutdown room-mixing period."""
        if self._settle_until is None:
            return 0
        remaining = (self._settle_until - dt_util.utcnow()).total_seconds()
        if remaining <= 0:
            self._settle_until = None
            return 0
        return math.ceil(remaining)

    def _should_send(self, key: str, current: Any, desired: Any) -> bool:
        """Deduplicate pending writes while still correcting later drift."""
        if self._command_confirmed(key, current, desired):
            # The downstream confirmed an earlier write. Removing the pending
            # marker lets a subsequent manual/cloud change be re-asserted.
            self._last_sent.pop(key, None)
            self._command_attempts.pop(key, None)
            return False
        if self._last_sent.get(key) != desired:
            return True
        attempt = self._command_attempts.get(key)
        if attempt is None:
            return True
        sent_at, count = attempt
        if key == "setpoint" and count >= SETPOINT_MAX_ATTEMPTS:
            if count == SETPOINT_MAX_ATTEMPTS:
                _LOGGER.warning(
                    "Downstream %s still reports setpoint=%s after %s attempts "
                    "to set %s; giving up until the target changes",
                    self._downstream,
                    current,
                    count,
                    desired,
                )
                self._command_attempts[key] = (sent_at, count + 1)
            return False
        delay = min(COMMAND_RETRY_MAX_S, COMMAND_RETRY_BASE_S * 2 ** min(count - 1, 4))
        return monotonic() - sent_at >= delay

    @staticmethod
    def _command_confirmed(key: str, current: Any, desired: Any) -> bool:
        """Return whether the downstream already reports the desired value."""
        if current == desired:
            return True
        if key != "setpoint":
            return False
        try:
            return abs(float(current) - float(desired)) <= SETPOINT_CONFIRM_TOLERANCE
        except (TypeError, ValueError):
            return False

    def _fan_limit_active(self) -> bool:
        """Return whether the temporary fan cap is still active."""
        mode = self._fan_limit_mode_value()
        until = self._fan_limit_until_value()
        return bool(mode) and until is not None and dt_util.utcnow() < until

    def _fan_limit_remaining_minutes(self) -> int:
        """Return whole minutes remaining on the temporary fan cap."""
        until = self._fan_limit_until_value()
        if not self._fan_limit_active() or until is None:
            return 0
        seconds = (until - dt_util.utcnow()).total_seconds()
        return max(0, math.ceil(seconds / 60))

    def _fan_limit_mode_value(self) -> str | None:
        """Return the current live fan-limit mode from config-entry options."""
        value = self._entry.options.get(CONF_FAN_LIMIT_MODE)
        return str(value) if value else None

    def _fan_limit_until_value(self) -> datetime | None:
        """Return the current live fan-limit expiration."""
        return dt_util.parse_datetime(self._entry.options.get(CONF_FAN_LIMIT_UNTIL, ""))

    def _cap_fan_mode(self, requested: str | None, available: list[str]) -> str | None:
        """Apply the temporary cap to a normal-operation fan mode."""
        if not requested or not self._fan_limit_active():
            return requested
        limit = self._fan_limit_mode_value()
        if limit not in available:
            return requested

        ranked = self._fan_ranking(available)
        if limit not in ranked:
            return limit
        if requested not in ranked:
            return limit
        return ranked[min(ranked.index(requested), ranked.index(limit))]

    def _fan_steps_below_turbo(self, error: float, available: list[str]) -> int:
        """Return how many distinct tier modes sit above the natural one, short of turbo."""
        usable = [t for t in self._fan_tiers if t["fan_mode"] in available]
        if not usable:
            return 0
        modes = list(dict.fromkeys(t["fan_mode"] for t in usable))
        natural = self._pick_fan_mode(error, available)
        if natural not in modes:
            return 0
        top = max(
            (i for i, m in enumerate(modes) if m.lower() != "turbo"), default=-1
        )
        return max(0, top - modes.index(natural))

    def _pick_fan_mode(
        self, error: float, available: list[str], tier_bump: int = 0
    ) -> str | None:
        if not available:
            return None
        # Build the list of tiers whose fan mode is actually offered by
        # the downstream device (in error-ascending order).
        usable = [t for t in self._fan_tiers if t["fan_mode"] in available]
        if not usable:
            for tier in reversed(self._fan_tiers):
                if tier["fan_mode"] in available:
                    return tier["fan_mode"]
            return available[0]
        # Find the natural index for the current error.
        natural_idx = len(usable) - 1
        for idx, tier in enumerate(usable):
            if error <= tier["max_error"]:
                natural_idx = idx
                break
        # Several tiers may share a mode; a bump moves to the next distinct one.
        modes = list(dict.fromkeys(t["fan_mode"] for t in usable))
        idx = modes.index(usable[natural_idx]["fan_mode"])
        return modes[min(len(modes) - 1, idx + max(0, tier_bump))]

    def _downstream_limits(
        self, ds_state: State | None = None
    ) -> tuple[float, float, float]:
        """Return (min_temp, max_temp, step) from the downstream, with fallbacks."""
        if ds_state is None:
            ds_state = self.hass.states.get(self._downstream)
        default = (45.0, 95.0, 1.0)
        if ds_state is None:
            return default
        try:
            return (
                float(ds_state.attributes.get(ATTR_MIN_TEMP, default[0])),
                float(ds_state.attributes.get(ATTR_MAX_TEMP, default[1])),
                float(ds_state.attributes.get(ATTR_TARGET_TEMP_STEP, default[2])),
            )
        except (TypeError, ValueError):
            return default

    @staticmethod
    def _clamp(value: float, low: float, high: float, step: float) -> float:
        value = max(low, min(high, value))
        if step > 0:
            value = round(value / step) * step
        return max(low, min(high, value))
