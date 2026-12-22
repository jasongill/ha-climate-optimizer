"""Pure thermal-control helpers for Climate Optimizer.

This module intentionally has no Home Assistant imports so the control math can
be replayed and unit tested without starting Home Assistant.
"""

from __future__ import annotations

from collections import deque
from dataclasses import dataclass
from datetime import datetime, timedelta
import math
from statistics import median
from typing import Any


TREND_WINDOW = timedelta(minutes=10)
HISTORY_WINDOW = timedelta(minutes=20)
MIN_TREND_SPAN = timedelta(minutes=3)
PROJECTION_MINUTES = 5.0
LEARNING_ALPHA = 0.15
FAST_LEARNING_ALPHA = 0.4
MIN_VALID_RATE = 0.005
MAX_VALID_RATE = 0.5
SENSOR_MOVE_DELTA = 3.0
SENSOR_MOVE_WINDOW = timedelta(minutes=10)
PREDICTIVE_STOP_MIN_CONFIDENCE = 0.5
PREDICTIVE_STOP_MAX_EARLY_DELTA = 0.5


def _mode_direction(mode: str) -> int:
    """Return the expected temperature direction for an active HVAC mode."""
    return -1 if mode == "cool" else 1


def confidence_aware_stop(
    *,
    cooling: bool,
    current: float,
    projected: float,
    target: float,
    confidence: float,
    slope_per_minute: float | None,
) -> tuple[bool, str]:
    """Return whether a cycle should stop without trusting a weak forecast.

    The measured/filtered room temperature always wins. A projection may stop
    a cycle early only when the learned model is at least moderately confident,
    the live trend is moving in the commanded direction, and the early cutoff
    is bounded to at most half a degree.
    """
    measured_reached = current <= target if cooling else current >= target
    if measured_reached:
        return True, "measured target reached"

    if confidence < PREDICTIVE_STOP_MIN_CONFIDENCE:
        return False, "prediction confidence too low"

    moving_correctly = (
        slope_per_minute is not None
        and (slope_per_minute < 0 if cooling else slope_per_minute > 0)
    )
    if not moving_correctly:
        return False, "room trend is not moving toward target"

    early_delta = min(
        PREDICTIVE_STOP_MAX_EARLY_DELTA,
        PREDICTIVE_STOP_MAX_EARLY_DELTA
        * (confidence - PREDICTIVE_STOP_MIN_CONFIDENCE)
        / (1.0 - PREDICTIVE_STOP_MIN_CONFIDENCE),
    )
    early_threshold = target + early_delta if cooling else target - early_delta
    projection_reached = projected <= target if cooling else projected >= target
    within_early_window = (
        current <= early_threshold if cooling else current >= early_threshold
    )
    if projection_reached and within_early_window:
        return True, f"high-confidence projection within {early_delta:.2f}°F"
    return False, "continuing gently toward measured target"


@dataclass(frozen=True)
class TemperatureEstimate:
    """Filtered room temperature and its recent trajectory."""

    filtered: float
    slope_per_minute: float | None
    projected_5m: float


class TemperatureTracker:
    """Keep a small, timestamped room-temperature history."""

    def __init__(self) -> None:
        self._samples: deque[tuple[datetime, float]] = deque()

    def add(self, timestamp: datetime, temperature: float) -> None:
        """Add a sensor sample, replacing duplicate timestamps."""
        if self._samples and timestamp < self._samples[-1][0]:
            self._samples.clear()
        if self._samples and timestamp == self._samples[-1][0]:
            self._samples[-1] = (timestamp, temperature)
        else:
            self._samples.append((timestamp, temperature))

        cutoff = timestamp - HISTORY_WINDOW
        while self._samples and self._samples[0][0] < cutoff:
            self._samples.popleft()

    def estimate(self) -> TemperatureEstimate | None:
        """Return a robust current value and least-squares ten-minute slope."""
        if not self._samples:
            return None

        filtered = float(median(value for _, value in list(self._samples)[-3:]))
        newest = self._samples[-1][0]
        cutoff = newest - TREND_WINDOW
        window = [(ts, value) for ts, value in self._samples if ts >= cutoff]

        slope: float | None = None
        if len(window) >= 3 and window[-1][0] - window[0][0] >= MIN_TREND_SPAN:
            origin = window[0][0]
            xs = [(ts - origin).total_seconds() / 60 for ts, _ in window]
            ys = [value for _, value in window]
            x_mean = sum(xs) / len(xs)
            y_mean = sum(ys) / len(ys)
            denominator = sum((x - x_mean) ** 2 for x in xs)
            if denominator:
                slope = (
                    sum((x - x_mean) * (y - y_mean) for x, y in zip(xs, ys))
                    / denominator
                )

        projected = filtered
        if slope is not None:
            projected += slope * PROJECTION_MINUTES
        return TemperatureEstimate(filtered, slope, projected)


@dataclass
class RateEstimate:
    """A bounded exponentially weighted thermal-rate estimate."""

    rate: float
    samples: int = 1

    @property
    def confidence(self) -> float:
        """Rise gradually; five observations are only 50% confidence."""
        return min(1.0, self.samples / 10.0)


