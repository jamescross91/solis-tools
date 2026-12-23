# Hypervolt EV charger integration

How `solis_poll.py` reads from and controls a Hypervolt home charger, and how
dynamic voltage control chooses whether to back off home battery charging or
the car when the grid needs protecting.

## Why this looks different from the Solis integration

Every other integration point in this project is Modbus TCP to a device on
the local network. A Hypervolt charger has no local protocol at all: no
Modbus, no OCPP, nothing to connect to on the LAN. Telemetry and control both
go through Hypervolt's own cloud service, reachable only over the internet.

`hypervolt_client.py` is a from-scratch reimplementation of that cloud wire
protocol, reverse-engineered from the openly published Home Assistant
integration (<https://github.com/gndean/home-assistant-hypervolt-charger>),
which Hypervolt is aware of and has not objected to. Hypervolt does not
document or support this interface. A failure here should be read as "the
vendor changed something on their side", not "the network blipped" — treat
protocol errors from this module with more suspicion than a Modbus timeout.

The protocol itself is:

- **Auth**: Keycloak OAuth2. A one-time password grant produces a refresh
  token; every subsequent run exchanges that refresh token for an access
  token, and rotates the refresh token in the process.
- **Control**: a WebSocket at `/ws/charger/{id}/sync`, request/response
  shaped like JSON-RPC. It carries `max_current` in milliamps (6000–32000)
  and a `release` command to stop drawing current without disconnecting.
- **Telemetry**: pushed on the same sync socket as `get.session`
  notifications, every few seconds while the car charges, with nothing to
  request. They carry `charging`, `true_milli_amps` and `watt_hours`.
  Hypervolt used to send these on a second WebSocket at
  `/ws/charger/{id}/session/in-progress`; it now answers that with 404, and
  the client no longer opens it.
- **Keepalive**: the client pings the sync socket every 30 seconds and
  treats 90 seconds with no frame at all, a pong included, as a lost
  connection, which the poller reconnects. A network blip once left the
  socket looking open for 36 hours with nothing arriving.

The same fields arrive in three envelopes, and the client reads all of them:
a `result` list answering `sync.snapshot`, a server-initiated notification
with the fields in `params` (a dict or a list of dicts), and bare objects with
the fields at the top level. Reading only the first once left a real charger's charging flag and
measured current unknown. A value of the wrong type is ignored rather than
stored.

Because the standard library has no WebSocket client and PyModbus is the
project's only permitted runtime dependency, `hypervolt_client.py` hand-rolls
the RFC 6455 handshake and frame format itself, in the same spirit as
`fake_inverter.py`'s hand-rolled Modbus framing. It implements exactly what
this client needs — masked client-to-server text frames, single-frame
server-to-client text frames, ping/pong, a clean close — and nothing more.

## Module boundaries

| Module | Role |
| --- | --- |
| `hypervolt_client.py` | The cloud transport. Auth, the sync WebSocket, `HypervoltState`, `HypervoltClient`. Knows nothing about voltage control. |
| `voltage_control.py` | Stays transport-independent. Holds the EV configuration fields, the tightened voltage bounds, and `allocate_import_step`, the pure function that decides how much of a change in import headroom falls on the battery versus the car. Knows nothing about WebSockets. |
| `solis_poll.py` | The integration layer: `HypervoltCurrentActuator` (mirrors the existing `ImportLimitActuator`/`ExportLimitActuator` pattern), the CLI flags, the independent Hypervolt poll/reconnect loop, and the wiring that calls `allocate_import_step` with live values and turns its output into a command. |
| `fake_hypervolt.py` | A stdlib test double serving the token endpoint, the discovery endpoint and the sync WebSocket on one port, in the same spirit as `fake_inverter.py`. |
| `hypervolt_login.py` | A one-time interactive script that performs the password grant and writes a refresh-token credentials file. Installed as the `hypervolt-login` command; not imported by anything else. |

This split exists so the delicate, already-tested Solis-only controller
state machine in `voltage_control.py` did not need to be rewritten. The EV
priority arbitration is a small post-processing step layered on top of its
existing decision, not a fork of it.

## Reading from the charger

`HypervoltClient.poll()` drains the sync socket without blocking and updates
`HypervoltClient.state`, a `HypervoltState` with `charging`,
`true_milli_amps`, `watt_hours`, the monotonic time of the last update and,
separately, of the last frame of any kind. The two differ while the car is
idle: updates may stop, but the link still answers pings. The stream carries
them as `telemetry_age_s` and `last_frame_age_s`.

A message that has only partly arrived stays in the buffer for the next call. One
call reads at most 200 frames, pings and pongs included, so a flood of them cannot
hold up the control loop.

Connecting is the part that waits: up to three round trips, each with the ten
second `--hypervolt-timeout`. `HypervoltLink` in `solis_poll.py` runs it on a
thread, one attempt at a time, so that a cloud that accepts connections but does
not answer cannot delay a reading or a limit write. The thread touches only the
credentials and the access token (`open_connection()`); the finished connection
is handed to the control loop (`use_connection()`), which does everything else.
Stopping does not wait for an attempt: it closes its own connection when it ends.

A connection that has worked and then drops is replaced at once. Failed attempts,
and connections that end before the charger has sent a reading, back off from 1 s to
60 s. An answer to the login is not a reading: the cloud may send one and close. In
the second case the access token is fetched again too, as it may be what
was refused. So is a login answered with `{"result": {"authenticated": false}}` or
with an `error`, which leaves the socket open and answering pings: the charger showed as connected,
with no readings and no error. The first reply is the one the Home Assistant integration
documents; nobody has seen either from a real charger. No other message ends a
connection, an error about anything but the login included. Any reply the client cannot use, such as one cut short or without
the expected fields, is a `HypervoltError` and so only another failed attempt.

`HypervoltState.is_charging(now, stale_age_s)` is deliberately fail-closed:
if the last update is older than `stale_age_s` (`--ev-stale-age`, default
30 s) or no update has ever arrived, it reports "not charging". A stale or
absent cloud connection must never be interpreted as "the car is definitely
charging" — that would let a lost cloud link silently disable the tighter
voltage protection charging is supposed to get. It is safe for it to mean
"the car might be charging and we can't tell", which is what "not charging"
plus a visible `last_error` in the stream conveys.

## Controlling the charger

`HypervoltCurrentActuator.command_ma()` sends `set_max_current_ma` through
the sync socket, subject to the same `--minimum-write-interval` write-rate
guard the Solis actuators use (with an `emergency` bypass, also matching
the Solis actuators). It does not wait for and does not assume the command
took effect: the next read of `HypervoltClient.state` is the only source of
truth for whether the car is actually drawing less current, exactly as the
Solis import actuator treats its own commanded value as a request, not a
confirmed outcome, until the next readback.

If sending the command raises `HypervoltError` — the cloud link is down, the
socket dropped, auth failed — `VoltageControlRuntime._allocate_ev_priority`
catches it and falls back to the controller's original, unmodified decision.
Home battery charging is never left unregulated because the EV side of the
system is unreachable; voltage safety must not depend on the Hypervolt cloud
API being up.

## Priority arbitration

The Solis import register (43488) caps the whole site's grid import, the car
included: the inverter charges the battery with whatever the house and the car
leave under it. Grid import tracks that ceiling while the car charges on top,
which is how it was confirmed on a live installation. So the ceiling is the
combined allowance and the only lever that changes total site demand. The
car's current decides how that allowance is shared.

The controller's change to the ceiling is therefore always applied in full.
`--ev-priority` only decides whether the car's share moves with it, one of:

| Priority | Behaviour |
| --- | --- |
| `battery` (default) | The car is the flexible share. A cut lowers the ceiling and the car's current together, so the battery keeps charging at the same rate. A restore raises the ceiling alone while the battery is charging from the grid, and the car only gets headroom the battery leaves (see below). |
| `ev` | The battery is the flexible share. A cut lowers the ceiling and the inverter throttles the battery; the car is only cut once the battery's measured charging power is used up. Between actions a trimmed car steps back up to its maximum while the voltage is clear, even with the battery charging. |
| `balanced` | The change to the car's share is half of the ceiling change, with any amount one side cannot absorb spilling over to the other. |

An earlier version treated the ceiling as a battery-only limit next to the car.
Cutting the car then left the ceiling alone, the battery took the freed import
back, and neither demand nor voltage moved. Each reduction cut the car again
until it sat at its minimum under an unused ceiling.

`voltage_control.allocate_import_step` is the pure function that splits a
ceiling change (`delta_w`, negative to cut, positive to restore) between the
battery's share, its measured charging power, and the car's, within each
side's bounds. It is symmetric: one function handles cuts and restores for
every priority. Under `battery` priority with the battery charging from the
grid, though, a restore never reaches it: it goes to the ceiling, and so to
the battery. Handing it to the car first, before the ceiling write that can
be suppressed, raised the car a step on every cycle while the ceiling stayed
put. On a live site the car climbed from 16 A to 32 A and the battery fell
from 9.4 kW to 3.3 kW.

Priority only settles a contest between two loads charging from the grid.
While the battery is idle or discharging there is nothing to protect, so:

- a normal reduction falls on the Solis import ceiling alone, exactly as it
  would without Hypervolt, and the car keeps its current;
- an emergency still cuts the car first, because it is then the one load whose
  current moves the voltage;
- a restore goes back to the car first.

In an emergency the car's share is worked out from the 2 kW the emergency calls
for (`--emergency-reduction-w`), not from the change to the ceiling. The two
differ when the ceiling comes down from well above the import, and when it is
already at its 1 kW floor and cannot come down at all: the car then used to keep
its full current through an emergency only it could answer. The charger takes a
few seconds to follow, so the car is cut at most once per `--control-settle-time`
while the ceiling is still cut on every sample. An ordinary reduction with the
ceiling at its floor leaves the car alone.

Trimming unused Solis import allowance down to measured demand
(`ControlDecision.allowance_trim`) is bookkeeping for the Solis register, not a
response to voltage, and never touches the car under any priority. Before
this, battery priority handed both kinds of reduction to the car, trimming it
while the battery was discharging.

Between voltage-control actions `VoltageControlRuntime._balance_ev_current`
moves the car one step per write-rate interval, once telemetry is fresh and the
previous change has settled, and logs each step:

- With the battery not grid charging, a car trimmed earlier steps back up by
  `--increase-step-w` while the filtered voltage is clear of the import
  target. The controller only restores through the Solis ceiling, which stops
  at measured demand, so without this a trimmed car stayed trimmed for the
  rest of its session.
- Under `battery` priority with the battery grid charging, grid import within
  300 W of the ceiling means the inverter is charging the battery less to
  stay under it, so the car steps down by `--reduction-step-w`, no lower than
  its minimum. With more than a step plus 300 W of headroom the battery has
  all it wants, and the car steps up while the voltage is clear.
- Under `ev` priority the car steps up to its maximum while the voltage is
  clear, whatever the battery is doing. Nothing did this before, so a car that
  battery priority had trimmed stayed trimmed after a switch to `ev`.

A Wattlark hub changes `--ev-priority` on the running poller by writing
`ev-priority <value>` to its stdin (see `docs/stream-contract.md`). It used to
restart the poller, and the data logger then refused new connections for
minutes.

`VoltageControlRuntime._allocate_ev_priority` is the only place amps and
watts meet: it reads the controller's decision in watts, takes the car's new
share from `allocate_import_step`, converts it to milliamps using the live
meter voltage, and commands that. The ceiling change in the decision is left
as it was, so a failed Hypervolt command still lowers the ceiling. The reallocation only runs
when the car is confirmed charging, `--hypervolt-enable` is set, and the
controller's decision this cycle was an import mode reduction, restore or
emergency action — a holding decision is left alone.

## Tighter voltage limits while the car is charging

Hypervolt's own charger enforces tighter voltage protection than most
household loads need. Its PEN-fault detection (BS 7671 722.411.4.1) stops
charging when line-neutral voltage stays above 253 V or below 207 V for five
seconds, and resumes after 30 s back inside that range.
`--ev-minimum-voltage` / `--ev-maximum-voltage` (defaults 207.0 V / 253.0 V)
express that; the low default was 216 V before it was checked against
Hypervolt's published threshold, and with the general 215 V floor the
effective floor is unchanged. Whenever `ev_charging` is true,
`DynamicVoltageController._voltage_bounds()` intersects the general bounds
with the EV bounds — whichever is tighter always wins — and every emergency
check, target and deadband calculation in `_evaluate_import` and
`_evaluate_export` uses that intersected pair for the rest of the cycle. The
general bounds are never widened by the EV values; they can only be
narrowed.

The same tightened band applies during an Intelligent Octopus planned charge
when `--octopus-enable` is on, before the car draws anything; that is what
stops a high supply voltage tripping the charger before it can report
charging. See `docs/octopus-integration.md`.

Detecting that the car is charging is also, on its own, enough to activate
import regulation, alongside the pre-existing battery-charging signal — a
car plugged in and drawing current is exactly the situation the tighter
bounds exist for, even on a day when the home battery is already full. This
is gated on `--hypervolt-enable` for defense in depth: a `GridTelemetrySample`
manufactured with `ev_charging=True` by a test, or a future caller, cannot
activate EV-aware behaviour unless the feature was actually turned on.

## Configuration surface

| Flag | Default | Meaning |
| --- | --- | --- |
| `--hypervolt-enable` | Off | Master opt-in; requires `--dynamic-voltage-control` |
| `--hypervolt-credentials` | `<state dir>/hypervolt.json` | Refresh-token file written by `hypervolt-login` |
| `--ev-priority` | `battery` | `battery`, `ev` or `balanced` — see above |
| `--ev-minimum-voltage` / `--ev-maximum-voltage` | 207.0 / 253.0 V | Tightened bounds applied while the car is charging or an Octopus charge is planned |
| `--ev-minimum-current` / `--ev-maximum-current` | 6.0 / 32.0 A | Clamp for the commanded charging current |
| `--ev-stale-age` | 30 s | Telemetry older than this reads as "not charging" |
| `--hypervolt-timeout` | 10 s | HTTP/WebSocket connect timeout |

`--ev-minimum-current` / `--ev-maximum-current` should stay within Hypervolt's
own hardware range (`HYPERVOLT_MIN_CURRENT_A` / `HYPERVOLT_MAX_CURRENT_A`,
6–32 A) — validated by `DynamicVoltageConfiguration.validate()`. There is no
`--dynamic-export-control`-style validation gate for the Hypervolt side: the
existing export write-evidence gate is unrelated and unaffected. Hypervolt
writes are current-trim commands to a charger the user already owns and has
authenticated to, not the kind of arbitrary-register write CLAUDE.md's
closed-whitelist rule concerns itself with.

## Credentials

Only a refresh token is ever persisted, at 0600 permissions, never the
account password. `hypervolt_login.py` (installed as the `hypervolt-login`
command) is the one place the password is used: it performs the password
grant once, discovers the charger ID, and writes the resulting
`HypervoltCredentials` to the credentials file. `HypervoltClient` rotates the
refresh token on every run after that, and calls `on_credentials_changed` to save
the new one as soon as it arrives, before anything else can fail: whether
Hypervolt accepts an old one again is not known. A save that fails is a warning,
since the connection works without it, and is tried again at the next attempt;
until it succeeds a restart may need a new sign-in. The password itself is never
stored or logged anywhere.

When run from a terminal with `--email` omitted, it prompts interactively
(`getpass`, never a CLI argument, so the password never lands in shell
history or a process listing). The menu-bar app's own "Sign in to Hypervolt"
form drives the same command as a subprocess instead of a terminal prompt: it
always passes `--email` as an argument (not a secret) and writes the password
followed by a newline to the subprocess's stdin pipe, which `getpass.getpass`
falls back to reading directly whenever stdin is not a terminal. Either way
the password exists only for the lifetime of that one short-lived process,
and `HypervoltLoginRunner.swift` never stores it — only the transient
`SecureField` state in `DashboardView`, cleared immediately after the
subprocess is launched.

## Testing without a real charger or cloud account

`fake_hypervolt.py` serves the token endpoint, the discovery endpoint and
both WebSockets on one local port, with a `set_charging()` test driver method
and `refuse_tokens` and `refuse_login` flags for auth-failure scenarios. `HypervoltClient`
accepts host/port/TLS overrides specifically so tests can redirect it there
instead of `kc.prod.hypervolt.co.uk` / `api.hypervolt.co.uk`; `solis_poll.py`
exposes the same overrides as hidden CLI flags for the end-to-end tests.

`test_hypervolt_client.py` covers the client and credentials handling in
isolation, bad replies included. `test_simulated_plant.py` covers control with a
car plugged in while the cloud hangs, refuses or closes, and the backoff. `test_voltage_control.py`'s `AllocateImportStepTests` and
`EvActivationAndBoundsTests` cover the arbitration function and the tightened
bounds as pure logic, with no network involved. `test_end_to_end.py`'s
`HypervoltPriorityTests` runs the real CLI as a subprocess against both a
`fake_inverter.py` and a `fake_hypervolt.py`, and proves both priorities end
to end: `battery` priority cuts the car and leaves the inverter's holding
register untouched; `ev` priority cuts the inverter and leaves the car's
commanded current untouched. It also proves the car is left alone while the
battery discharges and while unused allowance is trimmed, that a trimmed car
is restored, and that the stream carries the measured charging rate.
`fake_hypervolt.py` sends the real envelopes: bare objects on the session
socket and `params` notifications on the sync socket.

`hypervolt_login.py` carries the same hidden `--token-host`/`--token-port`/
`--api-host`/`--api-port`/`--insecure` overrides as `solis_poll.py`, so
`test_hypervolt_login.py` can run the real `hypervolt-login` command as a
subprocess against `fake_hypervolt.py`, piping a password to its stdin
exactly as `HypervoltLoginRunner.swift` does, and pin its exit codes and the
exact stdout/stderr text the Swift side parses.

## Menu-bar sign-in UI

The dashboard's Hypervolt settings section has its own "Sign in to
Hypervolt" form (email field, `SecureField` for the password, a status line
reading the credentials file's `charger_id` to show whether an account is
already signed in). `HypervoltLoginRunner` drives `hypervolt-login` as a
one-shot subprocess exactly as described in "Credentials" above, and reports
success or failure by parsing that process's stdout/stderr rather than
duplicating any auth logic in Swift. Every failure ends with a line that starts
with `error: `, which is what the form shows: a refused password, a service that
cannot be reached or a folder that cannot be written. The service's own reply is
never quoted. `ExecutableLocator` is shared with
`MonitorStore`'s own `solis-poll` lookup, since Homebrew installs both
commands into the same `bin` directory.

## Stream contract

`voltage_control.ev_priority`, `voltage_control.ev_charging` and
`voltage_control.hypervolt_actuator` are new, purely additive fields inside
the existing `voltage_control` object — see `docs/stream-contract.md` for the
full shape. No `schema_version` bump was needed: none of the changes rename,
remove or change the meaning of an existing field.
