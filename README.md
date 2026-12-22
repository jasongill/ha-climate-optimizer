# Climate Optimizer

A Home Assistant custom integration that wraps a "dumb" climate device (such as a mini split with an unreliable or poorly located internal sensor) with a **virtual climate entity** driven by an external temperature/humidity sensor in the same room.

Each virtual climate device pairs one room sensor with one downstream climate entity and runs its own control loop, so you can get tight room-level behavior out of equipment that would otherwise let temperature drift or idle its indoor fan 24/7.

## v0.17.2 — ready for Home Assistant 2027.11

- **New temperature API.** Home Assistant 2026.11 renamed the climate
  temperature members (`native_current_temperature` and friends) and stops
  supporting the old names in 2027.11. The entity now uses the new names on
  2026.11 and later, and the old ones on earlier versions, so the
  deprecation warnings are gone. Displayed temperatures and thermostat
  changes behave as before, in °F and °C.
- **New device lookup.** Assigning the device to its area now uses
  `async_get_device_by_identifier` (Home Assistant 2026.8+), since
  `async_get_device` stops working in 2027.8. Older versions use the
  previous call.
- The minimum Home Assistant version is unchanged (2026.3.0).

## v0.17.1 — early start on time

- **Early start accounts for the fan tiers.** A run starts on the tier for the
  whole gap and drops to lower, slower tiers as the room closes in. v0.17.0
  timed the whole gap at the starting tier's rate, so a large setback could
  finish late. Each tier's share of the gap is now timed at its own learned
  rate.
- **A thin outdoor-temperature bucket no longer hides a learned rate.** When
  the bucket for the current outdoor temperature has only a few samples, the
  fan's rate across all weather is used instead of the fallback rate.

## v0.17.0 — comfort schedules and quiet fan hours

