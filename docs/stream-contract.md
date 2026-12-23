# The JSON stream contract

When voltage control has no recorded samples, its optional `daily_summary` field
is JSON `null`, never an empty object. A populated summary retains all required
fields; older streams may omit it entirely.

`solis-poll --stream-json` writes one JSON object per sample to stdout,
newline-delimited and flushed. It is the interface the macOS menu-bar app
consumes, and the only supported integration point.

```sh
solis-poll --host 192.168.1.57 --stream-json
```

Produced by `stream_payload` in `solis_poll.py`; consumed by `StreamDecoder` and
the types in `SolisHubKit/Sources/SolisHubKit/StreamModels.swift`, which the
menu bar and the iOS app share.

The menu-bar app is not the only consumer. The Wattlark hub, developed
separately, is a second one: it reads this stream from a poller child on an
always-on machine and forwards each envelope unchanged, byte for byte, inside
its own message wrapper. It parses a line only to cache the fields
that are sent once or on change, and never renames, removes or adds a field to
a `sample`, so the rules below bind it exactly as they bind the app, and `schema_version`
stays 2. A consumer that keeps the last `configuration`, `recent_events` or
`octopus_schedule` it received must do so whether it reads this stream directly
or a hub's `snapshot` messages, which carry those fields already merged.

## Shape

```json
{
  "schema_version": 2,
  "timestamp": "2026-08-19T16:30:00.123+01:00",
  "device": {
    "model_code": 12695, "dsp_version": 26, "hmi_version": 46,
    "protocol_version": 1, "type_definition": 8193, "profile_validated": true,
    "remote_dispatch_supported": true, "remote_dispatch_version": 1
  },
  "reading": {
    "grid_voltage_v": 242.7, "meter_voltage_v": 242.5,
    "inverter_temperature_c": 52.4,
    "inverter_status_code": 3, "inverter_status": "Generating",
    "battery_soc_percent": 78, "house_load_kw": 2.32,
    "battery_kw": 2.5, "battery_flow_kw": 2.5, "battery_status": "Discharging",
    "grid_kw": -0.5, "grid_status": "Importing",
    "pv_kw": null, "pv_today_kwh": null,
    "alarms": [{ "code": "1041", "message": "ARC-FAULT", "severity": "fault" }]
  },
  "health": {
    "last_sample_age_s": 0.0, "latency_ms": 12.3, "successful_polls": 1,
    "total_failures": 0, "consecutive_failures": 0, "reconnects": 0,
    "rejected_samples": 0
  },
  "voltage_control": null,
  "cadence": { "interval_s": 2.0, "idle": false },
  "error": null
}
```

## Conventions worth knowing

**Names.** Python emits snake_case; Swift decodes with `.convertFromSnakeCase`.
`grid_voltage_v` becomes `gridVoltageV`, `pv_today_kwh` becomes `pvTodayKwh`.

**Signs.** `grid_kw` is **positive when exporting**. `battery_kw` is always the
magnitude, with direction in `battery_status`; `battery_flow_kw` is signed,
positive when discharging. The menu bar displays imports as positive via
`gridImportPositiveKw`, which is `-gridKw` — a display choice, not a second
convention in the data.

**Nullable fields.** `pv_kw` and `pv_today_kwh` are null unless `--pv` is given.
`meter_voltage_v` is null unless `--meter-voltage` or dynamic control is enabled,
and while the meter reads a voltage outside 100 to 300 V, as it may in a power
cut. The rest of the reading is still live then, `error` is null, and
`voltage_control` says why in `reason` with the state `Suspended`.
`type_definition` is null on firmware that does not expose register 35000.
`last_sample_age_s` is null before the first success. `error` carries the last
failure while the previous good reading is still being served, so a non-null
`error` with a populated `reading` is normal and means degraded, not broken.

`voltage_control` is null unless dynamic control is enabled. When populated it
contains the state/action/reason, raw and filtered PCC voltage, desired limit,
typed import/export actuator diagnostics, validation gate, write count, recent
events and recovery note. The object is additive and Swift treats it as
optional, so an older read-only poller still decodes.

