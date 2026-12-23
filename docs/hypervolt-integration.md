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
`--ev-priority` is the order in which the power left after the house is given
out. The first charger gets everything it can use, the second what is left
under the ceiling, and what either cannot use goes to the other. Each order
has its own optional refinements:

| `--ev-priority` | Order | Refinements |
| --- | --- | --- |
| `battery` (default) | House, battery, car | `--battery-first-kw`: the battery comes first for up to this much, and the car gets what is above it. `--battery-first-until-percent`: at this level the car comes first, without a limit; the battery comes first again 5 points lower |
| `ev` | House, car, battery | `--ev-first-kw`: the car comes first for up to this much, and the battery gets what is above it |
| `balanced` | House, then shared | `--ev-share-percent`: the car's part of the power left after the house. At 0 there is no share: the car moves by half of each change to the ceiling, with any amount one side cannot absorb spilling over to the other, and nothing holds the result to a proportion |

A refinement that belongs to another order is kept and ignored, so switching
the order and back restores it. A limit above the ceiling means all of it. A
charging car always keeps `--ev-minimum-current`, about 1.4 kW at 6 A, even in
second place; if the ceiling leaves less than that after the house, the battery
covers the gap. Nothing here starts or stops a charge.

An earlier version treated the ceiling as a battery-only limit next to the car.
Cutting the car then left the ceiling alone, the battery took the freed import
back, and neither demand nor voltage moved. Each reduction cut the car again
until it sat at its minimum under an unused ceiling.

`voltage_control.allocate_import_step` is the pure function that splits a
ceiling change (`delta_w`, negative to cut, positive to restore) between the
battery's share, its measured charging power, and the car's, within each
side's bounds. A cut goes through it under every order: `ChargeSharing` turns
the order into the part of the battery's charging power that the cut may not
take while the car has any to give, which is all of it under `battery` and
none under `ev`. A restore reaches it only under `balanced` without a share.
Under every other setting a restore goes to the ceiling alone, and the car is
raised separately, into room that has been measured.

Handing a restore to the car first, before the ceiling write that can be
suppressed, raised the car a step on every cycle while the ceiling stayed put.
On a live site the car climbed from 16 A to 32 A and the battery fell from
9.4 kW to 3.3 kW.

In a cut, the order only settles a contest between two loads charging from the
grid. While the battery is idle or discharging there is nothing to protect, so:

- a normal reduction falls on the Solis import ceiling alone, exactly as it
  would without Hypervolt, and the car keeps its current;
- an emergency still cuts the car first, because it is then the one load whose
  current moves the voltage;
- under `balanced` without a share, a restore goes back to the car first.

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
response to voltage, and never cuts the car under any order. Before
this, battery priority handed both kinds of reduction to the car, trimming it
while the battery was discharging.

Between voltage-control actions `VoltageControlRuntime._balance_ev_current`
moves the car to the part the order gives it. The rule is
`voltage_control.ChargeSharing`, which reads measurements and writes nothing.
It works out what the house uses (import, less the car's draw, less the
battery), what is left under the ceiling, and the battery's part of that. While
import is well below the ceiling, what the battery takes is what it wants; that
is remembered for when the ceiling holds it back.

- **Down** is one command, straight to the target, once the car has been over
  it for a settle time. A battery that the car has left with nothing is given
  its power back this way too. A car in first place is not lowered here, unless
  it is over its `--ev-first-kw`: the battery covers whatever the ceiling does
  not. See "A car in first place on a small ceiling" below.
- **Up** waits two settle times, and the house load that counts is the highest
  of the last two minutes (under `ev`, of the wait), so a kettle does not send
  the car up and down. With the voltage clear of the import target a raise is
  at most 2 kW, and less if the measured voltage response calls for it: the
  inverter takes seconds to give way, and the site would go over its limit
  meanwhile. The voltage that counts is the lower of the filtered one and the
  last reading, because the filter takes about ten seconds to show a sag, and a
  raise into one turned it into an emergency. Inside the band that the
  controller holds the voltage in, a raise is at most 500 W, and only against a
  battery measured above its part. Below the band nothing is raised. A raise
  never relies on discharging the battery.
- Commands are whole amps, because a charger that rounds down would never show
  a smaller step. The write interval applies, and the ceiling is left alone for
  that cycle, so that the two effects can be told apart.
- After a command, a cut for the voltage included, nothing more is asked here
  until the charger reports the new limit and the car draws it, or 20 s have
  passed. Until then the limit it reports is the old one. A cut for the voltage
  does not wait. It is worked out from the reported limit, so within those 20 s
  it asks for the lower of its own result and the command still on its way.
  Once a poll has seen the charger report the commanded limit, that command is
  done with: a limit set by hand after it is what the next cut is worked out
  from. One set before any poll saw the report cannot be told from the old
  limit, so a cut within the 20 s may take the car to the lower figure.
- An emergency, a voltage reduction, a trim that moves the register, stale
  telemetry or an unknown current limit means no move.
- Once settled, a quiet house needs no commands at all.