- **Comfort schedule.** Pick a Home Assistant Schedule helper under
  **Configure → Schedules**. While it is on, the normal targets apply (or a
  `heat_target` / `cool_target` set in the active block's data); while it is
  off, the targets relax by a heat and a cool setback (4° by default).
- **Early start.** Before comfort hours begin, the normal targets come back
  early enough for the room to be there on time, using the room's learned
  heating or cooling rate and the outdoor temperature (2 °F an hour until a
  rate is learned), and never more than 2 hours early by default.
- **Manual changes hold.** A thermostat change outside plain comfort hours
  holds until the schedule next changes; during comfort hours it changes the
  normal targets, as before.
- **Quiet fan hours.** Pick a second schedule (or the same one) and a quiet
  fan mode, such as the unit's mute or silent mode. While it is on, the unit
  runs at that mode and accepts longer runs. The fan steps up one level only
  when the room stays at least 1° short without progress for 30 minutes, up
  to a highest mode you choose, and steps back down once the room recovers.
- **Target edits in the options stick.** Changing the heat or cool target
  under Configure → Targets & Area now takes effect after the reload instead
  of being replaced by the targets saved before it. A restart still keeps
  targets set from the thermostat.
- **Nothing changes without a schedule.** With no schedule picked, the
  targets, fan and commands are exactly as in v0.16.1. See
  [Schedules](#options-configure--schedules).

## v0.16.1 — safer emergency fallback and Celsius-step setpoints

- **No emergency during startup.** For the first 2 minutes after the
  integration starts, an unavailable room sensor is treated as still loading:
  the downstream is left as it is instead of entering emergency mode. Stale or
  stuck sensors are handled as before.
- **The indoor guard no longer fights the weather.** With an outdoor reading,
  the unit's own temperature can request emergency cooling only at 65°F
  outdoor or warmer, and emergency heating only at 80°F or cooler. A unit that
  was heating reads hot from its warm coil long after it stops; that reading
  could previously switch the unit to cooling on a mild or cold day. Outside
  those limits the outdoor thresholds decide alone.
- **Setpoints in Celsius steps confirm.** A unit that stores its setpoint in
  0.5 °C steps reports a °F request up to 1° off (80 shows as 79). A reported
  setpoint within 1° of the request now counts as confirmed, so it is no
  longer resent until the retry cap. A larger miss is still corrected.

## v0.16.0 — stall tuning in the options

- **Per-device settings instead of fixed thresholds.** The unit-sensor
  correction and the fan step-up thresholds are now options on each device,
  under **Configure → Stall Correction & Fan Step-up**: the correction's cap,
  its fast and slow switch-on rules, the room gain that counts as progress,
  and the fan step-up's on/off switch, shortfall and waits. The defaults are
  the v0.15.0 behaviour, so nothing changes unless you edit them. See
  [Stall correction & fan step-up settings](#options-configure--stall-correction--fan-step-up).

## v0.15.0 — a larger unit-sensor correction that switches on sooner

- **Higher cap.** The unit-sensor correction is now capped at 18°F instead of
  10°F. Some units read 14–15°F above the room in cold weather, and the old
  cap left them throttling on their own sensor. 18°F covers that with room to
  spare and stays under the 20°F glitch limit for readings.
- **Switches on for a smaller, longer stall.** Besides the existing rule (1°F
  short for 10 minutes), the correction now also switches on when the room
  stays at least 0.5°F short for 30 minutes, with the unit at its own setpoint
  and the room gaining under 0.3°F. A normal start is a short dip near target
  and does not last that long. The slew, hysteresis, filtering and fan step-up
  logic are unchanged. See [Unit-sensor correction](#unit-sensor-correction).

## v0.14.0 — step the fan up when the setpoint has nothing left

- **Fan step-up on a stall.** When the pushed setpoint can rise no further
  (the unit-sensor correction is engaged and fully applied with recovery at
  its maximum, or the setpoint is at the unit's limit) and the room stays at
  least 0.5°F short of target, gaining under 0.3°F in 30 minutes, the fan goes
  one level above what the fan tiers pick. Each further 10 minutes without
  progress adds another level, up to the highest non-turbo mode. It drops back
  to the normal tier when the room reaches target or the unit stops. The fan
  tier thresholds are unchanged. See [Fan step-up](#fan-step-up).

## v0.13.0 — correct for a unit sensor that reads the wrong temperature

- **Unit-sensor correction.** A wall unit regulates its own sensor, which in
  heat often sits in its warm discharge air and reads 7–8°F above the room. Its
  thermostat is then satisfied, and it throttles or stops, while the room is
  still short. When a unit shows that (for 10 minutes the room stays at least
  1°F short of target and gains under 0.3°F, while the unit reads at or near
  its own setpoint), the
  controller adds the measured bias to the pushed setpoint, so the unit sees
  the room's real shortfall. Units whose rooms keep warming are left
  unchanged. See [Unit-sensor correction](#unit-sensor-correction).

## v0.12.0 — defrost awareness and ease-off in extreme weather

- **Defrost awareness.** During a heat pump defrost and the indoor-coil recovery
  after it, the controller holds the setpoint and fan instead of escalating. It
  makes no marginal stop decision, pauses recovery compensation, and keeps the
  window out of thermal learning and the unit-sensor bias. Afterwards the fan
  runs one tier higher for 10 minutes. Pick each unit's defrost binary sensor in
  **Advanced options**; without one, a sustained `drying` action in heat mode is
  used.
- **Ease off instead of stopping.** Below the per-unit ease-off heat threshold
  (default 40°F outdoor) or above the cool threshold (default 90°F), a cycle
  that reaches target lowers its setpoint offset to 1°F and drops to the lowest
  fan tier instead of switching off. It still stops 0.5°F past target, or after
  10 minutes at 0.3°F past. Needs an outdoor sensor.
- New `defrost` and `ease_off_*` attributes and status text show both features.

## v0.9.3 — temperature controls match the selected mode

- Cool mode shows a single cooling setpoint (blue), and heat mode shows a single
  heating setpoint (red). Heat/cool mode keeps the combined red/blue range.
- Adjusting a single setpoint updates only the selected mode's target.
- Both targets persist across restarts, including while in heat or cool mode.

## v0.9.2 — recovery from unconfirmed commands

- Lost mode, temperature, and fan commands retry after 30 seconds, then 60,
  120, 240, and at most 300 seconds between attempts. Retries run on the next
  control event or configured timer tick after that delay; confirmed commands
  are not repeated. Service calls time out after 30 seconds.
- A downstream disconnect clears stale pending commands on recovery, including
  brief disconnects. The controller reconciles the current demand automatically.
- Off commands also retry, including when the virtual thermostat is switched off
  while the split is disconnected. Manual mode changes serialize with the control
  loop so an in-flight cooling pass cannot overwrite an off request.
- Status distinguishes requested heating/cooling from the downstream's confirmed
  mode. `last_sent` and `command_attempts` expose outstanding requests; retries and
  service failures are logged.
- Thermal learning skips unconfirmed operation and breaks observations across
  disconnects or missing room-sensor data, preserving previously learned values.

Confirmation means the downstream HA entity reports the requested mode; it does
not independently verify compressor operation. Existing room-sensor safeguards,
comfort targets, and minimum-cycle rules continue to apply.

## What it does

For every virtual climate device you create, the integration:

- Reads a **room temperature sensor** you pick (and optionally a humidity sensor for display).
- Watches a **target range** with a configurable hysteresis deadband.
- Drives a **downstream climate entity** (the real mini split) to hit that range.
- Picks a **fan mode** based on how far the room is from the target band.
- Turns the downstream unit **fully off** once the room is back in range — no idling fan.
- Respects a **minimum cycle time** between transitions to protect the compressor.
- Falls back to a conservative **emergency mode** if the room sensor goes offline, optionally gated by an outdoor temperature sensor, to protect the room (and your pipes) until the sensor comes back.

The virtual entity exposes a `decision_reason` attribute so you can see, at a glance, why it is doing whatever it is doing.

## How the control loop works

The state machine uses hysteresis, temperature trajectory, and an explicit post-cycle settling period:

- **Start cooling** when the room climbs to `cool_target + deadband`. Command the downstream unit to `cool` with a setpoint pushed `setpoint_offset` degrees **below** the cool target, so the unit actually runs instead of thinking it is already at temperature.
- **Start heating** when the room drops to `heat_target - deadband`. Mirror image: command `heat` with a setpoint pushed `setpoint_offset` degrees **above** the heat target.
- **Ease off near target** by shrinking the downstream setpoint offset toward 2°F. This lets an inverter run longer at lower output instead of repeatedly demanding maximum capacity.
- **Stop conservatively** at the filtered room target, or slightly early only when a high-confidence five-minute projection agrees with the live trend. Afterward, observe room mixing only while demand remains satisfied; crossing a normal start threshold ends the mixing window immediately.
- On every tick, the commanded fan mode is re-evaluated based on the current error from the target band and the configured fan tiers.

Downstream commands are de-duplicated — the integration only resends mode/setpoint/fan changes when they actually differ from the downstream entity's current state.

## Low-sawtooth control

Remote room sensors react more slowly than air at a wall-mounted mini split. The integration keeps a de-duplicated 20-minute sample buffer, filters the three most recent readings with a median, and fits a temperature slope over the last 10 minutes. A five-minute projection allows cooling or heating to stop before sensor lag carries the room through the target.

The configured downstream offset is the maximum base offset. Within 1°F of target, the controller uses at most a 2°F offset; from 1–3°F error it interpolates smoothly toward the configured maximum. Fan mode continues to follow the configured tiers. The only automatic step past the natural tier is a 10-minute, one-tier bump after a heat pump defrost (see below).

### Unit-sensor correction

A mini split runs until its own sensor reaches its setpoint. When that sensor reads well above the room in heat (or below it in cool), the unit throttles or stops while the room is still short, and the gentle offset near target makes this worse. For example, if a unit's sensor reads 8°F above a room that should be at 68°F, a pushed setpoint of 70–74°F leaves it idling several degrees short.

The controller corrects for this, but only on a unit that has shown the problem: the unit reads at or above (within 1°F of) its own setpoint and the room gains less than 0.3°F, while the room stays at least 1°F short of target for 10 continuous minutes, or at least 0.5°F short for 30. A normal start dips only briefly near target, so it cannot qualify, and a room that is warming on its own does not count. Once engaged, the correction stays engaged for that mode, including across restarts; `unit_bias_compensation` shows whether it is. Once engaged, the correction is added to the pushed setpoint (target + gentle offset + correction), which makes the unit see the room's real shortfall:

- The bias is the median of the unit-minus-room difference over the last 30 minutes, using only readings taken while the unit reports heating (or cooling), after the start settle, outside a defrost window, and not stale. Readings more than 20°F off are discarded.
- Only the demand-increasing side is used: a unit reading high in heat, or low in cool. Heat and cool are tracked separately.
- The correction is capped at 18°F by default (readings more than 20°F off are discarded as glitches), ignores changes under 0.5°F, and moves at most 1°F every 10 minutes. The downstream min/max clamp still applies, and the controller still stops at the room target.
- It is saved in the entity's state, so a restart or options change does not drop it.

The switch-on rules, the gain that counts as progress, and the cap are per-device settings; see [Stall correction & fan step-up settings](#options-configure--stall-correction--fan-step-up). The values above are the defaults.

The `downstream_sensor_bias` attribute remains the fast diagnostic average; `unit_bias_compensation` shows the filtered estimate, whether the correction is engaged, and the value applied, per mode.

### Fan step-up

The fan tiers pick the fan speed from the room's error, so a room that sits just under 1°F short stays on the lowest tier. On a unit whose setpoint is already spent, that can hold the room short all night: with the unit-sensor correction at its cap and recovery at its maximum, a room can sit about 1°F under target from evening to morning in cold weather with the fan on low the whole time.

When the setpoint has nothing left to give, the controller uses airflow instead:

- **When.** The unit is running (heat or cool, after the start settle), the room is at least 0.5°F short of target, and the setpoint can rise no further. "Can rise no further" means the unit-sensor correction is engaged and fully applied (or above what it now wants) with recovery within 0.5°F of its maximum, or the setpoint is at the unit's min/max.
- **How fast.** The first step comes after 30 minutes in which the room gains less than 0.3°F; a normal start, where the room can sit still or dip before it climbs, rides that out. Each further 10 minutes without that much progress adds another level. The wait follows the room alone: if the setpoint is briefly not spent (recovery or the correction still moving), the step waits for it rather than starting over. Progress of 0.3°F restarts the wait, and a room that is under 0.5°F short keeps its level without stepping further.
- **How far.** Up to the highest fan tier that is not turbo. A level added on top of the natural tier stays put when the error crosses a tier boundary, so the fan does not flicker.
- **Until.** The room reaches target, the controller stops or idles, or updates stop for 5 minutes. A defrost holds the level and restarts the wait afterwards. The post-defrost fan boost and the temporary fan limit still apply. The level is not saved, so a restart or options change starts the wait over.

The shortfall, the waits, the gain that counts as progress, and whether the step-up runs at all are per-device settings; the values above are the defaults.

`fan_stall_boost` shows the current level and why, and the decision reason includes a "Stall fan step" note while it is watching or active.

### Ease off instead of stopping in extreme weather

When the outdoor temperature is below the **ease-off heat threshold** (default 40°F) or above the **ease-off cool threshold** (default 90°F), a unit needs long runs just to hold target. Stopping at target then only starts a sawtooth: the room can fall most of a degree within 10 minutes of every stop. So when a cycle reaches target in that weather, the controller eases off instead of stopping: it cuts the setpoint offset to 1°F and drops to the lowest fan tier. If the room falls back below target, normal demand resumes.

The cycle still ends if the room gets 0.5°F past target, or stays 0.3°F past it for 10 minutes. The thresholds are set per unit under **Advanced options** and are compared against that unit's outdoor sensor. Without an outdoor sensor, cycles always stop at target. Set the heat threshold very low, or the cool threshold very high, to disable either side.

The defaults are conservative starting points: in winter testing, heat duty passed about 70% somewhere between roughly 40°F and 50°F outdoor depending on the unit, while some units never needed long runs. The cool default rests on thinner summer data. Outdoor sensors mounted on or near the unit often read hot, so set thresholds in your sensor's own terms. Per-unit values may suit better.

### Defrost awareness

In heat mode the outdoor coil periodically defrosts. During it the indoor fan stops and the indoor coil runs cold, so the room falls, and the unit's own sensor plunges, for reasons the controller cannot fix. In cold, damp weather this can happen every hour or two, and each one can cut heat for 15–20 minutes, including the time the coil takes to warm back up.

The controller treats defrost and the coil recovery after it as one window. During that window it:

- keeps the pre-defrost setpoint and fan instead of escalating as the room drops;
- makes no stop decision;
- pauses recovery compensation without discarding it;
- keeps the window's readings out of thermal learning and the unit-sensor bias;
- ignores the unit's reading in the indoor emergency guard.

The window starts when the optional **defrost binary sensor** turns on. Without one, it starts when the unit reports a `drying` action in heat mode for at least 60 seconds; brief flashes at normal starts are ignored. It ends when the unit reports `heating` again and its own reading is back within 2°F of the pre-defrost value, or 15 minutes after the defrost itself ends, whichever comes first. The fan then runs one tier higher for 10 minutes to restore the lost heat, still subject to any temporary fan limit.

### Continuous learning

Each virtual device continuously learns bounded temperature-change rates separately for heating and cooling, for every fan mode it actually uses. When an outdoor sensor is configured, it also keeps coarse 10°F outdoor-temperature buckets so a mild spring day does not overwrite peak-summer behavior. The learner blends those estimates with the live room trend and learns the remaining temperature drift after shutdown.

Learning persists in the entity's restored state across Home Assistant restarts. Confidence rises gradually over repeated observations. A large temperature discontinuity while the equipment is idle is treated as a likely sensor move: confidence is reduced and adaptation temporarily speeds up. Learned rates affect predictive stopping only—they cannot select a higher fan tier, exceed a temporary fan limit, or push a more aggressive downstream setpoint. (The separate unit-sensor correction does raise the setpoint; see above.)

### Visibility
Control estimates and diagnostics are exposed as entity attributes:

| Attribute | Meaning |
| --- | --- |
| `decision_reason` | Plain-language description of the current control decision |
| `filtered_room_temperature` | Median-filtered room temperature used for control |
| `room_temperature_slope_per_minute` | Least-squares slope over recent readings |
| `projected_room_temperature_5m` | Five-minute room-temperature projection |
| `thermal_learning_confidence` | Confidence in the active mode/fan/outdoor model (0–1) |
| `thermal_learning` | Persistent learned rates, post-stop drift, sample counts, and detected sensor moves |
| `settling_remaining_seconds` | Time before a post-cycle restart is allowed |
| `downstream_sensor_bias` | Smoothed delta between minisplit sensor and room sensor |
| `downstream_sensor_stale` | True when the minisplit sensor has frozen |
| `unit_bias_compensation` | Per mode: filtered unit-sensor bias `estimate`, whether the correction is `engaged`, and the `applied` setpoint correction |
| `fan_stall_boost` | Fan levels added above the natural tier because the room stalled with the setpoint spent (`level`, as applied now; `episode_level`, the most reached in this stall), and why (`reason`) |
| `downstream_sensor_age_s` | Seconds since the minisplit sensor last reported a new value |
| `recent_heat_starts` / `recent_cool_starts` | Recent cycle start timestamps for diagnostics |
| `defrost` | Defrost window `phase` (`defrost`, `recovery` or none), detection `source`, `count_since_restart`, `last_started`, `last_ended`, `fan_boost_active` |

## Configuration

### Setup (initial)

When you add the integration, you only need to provide the essentials. Everything else uses conservative defaults.

| Field | Meaning | Default |
| --- | --- | --- |
| Virtual Climate Device Name | Name for the virtual climate entity | — |
| Room temperature sensor | Temperature sensor to read | — |
| Room humidity sensor | Optional, used for display | — |
| Downstream climate entity | The real mini split to command | — |
| Area | Optional area assignment for the device | — |
| Heat target | Below this, start heating (°F). Adjustable later from the thermostat card; persists across restarts. | 62 |
| Cool target | Above this, start cooling (°F). Adjustable later from the thermostat card; persists across restarts. | 74 |

### Options (Configure → Targets & Area)

After setup, use **Configure** on the integration entry to adjust heat/cool targets and area assignment.

### Options (Configure → Advanced Settings)

For power users. Most installs should begin with the defaults and tune from observed room history.

| Field | Meaning | Default |
| --- | --- | --- |
| Deadband | Hysteresis before starting a cycle (°F) | 0.5 |
| Setpoint offset | Maximum base offset past the target | 4 |
| Maximum additional recovery offset | Extra offset for sustained stalls; 0 disables, maximum 6°F | 0 |
| Recovery delay | Minutes of insufficient progress before the first boost (10–120) | 25 |
| Minimum cycle time | Seconds to wait between transitions | 300 |
| Maximum room mixing time | Maximum seconds to observe room mixing after shutdown while demand remains satisfied | 120 |
| Control loop interval | Safety-net tick in addition to sensor updates (s) | 30 |
| Start measurement delay | Seconds to ignore stop threshold after cycle start (avoids sensor blowby false stops) | 120 |
| Room sensor stale minutes | If the room sensor hasn't reported in this many minutes (unchanged readings count as reports), treat it as lost and trigger emergency mode (0 to disable) | 60 |
| Fan tiers (4 tiers) | Maps error-from-target to a fan mode name. Defaults: ≤1°F → `low`, ≤3°F → `medium`, ≤5°F → `high`, everything else → `turbo`. Fan mode names are free-form strings, so any downstream unit's naming works. | See left |
| Emergency fallback | When the room sensor is unavailable, stale, or stuck: use coarse unit-indoor guardrails and outdoor-temperature fallback. | Enabled |
| Unit indoor emergency guard | Use the mini split's reported indoor temperature only for emergency protection while the room sensor is lost | Enabled |
| Indoor emergency thresholds | Heat at or below 55°F; cool at or above 85°F. Configurable ranges: 40–60°F for heat, 80–100°F for cool | 55 / 85 |
| Outdoor temp sensor | For seasonal learning and emergency fallback decisions | — |
| Emergency thresholds | Force heat below 40°F outdoor, force cool above 90°F outdoor | 40 / 90 |
| Emergency setpoints | Conservative fixed setpoints during emergency | Heat 62°F, Cool 80°F |
| Emergency fan mode | Fan mode during emergency | `high` |

Emergency mode respects the virtual entity's current `hvac_mode` — if you've set it to `heat_only`, it won't emergency-cool you.

### Options (Configure → Stall Correction & Fan Step-up)

Thresholds for the [unit-sensor correction](#unit-sensor-correction) and the [fan step-up](#fan-step-up). The defaults suit most units; change them per device only if its attributes show a reason (for example, `unit_bias_compensation` with an `estimate` above the cap, or a room that sits just short of target for hours). Temperatures are in the room sensor's degrees.

| Setting | Default | Range | What it does |
|---|---|---|---|
| Maximum unit-sensor correction | 18 | 0–19.5 | Largest bias the correction adds to the pushed setpoint. 0 turns the correction off. The downstream min/max still clamps the setpoint. |
| Fast rule: shortfall | 1.0 | 0.3–5 | The correction switches on when the room is at least this far short… |
| Fast rule: minutes | 10 | 5–120 | …for this long, with the unit within 1° of its own setpoint and the room not gaining. |
| Slow rule: shortfall | 0.5 | 0.3–5 | A second, slower rule for a room that sits just short for a long time. Set it equal to the fast shortfall to use the fast rule only. |
| Slow rule: minutes | 30 | 10–240 | Keep this longer than a normal start, so a brief dip near target never switches the correction on. |
| Progress that counts as not stalled | 0.3 | 0.1–2 | A room gain of at least this much restarts the wait, for both the correction and the fan step-up. |
| Step the fan up | on | on/off | Turns the fan step-up on or off. |
| Fan step-up: shortfall | 0.5 | 0.3–5 | Only steps when the room is at least this far short. |
| Fan step-up: first wait | 30 | 10–240 | Stalled minutes before the first step; long enough to ride out a normal start. |
| Fan step-up: further waits | 10 | 5–120 | Stalled minutes before each further step. The fan never steps into turbo. |

Once a unit's correction has switched on, it stays on for that mode across restarts and option changes. Lowering the cap takes effect at once; to make a unit start over, set the cap to 0 and back.

### Options (Configure → Schedules)

Both features are optional and per device; leave an entity empty to turn that
feature off. Create the schedules under **Settings → Devices & services →
Helpers → Schedule**. An `input_boolean` or `binary_sensor` also works, but only
a Schedule helper says when the next period starts, which early start needs.
Temperatures are in the room sensor's degrees.

**Comfort schedule.** While the schedule is on, the device uses its normal
heat and cool targets. While it is off, the heat target drops by the heat
setback and the cool target rises by the cool setback. To use different
targets in one block, add data to that block in the Schedule helper, for
example `heat_target: 68` or `cool_target: 75`; Home Assistant exposes it
only while the block is active.

Before each comfort period starts, the normal targets come back early by
the time the room needs to close the gap, plus 25% and 10 minutes. A run
starts on the fan tier for the whole gap and drops to lower tiers as it
closes, so each tier's share of the gap is timed at the room's learned rate
for that mode, fan and outdoor temperature. Where a rate has not been learned
with reasonable confidence, the fallback rate is used for that share. Once
an early start has begun it holds until the period starts. It runs on the
normal fan tiers unless quiet fan hours are on at the same time.

A thermostat change during setback, an early start, or a block with its own
targets is a hold: it lasts until the schedule next changes, and the normal
targets are kept. A change during plain comfort hours changes the normal
targets. If the schedule entity is missing or unavailable, the normal targets
apply. The `comfort_schedule_state` attribute shows the period, any hold, and
the planned early start; `effective_heat_target` and `effective_cool_target`
show the targets in force, and the decision reason says why.

| Setting | Default | Range | What it does |
|---|---|---|---|
| Comfort schedule | none | entity | On = normal targets, off = setbacks. |
| Heat setback | 4 | 0–15 | How far the heat target drops outside comfort hours. |
| Cool setback | 4 | 0–15 | How far the cool target rises outside comfort hours. |
| Early start: maximum minutes | 120 | 0–360 | The most it will start before comfort hours. 0 turns early start off. |
| Early start: fallback rate | 2 | 0.5–10 | Degrees per hour assumed until a rate is learned. |

**Quiet fan hours.** While the quiet schedule is on, the unit runs its quiet
fan mode instead of the fan tiers, accepting longer runs. Pick the mode from
the unit's own list (for example a mute or silent mode below the tier modes);
left empty, the lowest tier mode is used. If the room stays at least the quiet
shortfall short of target and gains less than the stall-tuning progress figure
for the quiet wait, the fan goes up one level (through the tier modes, in
order), and again after each further wait, up to the highest mode allowed.
Once the room is back within half the shortfall, the fan comes down one level
per wait. The setpoint levers (offset, unit-sensor correction, recovery) work
as usual and, with the default waits, usually act before the fan does.

During quiet hours the stall fan step-up and the post-defrost fan boost are
off; easing off uses the quiet mode; a defrost keeps the fan as it was; and a
temporary fan limit still applies, so the lower of the two wins. Emergency
fallback ignores quiet hours. The `quiet_fan` attribute shows the ladder, the
level and why.

| Setting | Default | Range | What it does |
|---|---|---|---|
| Quiet fan schedule | none | entity | On = quietest fan. Can be the comfort schedule or another helper. |
| Quiet fan mode | lowest tier mode | fan mode | The mode to run during quiet hours. |
| Highest fan allowed | highest non-turbo mode | fan mode | The fan never goes above this during quiet hours. |
| Quiet shortfall | 1.0 | 0.3–5 | Only steps up when the room is at least this far short. |
| Quiet wait | 30 | 5–120 | Minutes without progress before each step up, and between steps down. |

### Temporary fan limit

Each virtual device provides **Maximum Fan Speed** and **Fan Limit Duration** entities for dashboards and automations. Set the duration, then select a maximum speed such as `low`; selecting `Disabled` clears the cap. The default duration is four hours.

The same controls remain available under **Configure → Temporary Fan Limit**, along with the maximum duration exposed by the dashboard number entity (24 hours by default). Dashboard changes apply live without restarting the climate control loop. The limit survives Home Assistant restarts and expires automatically. Emergency fallback is intentionally allowed to exceed this cap.

### Optional stalled-room recovery

Enable recovery separately for each virtual device under **Configure → Advanced
Settings** by setting **Maximum additional recovery offset** above zero. It is
**disabled by default** for new and existing devices. A conservative initial trial
is a 2°F additional cap with the default 25-minute observation window.

This addresses a room that stays cold (or hot) while the mini split's own sensor
thinks it has reached its setpoint. Recovery uses the room's measured progress,
not the difference between the unit and room sensors. While the downstream mode
is confirmed, after startup settling, a shortfall of at least 0.5°F with less than
0.25°F net progress over the observation window adds 0.5°F to the effective
setpoint offset. Continued stalls add another 0.5°F no more often than every ten
minutes, up to the configured additional cap (0–6°F). Cooling subtracts this
compensation from the commanded setpoint; heating adds it.

Each 0.25°F of recovery reduces accumulated compensation by 0.5°F and restarts
the observation window. Inside the last 0.5°F to target, compensation tapers to
zero. Normal measured/predictive stopping still takes priority. Fan tiers and
temporary fan limits are unchanged. The base offset plus recovery can exceed
`setpoint_offset`, but is limited by the additional cap and downstream temperature
limits. The accumulator is clipped to available actuator headroom.

Recovery resets on shutdown, a new cycle, target/mode changes, invalid or lost
room data, downstream unavailability/unconfirmed mode, or a control-observation
gap longer than five minutes. It is not restored after restart. Short modulation
or defrost pauses do not immediately raise demand; confirmed mode is not a direct
measurement of compressor operation or defrost. Recovery is not a diagnosis of
insufficient heating capacity.

Diagnostic attributes `recovery_offset` (additional °F before downstream rounding),
`recovery_max_offset`, and `recovery_reason` explain the current action. Monitor
room shortfall, overshoot, and cycling during a trial; set the cap back to zero
to disable it. Enable this selectively rather than increasing demand in rooms
already holding their targets.

## Control source

The virtual climate entity is intended to be the **only** thing driving the downstream unit. Any changes made directly to the downstream climate entity will be overwritten on the next tick. Treat the downstream entity as an implementation detail and drive everything through the virtual entity.

## Installation

This integration is distributed via [HACS](https://hacs.xyz/) as a custom repository:

1. In Home Assistant, open **HACS → Integrations**.
2. From the menu, choose **Custom repositories**.
3. Add `https://github.com/jasongill/ha-climate-optimizer` with category **Integration**.
4. Install **Climate Optimizer** from the HACS list and restart Home Assistant.
5. Go to **Settings → Devices & Services → Add Integration** and search for **Climate Optimizer**.
6. Create one virtual climate device per room/mini split pair.

## Requirements

- Home Assistant **2026.3** or newer.
- A downstream `climate` entity that supports `heat`, `cool`, `off`, a `target_temperature`, and one or more `fan_modes`.
- A `sensor` entity reporting room temperature (device_class `temperature`). Humidity and outdoor temperature sensors are optional.


### Unit indoor sensor emergency guard

When the external room sensor is unavailable, has not reported for the configured
timeout (default 60 minutes), or has not changed for the configured stuck timeout
(default 12 hours), the optimizer can use the mini split's `current_temperature`
as a coarse emergency guard. This reading never replaces the room sensor for
normal comfort control, thermal learning, or recovery compensation.

By default, a unit reading at or below **55°F** requests emergency heating at
**62°F**; a reading at or above **85°F** requests emergency cooling at **80°F**.
The existing emergency setpoints and fan setting are used. The indoor guard
releases after a 5°F recovery: heating at 60°F, cooling at 80°F with default
thresholds. Existing outdoor fallback can still request operation after release.
Choose emergency setpoints that allow the unit to reach the guard's release
temperature if customizing the thresholds.

When an outdoor sensor is configured, the unit's reading is trusted only where
it is plausible: it can request cooling only at 65°F outdoor or warmer, and
heating only at 80°F outdoor or cooler. A unit that was heating keeps reading
high from its warm coil after it stops, so on a mild or cold day that reading is
ignored and the outdoor thresholds decide. Without an outdoor sensor the guard
works as described above.

For the first 2 minutes after the integration starts, an unavailable room
sensor does not trigger the emergency fallback, since sensors from other
integrations can take a few seconds to load; the downstream is left unchanged.
A stale or stuck sensor is not delayed.

Within those limits, indoor guard requests take precedence over conflicting
outdoor requests. The selected HVAC mode, OFF setting, emergency enable setting, and minimum cycle
time are respected. If the required mode is not enabled, the opposite mode is
not commanded. A reversal stops the opposite operation before waiting for the
minimum cycle time. Normal room-sensor control resumes when that sensor is
usable again, with the normal startup/transition safeguards.

The unit sensor may be biased by mounting position, airflow, or frozen telemetry.
These broad thresholds provide precautionary protection, not accurate room
temperature limits. Missing/non-finite readings or downstream entity reports
older than 60 minutes are ignored, retaining the outdoor fallback. A recent
entity report does not prove that its indoor-temperature measurement refreshed.
The unit-sensor correction is not applied to these thresholds. The indoor guard is configurable
in Advanced settings and can be disabled separately.
