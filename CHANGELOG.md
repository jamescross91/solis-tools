# Changelog

Notable user-visible changes. This project follows [semantic
versioning](https://semver.org/spec/v2.0.0.html).

## 0.11.0

Who gets the grid power after the house can be set in detail and changed while
the monitor runs, a limit the voltage control changed always goes back to the
household's own, and the hub's token is sent over http only to a hub that has
proved itself.

Update the Wattlark hub before the menu bar. A hub without `/v1/identity` is
no longer sent the token over http, and one found by Bonjour needs the newer
proof described under Security. An https address works with any hub. Stop the
running menu-bar app before upgrading.

Dynamic voltage control stays off unless you turned it on, and export control
still needs its validation record. With control on, two things differ at once:
`--ev-priority battery` and `ev` share power as described under Changed, and a
limit set in the Solis app after the upgrade is the most the control will set
until it is changed again.

A limit set before the upgrade, or in force when control is first turned on, is
only handed back when the control has finished with it. As in 0.10.0, the
control still goes above it, up to the configured maximum. To make it the most
the control will set, change it in the Solis app to a slightly different value
while the monitor runs and leave it there, or lower `--maximum-import-kw` or
`--maximum-export-kw`. Check both limits in the Solis app after upgrading,
because an earlier version may have left one reduced.

Before going back to 0.10.0, stop the monitor normally and check both limits.
After a crash, 0.10.0 can take a reduced limit for the household's own.

### Security

- The hub's token is sent over plain http only after the hub at that address
  has proved it is the person's hub. The menu bar used to send it, unasked, to
  whatever answered at a typed home address, so another network with a device
  at the same address was given it. The check covers the stream, the history,
  the hub's settings, both sign-ins and Test connection, and applies to names
  such as `wattlark.local` too.
- The proof now names the hub's own address and port. The 0.9.0 notes said a
  device that merely advertises the hub's ID gets nothing. That was wrong: it
  could pass the question on to the real hub, return the hub's answer and be
  sent the token.
- A hub with the older proof still works at a typed address, where a hostile
  network that owns the address can still pass the question on. Updating the
  hub closes that.
- Over http the token still crosses the home network unencrypted, and so do
  the Hypervolt password and Octopus key while signing in. SECURITY.md says
  what the check does not cover.
- Requests to the hub over http no longer use the system's proxy, which a
  network can set. Redirects from the hub are refused, as before.

### Added

- `hypervolt_actuator.last_frame_age_s` in the stream says how long ago the
  link to the charger last delivered anything, keepalive replies included.
  Readings may stop while the car is idle, which made `telemetry_age_s` look
  the same for an idle charger and a lost one.
- `HubProvingTransport` in SolisHubKit puts the same check in front of an app's
  own transport, so its tests can play an impostor and see what it is sent.
- Who gets the grid power after the house can be set in more detail, each for
  one `--ev-priority`: `--battery-first-kw` (the battery comes first for up to
  this much), `--battery-first-until-percent` (the car comes first once the
  battery reaches this level), `--ev-first-kw` (the car comes first for up to
  this much) and `--ev-share-percent` (the car's part under `balanced`). All
  are off by default, and what one charger cannot use goes to the other.
- `charge-order` on stdin changes any of these and the order itself on the
  running poller, in one line that is applied whole or not at all.
  `ev-priority battery|ev|balanced` changes the order alone.
  `voltage_control.live_settings` lists what can be changed. A Wattlark
  hub used to restart the poller for this, and the data logger then refused
  new connections for minutes, so a change took about five minutes to land.
- `voltage_control.charge_order` in the stream has the settings and who comes
  first now. `voltage_control.configuration` is sent again after a live change.
- The menu bar has "Grid power goes to" in place of "Protect", for a hub and
  for Direct mode: House, battery, car; House, car, battery; or House, then
  shared. Each limit has a switch, which brings back its last figure. With the
  car's share off, sharing works as it did before. The dashboard says who comes
  first now, such as "car first, battery reached 80%".
- The menu bar applies a change that the hub's poller can take while it runs at
  once, and says "Saved. In use now." It warns of a restart only when there will
  be one.
- SolisHubKit has the same for an app. `HubControlSettings` gains
  `batteryFirstKw`, `batteryFirstUntilPercent`, `evFirstKw` and
  `evSharePercent`, all optional and left out for a hub that does not know them.
  `HubSettingsState.liveSettings` and `VoltageControlDetails.chargeOrder` are
  new, and `ChargeOrderSettings` and `ChargeOrderWording` hold the order as a
  form edits it and the words for it.

### Changed

- `--ev-priority battery` and `ev` now deliver the order they name. The splitting
  of voltage cuts has not changed, except that a second cut no longer replaces a
  lower one that the charger has not confirmed yet; nor has `balanced` without a
  share. Six corrections:
  - `battery` takes power back from a car that has left the battery with none,
    in one command. After a switch from `ev`, or with a car plugged in part way
    through a charge, the battery could stay at 0 kW for good.
  - `battery` no longer lets the battery discharge into the car to stay under
    the import limit. On a small limit a car in second place drops to what the
    grid can give, as low as 6 A.
  - `ev` takes power from a charging battery while the voltage is inside its
    band. It used to wait for a voltage above the band that the controller
    holds it in, so on a supply that limits the import it never happened.
  - Spare power reaches the car under both orders. An import limit due to move
    by less than the register's 100 W step used to keep the car where it was.
  - `ev` raises the car only on grid power, never by discharging the battery.
    After a voltage dip the car is back at full current more slowly. A car that
    starts at a high current still keeps it, as before, and on a small import
    limit the battery feeds it for the whole session unless `--ev-first-kw` is
    set.
  - Commands to the charger are whole amps, sized to the need, where they were
    fixed steps of less than one. A charger that rounds down could be sent the
    same command for ever. A command the charger has not confirmed is not sent
    again for 20 s, nor replaced by a higher one; only a cut for the voltage may
    follow it sooner.
- On a weak supply `ev` spends longer at a low voltage than before when the
  charger's cloud link is down, because the car really is at its maximum then
  and nothing else can slow it. See "What a lost cloud link means" in
  `docs/hypervolt-integration.md`.

- Temperature, inverter state and faults come out of the block every poll
  already reads, where they used to cost a request of their own every
  `--slow-interval`. Daily PV energy, the one value outside that block, is read
  at most once a minute. On a slow data logger a request takes seconds, so the
  polls that carried one reached the voltage controller late. No read is wider
  than before, and a logger that refuses the block is polled as it was.

- An Octopus rate limit is waited out for longer each time, up to 15 minutes, and
  the plan already read is used meanwhile.

- The terminal dashboard redraws its history graphs every ten seconds once it has
  many samples, instead of reading all of them again for every frame. With six
  hours kept that was nearly all of its work.
- The voltage history is kept in SQLite's write-ahead mode. Each limit change cost
  four waits for the disk on the control loop for the history alone, and now
  almost none; the recovery journal still waits for every write. An existing file is
  switched when it is opened. While the monitor runs there are two more files
  beside it, ending in `-wal` and `-shm`; a program that reads the history needs
  write access to the folder.
- A hub in a container or behind port forwarding, or a reverse proxy, cannot be
  used by an http address, because it cannot prove that address. Use its https
  address. http to a public address stops working once the hub is updated.
- A wrong token for a home address is reported as "The hub at ... does not hold
  this access token", because the token is no longer sent to find out.
- SolisHubKit makes the check inside `URLSessionHTTPTransport` and
  `URLSessionHubTransport`, so an app that uses them needs no change.
  `HubIdentity.verify` and the `verifyIdentity` parameter of `HubClient.init`
  are gone. `HubIdentityError.notProven` now carries the host, and the enum has
  three more cases. `HubHTTPTransport` gains `fetch(_:for:)`, with a default.

### Fixed

- A number typed in the menu bar's settings is used as it is typed. Clicking
  Apply or Save and connect straight after typing could send the figure from
  before. Text that is not a number blocks both and names the field, and a figure
  in a field that is hidden or greyed no longer does.
- The menu bar reads the hub's settings again before it applies a change. A form
  left open used to put back whatever another app had changed since, such as a
  lower import limit. It now keeps the edit, shows the hub's own values for the
  rest, and asks for another click.
- A kW setting that is infinite, or too large to convert to watts, is
  refused with the name of its flag. It used to end the program with a traceback,
  and a Wattlark hub that was sent one closed the connection without an answer.
- "Too many requests" from Octopus is no longer answered with a new token and the
  same query again, which more than doubled the requests. Only a refused token is
  replaced, at most once per refresh, and a refused token request says that the API
  key was refused only when it was. The plan as Octopus sent it (`dispatches`) is
  kept after such a failure, as the windows already were.
- One Octopus device without a plan, such as an old car still listed on the
  account, no longer loses the plan of every other one or stops `octopus-login`
  from saving the key. Retired devices and unfinished enrolments are left out.
- Under a Wattlark hub, `octopus_schedule.fetched_at` is when the hub last read
  Octopus, not when the monitor last read the hub's file, and the hub's error is
  passed on at once instead of after 15 minutes. An unchanged plan is no longer
  sent again every 15 seconds.
- `hypervolt-login` and `octopus-login` always say why they failed. With no
  internet, an unusable reply, a folder that cannot be written, nothing typed or
  something typed that is not text they could end in a traceback, and the sign-in
  forms then said only that the sign-in had failed, as if the password were wrong.
- A Hypervolt login that is refused without the connection being closed is
  reported and tried again with a growing delay. The charger showed as connected,
  with no readings and no error. The delay now also grows when the cloud answers
  the login and then closes the connection, which was tried again on every cycle.
- A flood of pings or pongs from Hypervolt's cloud can no longer hold up the control
  loop for as long as it lasts.
- The daily voltage summary starts at midnight on the two days the clocks change.
  It started an hour out, so it could miss the day's first hour or count the last
  one of the day before.
- A Hypervolt login service that is failing is no longer reported as having
  refused the login.
- A limit the controller has changed always goes back to the household's own,
  or the monitor says that it has not. It could be left reduced for good after
  a sample that arrived a little late, an emergency on the other limit, one
  failed read after an unclean stop, a restart while charging, or a configured
  maximum lowered below it, and in the last case the monitor would not start
  again. The rules are in `docs/architecture.md`, "Who owns a limit".
- Voltage control works on a data logger that takes up to almost 3 s to answer, or
  4 s with `--timeout 5`.
  From about 1.4 s a reply every increase, and from 2.1 s every reduction, was
  refused as too old and handled as a lost connection, so the only Modbus
  session was dropped again and again and a low voltage was never answered.
  The meter is now read again just before an increase, an accepted reduction is
  always sent, and a refused write is held rather than dropping the session.
- A limit set in the Solis app since the upgrade is never overwritten or
  exceeded. An emergency cut was counted from the last known limit without
  looking, so it could raise a lower one; a limit lowered during charging was
  trimmed on down to 1 kW; and the controller climbed above the chosen value.
  It is now the most the controller will set until it is changed again,
  restarts included. Set it to the configured maximum to give the controller
  its whole range back. The stream says so when it is what stops the import
  ceiling rising.
- A limit set outside the configured range suspends control of that direction,
  with the reason, until it is back in range. It used to stop the monitor. So
  did a change made during an unconfirmed write, which also kept it from
  starting again.
- A limit change that a data logger shows only a few seconds later, or two in a
  row with no answer, is recognised as the monitor's own. It could be taken for a
  limit set in the Solis app and then left in place for good.
- A write the inverter refuses is held and tried again instead of dropping the
  connection each time.
- Stopping before a limit left reduced by an earlier unclean stop has been read,
  or before start-up has finished with it, says that it is still reduced, and the
  next start returns it.
- Voltage control works on a slow data logger that refuses block reads. Every
  voltage was too old to act on from 2 s a reply.
- An emergency cut at low voltage brings the battery's charging back in steps.
  The cut stopped the charging, that read as the end of it, and the full limit
  came straight back: the supply dropped under its minimum about every 20
  seconds. A restore also waits for the voltage to be clear.
- An emergency cut counts from the power being imported, not from the limit, so
  the first one already helps when the limit is well above the import.
- An emergency cuts the car even when the import ceiling is already at its 1 kW
  floor. The car's cut was a share of the ceiling's, which was then nothing, so
  a car drawing 7 kW kept it. It is now cut by the emergency step itself, and
  not again until the charger has had time to follow.
- A damaged, locked or full voltage history file no longer stops the monitor.
  It only feeds charts, but any error in it ended the readings and the voltage
  protection, and a damaged file did so again at every start. It is now a
  warning; a damaged file is renamed and a new one started.
- A credentials file for Hypervolt or Octopus that is not text turns that feature off
  for the run, like any other damaged one, instead of stopping the monitor.
- Hypervolt's cloud can no longer hold up or stop the monitor. Signing in ran on
  the control loop, so a cloud that did not answer stopped readings and limit
  changes for ten seconds or more at every attempt. It now runs in the
  background. A reply cut short or without the expected fields, a connection
  reset at the wrong moment, or a token that could not be saved ended the
  monitor, the last reported as the inverter being unreachable.
- A new Hypervolt token is saved as soon as it arrives. It was saved only once the
  whole connection had succeeded, so a restart in between went back to a token
  that may already have been spent.
- A Hypervolt connection closed straight after the login is retried with a growing
  delay, not on every poll.
- A meter voltage out of range, as in a power cut, no longer hides the rest of
  the readings or stops the monitor from starting. Control is suspended, with
  the reason, until the voltage reads normally.
- A data logger that accepts a connection and then closes it is dialled with the
  same growing delay as one that refuses. It was dialled on every poll.
- Export control starts when import control is off, whatever the unused import
  limit register holds, and an unanswered read of a register that is only for
  diagnostics no longer stops the monitor from starting.
- A value the inverter will not take in full is no longer a lost connection.
- With no room on the disk for the recovery journal the limits are held where
  they are and the stream says why, instead of the connection being dropped on
  every poll. A small `.spare` file beside the journal keeps cuts possible, and
  the household's limit is handed back even without a record.
- The import ceiling rises again while import is pinned at it. Import the
  controller had released by raising the ceiling was discounted from demand,
  and over a charge that discount grew to the whole headroom, so the ceiling
  was trimmed instead: on one site it sat at 10 kW with the voltage 11 V clear
  of the target, while the inverter throttled the battery to nothing or
  discharged it. With import within 300 W of the ceiling the discount is now
  cleared and the voltage alone decides whether the ceiling rises.
- The charger no longer goes quiet for good after a network blip. The
  Hypervolt connection could stay "open" with nothing arriving, so the
  charger showed no readings and current commands went nowhere until the
  poller restarted; on one Pi that lasted 36 hours. The poller now pings
  Hypervolt every 30 seconds and reconnects after 90 seconds of silence.
- Live charging state and current draw come from the sync socket, where
  Hypervolt now sends them. The poller no longer asks every 5 minutes for the
  session socket Hypervolt retired, and `hypervolt_actuator.session_error` is
  always null.
- `--ev-priority battery` now favours the battery while it charges from the
  grid. Each increase in import allowance used to go to the car before the
  inverter's ceiling moved; when that ceiling write was suppressed, the car
  still rose a step on every cycle. On one site the car climbed from 16 A to
  32 A while the battery fell from 9.4 kW to 3.3 kW. Increases now go to the
  ceiling alone. While grid import sits at the ceiling the car is trimmed a
  step at a time, and it is raised only when the battery leaves headroom.
- `--ev-priority ev` raises a trimmed car back to its maximum while the
  battery charges; nothing did, so a car trimmed under battery priority stayed
  trimmed after a switch to `ev`.
- The import ceiling is no longer held at the old baseline for a whole run
  after an unclean shutdown; the hold now ends after two minutes. On one site
  every restart was unclean, so the ceiling never rose above 16.5 kW although
  23 kW was allowed.
- Shutdown takes one more meter reading when the last is older than the 4 s
  freshness window. A slow data logger takes 3 to 11 s per poll, so most
  shutdowns found their reading stale, left the reduced ceiling in place and
  were recorded as unclean.
- The menu bar finds its hub on the LAN again after the hub's machine has
  restarted. The hub advertises itself before it is listening, and one refused
  connection stopped the search for its address until the network changed, so
  the Mac stayed on the remote address or on none. The search is now retried
  every few seconds.
- Before starting its own poller, the menu bar looks for a hub on the network
  for up to 2.5 seconds, not 0.7. The shorter look asked only once, and a lost
  question or answer let a second controller start.
- The menu bar no longer drops a good connection to a typed hub address when
  it also finds that hub by Bonjour.
- A line on the poller's output that the menu bar cannot read no longer stops
  every sample after it, and samples that arrive together are all used, in
  order. Before, the activity log, the Octopus plan or the control settings
  could be missed until they next changed.
- The menu bar waits up to 25 seconds, not 15, for its poller to put the
  inverter's limits back, and says so when one that needed longer has
  finished. It used to report the restoration as pending for good.
- A poller newer than the menu bar is reported as one to upgrade for, and the
  message stays. It showed "Connection degraded" or "Stopped".
- When its own poller stops, the menu bar says why above the last reading. It
  said only "Connection failed".
- The menu bar shows no figures once stopped, where the last ones used to
  stay as if they were current.
- Disconnect lasts until you connect again or restart the app; opening the
  dashboard used to connect by itself. Opening it no longer restarts a poller
  that is waiting to try again after a crash.
- Direct-mode settings changed in the menu bar are stored only by **Save and
  connect**. They used to be stored as they were typed, so an abandoned edit,
  even turning on dynamic control, took effect at the next launch.
- Export regulation can always be turned off in the menu bar. After a change
  of logger address it was locked on, and the poller would not start.
- After switching to another hub, the menu bar no longer tries the previous
  hub's public address, which would have been sent the new hub's token.
- The hub settings form waits for a hub found by Bonjour to give its address
  and then reads its settings, instead of stopping at "No hub address to
  test".
- A change the hub applied without restarting its poller, such as the EV
  priority, is no longer reported as "already running these settings", and the
  question before it no longer promises a restart.
- The menu bar's voltage control charts show every emergency they hold and the
  lowest and highest voltages. The longer views keep one sample in 30 seconds,
  and drew only some of those, so a short emergency was usually left out. In
  Hub mode one from before the app connected can still be missing, because the
  hub keeps its own day of history the same way.
- After a dropped connection the menu bar asks the hub only for the history it
  missed, not for the whole day again (about 3 MB before compression).

## 0.10.0

Under a Wattlark hub, the hub becomes the only thing that reads Octopus, and
Hub mode says when the hub's Octopus or Hypervolt is off or failing. Upgrade
the menu bar for the warnings; a hub takes the poller change with its
solis-tools pin. Without a hub nothing changes, and nothing on the inverter
changes.

### Added

- `solis-poll --octopus-plan-file PATH` reads Intelligent Octopus's charge
  plan from a file a Wattlark hub writes, instead of asking Octopus. Under a
  hub, the hub is then the only thing that talks to Octopus: with the hub,
  the poller and an app each reading one account, Octopus refused requests as
  "Too many requests". A missing, damaged or stale file (over 15 minutes)
  counts as a failed refresh, so the last plan is kept and the band never
  relaxes early. See docs/octopus-integration.md.
- The menu bar's Hub mode warns when the hub's Octopus or Hypervolt is
  switched off in its settings, or has sent nothing new for over an hour
  (Octopus) or 30 minutes (Hypervolt), with the hub's own explanation when it
  gives one. Both were once switched off in a hub's saved settings for a week
  with nothing on screen to say so. It needs a Wattlark hub that reports its
  sources; with an older hub nothing changes.
- SolisHubKit decodes the hub's source health (`HubSources`, on `HubHello`,
  `HubSnapshot` and `HubStatus`, and the new `sources` message as
  `HubServerMessage.sources` and `HubEvent.sources`), keeps the latest in
  `HubFeedState.sources`, and reads `GET /v1/octopus/dispatches` with
  `HubHistoryClient.octopusDispatches()`. `HubEvent` gains a case, so an
  exhaustive `switch` over it needs one too.

## 0.9.1

Follows the car when Octopus gives it a new device ID. Upgrade wherever
`solis-poll` runs with `--octopus-enable` (on a Wattlark hub, the hub's
solis-tools pin). The credentials file gains `device_ids`; `device_id` is kept,
so older readers still work. Nothing on the inverter changes.

### Fixed

- `solis-poll` follows the car when Octopus enrols it again under a new device
  ID, as deleting and re-adding it in the Octopus app does. It saved one device
  ID at sign-in, and Octopus answers an old ID with an empty plan rather than an
  error, so the Octopus schedule (the stream's `octopus_schedule`, the menu
  bar's card and the voltage band) quietly showed no charge. It now lists the
  account's devices on every refresh, reads every device's plan, and saves the
  list back to the credentials file (`device_ids`, with `device_id` still the
  first). `octopus-login` saves every device on an account with several
  instead of asking for `--device`.

## 0.9.0

Keeps `solis-poll` running when Hypervolt or Octopus fails, streams Octopus's
dispatches as sent, and lets the menu bar use one hub address at home and
away. `solis-hub` is no longer part of solis-tools.

Upgrade the Wattlark hub before the Mac: the menu bar now asks a hub it finds
on the LAN to prove itself at `GET /v1/identity` before sending it the token,
and stays disconnected from a hub without that endpoint. Stop the running
menu-bar app before upgrading. Nothing on the inverter changes.

### Fixed

- A failing optional source no longer stops `solis-poll`. Hypervolt began
  refusing the session socket (HTTP 404) while still accepting the sync
  socket; the poller exited, restarted, and exited again, so inverter
  readings and voltage control were down for as long as Hypervolt refused.
  Now the charger connects without live session telemetry
  (`hypervolt_actuator.session_error` says why) and retries it every 5
  minutes. A Hypervolt or Octopus failure at startup, including a refused key
  or a missing credentials file, is reported and retried instead of fatal.
- A network error reaching Hypervolt is reported as Hypervolt's, not as
  "cannot connect to" the inverter.

### Added

- The stream's `octopus_schedule` carries `dispatches`: Intelligent Octopus's
  plan exactly as Octopus last sent it. `planned_windows` keeps a charge that
  has started to its original end, which is right for the voltage band but
  wrong for knowing when Octopus is dispatching: when Octopus split a running
  charge into 13:30–17:00 and 18:00–19:30, `planned_windows` still said
  12:09–19:30. The voltage band is unchanged.

- One hub address is enough. A Wattlark hub tells connected apps its public
  address (`public_url` in `hello` and `/v1/status`) and its ID, and the menu
  bar keeps both: at home it uses the hub's Bonjour advertisement over the LAN,
  away it uses the public address, and it moves between them by itself. Its Hub
  settings now take a single Address (the https address, or a LAN one), with a
  LAN address and the Cloudflare pair under Advanced, and show where it will
  connect at home and away. Existing two-address settings keep working and
  become one on the next save.
- A hub found by Bonjour must prove it holds the token (`GET /v1/identity`, an
  HMAC over a fresh nonce) before SolisHubKit sends it the token, for the
  stream, settings and Test connection. A device that merely advertises the
  hub's ID gets nothing. Needs a Wattlark hub with `/v1/identity`.

### Removed

- `solis-hub`, the Raspberry Pi deployment files and the hub's documentation
  have moved out of solis-tools into the separate Wattlark hub. Installing or
  upgrading solis-tools no longer installs `solis-hub`; an existing Pi
  installation keeps running, and is upgraded from the Wattlark hub from now
  on. The menu bar's Hub mode and `SolisHubKit` are unchanged and stay here.

## 0.8.1

Fixes the menu bar's energy use. Upgrading only the Mac is enough; the hub is
unchanged. Stop the running menu-bar app before upgrading. Nothing on the
inverter changes.

### Fixed

- The menu bar no longer keeps working after its popover is closed. Closing the
  popover hides its window without SwiftUI reporting it, so the app went on
  treating the dashboard as open: it re-rendered the dashboard and both charts
  in the hidden window on every sample, redrew the menu bar item each time, and
  kept the poller (or, in Hub mode, the hub's poller) at its fast cadence
  instead of the idle interval. Visibility now follows the popover's window,
  and the app no longer redraws the menu bar item on every change to the
  dashboard's state. On a Hub-mode Mac this took the closed menu bar from about
  10–16% CPU and 350 MB to under 2% and about 60 MB.
- The Swift tests no longer leave a preferences file in `~/Library/Preferences`
  for every test that stores settings.

## 0.8.0

The menu bar can now configure a hub and sign it in to Hypervolt and Octopus.
Upgrade the hub as well as the Mac: until the hub runs 0.8.0, the app's Hub
settings say to upgrade it. On a Raspberry Pi, `git pull` in the checkout and
run `sudo deploy/pi/install.sh` again; the hub restarts, and its poller restores
the inverter's limits before the new one starts. Stop the running menu-bar app
before upgrading the Mac. The hub token now also authorises changing control
settings, so treat it as a password. Nothing changes on the inverter until you
apply settings from the app, and the hub keeps using `hub.json` until then.

### Added

- The menu bar can configure a hub. In Hub mode its settings show the controller
  settings the hub is running, as an editable form with the same fields as
  Direct mode, and sign the hub in to Hypervolt and Octopus. The hub gains
  `GET`/`PUT /v1/settings` and `POST /v1/credentials/hypervolt` and `/octopus`,
  behind the existing token, and `SolisHubKit` gains `HubAdminClient` for the
  iOS app. The hub checks every change with `solis-poll`'s own validation,
  refuses export regulation without the installation-validation record, saves
  settings to `control-settings.json` in its state directory (where they take
  over from the control flags in `hub.json`), and applies them by restarting the
  poller, which restores the inverter's limits before the new one starts.
  Passwords and API keys reach `hypervolt-login` and `octopus-login` on the hub
  on stdin and are never returned or logged.

### Changed

- The hub token now also authorises changing control settings, so treat it as
  an administrator credential. Over the LAN address the token and any sign-in
  travel as plain HTTP; use the Cloudflare Tunnel's HTTPS address on a network
  you do not trust.

### Fixed

- `deploy/pi/install.sh` no longer fails half way on a Raspberry Pi whose Python is
  older than 3.10 (Raspberry Pi OS Bullseye ships 3.9, where pymodbus 3.10 cannot
  install). It now checks the interpreter first and stops with instructions before
  changing anything, picks a newer Python if one is installed, accepts
  `--python PATH`, replaces a virtualenv left by an earlier failed run, and shows
  pip's own output so a network problem is visible. `docs/hub.md` has the steps for
  building Python 3.11 on an older image.

## 0.7.1

Fixes the menu-bar app never connecting in Hub mode, and the Raspberry Pi login examples. Stop the running menu-bar
app before upgrading; the hub and poller are unchanged, so nothing on the
Raspberry Pi needs to be touched, and control keeps running there throughout.

### Fixed

- The hub client could hang with no error and no retry. Choosing a hub found by
  Bonjour makes the address list change a few milliseconds into the first
  connection attempt; the attempt was abandoned, and its pending read never
  returned, so the app sat on "No hub address to try; the network may be
  offline" and the hub saw one connection open and close. Closing a hub socket
  now always fails anything waiting on it.
- `docs/hub.md` showed `hypervolt-login` and `octopus-login` on the Raspberry Pi
  with no arguments, but both require `--credentials PATH`. The examples now pass
  `/var/lib/solis-tools/hypervolt.json` and `octopus.json`, and say that secrets
  are typed at the prompt, never on the command line.
- `octopus-login` and `hypervolt-login` now refuse a `--credentials` value that
  looks like an Octopus API key (`sk_`) or a Hypervolt token (`eyJ`), without
  repeating it. Passing a key there writes it into shell history. If you did,
  regenerate the key on the Octopus dashboard.

## 0.7.0

Adds the optional `solis-hub` and a Hub connection mode for the menu-bar app; Direct mode is unchanged by default. After upgrading, macOS may ask once for local network access (Bonjour discovery). Stop the running menu-bar app and poller before upgrading, and keep dynamic control off while testing an installation. Only one controller should run: before enabling the hub on a Raspberry Pi, turn control off on the Mac (see `docs/hub.md`).

### Added

- An optional always-on hub, `solis-hub`, for a Raspberry Pi. It supervises one
  `solis-poll` and shares its live stream with any number of viewers over an
  authenticated WebSocket and a small read-only HTTP API on one port, so voltage
  control keeps running with the Mac asleep or away, and the Mac and an iPhone
  see the same real-time data. It also serves in-memory sample history and the
  poller's control history, and can send ntfy notifications for emergencies, a
  down poller, an unreachable inverter and a pending restoration. It uses only
  the standard library, never speaks Modbus, and has no write path or control
  settings. Reach it away from home through a Cloudflare Tunnel with Access in
  front. `deploy/pi/install.sh` installs it with a systemd unit and an Avahi
  advertisement, `make hub-demo` runs it against a fake inverter, and
  `docs/hub.md` has the runbook for moving control from the Mac to the Pi.
- The menu-bar app has a Connection setting: Direct (the default, unchanged) or
  Hub. Hub mode never starts a local poller, shows the last data with its age
  when the hub is unreachable, and never falls back to Direct on its own.
  Direct mode that finds a hub on the network asks before starting its own
  poller. Hub settings take a LAN URL or a Bonjour-discovered hub, a remote URL,
  the token and optional Cloudflare Access credentials, kept in the Keychain.
- `SolisHubKit`, a Swift package shared by the menu bar and the iOS app, with
  the stream models, the hub client, endpoint resolution and Keychain storage.
- Hub clients (the menu bar and SolisHubKit) send the Cloudflare Access pair only
  to the remote endpoint, use a Bonjour-found hub only after it is chosen, refuse
  HTTP redirects, reconnect LAN-first when the network path changes, and back off
  with downward jitter that resets only after a stable connection.
- The menu-bar app's Info.plist now declares `_solis-hub._tcp` for Bonjour
  discovery, so macOS may ask once for local network access after upgrading.
  The stream models moved from the app into `SolisHubKit` with unchanged
  behaviour, and the Homebrew formula installs `solis-hub`.
- `fake_inverter.py --grid-charging` starts in a state the voltage controller
  acts on.
- A test that the poller restores the inverter's baseline on SIGTERM, which is
  how systemd stops it.

## 0.6.2

Export regulation now holds the export limit close to what is actually being
exported, so a restart climbs back from a lower limit and recovers more slowly
than before; raise `--export-headroom-kw` (or the menu-bar setting) to trade
some of that margin back. Export control still needs the endpoint's installation
validation and stays off until you enable it. Stop the running menu-bar app and
poller before upgrading, and keep dynamic control off while testing an
installation. Homebrew now builds the menu-bar app on your Mac, so Xcode or the
Command Line Tools must be installed. The GitHub Actions used by CI and releases
were also updated; this does not change the installed tools.

### Fixed

- Stop the export limit running far above real export. The house absorbs part
  of the generation, so the limit was raised whenever voltage had room even
  though export never reached it; a sudden drop in house load then sent export
  straight to that limit, over the voltage limit, and the inverter tripped. The
  limit is now held at most `--export-headroom-kw` (default 1 kW, also a menu-bar
  setting) above measured export and capped at `--maximum-export-kw`, the
  inverter's rating. It is brought down at once when export regulation starts
  and after 30 seconds of sustained excess thereafter, and is never raised while
  the export is not pressing on it. Reductions and emergencies are now cut from
  real export, so an emergency takes export down immediately instead of stepping
  an unused limit down over several cycles, and after a voltage-driven cut the
  limit stays under control for up to 10 minutes rather than snapping back to the
  captured baseline. Export regulation remains blocked until the installation is
  validated.

### Changed

- Homebrew builds the macOS menu-bar app from source again instead of
  downloading a prebuilt universal binary, which removes the two-push release
  flow. The formula needs Xcode or the Command Line Tools on macOS.

## 0.6.1

This release adds the optional Hypervolt EV charger and Intelligent Octopus
integrations. Both are off by default and need their own sign-in; dynamic
control itself still needs the existing explicit opt-in, and export control
still needs the endpoint's installation validation. Stop the running
menu-bar app and poller before upgrading, and keep dynamic control off while
testing an installation.

### Fixed

- Ramp export back up after a high-voltage emergency instead of restoring the
  full baseline in one write. Cutting the limit to zero stopped the export, the
  controller read that as export having ended, and the actuator restored the
  captured baseline (or the last manual limit), which put the voltage straight
  back over the maximum every few seconds. Export now stays under control while
  its limit is below the baseline and climbs in normal increase steps as the
  voltage allows; the baseline is still restored when the monitor stops.
- Lower the Solis import ceiling whenever EV priority cuts the car. The ceiling
  (43488) caps the whole site's import, car included, but the arbitration
  treated it as a battery-only limit: cutting the car left the ceiling alone,
  the battery took the freed import back, and neither demand nor voltage
  moved, so each reduction trimmed the car again. The ceiling now always moves
  by the controller's full change and the car's current only decides whose
  share moves. Seen live: an 18.1 kW ceiling held through two low-voltage
  emergencies while the car was cut to 4.8 kW.
- Battery priority no longer trims the car's charging current while the home
  battery is idle or discharging. Priority now only decides between two loads
  that are both charging from the grid; with the battery not grid charging a
  voltage reduction falls on the Solis import ceiling as it would without
  Hypervolt, and only an emergency may still cut the car. Trimming unused
  Solis import allowance down to measured demand never touches the car, and a
  car trimmed earlier is stepped back to its maximum once the battery stops
  grid charging and the voltage is clear.
- The live Hypervolt charging rate is read again. The client only understood
  `result` replies, so the session socket's bare state objects and the sync
  socket's `params` pushes were dropped, leaving the charging flag and
  measured current unknown. The stream's `hypervolt_actuator` gains
  `measured_current_a`, `charging_power_kw`, `session_energy_kwh` and
  `telemetry_age_s`, and the menu-bar app shows an EV charger card with the
  rate the car is drawing, its current limit and the session energy.

### Added

- The menu-bar app shows an Intelligent Octopus card outside the diagnostics:
  when the next charging slot is, the voltage band it narrows from and to,
  when that starts (the lead-in) and when it reverts. `octopus_schedule`
  gains `normal_minimum_voltage_v`, `normal_maximum_voltage_v`,
  `charge_minimum_voltage_v` and `charge_maximum_voltage_v`.

- Hold the supply voltage inside the EV charger's limits during Intelligent
  Octopus planned charges. `--octopus-enable` reads the charge plan Octopus
  publishes for the car and, from five minutes before each planned charge
  (`--octopus-lead-time`) until it ends, narrows the control band to
  `--ev-minimum-voltage`/`--ev-maximum-voltage`, so export regulation brings a
  254 V supply under Hypervolt's 253 V trip point before the car tries to
  start. The normal band returns by itself when the window ends. Octopus is
  only read, never asked to change a charge. The API key is saved once, at
  0600 permissions, by the new `octopus-login` command. A failed refresh keeps
  the known plan, and a charge that has started is kept until its planned end
  even if Octopus drops it. The stream gains `octopus_schedule`,
  `ev_voltage_limits_active` and the effective band, and the menu-bar app shows
  the active or next charge and gained a setting and a sign-in form for it. See
  `docs/octopus-integration.md`.
- Optional Hypervolt EV charger integration for dynamic voltage control.
  `--hypervolt-enable` adds a second, cloud-connected lever alongside the
  existing Solis import limit; `--ev-priority` (`battery`, `ev` or
  `balanced`) decides which side is cut and restored first when grid voltage
  needs protecting. While the car is confirmed charging, `--ev-minimum-voltage`
  and `--ev-maximum-voltage` narrow the operating band to Hypervolt's own
  tighter protection limits, and the car charging is on its own enough to
  activate import regulation. Credentials are a Hypervolt refresh token only,
  saved at 0600 permissions and obtained once with the `hypervolt-login`
  command, either from a terminal or the menu-bar app's own sign-in form; a
  lost cloud connection is read as "not charging" and a failed command leaves
  battery regulation unaffected. See `docs/hypervolt-integration.md`. The
  menu-bar app gained matching settings, a sign-in form and a status line
  showing EV charging state and commanded current.

### Fixed

- Wait out the reconnect backoff instead of polling through it. PyModbus dials
  the host inside every read, so each interval of a backoff made another
  connect attempt and blocked for the connect timeout; the displayed wait was
  only a message.
- Probe the optional meter/PCC voltage register once per run. Firmware without
  it answered the same read with illegal-address on every fast poll.
- Treat a Hypervolt WebSocket connection reset by the peer the same as a
  clean close. A TCP reset (rather than a graceful FIN) surfaced as a bare
  `ConnectionResetError` that escaped the poller's `HypervoltError` handling
  instead of the intended fail-closed "not charging" state.

### Changed

- `--ev-minimum-voltage` defaults to 207 V, Hypervolt's published
  PEN-protection threshold, instead of 216 V. With the default 215 V
  `--minimum-voltage` the effective floor while charging is unchanged.
- Slow the stream while nobody is watching. With `--idle-interval`, the poller
  idles at that interval while the consumer has written `attention off` to its
  stdin and dynamic control has nothing to regulate or restore; `attention on`
  is answered with a poll at once. The menu-bar app sends these as its popover
  closes and opens and gains an "Idle refresh" setting, 5 s by default, so a
  closed menu bar polls the inverter and wakes the app less than half as often.
  Control activity always uses the fast interval.
- Stream schema 2: every sample carries a `cadence` object, the control
  `configuration` is sent in the first sample of a run only, and
  `recent_events` only when the event log changes, which removes about two
  thirds of the bytes the app decoded per sample. Deploy the app and poller
  together; an older app refuses the new schema with an upgrade message.
- Read each poll as one block per register region: two requests for the fast
  poll and one for the slow poll, instead of up to five and three. Every request
  is a full round trip through the data logger, so poll latency and radio time
  fall with the request count. A logger that refuses a block is read span by
  span and decodes the same values.
- Keep the six-hour graph history only when the terminal dashboard is drawn.
  The JSON stream consumer keeps its own history, so the poller behind the
  menu-bar app no longer retains a copy.

## 0.5.4

### Fixed

- Start configured monitoring from the application lifecycle so a Homebrew or
  login launch resumes polling without waiting for the menu extra to be opened.
- Adopt manual import or export limit changes as the new live and recovery
  baseline, re-anchor import headroom and continue dynamic optimisation from the
  selected value instead of restoring or immediately overwriting it.
- Require a 500 W demand reduction to persist for 30 seconds before trimming the
  import ceiling, while still raising it promptly and preserving immediate
  voltage-safety action. Suppressed proposals now appear as holding state and no
  longer flood the activity log as increases and reductions that never occurred.

## 0.5.3

### Fixed

- Cap each import-regulation session at its initial measured grid demand plus a
  configurable 2 kW headroom, preventing unused grid peak-shaving allowance
  ratcheting towards the hard maximum. The ceiling tracks genuine demand down
  and back up, discounting settled demand caused by its own commands, and trims
  excess allowance without weakening voltage-triggered reductions.
- Plot the active export actuator with the correct sign instead of always
  showing the import actuator, and use data-driven scales that no longer flatten
  voltage and temperature against zero.
- Reduce menu-bar energy use by stopping closed-dashboard chart publications,
  refreshing the compact menu-bar display at most every five seconds unless an
  alert or control event changes, decoding telemetry away from the main actor,
  coalescing buffered frames, retaining compact chart-only samples in amortised
  constant-time buffers, publishing one dashboard snapshot per sample, and
  reusing timestamp parsers. Chart data is calculated once per refresh, visible
  marks are limited to display resolution, paths are linear, and hover state
  changes only when the nearest real measurement changes.
- Aggregate voltage-history samples in memory and write each minute to SQLite
  once, instead of updating the same database row on every control sample.
- Prevent automatic publication failing when GitHub briefly hides a newly
  created draft from both release lookup endpoints. The publisher now continues
  from the validated release object returned by the creation request.

### Changed

- Expand voltage-control activity with local times, previous and new limits,
  signed deltas, measurements and reasons.
- Add chart legends, operating-band annotations, latest-value labels and pointer
  hover tooltips with exact timestamps and measurements.

## 0.5.2

### Changed

- Enable export regulation only for an inverter endpoint with a matching live
  validation record. The 7 September hardware test confirmed raw holding PDU
  address 43074 at 100 W per unit, observed a 3 kW limit, and restored the
  original 5 kW baseline before normal monitoring resumed.
- Make the menu-bar export setting available after the connected endpoint's
  validation is reported by the poller; missing, malformed, mismatched or
  unrestored evidence remains fail-closed.
- Remove stale prebuilt metadata when a new release is first prepared, before
  attaching the matching candidate later in that same PR.
- Retrieve newly created draft releases from the release list when GitHub's
  by-tag endpoint temporarily reports them as missing, allowing asset upload and
  publication to complete.

## 0.5.1

### Changed

- Prepare releases in one PR containing version, changelog, source checksum and
  prebuilt macOS package metadata. Successful merged CI automatically publishes
  verified immutable assets without a follow-up formula PR.
- Add universal prebuilt macOS app candidates so future stable releases avoid
  Swift compilation during Homebrew installation; retain source builds for HEAD.
- Document the short `brew install solis-tools` command after tap/trust setup.

## 0.5.0

### Upgrade notes

- Dynamic voltage control remains off until explicitly enabled. Export writes
  remain locked pending installation validation; flash-write endurance has not
  been confirmed by local or CI tests.
- Upgrade the poller and menu-bar app together. Legacy recovery journals without
  inverter identity require verification before control can start. Stale-data
  shutdown defers restoration and retains the journal for later fresh recovery.

### Fixed

- Measure control freshness from meter acquisition and defer stale shutdown
  restoration while preserving recovery state.
- Persist pending writes before transmission, reconcile uncertain replies and
  scope recovery journals and exclusive controller ownership to the endpoint.
- Cap active crash recovery at the captured baseline and quantise actuator
  limits without exceeding configured bounds.
- Keep menu-bar shutdown responsive, drain subprocess output until exit and
  report a pending stop instead of replacing a running controller.
- Emit null empty-history summaries, batch telemetry commits and expire voltage
  sensitivity estimates based on measured rather than commanded power changes.

### Added

- Disabled-by-default Dynamic Grid Voltage Control for grid charging, using the
  meter/PCC voltage at raw input PDU address 33251, an EWMA, debounced operating
  states, asymmetric steps, dwell, stale-data recovery and recent adaptive
  voltage sensitivity.
- A typed import actuator for raw holding PDU address 43488 using FC03/FC06,
  verified 100 W scaling, read-back, write-rate limiting, ownership-safe baseline
  restoration and an unclean-shutdown journal. The export actuator is present
  but its writes remain blocked pending live validation of 43074.
- Menu-bar settings, live control status, diagnostics, recent events and a
  native-resolution 15-minute voltage/power chart.
- Private SQLite minute aggregates and sparse control events with bounded
  retention, plus fake-inverter FC03/FC06 coverage.

### Security

- Replaced the blanket read-only policy with a closed write whitelist. No
  arbitrary register writer is exposed; only typed 43488 import commands are
  enabled, and 43074 remains validation-gated.

## 0.4.0

### Fixed

- A single out-of-range register value no longer ends the process. Range
  failures are fatal only before the first successful poll, where they really do
  mean the register map is wrong; afterwards the sample is discarded, the
  connection is kept, and the count appears in the dashboard and the JSON
  stream. One corrupt Modbus frame previously terminated an unattended run.
- Register 35000 was tested both as a packed hex family byte and as leading
  decimal digits, and either match rejected the inverter. Those are
  incompatible readings of the same 16 bits, and 2368 values were rejected
  outright, including all of 1000–1099 and 10000–10999. Only the packed form
  rejects now, and `--skip-profile-check` overrides it.
- A failed first poll exited immediately, so a transient blip during startup was
  terminal. Startup now allows several attempts and reports that it could not
  obtain a reading rather than blaming the register map.
- Restoring history read the whole recording to recover six hours. A 30-day CSV
  took 16.7 s to parse and discarded 99.17% of it; it now reads backwards from
  the end of the file and takes 0.77 s on 580 MB. JSONL restore is bounded too.
- Restored alarms all came back as warnings, so a recovered fault did not raise
  the fault banner.
- The connection-health line was a fixed 90 characters and wrapped on an
  80-column terminal, breaking the fixed-height redraw. It and the footer now
  pick the widest variant that fits; 60 columns is the narrowest supported width.
- `--once` crashed formatting today's PV energy when only instantaneous PV power
  was available.
- The menu-bar app showed `Model 12,695` where the terminal showed `12695`,
  because locale grouping was applied to an identifier.
- The menu-bar app stayed dead until relaunch if `solis-poll` was missing when
  it started, for example during a Homebrew upgrade. It now retries, backing off
  to a minute rather than respawning every five seconds.
- The menu-bar app ignored `schema_version` and would have rendered a newer
  stream as though the fields still meant the same thing. It now reports that an
  upgrade is needed.
- Menu-bar chart ticks all showed the same hour and minute until the window was
  minutes wide.
- The menu-bar status-refresh interval was stored and passed to `solis-poll`
  with no control to set it.

### Security

- New recording files are created `0600` rather than `0644`. A half-second power
  trace shows when a house is empty and what is running in it.

### Added

- `--skip-profile-check` continues when the register map cannot be confirmed.
- `--host` accepts hostnames and mDNS names, not only IP literals.
- `rejected_samples` in the JSON stream and the dashboard's health line.
- `fake_inverter.py`, a Modbus TCP stand-in, so the monitor, the menu-bar app
  and the tests all run with no hardware. `make demo` starts it.
- `test_end_to_end.py` drives the real CLI against it, covering the poll loop,
  reconnect, recording and history restore for the first time.
- `swift test` works: the hand-compiled stream-contract check is a real test
  target.
- `Makefile` running every check CI runs, `CLAUDE.md` for contributors and
  coding agents, and `docs/architecture.md`, `docs/releasing.md`,
  `docs/stream-contract.md`.
- `scripts/version.py` makes `solis_poll.VERSION` the only place a version is
  written, and CI fails when a copy drifts.
- A release workflow builds and verifies the tarball on a tag.

### Changed

- Python is tested on 3.10 through 3.14, and the declared PyModbus 3.10 floor is
  exercised. Previously only the newest of each was.
- The Homebrew job installs from the published release tarball, so on a pull
  request it built the last release rather than the branch. It now runs after
  merge, weekly and on demand; a new job installs the working tree on every pull
  request instead.
- Swift CodeQL runs on pull requests.
- `ruff` and `mypy` gate every change.

## 0.3.1

See the [release notes](https://github.com/jamescross91/solis-tools/releases).