class ThermalLearner:
    """Continuously learn safe per-mode/per-fan room response.

    The model is deliberately small: active temperature rate by HVAC mode and
    fan, plus post-stop drift by mode. It can improve stop timing, but cannot
    select a stronger fan or a more aggressive equipment setpoint.
    """

    def __init__(self) -> None:
        self._rates: dict[str, RateEstimate] = {}
        self._post_stop: dict[str, RateEstimate] = {}
        self._last: tuple[datetime, float, str | None, str | None] | None = None
        self._settling: tuple[str, datetime, float] | None = None
        self._fast_samples = 0
        self.sensor_move_count = 0

    @staticmethod
    def _key(
        mode: str, fan_mode: str | None, outdoor_temperature: float | None = None
    ) -> str:
        base = f"{mode}:{fan_mode or 'unknown'}"
        if outdoor_temperature is None:
            return base
        outdoor_bucket = math.floor(outdoor_temperature / 10.0) * 10
        return f"{base}:outdoor_{outdoor_bucket}"

    @staticmethod
    def _update(
        estimates: dict[str, RateEstimate], key: str, value: float, alpha: float
    ) -> None:
        old = estimates.get(key)
        if old is None:
            estimates[key] = RateEstimate(value)
            return
        # Clip each innovation so a sensor glitch cannot rewrite the model.
        bounded = max(old.rate - 0.08, min(old.rate + 0.08, value))
        old.rate = (1 - alpha) * old.rate + alpha * bounded
        old.samples = min(1000, old.samples + 1)

    def reset_observation(self) -> None:
        """Break the sample interval after missing or unconfirmed operation."""
        self._last = None
        self._settling = None

    def observe(
        self,
        timestamp: datetime,
        temperature: float,
        mode: str | None,
        fan_mode: str | None,
        outdoor_temperature: float | None = None,
    ) -> None:
        """Consume one filtered observation and learn from valid intervals."""
        previous = self._last
        if previous is None:
            self._last = (timestamp, temperature, mode, fan_mode)
            return
        prev_time, prev_temp, prev_mode, prev_fan = previous
        if temperature == prev_temp and mode == prev_mode and fan_mode == prev_fan:
            # Do not turn a quantized sensor's eventual 0.1°F step into an
            # artificially fast 30-second rate. Measure from the last actual
            # temperature or actuator change instead.
            return
        elapsed = (timestamp - prev_time).total_seconds() / 60.0
        if elapsed <= 0:
            return
        if elapsed > 30:
            self._last = (timestamp, temperature, mode, fan_mode)
            return

        delta = temperature - prev_temp
        if (
            elapsed <= SENSOR_MOVE_WINDOW.total_seconds() / 60
            and abs(delta) >= SENSOR_MOVE_DELTA
            and mode is None
            and prev_mode is None
        ):
            # A large idle discontinuity is much more likely to be a moved
            # sensor than room physics. Keep learned values, but sharply lower
            # confidence and adapt faster for the next several observations.
            for estimate in (*self._rates.values(), *self._post_stop.values()):
                estimate.samples = min(estimate.samples, 2)
            self._fast_samples = 6
            self.sensor_move_count += 1
            self._settling = None
            self._last = (timestamp, temperature, mode, fan_mode)
            return

        alpha = FAST_LEARNING_ALPHA if self._fast_samples else LEARNING_ALPHA
        if self._fast_samples:
            self._fast_samples -= 1

        rate = delta / elapsed
        if prev_mode in ("cool", "heat") and mode == prev_mode:
            if (
                rate * _mode_direction(mode) > 0
                and MIN_VALID_RATE <= abs(rate) <= MAX_VALID_RATE
            ):
                self._update(self._rates, self._key(mode, prev_fan), rate, alpha)
                if outdoor_temperature is not None:
                    self._update(
                        self._rates,
                        self._key(mode, prev_fan, outdoor_temperature),
                        rate,
                        alpha,
                    )

        if prev_mode in ("cool", "heat") and mode is None:
            self._settling = (prev_mode, timestamp, temperature)
        elif self._settling is not None and mode is None:
            stopped_mode, stopped_at, stopped_temp = self._settling
            settle_minutes = (timestamp - stopped_at).total_seconds() / 60.0
            if 5 <= settle_minutes <= 30:
                drift = temperature - stopped_temp
                if drift * _mode_direction(stopped_mode) > 0 and abs(drift) <= 3.0:
                    drift_5m = drift * PROJECTION_MINUTES / settle_minutes
                    self._update(self._post_stop, stopped_mode, drift_5m, alpha)
                self._settling = None
            elif settle_minutes > 30:
                self._settling = None
        elif mode is not None:
            self._settling = None

        self._last = (timestamp, temperature, mode, fan_mode)

    def project(
        self,
        *,
        current: float,
        mode: str,
        fan_mode: str | None,
        live_slope: float | None,
        outdoor_temperature: float | None = None,
        minutes: float = PROJECTION_MINUTES,
    ) -> tuple[float, float]:
        """Return projected temperature and model confidence."""
        contextual = self._rates.get(self._key(mode, fan_mode, outdoor_temperature))
        estimate = contextual or self._rates.get(self._key(mode, fan_mode))
        confidence = estimate.confidence if estimate else 0.0
        learned_rate = estimate.rate if estimate else None

        if live_slope is None:
            # With no live trajectory, phase in learned behavior as evidence
            # accumulates instead of trusting one observation completely.
            rate = (learned_rate or 0.0) * confidence
        elif learned_rate is None:
            rate = live_slope
        else:
            # Live trajectory remains dominant until repeated cycles agree.
            learned_weight = 0.5 * confidence
            rate = live_slope * (1 - learned_weight) + learned_rate * learned_weight

        drift = self._post_stop.get(mode)
        post_stop = drift.rate * drift.confidence if drift else 0.0
        return current + rate * minutes + post_stop, confidence

    def learned_rate(
        self,
        mode: str,
        fan_mode: str | None,
        outdoor_temperature: float | None = None,
    ) -> tuple[float | None, float]:
        """Return the learned rate toward target (°F per minute) and confidence.

        Prefers a confident outdoor-temperature bucket, then whichever of it
        and the fan mode in any weather is better known. A rate in the wrong
        direction counts as unknown.
        """
        contextual = None
        if outdoor_temperature is not None:
            contextual = self._rates.get(
                self._key(mode, fan_mode, outdoor_temperature)
            )
        overall = self._rates.get(self._key(mode, fan_mode))
        if contextual is not None and (
            contextual.confidence >= PREDICTIVE_STOP_MIN_CONFIDENCE
            or overall is None
            or contextual.confidence >= overall.confidence
        ):
            estimate = contextual
        else:
            estimate = overall
        if estimate is None:
            return None, 0.0
        rate = estimate.rate * _mode_direction(mode)
        if rate <= 0:
            return None, 0.0
        return rate, estimate.confidence

    def as_dict(self) -> dict[str, Any]:
        """Return restart-safe, Home Assistant attribute-friendly state."""
        return {
            "version": 1,
            "rates": {
                key: {"rate": round(value.rate, 5), "samples": value.samples}
                for key, value in self._rates.items()
            },
            "post_stop": {
                key: {"drift": round(value.rate, 4), "samples": value.samples}
                for key, value in self._post_stop.items()
            },
            "sensor_move_count": self.sensor_move_count,
        }

    def restore(self, state: Any) -> None:
        """Restore validated estimates; silently ignore malformed old state."""
        if not isinstance(state, dict) or state.get("version") != 1:
            return
        for key, item in state.get("rates", {}).items():
            try:
                rate, samples = float(item["rate"]), int(item["samples"])
            except (KeyError, TypeError, ValueError):
                continue
            mode = str(key).partition(":")[0]
            if (
                mode in ("cool", "heat")
                and rate * _mode_direction(mode) > 0
                and MIN_VALID_RATE <= abs(rate) <= MAX_VALID_RATE
                and samples > 0
            ):
                self._rates[str(key)] = RateEstimate(rate, min(samples, 1000))
        for key, item in state.get("post_stop", {}).items():
            try:
                drift, samples = float(item["drift"]), int(item["samples"])
            except (KeyError, TypeError, ValueError):
                continue
            mode = str(key)
            if (
                mode in ("cool", "heat")
                and drift * _mode_direction(mode) > 0
                and abs(drift) <= 3.0
                and samples > 0
            ):
                self._post_stop[str(key)] = RateEstimate(drift, min(samples, 1000))
        try:
            self.sensor_move_count = max(0, int(state.get("sensor_move_count", 0)))
        except (TypeError, ValueError):
            pass