### Voltage-control fields

| Field | Meaning |
| --- | --- |
| `state`, `action`, `reason` | Human-readable decision and explanation; tolerate new values |
| `mode` | `import`, `export`, or null |
| `desired_limit_w` | Requested limit in watts, or null; not proof of an applied write |
| `raw_voltage_v`, `filtered_voltage_v` | PCC voltage in volts, nullable when unavailable |
| `emergency` | Whether the decision requests emergency intervention |
| `configuration` | Effective controller configuration in snake_case; see README control defaults. **Present in the first sample of a run, and once more after each live change of the charge order; absent otherwise.** Consumers keep the last one they received |
| `voltage_source` | Description of the meter/PCC register source |
| `estimated_voltage_sensitivity_v_per_kw` | Recent measured response estimate, or null |
| `import_actuator`, `export_actuator` | Register diagnostics described below |
| `export_write_validated` | Whether matching endpoint evidence permits export writes; UI may use this gate but must not infer it |
| `import_demand_ceiling_w` | Current import-session demand ceiling; follows estimated external demand plus headroom after discounting settled controller-induced demand (not while import is within 300 W of the ceiling, when the ceiling is what holds demand down), and never exceeds a limit set in the Solis app, or null outside a session |
| `recent_events` | Up to 20 recent events from the running process. **Present in the first sample and whenever the log has changed since the previous sample; absent otherwise.** Consumers keep the last list they received; the menu-bar app does this in `MonitorStore` |
| `daily_summary` | Current local-day aggregates, refreshed approximately once a minute, or null |
| `recovery_note` | Startup recovery explanation, or null |
| `ev_priority` | `battery`, `ev` or `balanced`, or null when `--hypervolt-enable` is off; see `docs/hypervolt-integration.md`. The order that was chosen, which `charge_order.first` may differ from |
| `charge_order` | Who gets the grid power after the house, described below, or null when `--hypervolt-enable` is off. Additive: an older poller omits it |
| `live_settings` | Settings this poller takes on stdin without a restart; currently `ev_priority`, `battery_first_kw`, `battery_first_until_percent`, `ev_first_kw` and `ev_share_percent`. An older poller lists `ev_priority` alone or omits the field, and a consumer must then restart it to change the rest |
| `ev_charging` | Whether the Hypervolt charger is confirmed charging, or null when the feature is off; a stale or unreachable cloud link reads as `false`, never guessed `true` |
| `hypervolt_actuator` | EV charger current diagnostics, described below, or null when the feature is off |
| `ev_voltage_limits_active` | Whether the EV charger's band governed the last sample: the car is confirmed charging or an Octopus charge window (with its lead-in) covers it |
| `effective_minimum_voltage_v`, `effective_maximum_voltage_v` | The band the last sample was held to: the general limits, narrowed by the EV limits while `ev_voltage_limits_active` |
| `octopus_schedule` | The Intelligent Octopus charge plan, described below, or null when `--octopus-enable` is off. **Present in the first sample and whenever the plan is refreshed or a window's lead-in or end passes; absent otherwise.** Consumers keep the last plan they received; the menu-bar app does this in `MonitorStore` and resets it for each new poller run |

Actuator diagnostics contain `pdu_address`, `resolution_w`, `baseline_raw`,
`last_commanded_raw`, `last_requested_raw`, `last_write_at`, `writes_last_hour`,
`total_write_count` and `last_error`. Raw limits require multiplication by
`resolution_w`. Requested values may be suppressed by write guards; command
values reflect confirmed or reconciled readback. Write counts include attempted
transmissions with uncertain replies and reset when the process restarts.

