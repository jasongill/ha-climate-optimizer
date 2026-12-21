"""Constants for the Climate Optimizer integration."""

from __future__ import annotations

DOMAIN = "climate_optimizer"

CONFIG_VERSION = 2

CONF_SOURCE_TEMP_SENSOR = "source_temp_sensor"
CONF_SOURCE_HUMIDITY_SENSOR = "source_humidity_sensor"
CONF_DOWNSTREAM_CLIMATE = "downstream_climate"
CONF_AREA_ID = "area_id"

CONF_HEAT_TARGET = "heat_target"
CONF_COOL_TARGET = "cool_target"
CONF_DEADBAND = "deadband"
CONF_SETPOINT_OFFSET = "setpoint_offset"
CONF_MIN_CYCLE_TIME = "min_cycle_time"
CONF_SETTLING_TIME = "settling_time"
CONF_TICK_INTERVAL = "tick_interval"
CONF_START_MEASUREMENT_DELAY = "start_measurement_delay"

# Fan tiers map "how far out of the target band are we" to a downstream
# fan_mode name. Stored as four flat (error, mode) pairs so they can be
# edited directly in the config flow UI. The entity sorts them by max_error
# and picks the first tier whose threshold is >= current error.
CONF_FAN_TIER_1_ERROR = "fan_tier_1_error"
CONF_FAN_TIER_1_MODE = "fan_tier_1_mode"
CONF_FAN_TIER_2_ERROR = "fan_tier_2_error"
CONF_FAN_TIER_2_MODE = "fan_tier_2_mode"
CONF_FAN_TIER_3_ERROR = "fan_tier_3_error"
CONF_FAN_TIER_3_MODE = "fan_tier_3_mode"
CONF_FAN_TIER_4_ERROR = "fan_tier_4_error"
CONF_FAN_TIER_4_MODE = "fan_tier_4_mode"
CONF_FAN_LIMIT_MODE = "fan_limit_mode"
CONF_FAN_LIMIT_HOURS = "fan_limit_hours"
CONF_FAN_LIMIT_UNTIL = "fan_limit_until"
CONF_FAN_LIMIT_MAX_HOURS = "fan_limit_max_hours"
FAN_LIMIT_DISABLED = "Disabled"
DEFAULT_FAN_LIMIT_HOURS = 4.0
DEFAULT_FAN_LIMIT_MAX_HOURS = 24.0

FAN_LIMIT_OPTION_KEYS = frozenset(
    {
        CONF_FAN_LIMIT_MODE,
        CONF_FAN_LIMIT_HOURS,
        CONF_FAN_LIMIT_UNTIL,
        CONF_FAN_LIMIT_MAX_HOURS,
    }
)

CONF_ROOM_SENSOR_STALE_MINUTES = "room_sensor_stale_minutes"
CONF_ROOM_SENSOR_STUCK_HOURS = "room_sensor_stuck_hours"
CONF_OUTDOOR_TEMP_SENSOR = "outdoor_temp_sensor"
# Optional binary_sensor that is on while the outdoor coil defrosts. Without
# it, a sustained "drying" hvac_action in heat mode is treated as defrost.
CONF_DEFROST_SENSOR = "defrost_sensor"

# Outdoor temperatures beyond which a cycle that reaches target eases off
# (small offset, lowest fan) instead of stopping. Needs an outdoor sensor.
CONF_EASE_OFF_HEAT_BELOW_OUTDOOR = "ease_off_heat_below_outdoor"
CONF_EASE_OFF_COOL_ABOVE_OUTDOOR = "ease_off_cool_above_outdoor"
DEFAULT_EASE_OFF_HEAT_BELOW_OUTDOOR = 40.0
DEFAULT_EASE_OFF_COOL_ABOVE_OUTDOOR = 90.0
CONF_EMERGENCY_ENABLE = "emergency_enable"
CONF_EMERGENCY_HEAT_BELOW_OUTDOOR = "emergency_heat_below_outdoor"
CONF_EMERGENCY_COOL_ABOVE_OUTDOOR = "emergency_cool_above_outdoor"
CONF_EMERGENCY_HEAT_SETPOINT = "emergency_heat_setpoint"
CONF_EMERGENCY_COOL_SETPOINT = "emergency_cool_setpoint"
CONF_EMERGENCY_FAN_MODE = "emergency_fan_mode"

DEFAULT_HEAT_TARGET = 62.0
DEFAULT_COOL_TARGET = 74.0
DEFAULT_DEADBAND = 0.5
DEFAULT_SETPOINT_OFFSET = 4.0
DEFAULT_MIN_CYCLE_TIME = 300  # seconds
DEFAULT_SETTLING_TIME = 120  # maximum seconds to observe room mixing after shutdown
DEFAULT_TICK_INTERVAL = 30  # seconds
DEFAULT_START_MEASUREMENT_DELAY = 120  # seconds