def gentle_setpoint_offset(
    error: float,
    configured_offset: float,
    *,
    gentle_error: float = 1.0,
    full_error: float = 3.0,
    gentle_offset: float = 2.0,
) -> float:
    """Return a smaller downstream offset as the room approaches target."""
    configured = max(0.0, configured_offset)
    gentle = min(configured, max(0.0, gentle_offset))
    if error <= gentle_error or full_error <= gentle_error:
        return gentle
    if error >= full_error:
        return configured
    fraction = (error - gentle_error) / (full_error - gentle_error)
    return gentle + fraction * (configured - gentle)


def projected_stop(
    *,
    cooling: bool,
    current: float,
    projected: float,
    target: float,
    anticipation: float = 0.1,
) -> bool:
    """Stop at target, or slightly early when the trajectory will cross it."""
    if cooling:
        return current <= target or (
            projected < current and projected <= target + anticipation
        )
    return current >= target or (
        projected > current and projected >= target - anticipation
    )


class RecoveryCompensator:
    """Bounded, elapsed-time recovery based on room progress, not unit bias.

    A confirmed heating/cooling mode is not proof of compressor operation.
    Wait through a full observation window before adding demand; short defrost
    or modulation pauses must not cause an immediate boost. No state is restored.
    """

    def __init__(self) -> None:
        self.reset()

    def reset(self, reason: str = "inactive") -> None:
        self.offset = 0.0
        self.applied = 0.0
        self.reason = reason
        self._key: tuple[str, float] | None = None
        self._since: datetime | None = None
        self._last: datetime | None = None
        self._baseline = 0.0
        self._boosted = False

    def hold(self, now: datetime, reason: str) -> float:
        """Freeze the accumulator through a pause such as a defrost.

        Elapsed time and the progress baseline shift forward, so the pause
        neither counts toward a boost nor reads as a gap that resets state.
        """
        if self._last is not None and self._since is not None and now > self._last:
            self._since += now - self._last
            self._last = now
        self.reason = reason
        return self.applied

    def update(
        self,
        now: datetime,
        *,
        mode: str,
        target: float,
        current: float,
        max_offset: float,
        delay_minutes: float,
        confirmed: bool,
    ) -> float:
        if (
            not all(
                math.isfinite(x) for x in (target, current, max_offset, delay_minutes)
            )
            or delay_minutes <= 0
            or mode not in ("heat", "cool")
        ):
            self.reset("invalid recovery input")
            return 0.0
        if max_offset <= 0 or not confirmed:
            self.reset(
                "disabled or no headroom"
                if max_offset <= 0
                else "waiting for confirmed mode / sensor settling"
            )
            return 0.0
        direction = _mode_direction(mode)
        error = (target - current) * direction
        if error <= 0:
            self.reset("target reached")
            return 0.0
        key = (mode, target)
        gap = (now - self._last).total_seconds() if self._last else 0
        if key != self._key or gap < 0 or gap > 300:
            self.reset("collecting room recovery history")
            self._key = key
            self._since = now
            self._baseline = current
        self._last = now
        self.offset = min(self.offset, max_offset)
        progress = (current - self._baseline) * direction
        elapsed = (now - self._since).total_seconds() / 60
        if progress >= 0.25:
            # Remove accumulated demand as the room responds; never wind it up
            # merely because an improving room has not yet reached target.
            self.offset = max(0.0, self.offset - 0.5)
            self._since, self._baseline = now, current
            self._boosted = False
            self.reason = "room recovering; reducing compensation"
        elif error < 0.5:
            self._since, self._baseline = now, current
            self._boosted = False
            self.reason = "near target; tapering compensation"
        elif elapsed >= (10 if self._boosted else delay_minutes):
            self.offset = min(max_offset, self.offset + 0.5)
            self._since, self._baseline = now, current
            self._boosted = True
            self.reason = "persistent shortfall; bounded recovery boost"
        else:
            self.reason = "observing room progress"
        self.applied = self.offset * min(1.0, error / 0.5)
        return self.applied


DEFROST_ACTION = "drying"
DEFROST_DEBOUNCE = timedelta(seconds=60)
DEFROST_MAX = timedelta(minutes=20)
DEFROST_RECOVERY_MAX = timedelta(minutes=15)
DEFROST_RECOVERY_MIN = timedelta(minutes=2)
DEFROST_RECOVERY_TOLERANCE = 2.0
DEFROST_FAN_BOOST = timedelta(minutes=10)