`--ev-priority balanced` without a share takes none of this. It behaves as it
always has: between actions `_return_ev_current` steps a trimmed car back up by
`--increase-step-w`, and only while the battery is not charging from the grid
and the voltage is clear.

The battery's level hands the order over only after it has read past the mark
for a minute, because a level can read 0% for half a minute. A missing level
leaves whoever is first where they are, and until one has been read the battery
is first.

With the voltage holding the ceiling and `--minimum-write-interval 60`, going
from battery first to car first takes about eleven minutes on the simulated
plant, at 500 W a command. After a start, or a gap of over 30 s, `battery`
drops the car to its minimum if the ceiling is binding, until it has seen what
the battery wants.

### A car in first place on a small ceiling

Under `ev` the car is raised only onto grid power, but without `--ev-first-kw`
it is never lowered to make room. A car that starts at a high limit keeps it,
and if the house and the car together need more than the ceiling, **the battery
discharges into the car for the whole session**, not only while the house peaks.
In simulation, with a 6 kW ceiling, 1.3 kW of house and a charger already set to
32 A, the car takes 7.4 kW and the battery gives 2.7 kW throughout. The same car
starting at 6 A is raised only to what the grid can give, and the battery gives
nothing. So the result depends on where the charger's limit was when the charge
began. Keeping a high limit is how `ev` has always behaved; it used to raise the
other car to the same 7.4 kW as well. To keep the battery out of it, set
`--ev-first-kw` below what the ceiling leaves after the house, or lower
`--ev-maximum-current`.
A car that comes first because the battery has reached its level
(`--battery-first-until-percent`) is lowered to what the grid can give.

### Without import control

The order runs with `--no-dynamic-import-control` too, against whatever limit
the register holds. A register below the 1 kW floor is then not taken as a
limit: `--maximum-import-kw` is used instead. This program did not write it, and
an inverter may hold 0 there for no limit at all; taken at its word it left no
room for a car, which stayed at its minimum for good. Nothing is written to the
register, and the car is still raised only while the voltage is clear and only
up to `--maximum-import-kw`. If the inverter does enforce so low a limit, the
battery supplies the car, as it did before there was an order. With import
control on, a register outside the configured range is the household's own limit,
and the car is left alone.

### What a lost cloud link means

Without fresh data from the charger the car reads as not charging. There is
then no order: the car draws what its last limit allows, the inverter gives the
battery the rest, and only the ceiling answers a low voltage. How long the
voltage stays low then depends on what the car was drawing when the link went.
A car in first place really does draw its maximum, so on a weak supply `ev`
spends longer at a low voltage than `battery` does, and longer than it did when
the car was often left below its maximum: in 24 simulated weak evenings with
link drops, 3,698 samples at or below the minimum against 2,919 before. The
cuts are no slower, and neither the emergency samples nor the lowest voltage
got worse. On a weak supply prefer `battery`, or limit the car with
`--ev-first-kw` or `--ev-maximum-current`.

### Changing the order on the running poller

A Wattlark hub changes any of the five settings by writing a `charge-order`
line to the poller's stdin (see `docs/stream-contract.md`). It used to restart
the poller, and the data logger then refused new connections for minutes. The
voltage controller keeps the configuration it started with and reads none of
these settings, so a live change cannot alter how the voltage is protected. It
writes no register and does not touch the recovery journal.

`VoltageControlRuntime._allocate_ev_priority` is the only place amps and
watts meet in a cut: it reads the controller's decision in watts, takes the car's new
share from `allocate_import_step`, converts it to milliamps using the live
meter voltage, and commands that. The ceiling change in the decision is left
as it was, so a failed Hypervolt command still lowers the ceiling. The reallocation only runs
when the car is confirmed charging, `--hypervolt-enable` is set, and the
controller's decision this cycle was an import mode reduction or emergency
action, or a restore under `balanced` without a share.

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
| `--ev-priority` | `battery` | `battery`, `ev` or `balanced`: who gets the grid power after the house; see above |
| `--battery-first-kw` | 0 (no limit) | With `battery`: the battery comes first for up to this much; 0.5 to 25 kW |
| `--battery-first-until-percent` | 100 (always) | With `battery`: the level at which the car comes first; 10 to 100 |
| `--ev-first-kw` | 0 (no limit) | With `ev`: the car comes first for up to this much; 1.5 to 25 kW |
| `--ev-share-percent` | 0 (half of each change) | With `balanced`: the car's part of the power left after the house; 10 to 90 |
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
car plugged in while the cloud hangs, refuses or closes, and the backoff.
`test_charge_order.py` covers the charge order in the same simulated house, from
the split each setting reaches to a charger that is slow or rounds its limit.
`test_voltage_control.py`'s `AllocateImportStepTests` and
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

`voltage_control.ev_priority`, `voltage_control.charge_order`,
`voltage_control.ev_charging` and
`voltage_control.hypervolt_actuator` are new, purely additive fields inside
the existing `voltage_control` object — see `docs/stream-contract.md` for the
full shape. No `schema_version` bump was needed: none of the changes rename,
remove or change the meaning of an existing field.