DEFAULT_FAN_TIER_1_ERROR = 1.0
DEFAULT_FAN_TIER_1_MODE = "low"
DEFAULT_FAN_TIER_2_ERROR = 3.0
DEFAULT_FAN_TIER_2_MODE = "medium"
DEFAULT_FAN_TIER_3_ERROR = 5.0
DEFAULT_FAN_TIER_3_MODE = "high"
DEFAULT_FAN_TIER_4_ERROR = 999.0
DEFAULT_FAN_TIER_4_MODE = "turbo"

DEFAULT_ROOM_SENSOR_STALE_MINUTES = 60  # 1 hour
DEFAULT_ROOM_SENSOR_STUCK_HOURS = 12

DEFAULT_EMERGENCY_ENABLE = True
DEFAULT_EMERGENCY_HEAT_BELOW_OUTDOOR = 40.0
DEFAULT_EMERGENCY_COOL_ABOVE_OUTDOOR = 90.0
DEFAULT_EMERGENCY_HEAT_SETPOINT = 62.0
DEFAULT_EMERGENCY_COOL_SETPOINT = 80.0
DEFAULT_EMERGENCY_FAN_MODE = "high"

# Ordered list used to iterate over all fan tier fields at once.
FAN_TIER_KEYS: list[tuple[str, float, str, str]] = [
    (
        CONF_FAN_TIER_1_ERROR,
        DEFAULT_FAN_TIER_1_ERROR,
        CONF_FAN_TIER_1_MODE,
        DEFAULT_FAN_TIER_1_MODE,
    ),
    (
        CONF_FAN_TIER_2_ERROR,
        DEFAULT_FAN_TIER_2_ERROR,
        CONF_FAN_TIER_2_MODE,
        DEFAULT_FAN_TIER_2_MODE,
    ),
    (
        CONF_FAN_TIER_3_ERROR,
        DEFAULT_FAN_TIER_3_ERROR,
        CONF_FAN_TIER_3_MODE,
        DEFAULT_FAN_TIER_3_MODE,
    ),
    (
        CONF_FAN_TIER_4_ERROR,
        DEFAULT_FAN_TIER_4_ERROR,
        CONF_FAN_TIER_4_MODE,
        DEFAULT_FAN_TIER_4_MODE,
    ),
]

# Recovery is opt-in per device; the cap is additional to the gentle offset.
CONF_RECOVERY_MAX_OFFSET = "recovery_max_offset"
CONF_RECOVERY_DELAY = "recovery_delay"
DEFAULT_RECOVERY_MAX_OFFSET = 0.0
DEFAULT_RECOVERY_DELAY = 25  # minutes

# Conservative unit-sensor guardrails used only while the room sensor is lost.
CONF_EMERGENCY_INDOOR_ENABLE = "emergency_indoor_enable"
DEFAULT_EMERGENCY_INDOOR_ENABLE = True
CONF_EMERGENCY_HEAT_BELOW_INDOOR = "emergency_heat_below_indoor"
DEFAULT_EMERGENCY_HEAT_BELOW_INDOOR = 55.0
CONF_EMERGENCY_COOL_ABOVE_INDOOR = "emergency_cool_above_indoor"
DEFAULT_EMERGENCY_COOL_ABOVE_INDOOR = 85.0
EMERGENCY_INDOOR_HYSTERESIS = 5.0