class DefrostTracker:
    """Track a heat pump defrost and the indoor-coil recovery after it.

    In reverse cycle the indoor coil goes cold and the indoor fan stops, so the
    room falls and the unit's own sensor plunges for reasons control cannot
    fix. The window covers the defrost itself and the recovery after it: it
    ends once the unit reports heating again and its own reading is back near
    the last steady value, or after a fixed cap. A dedicated binary sensor is
    authoritative when configured. Without one, a sustained ``drying`` action
    in heat mode counts (Aux/Midea firmware reports defrost that way); it is
    debounced because the same action flashes for a second at normal starts.
    """

    def __init__(self) -> None:
        self.phase: str | None = None
        self.count = 0
        self.last_started: datetime | None = None
        self.last_ended: datetime | None = None
        self.source: str | None = None
        self._drying_since: datetime | None = None
        self._recovery_since: datetime | None = None
        self._steady_unit_temp: float | None = None
        self._boost_until: datetime | None = None
        # Set when a defrost signal outlives DEFROST_MAX (a stuck sensor or an
        # action that never returns to heating); ignored until it clears.
        self._ignore_signal = False

    @property
    def active(self) -> bool:
        """Return whether control should hold through defrost or recovery."""
        return self.phase is not None

    def fan_boost(self, now: datetime) -> bool:
        """Return whether the post-recovery fan bump is still running."""
        return self._boost_until is not None and now < self._boost_until

    def reset(self) -> None:
        """Forget an in-progress window, e.g. when heating stops."""
        self.phase = None
        self._drying_since = None
        self._recovery_since = None
        self._boost_until = None
        self._ignore_signal = False

    def update(
        self,
        now: datetime,
        *,
        heating: bool,
        sensor_on: bool | None,
        hvac_action: str | None,
        unit_temp: float | None,
    ) -> bool:
        """Consume one observation and return whether the window is active."""
        if not heating:
            self.reset()
            return False

        if sensor_on is not None:
            defrosting, source = sensor_on, "sensor"
            self._drying_since = None
        else:
            source = "hvac_action"
            if hvac_action == DEFROST_ACTION:
                if self._drying_since is None:
                    self._drying_since = now
            else:
                # The debounce needs continuous drying; a start-up flash
                # followed by idle must not age into a defrost.
                self._drying_since = None
            # Firmware alternates drying and idle during a defrost: once the
            # debounce confirms it, anything short of heating continues it.
            debounced = (
                self._drying_since is not None
                and now - self._drying_since >= DEFROST_DEBOUNCE
            )
            defrosting = debounced or (
                self.phase == "defrost" and hvac_action != "heating"
            )

        if not defrosting:
            self._ignore_signal = False
        elif self._ignore_signal:
            defrosting = False
        elif (
            self.phase == "defrost"
            and self.last_started is not None
            and now - self.last_started >= DEFROST_MAX
        ):
            # Real defrosts last 10-12 minutes. A longer one is a stuck
            # signal, and holding commands on it would be unbounded.
            self._ignore_signal = True
            defrosting = False

        if defrosting:
            if self.phase != "defrost":
                if self.phase is None:
                    self.count += 1
                    self.last_started = now
                self.phase = "defrost"
                self.source = source
                self._boost_until = None
            self._recovery_since = None
            return True

        if self.phase == "defrost":
            self.phase = "recovery"
            self._recovery_since = now

        if self.phase == "recovery":
            assert self._recovery_since is not None
            elapsed = now - self._recovery_since
            recovered = (
                hvac_action in (None, "heating")
                and elapsed >= DEFROST_RECOVERY_MIN
                and (
                    unit_temp is None
                    or self._steady_unit_temp is None
                    or unit_temp >= self._steady_unit_temp - DEFROST_RECOVERY_TOLERANCE
                )
            )
            if recovered or elapsed >= DEFROST_RECOVERY_MAX:
                self.phase = None
                self._recovery_since = None
                self.last_ended = now
                self._boost_until = now + DEFROST_FAN_BOOST
            return self.phase is not None

        if hvac_action == "heating" and unit_temp is not None:
            self._steady_unit_temp = unit_temp
        return False

    def as_dict(self, now: datetime) -> dict[str, Any]:
        """Return diagnostics for entity attributes."""
        return {
            "phase": self.phase,
            "source": self.source,
            "count_since_restart": self.count,
            "last_started": self.last_started.isoformat()
            if self.last_started
            else None,
            "last_ended": self.last_ended.isoformat() if self.last_ended else None,
            "fan_boost_active": self.fan_boost(now),
        }


EASE_OFF_OFFSET = 1.0
EASE_OFF_SOFT_OVERSHOOT = 0.3
EASE_OFF_HARD_OVERSHOOT = 0.5
EASE_OFF_SOFT_HOLD = timedelta(minutes=10)


def ease_off_eligible(
    mode: str,
    outdoor_temperature: float | None,
    heat_below: float,
    cool_above: float,
) -> bool:
    """Return whether the weather calls for easing off instead of stopping.

    Below the heat threshold (or above the cool one) a unit needs long runs
    just to hold target, so stopping at target only starts a sawtooth.
    """
    if outdoor_temperature is None or not math.isfinite(outdoor_temperature):
        return False
    if mode == "heat":
        return outdoor_temperature < heat_below
    if mode == "cool":
        return outdoor_temperature > cool_above
    return False


class EaseOff:
    """Keep a cycle running gently at target in extreme weather.

    When a heat or cool cycle reaches target and the weather qualifies, the
    controller lowers demand (a small setpoint offset and the lowest fan
    tier) instead of switching off. The cycle still ends if the room runs
    clearly past target, or stays a little past it for ten minutes, so
    easing off never banks more than half a degree.
    """

    def __init__(self) -> None:
        self.active = False
        self._over_since: datetime | None = None

    def reset(self) -> None:
        self.active = False
        self._over_since = None

    def decide(
        self, now: datetime, *, cooling: bool, current: float, target: float
    ) -> tuple[bool, str]:
        """Return (stop, reason) for a cycle whose stop condition is met."""
        # Round away float noise: 75 - 74.7 must count as 0.3°F past target.
        over = round(target - current if cooling else current - target, 6)
        if over >= EASE_OFF_HARD_OVERSHOOT:
            self.reset()
            return True, f"room {over:.1f}°F past target while easing off"
        if over >= EASE_OFF_SOFT_OVERSHOOT:
            if self._over_since is None:
                self._over_since = now
            elif now - self._over_since >= EASE_OFF_SOFT_HOLD:
                self.reset()
                return True, (
                    f"room held {EASE_OFF_SOFT_OVERSHOOT:.1f}°F past target for "
                    f"{int(EASE_OFF_SOFT_HOLD.total_seconds() // 60)} min"
                )
        else:
            self._over_since = None
        self.active = True
        return False, "easing off instead of stopping"