`hypervolt_actuator` diagnostics have a different, unrelated shape — there is
no PDU address or register scale, because the charger is a cloud device, not
a Modbus one. It contains `connected`, `commanded_current_a`,
`minimum_current_a`, `maximum_current_a`, `total_write_count` and
`last_error`. `commanded_current_a` is the last current requested of the
charger, not a confirmed readback; `connected` reflects the state of the
Hypervolt WebSocket connection, independent of the Modbus connection health
reported elsewhere in the envelope. `measured_current_a` is what the car is
actually drawing, from the charger's session telemetry, and
`charging_power_kw` is that current at the last meter voltage;
`session_energy_kwh` is the current session's energy and `telemetry_age_s` the
seconds since Hypervolt last reported a value. The four are null until the charger
reports them, and consumers should use `ev_charging`, which fails closed on
stale telemetry, to decide whether the car is charging. `session_error` is
always null: Hypervolt retired the session socket it reported on, and session
telemetry now arrives on the sync socket.

`last_frame_age_s` is the seconds since the link to the charger last delivered
anything at all, keepalive replies included, and null when nothing ever has;
it is absent from a poller older than the field. Reported values may stop while
the car is idle, so a large `telemetry_age_s` alone does not mean a fault:
with `connected` true and a recent frame the charger is quiet, not lost. On a
quiet link the only frames are replies to a ping sent every 30 seconds and read
at the next poll, so this climbs past 30 seconds between them and a consumer
must allow for that; the poller itself gives up on the link after 90. It
restarts from an arriving frame, not from a reconnect, so `connected` can be
true with an old value just after one. It says nothing about whether the car is
charging: `ev_charging` still decides that.

`charge_order` says how the grid power left after the house is given out:

| Field | Meaning |
| --- | --- |
| `ev_priority` | `battery` (house, battery, car), `ev` (house, car, battery) or `balanced` (house, then shared) |
| `battery_first_kw` | With `battery`: the battery comes first for up to this much. 0 for no limit, or 0.5 to 25 |
| `battery_first_until_percent` | With `battery`: the battery level at which the car comes first, until it falls 5 points lower. Whole, 10 to 100; 100 is never |
| `ev_first_kw` | With `ev`: the car comes first for up to this much. 0 for no limit, or 1.5 to 25 |
| `ev_share_percent` | With `balanced`: the car's part. Whole, 0 for half of each change to the limit, or 10 to 90 |
| `first` | Who comes first **now**: `battery`, `ev` or `shared`. It is `ev` under `battery` once the battery has reached its level |

A setting that belongs to another order is reported but has no effect.

`octopus_schedule` contains `charge_window_active`, `active_window`,
`next_window`, `planned_windows`, `lead_time_s`, `fetched_at` and
`last_error`. A window is an object with `start`, `end` (ISO 8601 with UTC
offset) and `kind` (Octopus's dispatch type, such as `SMART` or `BOOST`, or
`MIXED` where touching slots of different types were merged).
`charge_window_active` counts the lead-in, so it can be true a few minutes
before `active_window.start`. `planned_windows` is what the voltage band
follows: once a charge has started it is kept to its end even if Octopus
drops or shortens it, so the band doesn't relax under a car still drawing.
`dispatches` (from 0.8.2) is Octopus's plan exactly as last sent, unmerged
and not kept, so it shows the gaps Octopus has replanned; use it to know when
Octopus is dispatching, for example to price a half-hour or plan around the
car. It is absent from an older poller. After a failed refresh the previous plan is
kept and `last_error` says why; `fetched_at` is the last successful refresh.
`last_error` can also come with a new plan, when one of several devices could not
be read. Under a hub both are the hub's own: when it last read Octopus, up to 15
minutes ago, and why it has not since.
`normal_minimum_voltage_v` / `normal_maximum_voltage_v` are the band held
outside a charge and `charge_minimum_voltage_v` / `charge_maximum_voltage_v`
the band held during one, lead-in included, so a consumer can say what a
planned charge changes and what it returns to before it starts.