# Unit-sensor correction and fan step-up ("Stall tuning" options page).
# Defaults are the built-in behaviour.
CONF_BIAS_CAP = "bias_cap"
CONF_BIAS_FAST_SHORTFALL = "bias_fast_shortfall"
CONF_BIAS_FAST_MINUTES = "bias_fast_minutes"
CONF_BIAS_SLOW_SHORTFALL = "bias_slow_shortfall"
CONF_BIAS_SLOW_MINUTES = "bias_slow_minutes"
CONF_STALL_MIN_GAIN = "stall_min_gain"
CONF_FAN_STEP_ENABLE = "fan_step_enable"
CONF_FAN_STEP_SHORTFALL = "fan_step_shortfall"
CONF_FAN_STEP_FIRST_MINUTES = "fan_step_first_minutes"
CONF_FAN_STEP_NEXT_MINUTES = "fan_step_next_minutes"
DEFAULT_BIAS_CAP = 18.0
DEFAULT_BIAS_FAST_SHORTFALL = 1.0
DEFAULT_BIAS_FAST_MINUTES = 10
DEFAULT_BIAS_SLOW_SHORTFALL = 0.5
DEFAULT_BIAS_SLOW_MINUTES = 30
DEFAULT_STALL_MIN_GAIN = 0.3
DEFAULT_FAN_STEP_ENABLE = True
DEFAULT_FAN_STEP_SHORTFALL = 0.5
DEFAULT_FAN_STEP_FIRST_MINUTES = 30
DEFAULT_FAN_STEP_NEXT_MINUTES = 10
# (key, default, minimum, maximum); the cap stays under the 20°F glitch limit.
STALL_TUNING_FIELDS: list[tuple[str, float, float, float]] = [
    (CONF_BIAS_CAP, DEFAULT_BIAS_CAP, 0.0, 19.5),
    (CONF_BIAS_FAST_SHORTFALL, DEFAULT_BIAS_FAST_SHORTFALL, 0.3, 5.0),
    (CONF_BIAS_FAST_MINUTES, DEFAULT_BIAS_FAST_MINUTES, 5, 120),
    (CONF_BIAS_SLOW_SHORTFALL, DEFAULT_BIAS_SLOW_SHORTFALL, 0.3, 5.0),
    (CONF_BIAS_SLOW_MINUTES, DEFAULT_BIAS_SLOW_MINUTES, 10, 240),
    (CONF_STALL_MIN_GAIN, DEFAULT_STALL_MIN_GAIN, 0.1, 2.0),
    (CONF_FAN_STEP_SHORTFALL, DEFAULT_FAN_STEP_SHORTFALL, 0.3, 5.0),
    (CONF_FAN_STEP_FIRST_MINUTES, DEFAULT_FAN_STEP_FIRST_MINUTES, 10, 240),
    (CONF_FAN_STEP_NEXT_MINUTES, DEFAULT_FAN_STEP_NEXT_MINUTES, 5, 120),
]

# Comfort schedule ("Schedules" options page). An on/off entity, normally a
# schedule helper: on = normal targets, off = targets relaxed by the setbacks.
CONF_COMFORT_SCHEDULE = "comfort_schedule"
CONF_SCHEDULE_HEAT_SETBACK = "schedule_heat_setback"
CONF_SCHEDULE_COOL_SETBACK = "schedule_cool_setback"
CONF_EARLY_START_MAX_MINUTES = "early_start_max_minutes"
CONF_EARLY_START_FALLBACK_RATE = "early_start_fallback_rate"
DEFAULT_SCHEDULE_HEAT_SETBACK = 4.0
DEFAULT_SCHEDULE_COOL_SETBACK = 4.0
DEFAULT_EARLY_START_MAX_MINUTES = 120
DEFAULT_EARLY_START_FALLBACK_RATE = 2.0  # °F per hour
# Optional per-block data keys on the schedule helper.
SCHEDULE_DATA_HEAT_TARGET = "heat_target"
SCHEDULE_DATA_COOL_TARGET = "cool_target"

# Quiet fan hours: while this on/off entity is on, run the quietest fan and
# step up only when the room falls behind.
CONF_QUIET_SCHEDULE = "quiet_schedule"
CONF_QUIET_FAN_MODE = "quiet_fan_mode"
CONF_QUIET_MAX_FAN_MODE = "quiet_max_fan_mode"
CONF_QUIET_SHORTFALL = "quiet_shortfall"
CONF_QUIET_STEP_MINUTES = "quiet_step_minutes"
DEFAULT_QUIET_SHORTFALL = 1.0
DEFAULT_QUIET_STEP_MINUTES = 30

# (key, default, minimum, maximum)
SCHEDULE_NUMBER_FIELDS: list[tuple[str, float, float, float]] = [
    (CONF_SCHEDULE_HEAT_SETBACK, DEFAULT_SCHEDULE_HEAT_SETBACK, 0.0, 15.0),
    (CONF_SCHEDULE_COOL_SETBACK, DEFAULT_SCHEDULE_COOL_SETBACK, 0.0, 15.0),
    (CONF_EARLY_START_MAX_MINUTES, DEFAULT_EARLY_START_MAX_MINUTES, 0, 360),
    (CONF_EARLY_START_FALLBACK_RATE, DEFAULT_EARLY_START_FALLBACK_RATE, 0.5, 10.0),
    (CONF_QUIET_SHORTFALL, DEFAULT_QUIET_SHORTFALL, 0.3, 5.0),
    (CONF_QUIET_STEP_MINUTES, DEFAULT_QUIET_STEP_MINUTES, 5, 120),
]