BIAS_COMP_MAX = 18.0
BIAS_SAMPLE_WINDOW = timedelta(minutes=30)
BIAS_MIN_SAMPLES = 5
BIAS_GLITCH = 20.0
BIAS_ENGAGE_SHORTFALL = 1.0
BIAS_ENGAGE_PINNED_WITHIN = 1.0
BIAS_ENGAGE_AFTER = timedelta(minutes=10)
# A smaller shortfall can also engage, but only if it lasts three times as
# long, which a normal start (about one deadband short) never does.
BIAS_ENGAGE_SLOW_SHORTFALL = 0.5
BIAS_ENGAGE_SLOW_AFTER = timedelta(minutes=30)
BIAS_ENGAGE_MAX_PROGRESS = 0.3
BIAS_HYSTERESIS = 0.5
BIAS_SLEW = 1.0
BIAS_SLEW_INTERVAL = timedelta(minutes=10)
BIAS_GAP = timedelta(minutes=5)
@dataclass(frozen=True)
class StallSettings:
    """Per-device thresholds for the unit-sensor correction and fan step-up.

    The defaults are the built-in behaviour. Shortfalls and gains are in
    degrees of the room sensor; durations are timedeltas.
    """

    bias_cap: float = 18.0
    fast_shortfall: float = 1.0
    fast_after: timedelta = timedelta(minutes=10)
    slow_shortfall: float = 0.5
    slow_after: timedelta = timedelta(minutes=30)
    min_gain: float = 0.3
    fan_step_enabled: bool = True
    fan_step_shortfall: float = 0.5
    fan_step_first_after: timedelta = timedelta(minutes=30)
    fan_step_after: timedelta = timedelta(minutes=10)


_BIAS_RUNNING_ACTION = {"heat": "heating", "cool": "cooling"}


class _ModeBias:
    def __init__(self) -> None:
        self.samples: deque[tuple[datetime, float]] = deque()
        self.estimate: float | None = None
        self.engaged = False
        self.applied = 0.0
        self.pinned_since: datetime | None = None
        self.pinned_room = 0.0
        self.short_since: datetime | None = None
        self.changed_at: datetime | None = None
        self.last_update: datetime | None = None
        self.wanted = 0.0


class BiasCompensator:
    """Correct the pushed setpoint for a unit sensor that misreads the room.

    A wall unit regulates its own sensor, which in heat often sits in the warm
    discharge air and reads several degrees above the room. Its thermostat is
    then satisfied, and the unit throttles or stops, while the room is still
    short of target. Adding the measured bias to the pushed setpoint makes the
    unit see the room's real shortfall.

    It is applied only to a unit that has shown the problem: the unit reads
    at or above (within a degree of) its own setpoint and the room gains less
    than 0.3 degrees, while the room stays at least a degree short of target
    for ten continuous minutes, or at least half a degree short for thirty.
    A normal start dips only briefly near target, so it cannot qualify. Once engaged, the correction stays
    engaged for that mode, across restarts. Units that keep
    delivering heat however their sensor reads are left unchanged. Only the
    demand-increasing side is used (a unit reading high in heat, or low in
    cool). The bias is the median of running samples over 30 minutes, which
    skips start-up, defrost and stale readings. The result is capped, and once
    engaged it moves in steps of at most a degree every ten minutes.
    """

    def __init__(self, settings: StallSettings | None = None) -> None:
        self._modes = {"heat": _ModeBias(), "cool": _ModeBias()}
        self._s = settings or StallSettings()
        self.reason = "no data"

    def state(self, mode: str) -> _ModeBias | None:
        return self._modes.get(mode)

    def applied(self, mode: str) -> float:
        """Return the signed setpoint adjustment currently in force."""
        state = self._modes.get(mode)
        if state is None:
            return 0.0
        return _mode_direction(mode) * state.applied

    def update(
        self,
        now: datetime,
        *,
        mode: str,
        room: float,
        target: float,
        unit_temp: float | None,
        unit_setpoint: float | None,
        unit_action: str | None,
        eligible: bool,
    ) -> float:
        """Consume one observation; return the signed setpoint adjustment."""
        state = self._modes.get(mode)
        if state is None or not math.isfinite(room) or not math.isfinite(target):
            return 0.0
        direction = _mode_direction(mode)
        if self._s.bias_cap <= 0:
            # A zero cap turns the correction off and forgets that it engaged.
            state.engaged = False
            state.applied = 0.0
            state.pinned_since = None
            state.short_since = None
            self.reason = "disabled"
            return 0.0
        if state.last_update is not None and (
            now < state.last_update or now - state.last_update > BIAS_GAP
        ):
            # A stopped cycle or clock reversal breaks the pinned interval.
            state.pinned_since = None
            state.short_since = None
        state.last_update = now

        usable = (
            eligible and unit_temp is not None and math.isfinite(unit_temp)
        )
        if usable and unit_action in (None, _BIAS_RUNNING_ACTION[mode]):
            raw = unit_temp - room
            if abs(raw) <= BIAS_GLITCH:
                if state.samples and now < state.samples[-1][0]:
                    state.samples.clear()
                state.samples.append((now, raw))
        cutoff = now - BIAS_SAMPLE_WINDOW
        while state.samples and state.samples[0][0] < cutoff:
            state.samples.popleft()
        if len(state.samples) >= BIAS_MIN_SAMPLES:
            state.estimate = float(median(v for _, v in state.samples))

        wanted = 0.0
        if state.estimate is not None:
            wanted = max(0.0, min(self._s.bias_cap, direction * state.estimate))
        state.wanted = wanted

        if not state.engaged:
            shortfall = (target - room) * direction
            pinned = (
                usable
                and unit_setpoint is not None
                and math.isfinite(unit_setpoint)
                and shortfall >= min(self._s.slow_shortfall, self._s.fast_shortfall)
                and (unit_setpoint - unit_temp) * direction
                <= BIAS_ENGAGE_PINNED_WITHIN
            )
            if pinned and state.pinned_since is not None and (
                (room - state.pinned_room) * direction >= self._s.min_gain
            ):
                # The room is recovering on its own; this is not a stall.
                pinned = False
            if not pinned:
                state.pinned_since = None
                state.short_since = None
            else:
                if state.pinned_since is None:
                    state.pinned_since = now
                    state.pinned_room = room
                # The fast path needs the full degree for the whole interval.
                if shortfall < self._s.fast_shortfall:
                    state.short_since = None
                elif state.short_since is None:
                    state.short_since = now
            if wanted > 0 and (
                (
                    state.short_since is not None
                    and now - state.short_since >= self._s.fast_after
                )
                or (
                    state.pinned_since is not None
                    and shortfall >= self._s.slow_shortfall
                    and now - state.pinned_since >= self._s.slow_after
                )
            ):
                state.engaged = True
                state.applied = round(wanted, 1)
                state.changed_at = now
                self.reason = "engaged: unit held at its setpoint short of target"
            else:
                self.reason = (
                    "not engaged (unit has not stalled short of target)"
                    if state.pinned_since is None
                    else "watching: unit at its setpoint short of target"
                )
            return direction * state.applied

        if abs(wanted - state.applied) >= BIAS_HYSTERESIS and (
            state.changed_at is None
            or now < state.changed_at
            or now - state.changed_at >= BIAS_SLEW_INTERVAL
        ):
            step = max(-BIAS_SLEW, min(BIAS_SLEW, wanted - state.applied))
            state.applied = round(state.applied + step, 1)
            state.changed_at = now
        self.reason = "engaged"
        return direction * state.applied

    def exhausted(self, mode: str) -> bool:
        """Return whether the engaged correction has nothing more to add.

        True when it is engaged and already within the hysteresis of what it
        wants, including when what it wants is held at the cap.
        """
        state = self._modes.get(mode)
        if state is None or not state.engaged:
            return False
        return state.wanted - state.applied < BIAS_HYSTERESIS

    def as_dict(self) -> dict[str, Any]:
        """Return restart-safe, attribute-friendly state."""
        return {
            "version": 1,
            **{
                mode: {
                    "estimate": round(s.estimate, 2)
                    if s.estimate is not None
                    else None,
                    "engaged": s.engaged,
                    "applied": round(_mode_direction(mode) * s.applied, 1),
                }
                for mode, s in self._modes.items()
            },
        }

    def restore(self, data: Any) -> None:
        """Restore per-mode estimates; ignore malformed or out-of-range state."""
        if not isinstance(data, dict) or data.get("version") != 1:
            return
        for mode, state in self._modes.items():
            item = data.get(mode)
            if not isinstance(item, dict):
                continue
            direction = _mode_direction(mode)
            try:
                estimate = item.get("estimate")
                estimate = None if estimate is None else float(estimate)
                applied = direction * float(item.get("applied", 0.0))
            except (TypeError, ValueError):
                continue
            if estimate is not None and (
                not math.isfinite(estimate) or abs(estimate) > BIAS_GLITCH
            ):
                continue
            if not math.isfinite(applied) or not 0.0 <= applied <= BIAS_GLITCH:
                continue
            # A cap lowered since the state was saved takes effect at once.
            applied = min(applied, self._s.bias_cap)
            state.estimate = estimate
            state.engaged = item.get("engaged") is True and self._s.bias_cap > 0
            state.applied = applied if state.engaged else 0.0