Events contain `timestamp`, `state`, `action`, `mode`, `message`, `voltage_v`,
`grid_kw`, `limit_w`, `previous_limit_w` and `limit_delta_w`. The last three
fields make held, increased, reduced and restored limits explicit without
parsing prose. Suppressed command proposals are holding samples rather than
activity events. Manual limit adoption produces a holding event whose previous
and new limits identify the external change. A limit set outside the configured
range is not adopted: its event and the state `Suspended` say so. Populated daily summaries contain `lowest_voltage_v`,
`highest_voltage_v`, `import_regulating_s`, `export_regulating_s`,
`emergency_interventions`, `maximum_import_kw`, `maximum_export_kw` and
`average_grid_kw`. These are observed sample aggregates, not an energy meter.

The internal monotonic meter timestamp is not serialised. The envelope's health
age describes the last completed poll, not the controller's meter freshness
test. Consumers should show control state and errors rather than infer write
permission from envelope age alone. Additive decoding compatibility does not
imply executable compatibility: deploy the app and poller together so all CLI
flags passed by the app are recognised.

**Cadence.** One object per poll, emitted whether or not the poll succeeded — a
failed poll re-emits the last good reading with `error` set. Fields sourced from
the slow poll only change every `--slow-interval`, and `pv_today_kwh` at most
once a minute. The top-level `cadence`
object reports the interval the poller will wait before its next sample and
whether it is idling.

The interval is `--interval` unless `--idle-interval` is given, in which case
the poller idles at that longer interval while both of these hold: the
consumer has written `attention off` to the poller's stdin and dynamic control
has nothing to regulate or restore. The menu-bar app writes `attention on`
when its popover opens and `attention off` when it closes. The poller waits on
stdin rather than sleeping, so `attention on` is answered with a poll at once.

A Wattlark hub also changes the charge order on the running poller, one line
at a time, with any of the settings that `voltage_control.live_settings` lists:

```
charge-order ev_priority=battery battery_first_kw=3 battery_first_until_percent=80
```

The keys, units and ranges are those of `charge_order` above. A line is applied
whole or not at all: an unknown or repeated key, a value that does not parse or
one out of range changes nothing. Either way the poller logs an event, and
after a change it sends `configuration` again. Lines are applied in turn before
the next poll. `ev-priority battery`, `ev-priority ev` and `ev-priority
balanced` are the older form of `charge-order ev_priority=...`, and all that a
poller listing only `ev_priority` takes. Other lines are ignored; a closed
stdin means attention is assumed for the rest of the run.

## Changing it

The version is `schema_version`, and the consumer enforces it:
`StreamDecoder.decode` throws `StreamError.unsupportedSchema` for anything it
does not recognise, so a newer poller with an older app fails with an upgrade
message rather than silently mis-rendering.

| Change | Version bump | Notes |
| --- | --- | --- |
| Add a field | No | Make it `Optional` in Swift so an older poller still decodes |
| Add an enum-like string value | No | Consumers must tolerate unknown values |
| Rename or remove a field | **Yes** | Breaks every existing consumer |
| Change a unit, scale or sign | **Yes** | Silently wrong is worse than broken |

When you bump it, change the constant in both places:
`STREAM_SCHEMA_VERSION` in `solis_poll.py`, and
`StreamDecoder.supportedSchemaVersion` in `StreamModels.swift`.

| Version | Change |
| --- | --- |
| 1 | Original contract |
| 2 | `cadence` added; `voltage_control.configuration` sent in the first sample only; `voltage_control.recent_events` sent only when changed |

Every field is pinned in
`SolisHubKit/Tests/SolisHubKitTests/StreamContractTests.swift`, including a
case asserting that an older poller without `rejected_samples` still decodes.
Add to those tests in the same change; `make swift` runs them with the menu
bar's tests, and CI runs both packages on macOS.

## Consuming it from a script

```sh
solis-poll --host 192.168.1.57 --stream-json \
  | jq -r 'select(.error == null)
           | [.timestamp, .reading.house_load_kw, .reading.battery_soc_percent]
           | @tsv'
```

For a one-shot reading in a health check, `--once` prints `key=value` lines and
exits, which is cheaper to parse and does not need `jq`.
