# solis-tools

[![CI](https://github.com/jamescross91/solis-tools/actions/workflows/ci.yml/badge.svg)](https://github.com/jamescross91/solis-tools/actions/workflows/ci.yml)
[![CodeQL](https://github.com/jamescross91/solis-tools/actions/workflows/codeql.yml/badge.svg)](https://github.com/jamescross91/solis-tools/actions/workflows/codeql.yml)
[![GitHub release](https://img.shields.io/github/v/release/jamescross91/solis-tools)](https://github.com/jamescross91/solis-tools/releases/latest)
[![License: GPL-3.0](https://img.shields.io/badge/License-GPL--3.0-blue.svg)](LICENSE)

`solis-poll` is a lightweight, nmon-inspired terminal monitor for a Solis hybrid inverter exposed over Modbus TCP. Telemetry is read-only by default. The macOS app also provides optional Dynamic Grid Voltage Control through one narrowly whitelisted import-limit actuator.

It provides:

- a native macOS menu-bar dashboard with live metrics and selectable charts
- live voltage, temperature, battery, house-load and grid-flow gauges
- inverter state plus decoded inverter and BMS fault indicators
- connection latency, last-sample age, failure and reconnect counters
- rolling line graphs, with up to 24 hours in the menu-bar app
- optional CSV and JSONL recording
- optional PV power, daily generation and history
- fast power polling with slower status, temperature and energy polling
- disabled-by-default adaptive import control around configurable PCC voltage limits

PV monitoring is **off by default**, so installations without panels do not read or display PV registers.

## Screenshots

### Terminal dashboard

![Solis Live terminal dashboard](docs/images/solis-live-terminal.png)

### macOS menu-bar app

<img src="docs/images/solis-menubar.png" alt="Solis Live macOS menu-bar dashboard" width="418">

The dashboard surfaces the current PCC voltage, filtered control value, active
limit, recent activity and an annotated voltage chart with selectable time
ranges.

### Compact menu-bar metrics

<img src="docs/images/solis-menubar-metrics.png" alt="Solis Live compact menu-bar metrics showing house load, battery state of charge, grid flow and inverter temperature" width="476">

## Install with Homebrew

On macOS or Linux, add this repository as a Homebrew tap, then install the
latest stable release:

```sh
brew tap jamescross91/solis-tools https://github.com/jamescross91/solis-tools
brew trust --formula jamescross91/solis-tools/solis-tools
brew install solis-tools
```

The tap/trust commands are one-time setup (older Homebrew versions without
`brew trust` can omit that step). Afterwards use `brew install solis-tools` or
`brew upgrade solis-tools`. Homebrew does not accept the two-part
`brew install jamescross91/solis-tools` spelling: qualified formula names require
`owner/tap/formula`, whereas a tap itself uses `owner/tap`.

Then run:

```sh
solis-poll --host 192.168.1.57
```

On macOS 13 or later, the same package also installs the native menu-bar app:

```sh
solis-menubar
```

Open its menu-bar item, enter the inverter data-logger IP, and select **Save and
connect**. Select which compact house-load, battery state-of-charge, grid-flow,
temperature and PV metrics appear in the menu bar from Settings; PV generation
is available when PV is enabled. The popover provides battery, grid,
temperature, voltage, alarms, connection health and selectable charts.
Its connection settings are stored in the current macOS user's preferences. PV
remains disabled unless enabled in the app settings.

Dynamic Grid Voltage Control is also off by default. Enabling import regulation
authorises the poller to adjust only raw holding-register PDU address `43488`.
The controller
captures the live limit, verifies each FC06 write with FC03, suppresses duplicate
writes and ownership-checks before restoring the baseline when regulation ends,
on disable, or on orderly quit, provided telemetry is fresh and recovered.
Changes to the connection and control settings, including disabling control,
are stored and take effect when **Save and connect** is selected; closing the
settings without it discards them. Changing a toggle alone does not stop the
running poller. Export control becomes selectable only after the connected endpoint's
`43074` response has been validated live and the poller has loaded matching
evidence. First enable dynamic control and select **Save and connect**; reopen
Settings after a reading arrives to enable export regulation. Changing host,
port or Modbus unit makes the evidence inapplicable: the setting can then be
turned off but not on, and while it is on the poller will not start.

The menu-bar app retains up to 24 hours of chart history at a 30-second display
resolution, plus the last 30 minutes of voltage-control data at native polling
resolution. This keeps its popover responsive during long-running sessions.
Chart history is memory-only and is cleared whenever the app is quit and
restarted, including after an update.

The safety controller continues sampling at the configured interval when the
dashboard is closed. Presentation work is independent: the compact menu-bar
display refreshes at most every five seconds during normal operation, while
connection changes, alarms, emergencies and control activity appear
immediately. Opening the dashboard publishes the latest sample and resumes its
full live refresh.

Homebrew compiles the app on your Mac, so it needs Xcode or the Command Line
Tools. Linux installations install the terminal monitor only. The app is
ad-hoc signed, not Apple-notarised.

Homebrew installs Python and PyModbus in an isolated environment. Upgrade or remove it with:

```sh
brew upgrade solis-tools
brew uninstall solis-tools
```

## Install from source

- Python 3.10 or later
- PyModbus 3.10–3.x
- network access to the inverter/logger's Modbus TCP service
- a Solis hybrid inverter using the ESINV-33000 input-register layout

Install the required package in a virtual environment:

```sh
python3 -m venv .venv
source .venv/bin/activate
python3 -m pip install -r requirements.txt
```

The monitor checks the Python version and imports PyModbus before connecting. If either requirement is missing, it exits with an actionable error rather than attempting to start the dashboard.

## Run

The inverter data logger's address is deliberately mandatory. It may be an IP
address or a hostname, including an mDNS name such as `inverter.local`. When
running from a source checkout:

```sh
./solis_poll.py --host 192.168.1.57
```

Defaults are port `502`, slave ID `1`, a 0.5-second power refresh, a 10-second temperature/status refresh, a three-second timeout, 10 kW inverter capacity and 23 kW grid capacity:

```sh
./solis_poll.py \
  --host 192.168.1.57 \
  --port 502 \
  --slave 1 \
  --interval 0.5 \
  --slow-interval 10 \
  --inverter-max-kw 10 \
  --grid-max-kw 23
```

Use `--once` for a plain-text, script-friendly health check:

```sh
./solis_poll.py --host 192.168.1.57 --once --timeout 5
```

Use `--no-colour` to disable ANSI colours. Press `Ctrl-C` to stop the live
dashboard. The dashboard sizes itself to the terminal and needs at least 60
columns.

Use `--stream-json` to emit a versioned JSON object after every poll. This is
the integration interface used by the menu-bar app:

```sh
./solis_poll.py --host 192.168.1.57 --stream-json
```

With `--idle-interval SECONDS` the stream slows to that interval while the
consumer has written `attention off` to the poller's stdin and dynamic control
has nothing to regulate; `attention on` restores `--interval` and is answered
with a poll immediately. The menu-bar app sends these as its popover closes and
opens, so a closed menu bar polls the inverter every 5 s by default instead of
every 2 s. Each sample reports the cadence in use.

## Optional PV monitoring

PV registers are not read unless `--pv` is supplied:

```sh
./solis_poll.py --host 192.168.1.57 --pv
```

This adds current PV generation, today's generated energy and a PV history graph. The PV bar uses `--inverter-max-kw` as its full-scale value.

## Dynamic Grid Voltage Control

The feature maximises grid charging power above the configured lower voltage
boundary and can constrain export below the configured upper boundary. It is a
closed loop, not a voltage-to-power lookup table. Import regulation activates
only after both sustained grid import and the existing battery-direction signal
report grid charging. Export regulation requires sustained export and matching
installation evidence. Ordinary house import remains in standby.

The default working floor is `215.0 V + 1.5 V`, with a `0.75 V` deadband.
Increases are cautious (200 W), reductions are faster (500 W or 1 kW near the
boundary), and raw voltage at or below 215 V immediately requests a 2 kW
reduction. After such a cut the limit stays under control for up to 10 minutes
and comes back in steps, even with the battery no longer charging, because it is
usually the cut that stopped it. The limit is clamped to 1–14 kW. A five-second dwell blocks further
increases after a command while raw-voltage emergency intervention remains
available. Telemetry older than four seconds cannot cause an increase; after
communications loss, three fresh samples are required before optimisation
resumes. Routine increases also stop at the peak demand observed during the
activation delay plus 2 kW of headroom.

The menu-bar settings are the supported way to enable control. For development,
the equivalent CLI entry point is:

```sh
solis-poll --host 192.168.1.57 --interval 2 \
  --dynamic-voltage-control --dynamic-import-control \
  --minimum-voltage 215 --maximum-voltage 258 \
  --maximum-import-kw 14 --import-headroom-kw 2
```

Do not run a second poller or Modbus client concurrently: the tested logger
supports only one active Modbus TCP session. That includes an always-on hub
(below): while a hub owns the logger, the Mac's menu-bar app must be in Hub
mode and must not start its own poller. The controller journal, minute
aggregates and sparse events are private files under the platform state or
Application Support directory. `--dynamic-export-control` is rejected unless
the endpoint-specific validation record proves register scaling, physical
limiting and baseline restoration. Missing, malformed or mismatched evidence
cannot authorise a write.

Control journals are scoped to the configured host, port and Modbus unit. Use a
consistent endpoint spelling: aliases for the same logger are not recognised as
the same device. An operating-system lock prevents two controllers using the
same endpoint, including with different journal files. Other Modbus applications
do not honour this lock. A legacy unscoped journal blocks automatic startup until
its inverter and baseline have been checked and the file migrated or archived;
never discard an unresolved recovery record merely to enable control.

Every write first durably records a pending command. Lost replies are reconciled
against the old and intended values before another write is allowed; any other
value was set by the household and stands. A limit left reduced by an unclean
stop is returned once the voltage is clear, in steps if it was cut for the
voltage, and even if `--maximum-import-kw` or `--maximum-export-kw` has been
lowered below it since. After an
unclean restart during charging, the recovered baseline caps further increases
for two minutes; after that the configured maximum applies again.
Each import-control session starts with a demand ceiling from its first measured
grid peak plus the configured headroom. The ceiling follows genuine measured
demand down and back up, but discounts the observed response to its own recent
commands so released charging demand cannot ratchet it towards the hard maximum.
The discount does not apply while import sits within 300 W of the ceiling: the
ceiling is then what holds demand down, so the voltage alone decides whether it
rises. Discounting there once held a 10 kW ceiling, with the voltage 11 V clear
of the target, while the inverter throttled the battery to nothing.
Rises are accepted promptly; a 500 W change must persist for 30 seconds before
the ceiling falls, preventing brief load dips from causing a large trim followed
by a slow climb. Voltage-triggered safety reductions remain immediate. The
estimate resets after the import condition ends.

Export regulation does not assume the export limit is what is being exported.
The house absorbs part of the generation, so a limit of 8 kW may sit over only
3 kW of real export; when the house load then drops, export jumps to the limit,
the voltage follows it up, and the inverter can trip. The export limit is
therefore held at most `--export-headroom-kw` (default 1 kW) above the measured
export, capped at `--maximum-export-kw`, which is the inverter's rated output.
A limit well above real export is brought down at once when export regulation
starts and, later, only after the excess has lasted 30 seconds, so passing load
does not make it chase every dip. A limit the export is not touching is never
raised, however much voltage room there is. Reductions and emergencies are cut
from what is actually exported, so an emergency takes export down immediately
instead of stepping an unused limit down first. After a voltage-driven cut the
limit stays under control for up to 10 minutes even with nothing exporting, so
the captured baseline is not written straight back while the cause persists.
Raise the headroom to give export more room to recover after a load drop, at
the cost of a larger possible jump; export below the 0.5 kW activation
threshold is not regulated.

The controller checks the active typed limit for changes made in the Solis app.
A manual import or export adjustment is adopted as the current value, the new
restoration baseline and the most the controller will set, with a fresh settle
period. To give the controller its whole range back, set the limit to the
configured maximum in the Solis app. A limit set outside the configured range
suspends control of that direction, which resumes when it is back in range. A
final read before every write, an emergency's included, prevents a just-made
manual change being overwritten between periodic checks.
Voltage age is measured from the start of the meter request using a monotonic
clock. When the voltage behind an increase, or a restore on the way out, has
passed the 4 s freshness window, the meter is read once more just before the
write, since a slow data logger can take longer than that per poll. An increase
that is still refused is held and tried again, without dropping the connection.
Shutdown without a fresh reading even then leaves the current limit and unclean
journal intact for the next start to recover rather than raising power.

Stopping the menu-bar poller is asynchronous and keeps draining its output. If
it has not exited after 25 seconds, the app reports pending restoration and
retains the process instead of launching another one. Minute-history transactions
are committed once per minute in steady operation, on meaningful events, and on
close; an abrupt crash can lose the current uncommitted history, not the separately
flushed safety journal. A power cut can also lose the last rows committed, because
the history does not wait for the disk. While the poller runs, the newest rows are
in `voltage-history.sqlite3-wal`, so copy the file only once the poller has
stopped. Reading it needs write access to its folder, which SQLite uses to keep
that file and `voltage-history.sqlite3-shm`. The folder must be on a local disk, not a network
share. The history only feeds charts and the daily summary, so
control never depends on it: a file that is locked, full or read-only is a warning
and is tried again every minute, and a damaged one is renamed to
`voltage-history.sqlite3.damaged-<time>` and a new one started.

The control charts identify each series, focus their scales on the relevant
operating range, label targets and safety boundaries, and show the exact local
time and measurements under the pointer. The activity list records when a limit
changed, its previous and new values, the signed difference, the measured PCC
voltage and grid flow, and the controller's reason. Proposals suppressed by the
write-rate or unchanged-value guards are shown as holding state and do not create
misleading increase/trim activity entries.

Long histories are sampled to the chart's visible resolution before drawing to
avoid wasting energy on thousands of indistinguishable marks. Axis ranges and
pointer tooltips continue to use the complete in-memory history, so peaks and
exact hovered measurements are not rounded to the displayed line samples.

Chart history stores only the numeric and control fields it plots, not repeated
diagnostics or activity arrays. Its time-bounded buffers discard expired points
without shifting the retained array on every sample. Telemetry is decoded away
from the main actor, buffered frames are coalesced to the newest snapshot, and
the dashboard receives one atomic publication per displayed sample. These
choices keep a closed menu-bar item from continuously laying out hidden charts.

### Control options and defaults

The CLI still defaults to a 0.5-second poll; new menu-bar settings default to
2 seconds. The example above explicitly uses the latter. All power limits are
quantised to 100 W; ceilings round down and the 1 kW import floor cannot be
disabled. The export limit is distinct from site permission and neither is
changed by capturing its baseline.

| Option | Default | Meaning |
| --- | --- | --- |
| `--meter-voltage` | Off in CLI | Read PCC voltage without authorising writes |
| `--dynamic-voltage-control` | Off | Master control opt-in; also reads PCC voltage |
| `--dynamic-import-control` / `--no-dynamic-import-control` | On beneath master | Allow/block import regulation |
| `--dynamic-export-control` | Off, gated per endpoint | Allow export regulation only with matching live-validation evidence |
| `--export-control-validation` | Endpoint-hashed JSON in state directory | Override the validation-evidence path; identity checks still apply |
| `--minimum-voltage` / `--maximum-voltage` | 215 / 258 V | Raw emergency boundaries |
| `--voltage-safety-margin` | 1.5 V | Working targets inside boundaries |
| `--voltage-deadband` | 0.75 V | Holding band around working targets |
| `--maximum-import-kw` | 14 kW | Normal import ceiling |
| `--import-headroom-kw` | 2 kW | Unused import allowance above estimated external demand; rises promptly and sustained falls reduce the session ceiling |
| `--maximum-export-kw` | 10 kW | The inverter's rated export power: the most the export limit is ever raised to |
| `--export-headroom-kw` | 1 kW | Most the export limit is held above real export, limiting the jump when house load drops |
| `--site-export-permission-kw` | 10 kW | Site permission; effective export ceiling is the lower of this and the dynamic ceiling |
| `--increase-step-w` / `--reduction-step-w` | 200 / 500 W | Normal adjustment steps |
| `--near-limit-reduction-w` / `--emergency-reduction-w` | 1,000 / 2,000 W | Faster safety reductions |
| `--control-settle-time` | 5 s | Dwell after a changed command |
| `--control-activation-delay` / `--control-deactivation-delay` | 5 / 10 s | Operating-state debounce |
| `--import-activation-kw` / `--export-activation-kw` | 1 / 0.5 kW | Activation thresholds; import also requires battery charging |
| `--minimum-write-interval` | 5 s | Minimum normal-write spacing; emergency reductions bypass it |
| `--control-journal` | Endpoint-hashed JSON in state directory | Override recovery path, not device identity |
| `--voltage-history-db` | `voltage-history.sqlite3` in state directory | Override private SQLite history path |
| `--voltage-history-retention-days` | 30 days | Retention for minute aggregates and control events |
| `--hypervolt-enable` | Off | Enable the Hypervolt EV charger lever; requires `--dynamic-voltage-control` |
| `--hypervolt-credentials` | `hypervolt.json` in state directory | Refresh-token file written by `hypervolt-login` |
| `--ev-priority` | `battery` | `battery`, `ev` or `balanced`: who gets the grid power left after the house; see below |
| `--battery-first-kw` | 0 (no limit) | With `battery`: the battery comes first for up to this much, 0.5 to 25 kW; the car gets what is above it |
| `--battery-first-until-percent` | 100 (always) | With `battery`: the car comes first once the battery reaches this level, 10 to 100 |
| `--ev-first-kw` | 0 (no limit) | With `ev`: the car comes first for up to this much, 1.5 to 25 kW; the battery gets what is above it |
| `--ev-share-percent` | 0 (half of each change) | With `balanced`: the car's part of the power left after the house, 10 to 90 |
| `--ev-minimum-voltage` / `--ev-maximum-voltage` | 207 / 253 V | Hypervolt's own trip thresholds, applied while the car is charging or an Octopus charge is planned |
| `--ev-minimum-current` / `--ev-maximum-current` | 6 / 32 A | Clamp for the commanded charging current |
| `--ev-stale-age` | 30 s | Telemetry older than this reads as "not charging", never guessed |
| `--octopus-enable` | Off | Hold the EV band during Intelligent Octopus planned charges; requires `--dynamic-voltage-control` |
| `--octopus-credentials` | `octopus.json` in state directory | API-key file written by `octopus-login` |
| `--octopus-lead-time` | 300 s | How long before a planned charge the EV band starts |
| `--octopus-interval` | 180 s | Seconds between Octopus schedule refreshes; at least 60 |
| `--octopus-timeout` | 10 s | HTTP timeout for the Octopus API |

The state directory is `~/Library/Application Support/SolisTools` on macOS and
`$XDG_STATE_HOME/solis-tools` (or `~/.local/state/solis-tools`) on Linux. If using
multiple inverters, select a separate history database for each; the default
history database, unlike recovery journals, is not endpoint-scoped.

The existing CSV/JSONL recorder does not store PCC/control diagnostics. These
remain available through the JSON stream and the separate control database;
the app's charts are not reloaded from that database. The terminal dashboard is
not a control-status console: use the menu-bar diagnostics or JSON stream.

### Recovery and deployment precautions

If restoration is deferred, retain the journal and use the same endpoint and
journal path on a later control-enabled run with fresh telemetry. Starting a
read-only poller does not recover an unfinished control session. A pending write
is reconciled only if the live register matches its previous or intended value;
any other value is taken as the household's own and left in force. Invalid
journals require investigation rather than deletion.

Legacy unscoped journals cannot establish which inverter they belong to. Before
archiving one, independently verify that its recorded baseline is restored on
the correct inverter and no controller remains active. Do not manually assign an
identity to an unverified journal. Inverter flash-write endurance remains
unconfirmed: retain the write-rate guard and inspect write counts. The export
validation record is scoped to the exact normalised host, port and Modbus unit;
revalidate after an endpoint or inverter change. Automated tests exercise
simulated hardware and never create evidence for physical installations.

## Hypervolt EV charger priority

Dynamic voltage control can also see and control a Hypervolt home EV charger,
giving it a second lever to protect grid voltage alongside the existing Solis
import limit. A Hypervolt charger has no local protocol, so this talks to
Hypervolt's cloud API rather than the inverter; the full protocol and design
notes are in [docs/hypervolt-integration.md](docs/hypervolt-integration.md).

The Solis import limit caps the whole site's grid import, car included, so
every reduction or restore the controller decides moves that limit in full.
`--ev-priority` decides who gets the power under it:

- `battery` (default): house, battery, car. The battery takes all it can use
  and the car gets the rest. With `--battery-first-kw 3` the battery comes
  first for up to 3 kW only; with `--battery-first-until-percent 80` the car
  comes first once the battery has reached 80%, until it falls to 75%.
- `ev`: house, car, battery. The car takes all it can use and the battery gets
  the rest. With `--ev-first-kw 4` the car comes first for up to 4 kW only.
- `balanced`: house, then shared. `--ev-share-percent 50` gives the car half of
  what the house leaves. Without a share the car's current moves by half of
  each change to the limit instead, whatever proportion that comes to.

What one of them cannot use goes to the other. While it is charging the car
always keeps `--ev-minimum-current`, about 1.4 kW at 6 A, even in second place:
nothing here pauses a charge.

Under `ev` without `--ev-first-kw` a car that is already at a high current keeps
it, and the battery covers whatever the import limit does not. That is so when
the house peaks, and on a small import limit it is so for the whole session: with
6 kW allowed, 1.3 kW of house and the charger set to 32 A, the battery gives the
car 2.7 kW throughout. A limit such as `--ev-first-kw 4` prevents it.

A cut to protect the voltage lowers the import limit in full whatever the
order. Under `battery` the car's current comes down with it so that the battery
keeps charging; under `ev` the battery gives way first. With the battery idle
or discharging a normal reduction leaves the car alone and only an emergency
may still cut it. Trimming unused Solis import allowance never cuts the car.

If the charger's cloud link is down nothing can slow the car. Under `ev` it is
more often drawing its maximum when that happens, so on a weak supply the
voltage can stay low for longer than under `battery`.

A Wattlark hub can change all of these on the running poller; see
[docs/stream-contract.md](docs/stream-contract.md).

The menu-bar app shows the rate the car is drawing in its EV charger card.

Raw-voltage emergency protection, the deadband and the import ceiling all
work exactly as they do without Hypervolt.

Hypervolt's own charger enforces tighter voltage protection than most
household loads need: its PEN-fault protection stops charging when the supply
stays above 253 V or below 207 V for five seconds. While the car is confirmed
charging, `--ev-minimum-voltage` and `--ev-maximum-voltage` (207 V / 253 V by
default) narrow the operating band on top of `--minimum-voltage` /
`--maximum-voltage`; whichever bound is tighter always wins. The car being
confirmed charging is, on its own, also enough to activate import regulation,
in addition to the existing battery-charging signal. The same band applies
during an Intelligent Octopus planned charge; see below.

Enable it with:

```sh
solis-poll --host 192.168.1.57 --dynamic-voltage-control --dynamic-import-control \
  --hypervolt-enable --ev-priority battery
```

Credentials are a Hypervolt refresh token, never the account password, saved
at 0600 permissions to `--hypervolt-credentials` (default `hypervolt.json` in
the state directory). The menu-bar app's settings have a "Sign in to
Hypervolt" form that obtains one for you; from the CLI, obtain one once with:

```sh
hypervolt-login --credentials ~/.local/state/solis-tools/hypervolt.json
```

The connection is made in the background, so the first samples show the charger
as disconnected and a cloud that does not answer cannot delay the readings.
A lost or stale Hypervolt cloud connection is read as "the car is not
charging", never guessed as charging: it cannot silently disable the tighter
voltage protection charging is supposed to get, and a failed command to the
charger leaves home battery regulation running exactly as it would without
the feature enabled.

## Intelligent Octopus charge windows

A Hypervolt that trips on high voltage never starts charging, so it never
reports charging, so the tighter band above never applies. On a sunny
afternoon with the house exporting, the supply can sit above 253 V for the
whole of an Intelligent Octopus charge slot and the car gets nothing.

`--octopus-enable` reads the charge plan Octopus publishes for the car and
holds voltage inside the charger's limits for each planned charge, starting
`--octopus-lead-time` (five minutes) before it so the voltage is already down
when the charger tries to start. At 254 V with the default 258 V ceiling that
means export regulation cuts export as an emergency rather than raising it.
The normal band returns on its own when the window ends; nothing is written
to the inverter to change the limits themselves. Export regulation is the only
lever that can lower a high supply voltage, so this needs
`--dynamic-export-control` and its installation validation to do anything
about high voltage. On the low side the default 215 V floor is already tighter
than the charger's 207 V.

```sh
octopus-login --credentials ~/.local/state/solis-tools/octopus.json
solis-poll --host 192.168.1.57 --dynamic-voltage-control --dynamic-export-control \
  --octopus-enable
```

The menu-bar app's settings have an Octopus sign-in form for the API key from
the Octopus dashboard (Personal details, API access); from the CLI,
`octopus-login` prompts for it. Either way it finds the account and the
enrolled car or charger and saves them at 0600 permissions. Octopus is only ever read: this never starts,
stops or reschedules a charge. The menu-bar app's Intelligent Octopus card
shows when the next slot is, the band it narrows from and to (258 V to 253 V
on the high side with the defaults), when that starts and when it reverts;
the same plan is in the stream. Details and
failure handling are in [docs/octopus-integration.md](docs/octopus-integration.md).

## Hub mode (optional)

Voltage control stops whenever the Mac running the menu-bar app sleeps. An
always-on hub on another machine, such as a Raspberry Pi, can own the single
Modbus session and the voltage controller instead, and share the live stream
with the Mac and an iPhone. The hub itself is the Wattlark hub, which is
developed and distributed separately from solis-tools; this repository keeps
the client side: the menu bar's Hub mode and `SolisHubKit`, the Swift package
it and the iOS app connect through.

In the menu bar, Connection defaults to Direct, which behaves exactly as it
always has. Hub mode never starts a local poller, there is no automatic
fallback from Hub to Direct, and a Direct-mode app that finds a hub on the
network waits for you to decide. In Hub mode the menu bar edits the hub's
control settings and signs the hub in to Hypervolt and Octopus; the hub checks
each change with the poller's own rules, hands who gets the grid power to its
running poller, and restarts the poller for the rest.

Over an http address the menu bar sends the hub's token only after the hub has
proved it is yours, so the same address on another network is not given it.
The token itself is not encrypted on the home network; use an https address if
that matters to you. See [SECURITY.md](SECURITY.md). Update the hub before the
menu bar.

## Recording and restored history

Append every successful sample to CSV or JSONL:

```sh
./solis_poll.py --host 192.168.1.57 --csv readings.csv
./solis_poll.py --host 192.168.1.57 --jsonl readings.jsonl
```

Both flags may be used together. Files are appended and flushed after each successful sample. On startup, the monitor restores up to the last six hours from the CSV file, or from JSONL when CSV is not configured. This lets the line graphs survive restarts while keeping their six-hour limit. Only the tail of the file is read, so startup does not slow down as the recording grows.

Recordings are append-only and are never rotated or truncated. At the default
0.5-second interval a CSV grows by roughly 17 MB a day and a JSONL by roughly
58 MB. Raise `--interval`, or rotate the files yourself, for a long-running
capture.

New recording files are created readable only by their owner, because a
half-second power trace shows when a house is empty and what is running in it.
An existing file keeps whatever permissions it already has.

The parent directory must already exist. A missing or unwritable directory produces a clear error and the monitor exits.

## Status, alarms and connection health

The header shows the inverter's model and software/protocol codes. The monitor
checks the Solis type-definition register where available and rejects a
positively identified string-inverter layout. Pass `--skip-profile-check` to
continue anyway if your hybrid inverter is misidentified; decoded values may then
be meaningless, so check them against the inverter's own display.

Every decoded value is range-checked. Before the first successful poll a value
outside its physical range means the register map is wrong, and the monitor stops
and says so. Afterwards the map is proven, so an impossible value is a corrupt
response: that sample is discarded, the previous reading is retained, and the
count appears in the connection line as `rejected`.

The status area shows normal states such as `Waiting`, `Generating` and `Off-grid`. Active fault bits from inverter registers `33116–33120` are decoded to Solis alarm names and codes. BMS fault bit meanings vary between low- and high-voltage battery models, so active BMS bits are reported by exact register and bit rather than given a potentially incorrect description.

Connection health includes:

- age of the last successful sample
- round-trip poll latency
- total and consecutive failures
- successful reconnect count
- samples discarded as physically impossible

After a transient communication failure, the dashboard retains the last good reading and reconnects automatically.

## History graphs and polling

Successful readings are kept for a maximum of six hours. The graphs downsample retained readings to the terminal width and show the observed minimum and maximum. Once there are 2000 of them the graphs are redrawn every ten seconds, by when a column covers longer than that; the live readings above them still change with every sample.

The standard graphs are:

- grid voltage
- inverter temperature
- house load
- battery flow
- grid flow
- PV generation, only with `--pv`

Battery history is positive when discharging and negative when charging. Grid history is positive when exporting and negative when importing. Battery SoC remains a live gauge and is deliberately excluded from history.

Power-flow registers are read every `--interval` seconds, or every `--idle-interval` seconds while a stream consumer reports no attention and control is idle. Temperature, inverter state and inverter faults are refreshed every `--slow-interval` seconds, and daily PV energy with them but at most once a minute. Each poll reads the registers it needs as one block per register region rather than one request per value, because every request is a full round trip through the data logger: a poll is two requests, with the slower values taken from the same blocks, and a third once a minute for daily PV energy with `--pv`. A logger that refuses a block is read span by span instead, with a separate request for the slower values when they are due, so the values are the same either way. After a connection failure, reconnect attempts back off from 1 s to 60 s and the health line shows the wait.

## Register assumptions

The monitor uses the Solis hybrid ESINV-33000 **input-register** map. The `mbpoll` references used by the original shell prototype were 1-based; raw Modbus PDU addresses are zero-based. The Python client preserves that conversion internally.

| Raw PDU address(es) | 1-based reference(s) | Value used |
| --- | --- | --- |
| `33000–33003` | `33001–33004` | Model, DSP, HMI and protocol codes |
| `33035` | `33036` | Today's PV generation, scaled by 10; only with `--pv` |
| `33057–33058` | `33058–33059` | Total PV power, scaled by 1000; only with `--pv` |
| `33073` | `33074` | Grid voltage, scaled by 10 |
| `33251` | `33252` | Meter/PCC voltage, scaled by 10; with `--meter-voltage` or dynamic control |
| `33093` | `33094` | Inverter temperature, signed and scaled by 10 |
| `33095` | `33096` | Inverter state |
| `33116–33120` | `33117–33121` | Inverter fault words |
| `33135` | `33136` | Battery operating direction |
| `33139` | `33140` | Battery state of charge (%) |
| `33145–33146` | `33146–33147` | BMS fault words |
| `33147` | `33148` | House load, scaled by 1000 |
| `33149–33150` | `33150–33151` | Battery power, scaled by 1000 |
| `33263–33264` | `33264–33265` | Grid power, signed and scaled by 1000 |

Each poll reads raw `33073–33150` (`33057–33150` with `--pv`) and `33263–33264` (`33251–33264` with meter voltage) as two blocks. Temperature, state and fault words are inside the first; `33035` is read by itself. A logger that refuses the first block is asked for `33093–33120` (`33035–33120` with `--pv`) separately. The widest block is 94 registers, inside the Modbus limit of 125. Only the addresses in the table are decoded; the registers between them are read and ignored.
| `35000` | `35001` | Inverter register-family definition, where supported |

Control holding registers use raw PDU addresses directly; they do not use the
input-register helper's 1-based call convention.

| Raw holding PDU address | Read/write | Scale | Policy |
| --- | --- | --- | --- |
| `43488` | FC03 / FC06 | 100 W per unit | Typed import actuator; explicit opt-in |
| `43074` | FC03 / FC06 | 100 W per unit | Typed export actuator; matching endpoint validation required |

No other holding-register write is permitted. In particular, Remote Dispatch,
Flexible Export and operating-mode registers are outside the whitelist.

Inverter firmware can change register availability. Check the map against the exact model before relying on the display operationally.

Register names, scales and alarms were cross-checked against the [Solis Modbus sensor documentation](https://solis-modbus.readthedocs.io/en/latest/sensors.html), the published [Solis hybrid protocol](https://www.scss.tcd.ie/Brian.Coghlan/Elios4you/RS485_MODBUS-Hybrid-BACoghlan-201811228-1854.pdf) and the MIT-licensed [community register map](https://github.com/szlaskidaniel/solar-inverter-modbus-registers).

## Development and tests

`make` creates a virtual environment and runs every check CI runs — lint,
formatting, types, version consistency and the test suite. `make help` lists the
individual targets.

```sh
make
make swift   # macOS: swift test for SolisHubKit and the menu-bar package
make app     # macOS: build the .app bundle
```

`test_solis_poll.py` covers status and fault decoding, BMS bit reporting,
recording and restoration, and chart generation against a fake client.
`test_end_to_end.py` runs the real CLI as a subprocess against
`fake_inverter.py`, covering the poll loop, reconnection, the corrupt-sample
path and recording. `test_docs.py` checks that relative links and anchors in
the documentation resolve.

### Running without an inverter

`fake_inverter.py` answers Modbus input reads and emulates FC03/FC06 for only the
two control whitelist addresses, so control and restoration tests run with no
hardware:

```sh
make demo                                                # dashboard against a fake inverter
python3 fake_inverter.py --port 5020 --drop-after 10      # forces a reconnect
python3 fake_inverter.py --port 5020 --max-read 20        # refuses block reads
python3 fake_inverter.py --port 5020 --max-read 20 --over-max-read stall  # never answers them
python3 fake_inverter.py --port 5020 --corrupt-after 8    # a bad register mid-run
python3 fake_inverter.py --port 5020 --string-inverter    # the wrong register family
python3 fake_inverter.py --port 5020 --grid-charging      # a state voltage control acts on
```

Point the menu-bar app at `127.0.0.1` port `5020` to exercise it the same way.

## Documentation

- [docs/architecture.md](docs/architecture.md) — module layout, register
  addressing, the subprocess boundary
- [docs/stream-contract.md](docs/stream-contract.md) — the `--stream-json`
  payload and how to change it
- [docs/hub-ios-integration.md](docs/hub-ios-integration.md): SolisHubKit and the
  iOS app contract
- [docs/hypervolt-integration.md](docs/hypervolt-integration.md) — the
  Hypervolt EV charger cloud protocol and priority arbitration design
- [docs/octopus-integration.md](docs/octopus-integration.md): reading
  Intelligent Octopus charge plans and holding the charger's voltage limits
- [docs/releasing.md](docs/releasing.md) — the release runbook
- [CLAUDE.md](CLAUDE.md) — conventions and traps, for contributors and coding
  agents
- [CHANGELOG.md](CHANGELOG.md) — user-visible changes

## Contributing, support and security

Contributions are welcome through pull requests. See
[CONTRIBUTING.md](CONTRIBUTING.md) for the development workflow and required
checks, [SUPPORT.md](SUPPORT.md) for help, and [SECURITY.md](SECURITY.md) for
private vulnerability reporting. Project decisions and maintainer
responsibilities are documented in [GOVERNANCE.md](GOVERNANCE.md) and
[MAINTAINERS.md](MAINTAINERS.md).

## Troubleshooting

- **`pymodbus is not installed`** — activate the intended virtual environment and run `python3 -m pip install -r requirements.txt`.
- **Unsupported register map** — this tool supports Solis hybrid ESINV-33000 registers. Confirm the inverter model and firmware map.
- **No route from VS Code, but an external terminal works** — enable **Visual Studio Code** under **System Settings → Privacy & Security → Local Network**, then fully quit and reopen VS Code.
- **A poll fails** — check the logger address, port, slave ID and Modbus configuration. The dashboard will reconnect while retaining its last good reading.
- **`outside the expected ... range` on startup** — the register map does not match this inverter. Confirm the model, then try `--skip-profile-check` if you believe it is a supported hybrid.
- **A rising `rejected` count** — the inverter is returning occasional impossible values. Readings are still correct; the bad samples are discarded.
- **Recording fails** — create the parent directory and verify it is writable.
- **No colour or redraw** — use an interactive ANSI-capable terminal. Use `--once` for scripts and diagnostics.