FAN_STALL_SHORTFALL = 0.5
FAN_STALL_FIRST_AFTER = timedelta(minutes=30)
FAN_STALL_AFTER = timedelta(minutes=10)
FAN_STALL_MAX_PROGRESS = 0.3
FAN_STALL_GAP = timedelta(minutes=5)


class FanStallBoost:
    """Step the fan up when the room stalls short of target at full push.

    When the pushed setpoint can rise no further (the unit-sensor correction
    is engaged and fully applied, or above what it now wants, with recovery
    near its maximum; or the setpoint is at the unit's limit), the only lever
    left is airflow. If the room stays at least half a degree short of target
    and gains less than 0.3 degrees over thirty minutes while the unit runs,
    and the setpoint is spent at that point, the fan goes one level above
    what the fan tiers pick. Thirty minutes rides out a normal start, where
    the room can sit still or dip before it climbs. The wait follows the room
    alone: a setpoint that is briefly not spent delays a step but does not
    restart it. Each further ten minutes without that much progress adds
    another level, up to the caller's limit (the highest non-turbo mode).

    A level is kept until the room reaches target or updates stop for five
    minutes; the controller also resets it when it stops or idles. A defrost
    holds it and restarts the wait afterwards, and a tick where the unit is
    not running applies no step but keeps the level.
    """

    def __init__(self, settings: StallSettings | None = None) -> None:
        self._s = settings or StallSettings()
        self.level = 0
        self.applied = 0
        self.reason = "idle"
        self._mode: str | None = None
        self._watch_since: datetime | None = None
        self._watch_room = 0.0
        self._last_update: datetime | None = None

    def reset(self, reason: str) -> None:
        self.level = 0
        self.applied = 0
        self.reason = reason
        self._mode = None
        self._watch_since = None

    def update(
        self,
        now: datetime,
        *,
        mode: str,
        room: float,
        target: float,
        push_exhausted: bool,
        running: bool,
        hold: bool,
        max_level: int,
    ) -> int:
        """Consume one observation; return the number of fan levels to add."""
        if self._last_update is not None and (
            now < self._last_update or now - self._last_update > FAN_STALL_GAP
        ):
            self.reset("restarted after a gap")
        self._last_update = now
        if not self._s.fan_step_enabled:
            self.reset("disabled")
            return self._applied(0)
        if mode not in ("heat", "cool") or not math.isfinite(room):
            self.reset("not heating or cooling")
            return self._applied(0)
        if mode != self._mode:
            self.reset("mode changed")
            self._mode = mode
        direction = _mode_direction(mode)
        shortfall = (target - room) * direction
        if shortfall <= 0:
            self.reset("room at target")
            self._mode = mode
            return self._applied(0)
        # The stored level is the most ever needed this episode. What is
        # applied is limited by how far the natural tier sits below the top,
        # which shifts as the error crosses a tier boundary; clamping the
        # stored level there would drop the fan back each time.
        max_level = max(0, max_level)
        if hold:
            self._watch_since = None
            self.reason = "holding through defrost"
            return self._applied(min(self.level, max_level))
        if not running:
            # A start settle or a single odd report; real stops reset this
            # explicitly (controller stop or idle) or through the update gap.
            self._watch_since = None
            self.reason = "paused: unit not running in this mode"
            return self._applied(0)
        if shortfall < self._s.fan_step_shortfall:
            self._watch_since = None
            self.reason = (
                f"holding +{self.level} until target" if self.level else "not stalled"
            )
            return self._applied(min(self.level, max_level))
        # The stall clock follows the room alone, so a setpoint that briefly
        # dips below its limit (recovery or the correction moving by a few
        # tenths) pauses a step instead of restarting the wait.
        if self._watch_since is None or (
            (room - self._watch_room) * direction >= self._s.min_gain
        ):
            self._watch_since = now
            self._watch_room = room
            self.reason = (
                f"holding +{self.level}; watching for a stall"
                if self.level
                else "watching: room short of target and not gaining"
            )
            return self._applied(min(self.level, max_level))
        dwell = self._s.fan_step_after if self.level else self._s.fan_step_first_after
        if not push_exhausted:
            self.reason = (
                f"holding +{self.level}; " if self.level else "watching: "
            ) + "room not gaining, but the setpoint can still rise"
            return self._applied(min(self.level, max_level))
        if now - self._watch_since >= dwell:
            if min(self.level, max_level) < max_level:
                self.level = min(self.level, max_level) + 1
                self.reason = (
                    f"stepped up to +{self.level}: room stalled "
                    f"{shortfall:.1f}°F short with the setpoint at its limit"
                )
            else:
                self.reason = (
                    f"at +{self.level}, the highest non-turbo fan; still stalled"
                )
            self._watch_since = now
            self._watch_room = room
        else:
            self.reason = (
                f"holding +{self.level}; watching for a stall"
                if self.level
                else "watching: room short of target with the setpoint at its limit"
            )
        return self._applied(min(self.level, max_level))

    def _applied(self, value: int) -> int:
        self.applied = value
        return value

    def as_dict(self) -> dict[str, Any]:
        return {
            "level": self.applied,
            "episode_level": self.level,
            "reason": self.reason,
        }


