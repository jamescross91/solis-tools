# Architecture

Two programs, one repository, one interface between them. An always-on hub,
developed separately, is a second consumer of that interface (see below).

```
             Modbus TCP: FC04 telemetry; typed FC03/FC06 control
   inverter  <───────────────────────────────────────  solis_poll.py
   / logger                                                 │    ▲
                                                              │    │ cloud auth + WebSocket
                                                              │    │ (hypervolt_client.py)
                                                              │    ▼
                                                              │  Hypervolt charger
                                                              │
                                                              │  HTTPS GraphQL, read only
                                                              │  (octopus_client.py) ──> Octopus plan
                                                              │ one JSON object
                                                              │ per sample, stdout
                                                              ▼
                                                     SolisMenuBar.app
```

In Hub mode the menu-bar app is a viewer instead of the poller's parent; see
[Hub mode](#hub-mode-optional) below.

## Python poller and controller

`solis_poll.py` retains the register decoder, persistent connection, recording,
terminal presentation and process lifecycle. `voltage_control.py` contains the
transport-independent configuration, filter, state detector, controller and
crash journal, so safety behaviour can be tested with deterministic samples.

| Layer | What it holds |
| --- | --- |
| Register map | `INVERTER_FAULTS`, `STATUS_LABELS`, the `*_SPANS` on `SolisClient` and the addresses inside `_decode_slow` / `_complete_poll` |
| Client | `SolisClient` — connect, read, decode, range-check |
| Recording | `Recorder` — CSV/JSONL append, bounded history restore |
| Presentation | `render`, `HistoryGraphs`, `sparkline`, `bar`, `fit`, `Palette` |
| Interfaces | `parse_args`, `print_once`, `stream_payload`, `main` |
| Voltage control | Typed actuators, baseline ownership, SQLite minute history and event log |
| Hypervolt | `hypervolt_client.py` — cloud auth and WebSocket transport for the EV charger, independent of Modbus |
| Octopus | `octopus_client.py`, which reads Intelligent Octopus planned charges on a background thread |

### Dynamic-voltage path

```text
raw 33251 PCC voltage + existing battery/grid telemetry
        -> state detector -> EWMA/filter and raw safety check
        -> adaptive controller -> dwell and write-rate guard
        -> typed import/export actuator -> raw holding PDU 43488/43074, FC06
```

All transactions use the same `SolisClient` connection. The import actuator
reads its live baseline with FC03, suppresses duplicate writes, clamps values to
1–14 kW by default, verifies each write, and restores only while the register
still equals its last command. Export register 43074 has the same typed boundary,
but both configuration and the write method refuse operation without evidence
scoped to the normalised host, port and Modbus unit. The record must describe a
reduced limit, observed physical response and successful restoration using the
expected address and 100 W scale. Missing, invalid or mismatched evidence fails
closed. No arbitrary address/value operation is exposed to controller or UI code.

### Hypervolt EV charger path

A Hypervolt charger has no local protocol, so it is not part of the Modbus
transaction above. `hypervolt_client.py` is a separate, independent transport
speaking Hypervolt's cloud API — Keycloak OAuth2 plus a hand-rolled WebSocket
client, described in full in `docs/hypervolt-integration.md`. `solis_poll.py`
polls it every loop iteration alongside, not instead of, the Modbus poll, through
`HypervoltLink`, which signs in on a background thread with its own backoff so
that the loop never waits for the cloud.

`voltage_control.py` stays transport-independent: it gained EV configuration
fields, a `_voltage_bounds()` resolver that tightens the operating band while
the car is charging, and two pieces that decide who gets the grid power.
`allocate_import_step` is a pure function that splits a cut to the import limit
between the battery and the car. `ChargeSharing` works out, between cuts, the
current that gives the car its part under `--ev-priority` and its refinements;
it reads measurements and writes nothing. `VoltageControlRuntime` composes the
existing Solis import/export actuators with a `HypervoltCurrentActuator` and
applies both as a post-processing step on the controller's existing decision
rather than changing how that decision is made. The controller reads none of
the charge order, so changing it on the running poller (`charge-order` on
stdin) cannot reach the voltage protection. A failed Hypervolt
command falls back to the controller's original, un-reallocated decision, so
battery regulation never depends on the Hypervolt cloud link being up.

### Octopus charge-plan path

`octopus_client.py` reads Intelligent Octopus planned dispatches from the
Kraken GraphQL API. The request blocks, so `OctopusScheduleMonitor` makes it on
a daemon thread every `--octopus-interval` and publishes an immutable
`OctopusSchedule`; the control loop only reads the latest snapshot, so a slow
or dead Octopus API can never delay a Modbus poll. `VoltageControlRuntime`
turns "a window covers now" into `GridTelemetrySample.ev_charge_window`, and
`DynamicVoltageController._voltage_bounds` narrows the band for it exactly as it
does for a confirmed charging car. See `docs/octopus-integration.md`.

### Register addressing

`SolisClient._registers(reference, count)` takes a **1-based reference** and
reads PDU address `reference - 1`. Everything else in the project — inline
comments, the README table, `fake_inverter.py` — uses the **raw** zero-based
address. The polls do not call `_registers` directly: they pass raw address
spans to `_input_registers`, which reads them as one block through
`_input_block(first, last)` (itself `_registers(first + 1, last - first + 1)`)
and returns a mapping keyed by raw address, so `registers[33145]` is raw 33145.
The conversion is confined to that one helper.

The conversion exists because the original `mbpoll` shell prototype used 1-based
references, and preserving them made the Python port checkable line by line
against it.

Dynamic-control addresses were verified as raw zero-based PDU addresses.
Holding-register calls therefore use 43488/43074 exactly. PCC voltage raw 33251
still passes through `_registers`, so its call-site reference is 33252.

### Polling cadence

Power flows change continuously; temperature, inverter state, fault words and
daily energy do not. `--interval` (0.5 s) drives the fast read;
new menu-bar configurations explicitly select 2 s instead.
`--slow-interval` (10 s) drives the rest, except that daily PV energy is read at
most once a minute.

Each poll is as few requests as the Modbus limit of 125 registers allows,
because a request through a Wi-Fi data logger is a round trip of tens of
milliseconds however few registers it carries, and of seconds on some. A poll
reads raw 33073–33150 (33057–33150 with `--pv`), covering grid voltage, battery
direction, state of charge, BMS fault words, house load and battery power, then
33263–33264 (33251–33264 with meter voltage). Grid power cannot join the first
block: 33073 to 33264 is 192 registers.

The first block also holds temperature, inverter state and the fault words, so
when those are due `SolisClient.poll` decodes them from it rather than asking
again. Only PV energy today, 33035, lies outside, and it is read by itself.
One refusal of that read is retried at once rather than costing the session.
Widening the block to 33035–33150 would save that request too, but at 116
registers it is wider than anything sent to a real logger so far. A refusal
would be harmless; a logger that hangs or drops the connection over it would
not, because some refuse new connections for minutes, and software cannot undo
that. The widest read therefore stays at 94 until 116 has been tried on
hardware.

A logger that refuses the first block has the slow registers read separately,
33093–33120 (33035–33120 with `--pv`), when they are due and before the power
registers, so the voltage the controller acts on is no older for it.

A device that answers a block read with a Modbus exception, or with too few
registers, is read span by span for that poll, and after two consecutive
refusals for the rest of the run; a transport failure propagates unchanged, so
a dead link is detected no later than before. The meter/PCC register is probed
once per run rather than on every fast poll, because firmware without it
answered the same read with illegal-address every half second.

The first redial after a dropped connection is immediate. If no poll succeeds
after that, the delay doubles from 1 s to 60 s, whether the logger refuses the
connection or accepts it and then closes it. The
loop does not poll during that wait: PyModbus dials the host inside every read,
so polling through the backoff made a connect attempt every interval.

In stream mode the cadence adapts. `--idle-interval` names a slower interval
the poller uses while the consumer has written `attention off` to stdin and
`VoltageControlRuntime.needs_fast_telemetry()` is false, which is any state in
which nothing is being regulated or restored. The first sample showing
controllable flow puts the controller into a candidate state and the next wait
is already the fast one. `AttentionChannel` waits on stdin with `select` in
place of sleeping, so `attention on` ends the wait and the next poll happens
at once. Every sample carries the cadence it chose. Wakeups, not per-sample
CPU, decide the power draw of the poller, the Wi-Fi radio and the logger, so
this is the largest energy lever the app has.

A slow-metric failure sets `slow_metrics = None`, so the next iteration refetches
rather than carrying stale state forward.

### Plausibility and its two meanings

`checked(value, low, high, name)` raises `ImplausibleReadingError` when a decoded
value is physically impossible. The same signal means two different things:

- **before the first successful poll** — the register map is wrong. Stop, and say
  so. `--skip-profile-check` overrides.
- **after** — the map is proven, so this is a corrupt frame. Discard the sample,
  keep the connection, count it in `rejected_samples`.

Treating both as fatal is why one bad frame used to end a multi-week run.

The meter/PCC voltage is the exception. In a power cut, or with the meter's link
down, it may honestly read 0 for hours (not confirmed on hardware), and every
other register is still good. So the sample is kept with no meter voltage,
control is suspended with the value it read as the reason, and the filter and
the three recovery samples start again when it comes back.

### Recording and history

Both `--csv` and `--jsonl` are append-only, flushed per sample, and grow by
roughly 17 MB and 58 MB a day at the default interval. Only the last six hours
are ever restored, so `Recorder._tail_lines` walks backwards from the end of the
file in 1 MiB chunks until it passes the cut-off. Reading the whole file instead
made startup scale with uptime.

The restore path is lossy by design: `Recorder.CSV_FIELDS` is a fixed header that
`_validate_csv_header` enforces, so alarm severity is recovered by looking the
code back up in `severity_for_code` rather than by widening the header and
invalidating every existing recording.

## The subprocess boundary

The menu-bar app runs `solis-poll --stream-json` and parses its stdout. The app
holds no Modbus transport code: it supplies validated settings, while the poller
owns telemetry, typed control and orderly restoration over one connection. The
only traffic in the other direction is the attention hint: the app writes
`attention on` or `attention off` to the poller's stdin as its popover opens
and closes, and passes `--idle-interval` from its settings. SIGPIPE is ignored
in the app so a hint written to a poller that has just exited is an error to
drop rather than a crash. A second poller would still open another connection
and must not be run against a logger limited to one session.

Stream framing and JSON decoding run outside the main actor. If several complete
frames arrive together, only the newest is delivered to the presentation layer;
the Python process has already evaluated every sample for control purposes.
The control section of a sample carries its configuration once per run, again
after a live change of the charge order, and its event log only when the log
changes; `MonitorStore.receive` carries the last
event list forward so views never see the gap.

In Direct mode `PollerProcessSource` owns the child process: it locates the
binary, streams newline-delimited JSON and retries with backoff. `MonitorStore`
translates stream state from either source into `.connecting` / `.connected` /
`.degraded` / `.failed`. See
[stream-contract.md](stream-contract.md) for the payload and how to change it.

## Hub mode (optional)

The menu bar can also be a viewer instead of the poller's parent. The Wattlark
hub, developed and distributed separately from this repository, runs one
`solis-poll --stream-json` child on an always-on machine and fans its stream
out to clients over an authenticated WebSocket. It is a second consumer of
exactly the stdout contract above, and it depends on `solis_poll` for
`check_arguments`, `PollerArgumentError`, `control_identity`,
`default_control_state_dir` and `VERSION`, and on `voltage_control` for
`ExportControlValidation` and `export_validation_path`. Treat those names as an
interface: renaming one breaks the hub.

**The single-controller rule.** At any moment exactly one `solis-poll` holds
the Modbus session and runs voltage control, either the Mac's (Direct mode) or
the hub's. No client opens a second session and none falls back automatically
from one to the other.

### SolisHubKit

`SolisHubKit/` is a Swift package (macOS 13, iOS 17; Apple system frameworks
only: Foundation, Network, CryptoKit and Security, no third-party dependencies) shared by the menu bar and the iOS app. It holds the stream contract
types and `StreamDecoder` (moved out of the menu bar's `Models.swift`, with their contract
tests), the hub message types, `HubClient`, the merged state, endpoint
resolution (Bonjour then LAN then remote), the history client and Keychain
storage. See [hub-ios-integration.md](hub-ios-integration.md).

`HubProver` is the only place that decides whether an http address may be sent
the token. Both URLSession transports send through it, so no client can forget
to ask. It looks a name up itself, asks each numeric address
`GET /v1/identity` with a fresh nonce, and sends the request to the numeric
address that proved itself, because a second lookup could give another. The
proof is an HMAC, keyed by the token, over the nonce and the address and port
the hub's own socket accepted on; a device that passes the question on gets an
answer naming the hub's address and not its own. A pass lasts 10 seconds for
requests, is never reused for a stream, and ends when the network changes. It
is judged once more immediately before sending, because an app can be suspended
in between. Nothing is stored: the nonce is longer than older apps send, and an
updated hub gives such a nonce no older proof, so an older proof can only come
from a hub not yet updated. That is accepted for a typed address and refused
for one found by Bonjour. https is sent without a check, since TLS names the
host. [SECURITY.md](../SECURITY.md) lists what this does not cover.

### Two menu-bar sources

`MonitorStore` reads from a `TelemetrySource`. `PollerProcessSource` is the
child-process code described above, moved rather than rewritten, and is the
default (Direct mode). `HubSource` wraps the `SolisHubKit` client. Both feed the
same receive path, so every view is unchanged. A `ConnectionPolicy` decides
whether a local poller may start: never in Hub mode, and in Direct mode not
while a hub is advertised until the user has decided. A hub that stops being
advertised frees the launch it was holding, so a hub whose machine is only
restarting can come back to find the Mac's poller running; the dashboard then
asks again, but does not stop it.

`HubSource` fills the charts from the hub's history on every connection. After
the first it asks only for what came after the last sample known to be held
without a gap, in the hub's own timestamps, and for everything again if the
hub's ID changes. The public address a hub reports is kept with that hub: a new
hub ID, or a new token in the form, forgets it, so that one hub's token is never
sent to another's address.

## SolisMenuBar

| File | Responsibility |
| --- | --- |
| `Models.swift` | `HistoryBuffer`, `HistoryMetric` and chart projections (the stream contract types live in `SolisHubKit`) |
| `MonitorStore.swift` | Observable state and the receive path shared by both sources |
| `TelemetrySource.swift` | The source protocol: `events`, `start()`, `stop()` and `setAttention(_:)` |
| `PollerProcessSource.swift` | Direct mode: the child-process lifecycle, retry and restoration code moved out of `MonitorStore` |
| `HubSource.swift` | Hub mode: wraps the `SolisHubKit` client, Bonjour discovery and history backfill |
| `ConnectionPolicy.swift` | Pure rules for the single-controller guards, unit-tested |
| `HubSettings.swift` | Hub connection settings, Keychain-backed secrets and "Test connection" |
| `DashboardView.swift` | Popover: metric cards, chart, alarms, settings |
| `SolisMenuBarApp.swift` | `MenuBarExtra` scene and the compact menu-bar label |
| `ExecutableLocator.swift` | Finds a Homebrew-installed command line tool beside the app; shared by `PollerProcessSource` (`solis-poll`) and `HypervoltLoginRunner` (`hypervolt-login`) |
| `HypervoltLoginRunner.swift` | Drives `hypervolt-login` as a one-shot subprocess for the dashboard's own sign-in form — see docs/hypervolt-integration.md |
| `OctopusLoginRunner.swift` | Drives `octopus-login` the same way for the Octopus sign-in form; see docs/octopus-integration.md |

General chart history is memory-only and downsampled to one point per 30 seconds
over a 24-hour window, about 2,880 points. Retaining every poll sample for that
long made the popover slow to open. An emergency takes the place of the ordinary
point in its 30 seconds, because it can be a single sample.

When dynamic control is enabled, a separate native-resolution ring retains the
last 30 minutes for the voltage/power control chart. The poller persists
one-minute aggregates and sparse state/change events in a private SQLite file,
with 30-day retention by default. A small private JSON journal records baseline
ownership and unclean-shutdown recovery state.

Chart axes fit observed values with meaningful headroom rather than forcing
voltage and temperature through zero. Voltage-control charts select the relevant
high- or low-voltage operating band, distinguish signed grid flow from the active
actuator limit, and expose exact samples on pointer hover. Activity events carry
the previous, current and delta limit so the UI can state what changed and why.

Chart preparation runs once per SwiftUI refresh. Lines are sampled to about 360
visible marks, while ranges and hover lookup retain the full history. The
voltage control charts keep the lowest and highest voltage of each stretch and
every emergency, which an even sampling would mostly miss; the others are
sampled evenly.
Hover dates snap to real samples and only publish state when that sample changes;
nearest-sample lookup is logarithmic because history remains time ordered.

History points are compact chart projections rather than full stream envelopes,
so repeated diagnostics and recent-event arrays are not retained per sample.
The buffers expire points with an advancing start index and compact only
occasionally, avoiding a full array shift on every steady-state insertion.

The menu label and dashboard use separate publication paths. While the popover
is closed, chart arrays continue accumulating privately but are not published to
SwiftUI; the label refreshes at most every five seconds unless connection state,
alarms, emergencies or control activity changes. Opening the popover publishes
one current dashboard snapshot and resumes live chart updates. Control polling
never depends on presentation visibility.

Export validation is a separate endpoint-hashed JSON record in the same private
state directory. It is installation evidence, not recovery state: changing the
endpoint selects a different record, while `--export-control-validation` may
override only its path, not the identity or register-semantic checks. The stream
reports the resulting gate so the menu-bar toggle is enabled only for the active
matching configuration.

Control acquisition carries a monotonic meter-request timestamp through the
reading; envelope emission time is not evidence of fresh voltage. The
endpoint-scoped journal uses write-ahead pending commands, file and directory
fsync, atomic replacement and a process-lifetime endpoint lock.

### Who owns a limit

The import limit (43488) and the export limit (43074) are owned separately, and
every rule below applies to each on its own. They are one set, because each was
added after a limit was lost through a gap between two of the others.

**Whose value is in the register.** `baseline_raw` is the household's own limit,
the one to hand back. `last_commanded_raw` is what the register held when this
program last wrote or read it. While the two differ the limit is *outstanding*:
ours to hand back. It stays outstanding until the baseline is back in the
register or the household sets another limit, whatever else happens in between: a
refused write, a lost connection, an emergency on the other limit, a restart.

`sent_raws` holds the values this program has sent that the register has not been
seen to settle on: the reply was lost, or the write was answered and the register
still showed its old value, as a data logger that answers reads from memory
would. Any of them may turn up later, and is then ours, not the household's. They
are remembered until the last one shows, or until a read a minute after they were
sent, and across a restart. While there are any, the limit counts as outstanding,
and a household value equal to one of them cannot be told apart from it.

**The household always wins.** The register is read before every write. A value
that is neither the old one nor the one being written was set in the Solis app
(or by an installer), so it becomes the baseline and also the most this program
will set until the household changes it again. It survives a restart, and a limit
changed while the monitor was idle or stopped counts too. A value outside the
configured range is not adopted: control of that direction is suspended, with
the reason in the stream, nothing is written to it even on the way out, and it
is looked at again every 5 s. The limit in force when the monitor first ran is
the baseline but not a cap: taking import above it is what `--maximum-import-kw`
asks for. Modbus has no compare-and-swap, so a change made in the instant
between the read and the write cannot be seen.

**When a sample is fresh enough.** Age counts from the start of the meter
request.

| Write | Rule |
| --- | --- |
| A cut | The sample must be under 6 s old when the decision is made. The cut is then always sent, however long the requests in between take. |
| A raise | The voltage must be under 4 s old when the write is sent, and still clear. If the reads that come first have used the 4 s up, the meter is read again, last. |
| A baseline nobody is regulating | As a raise, and the voltage must be inside the band by the safety margin. After 10 minutes inside the band without the margin will do. |
| On the way out | As a raise, but at any voltage: without the monitor, the household's own limit is what should be in force. |

So a data logger can take almost 4 s to answer and still have its limits
raised, given a `--timeout` above that (a reply that takes longer than the
timeout, 3 s by default, counts as lost); the two reads before a write used to count against the same sample,
which stopped raises at 1.4 s a reply and cuts at 2.1 s.

**An emergency** reads the live register first, so the cut is counted from a
limit the household may have just lowered, and never raises it. An inverter that
refuses that read twice, or lets it time out twice running, is cut from the last
known limit: at that point the voltage matters more. From a poll that shows an
emergency to the write takes at most three and a half replies.

**After a cut for the voltage** nothing usually flows any more, because of the
cut. That is not the end of the session: the limit stays under control for up to
10 minutes and comes back in normal increase steps while the voltage is clear.
A flow in the other direction takes over at once.

**When a write is refused.** `WriteDeferred` (too old, no longer clear, not
taken by the inverter) and `JournalError` (the recovery record cannot be
written) hold the limit, say why, and try again. They are deliberately not
connection errors: the link is fine, and dropping the only Modbus session over
one can leave a data logger refusing connections for minutes. A write the inverter
answers with an exception is one of these. Only a write whose outcome is unknown
drops the link, and the register is read before anything else is written. A
baseline the inverter will not take is asked for less and less often, down to
every five minutes.

**The journal.** No limit is moved without a record on disk of the baseline and
the value about to be written, with one exception: the baseline itself, which
needs none, since a restart that finds it in force has nothing to do. A few
blocks are kept in a `.spare` file beside the journal and given up when the disk
is full, so cuts continue. After an unclean stop, start-up only reads. A live
value matching the last or the pending command is ours and goes back by the
rules above, even above today's configured maximum; anything else is the
household's.

**If a limit cannot be handed back** the monitor says so: as an event and in the
stream while running, and on stderr as `baseline restoration deferred` or
`baseline restoration failed` when stopping. The hub looks for those words. A run
that stops before it has read a limit an earlier one left reduced says so too. An
export limit whose validation record has since gone cannot be written, so it stays
in the journal as owed, and is reported at every stop, until export control is
validated again.

`test_simulated_plant.py` runs `main()` against a simulated house and checks
these promises over seeded random runs of slow, lost and refused replies, kills,
clock steps, changes in the Solis app and live changes of the charge order.

### Import demand

Import regulation starts a per-session ceiling at initial measured grid demand
plus configured headroom. It follows genuine measured demand in both directions,
raising promptly but requiring a 500 W fall to persist for 30 seconds before
trimming; voltage safety reductions remain immediate. Import changes record
their settled grid response; that attributable response is removed from the
demand estimate so the controller cannot ratchet its own ceiling. Upward tracking
pauses while a command response is pending.

While regulation is active, the runtime checks the typed actuator every five
seconds, unless a write has just read it, and immediately before a write. This
adds at most one FC03 check per five seconds for the active actuator; it never
writes an arbitrary register. Suppressed command proposals become holding
samples and only real writes or operating-state transitions enter the event log.

SQLite telemetry transactions are batched for 60 seconds, with event and close
flushes. `OptionalVoltageHistory` stands between them and the control loop: any
error is a warning, waits at most a second, and closes the store for a minute.
The file is in write-ahead mode with `synchronous=NORMAL`, so a commit does not
wait for a reader and syncs the disk only when SQLite folds its log back into the
file, about once in 1000 pages; it used to take four syncs on the control loop's
thread every time. A file in the older mode is switched when it is opened, unless
somebody is reading it at that moment. It then stays as it was, with its own full
syncs, until the next start.
Safety-journal writes are independent and durable before transmission.
Sensitivity observations use signed measured grid-power responses and expire
even if no later command occurs. The menu-bar lifecycle serialises asynchronous
stop/start requests, drains pipes until exit and refuses replacement on timeout.

## Release boundary

`scripts/release.py` prepares a reproducible source archive and formula in one
release PR. The formula is excluded from the source archive to avoid checksum
recursion, and Homebrew compiles the menu-bar app from that archive, so there is
no binary to build, attach or verify. CI verifies the candidate Homebrew install
before merge when the version or formula changes. Successful main CI triggers
publication of the source archive, followed by public-URL Homebrew tests. Only publication has write permissions; there is no
bot commit to protected main. Draft creation uses GitHub's returned release
object directly because its lookup endpoints are briefly eventually consistent.
See [releasing.md](releasing.md).

## Test coverage

| Layer | Where |
| --- | --- |
| Decoders, recorder, sparkline | `test_solis_poll.py`, with a fake client |
| Control, freshness, write recovery, ownership and history | `test_voltage_control.py`, deterministic samples and fake clients |
| Who owns a limit, whatever goes wrong | `test_simulated_plant.py`, the real `main()` over a virtual clock and a simulated house |
| Who gets the grid power, and that no setting weakens a cut | `test_charge_order.py`, the rule alone and `main()` in the same simulated house |
| Poll loop, reconnect, CLI, recording | `test_end_to_end.py`, real subprocess against `fake_inverter.py` |
| Python/Swift contract | `SolisHubKit/Tests/`, `SolisMenuBar/Tests/SolisMenuBarTests/` |

`fake_inverter.py` is the reason the middle row exists. Nothing in the main loop
was reachable in a test before it, because it all needed an inverter on the LAN.