# ---------------------------------------------------------------------------
# Comfort schedule
# ---------------------------------------------------------------------------

# Early start: learned minutes to close the gap are stretched by this factor
# and padded, so the room is at target when the comfort period begins rather
# than still climbing.
EARLY_START_MARGIN = 1.25
EARLY_START_PAD = timedelta(minutes=10)
EARLY_START_MIN_CONFIDENCE = 0.5
# Effective heat and cool targets never come closer than this.
SCHEDULE_MIN_TARGET_GAP = 1.0

SCHEDULE_PERIOD_NONE = "none"
SCHEDULE_PERIOD_UNAVAILABLE = "unavailable"
SCHEDULE_PERIOD_COMFORT = "comfort"
SCHEDULE_PERIOD_SETBACK = "setback"
SCHEDULE_PERIOD_EARLY_START = "early_start"
SCHEDULE_PERIOD_HOLD = "hold"


@dataclass
class ScheduleSettings:
    """Comfort-schedule options; the defaults are the built-in behaviour."""

    heat_setback: float = 4.0
    cool_setback: float = 4.0
    early_start_max: timedelta = timedelta(minutes=120)
    # °F per minute assumed when too little has been learned (2 °F an hour).
    fallback_rate: float = 2.0 / 60.0


@dataclass
class ScheduleTargets:
    """Targets the controller should use for this tick."""

    heat: float
    cool: float
    period: str
    reason: str


def parse_event_time(value: Any) -> datetime | None:
    """Return a timezone-aware datetime from a datetime or ISO string."""
    if isinstance(value, datetime):
        parsed = value
    elif isinstance(value, str) and value:
        try:
            parsed = datetime.fromisoformat(value)
        except ValueError:
            return None
    else:
        return None
    if parsed.tzinfo is None:
        return None
    return parsed


def _iso(value: datetime | None) -> str | None:
    return value.isoformat() if value is not None else None


class ComfortSchedule:
    """Turn an on/off comfort schedule into effective heat and cool targets.

    While the schedule is on, the normal targets apply, or a heat_target and
    cool_target given in the active block's data. While it is off, the targets
    relax by the heat and cool setbacks. Before the next comfort period the
    normal targets apply early, by as long as the room needs at its learned
    rate (capped by early_start_max); once begun, that early start holds until
    the period starts so a warming room does not cut it short. A manual change
    outside plain comfort hours is a hold that lasts until the schedule next
    changes. Without a usable schedule the normal targets apply.
    """

    def __init__(self, settings: ScheduleSettings | None = None) -> None:
        self._s = settings or ScheduleSettings()
        self.settings = self._s
        self.hold: dict[str, Any] | None = None
        self.early_start_for: datetime | None = None
        self.planned_start: datetime | None = None
        self.period = SCHEDULE_PERIOD_NONE
        self.reason = "no comfort schedule"

    def set_hold(
        self,
        heat: float,
        cool: float,
        *,
        schedule_state: str | None,
        next_event: datetime | None,
    ) -> None:
        """Hold manually chosen targets until the schedule next changes."""
        self.hold = {
            "heat": float(heat),
            "cool": float(cool),
            "state": schedule_state,
            "until": next_event,
        }

    def clear_hold(self) -> None:
        self.hold = None

    def resolve(
        self,
        now: datetime,
        *,
        schedule_state: str | None,
        next_event: datetime | None,
        block_heat: float | None,
        block_cool: float | None,
        base_heat: float,
        base_cool: float,
        room: float | None,
        rates: dict[str, tuple[float | None, float]],
        allow_heat: bool,
        allow_cool: bool,
    ) -> ScheduleTargets:
        """Return this tick's targets and remember why."""
        self.planned_start = None
        if schedule_state not in ("on", "off"):
            self.early_start_for = None
            self.period = SCHEDULE_PERIOD_UNAVAILABLE
            self.reason = "comfort schedule unavailable; normal targets"
            return self._result(base_heat, base_cool)

        hold = self.hold
        if hold is not None:
            until = hold.get("until")
            if hold.get("state") != schedule_state or (
                until is not None and now >= until
            ):
                self.hold = None

        if schedule_state == "on":
            self.early_start_for = None
            heat = block_heat if block_heat is not None else base_heat
            cool = block_cool if block_cool is not None else base_cool
            self.period = SCHEDULE_PERIOD_COMFORT
            self.reason = (
                "comfort period (targets from the schedule block)"
                if block_heat is not None or block_cool is not None
                else "comfort period"
            )
        else:
            heat = base_heat - self._s.heat_setback
            cool = base_cool + self._s.cool_setback
            self.period = SCHEDULE_PERIOD_SETBACK
            self.reason = "outside comfort hours; setback targets"
            if self.early_start_for is not None and (
                next_event != self.early_start_for or now >= self.early_start_for
            ):
                self.early_start_for = None
            if (
                self.early_start_for is None
                and next_event is not None
                and now < next_event
                and self._s.early_start_max > timedelta(0)
            ):
                lead = self._lead_time(
                    base_heat, base_cool, room, rates, allow_heat, allow_cool
                )
                if lead > timedelta(0):
                    self.planned_start = next_event - lead
                    if now >= self.planned_start:
                        self.early_start_for = next_event
            if self.early_start_for is not None:
                heat, cool = base_heat, base_cool
                self.period = SCHEDULE_PERIOD_EARLY_START
                self.reason = (
                    "early start for the comfort period at "
                    f"{self.early_start_for.isoformat()}"
                )

        if self.hold is not None:
            heat, cool = self.hold["heat"], self.hold["cool"]
            self.period = SCHEDULE_PERIOD_HOLD
            until = self.hold.get("until")
            self.reason = (
                f"manual hold until {until.isoformat()}"
                if until is not None
                else "manual hold until the schedule changes"
            )
        return self._result(heat, cool)

    def _lead_time(
        self,
        base_heat: float,
        base_cool: float,
        room: float | None,
        rates: dict[str, tuple[float | None, float]],
        allow_heat: bool,
        allow_cool: bool,
    ) -> timedelta:
        if room is None or not math.isfinite(room):
            return timedelta(0)
        gaps = []
        if allow_heat and base_heat - room > 0:
            gaps.append(("heat", base_heat - room))
        if allow_cool and room - base_cool > 0:
            gaps.append(("cool", room - base_cool))
        lead = timedelta(0)
        for mode, gap in gaps:
            rate, confidence = rates.get(mode, (None, 0.0))
            if rate is None or rate <= 0 or confidence < EARLY_START_MIN_CONFIDENCE:
                rate = self._s.fallback_rate
            minutes = gap / rate * EARLY_START_MARGIN
            lead = max(lead, timedelta(minutes=minutes) + EARLY_START_PAD)
        return min(lead, self._s.early_start_max)

    def _result(self, heat: float, cool: float) -> ScheduleTargets:
        if cool < heat + SCHEDULE_MIN_TARGET_GAP:
            cool = heat + SCHEDULE_MIN_TARGET_GAP
        return ScheduleTargets(heat, cool, self.period, self.reason)

    def as_dict(self) -> dict[str, Any]:
        hold = None
        if self.hold is not None:
            hold = {
                "heat": self.hold["heat"],
                "cool": self.hold["cool"],
                "state": self.hold.get("state"),
                "until": _iso(self.hold.get("until")),
            }
        return {
            "period": self.period,
            "reason": self.reason,
            "hold": hold,
            "early_start_for": _iso(self.early_start_for),
            "planned_early_start": _iso(self.planned_start),
        }

    def restore(self, data: Any) -> None:
        """Restore a hold and an early start that has already begun."""
        if not isinstance(data, dict):
            return
        hold = data.get("hold")
        if isinstance(hold, dict):
            try:
                heat = float(hold["heat"])
                cool = float(hold["cool"])
            except (KeyError, TypeError, ValueError):
                heat = cool = math.nan
            if math.isfinite(heat) and math.isfinite(cool) and heat < cool:
                self.hold = {
                    "heat": heat,
                    "cool": cool,
                    "state": hold.get("state"),
                    "until": parse_event_time(hold.get("until")),
                }
        self.early_start_for = parse_event_time(data.get("early_start_for"))


# ---------------------------------------------------------------------------
# Quiet fan hours
# ---------------------------------------------------------------------------


@dataclass
class QuietSettings:
    """Quiet-fan options; the defaults are the built-in behaviour."""

    shortfall: float = 1.0
    step_after: timedelta = timedelta(minutes=30)
    min_gain: float = 0.3


class QuietFan:
    """Keep the fan at its quietest during quiet hours unless the room falls behind.

    Level 0 is the quiet mode. If the room stays at least `shortfall` short of
    target and gains less than `min_gain` for `step_after` while the unit runs,
    the fan goes up one level, up to the caller's limit; each further wait
    without that much progress adds another. Once the room is back within half
    the shortfall, the fan comes down one level per `step_after`. A defrost
    holds the level, a tick where the unit is not running keeps it without
    counting, and the controller resets it when a cycle ends.
    """

    def __init__(self, settings: QuietSettings | None = None) -> None:
        self._s = settings or QuietSettings()
        self.level = 0
        self.reason = "idle"
        self._mode: str | None = None
        self._watch_since: datetime | None = None
        self._watch_room = 0.0
        self._down_since: datetime | None = None
        self._last_update: datetime | None = None

    def reset(self, reason: str) -> None:
        self.level = 0
        self.reason = reason
        self._mode = None
        self._watch_since = None
        self._down_since = None

    def update(
        self,
        now: datetime,
        *,
        mode: str,
        room: float,
        target: float,
        running: bool,
        hold: bool,
        max_level: int,
    ) -> int:
        """Consume one observation; return the ladder level to use."""
        if self._last_update is not None and (
            now < self._last_update or now - self._last_update > FAN_STALL_GAP
        ):
            self.reset("restarted after a gap")
        self._last_update = now
        if mode not in ("heat", "cool") or not math.isfinite(room):
            self.reset("not heating or cooling")
            return 0
        if mode != self._mode:
            self.reset("mode changed")
            self._mode = mode
        max_level = max(0, max_level)
        self.level = min(self.level, max_level)
        if hold:
            self._watch_since = None
            self._down_since = None
            self.reason = f"holding level {self.level} through defrost"
            return self.level
        if not running:
            self._watch_since = None
            self._down_since = None
            self.reason = f"level {self.level}; unit not running in this mode"
            return self.level
        direction = _mode_direction(mode)
        shortfall = (target - room) * direction
        if shortfall >= self._s.shortfall:
            self._down_since = None
            if self._watch_since is None or (
                (room - self._watch_room) * direction >= self._s.min_gain
            ):
                self._watch_since = now
                self._watch_room = room
                self.reason = f"level {self.level}; room {shortfall:.1f}°F short, watching"
            elif now - self._watch_since >= self._s.step_after:
                if self.level < max_level:
                    self.level += 1
                    self.reason = (
                        f"stepped up to level {self.level}: room {shortfall:.1f}°F "
                        "short and not gaining"
                    )
                else:
                    self.reason = (
                        f"at level {self.level}, the highest allowed in quiet "
                        "hours; still short"
                    )
                self._watch_since = now
                self._watch_room = room
            else:
                self.reason = (
                    f"level {self.level}; room {shortfall:.1f}°F short and not "
                    "gaining, waiting"
                )
            return self.level
        self._watch_since = None
        if shortfall <= self._s.shortfall / 2 and self.level > 0:
            if self._down_since is None:
                self._down_since = now
            if now - self._down_since >= self._s.step_after:
                self.level -= 1
                self._down_since = now
                self.reason = f"stepped down to level {self.level}: room recovered"
            else:
                self.reason = f"level {self.level}; room recovered, stepping down soon"
            return self.level
        self._down_since = None
        self.reason = f"level {self.level}" if self.level else "quietest fan"
        return self.level

    def as_dict(self) -> dict[str, Any]:
        return {"level": self.level, "reason": self.reason}
