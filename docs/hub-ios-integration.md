# Using the hub from the iOS app

The iOS energy monitor adopts `SolisHubKit` in its own repository, after this
one lands. This page is the contract it builds against. The wire format is in
the Wattlark hub repository, which also covers running the hub.

## Principles

- The app keeps working standalone with its existing data sources. Hub mode is
  an optional setting that adds the live inverter feed and voltage control
  activity.
- Same single-controller rule as the Mac: the iOS app never opens a Modbus
  session. It may change the hub's control settings and sign the hub in to
  Hypervolt and Octopus through `HubAdminClient`, which the hub applies by
  restarting its own poller.
- iOS suspends sockets in the background. Disconnect when the app goes to the
  background and reconnect on foreground, sending attention on while the app is
  visible. Alerts while backgrounded come from notifications (the hub's ntfy
  option today, APNs later), not from the socket.
- The hub's token and any Cloudflare Access credentials live in the Keychain.
  Never put them in `UserDefaults`, logs or analytics.

## Adding the package

Add `SolisHubKit` as a Swift Package Manager dependency by Git URL and tag:
`https://github.com/jamescross91/solis-tools`, product `SolisHubKit`. The
repository's root `Package.swift` exists for this (SwiftPM only reads a root
manifest) and builds the same sources as `SolisHubKit/Package.swift`, which the
menu bar uses by path. Pin to a release tag that includes it. The package
targets iOS 17 and macOS 13 and uses Apple system frameworks only (Foundation,
Network, CryptoKit and Security), with no third-party dependencies. CryptoKit is
used for HMAC-SHA256, to authenticate the hub.

For plain `ws://` on the home network the app's Info.plist needs
`NSAppTransportSecurity` with `NSAllowsLocalNetworking` set to true, and
`NSLocalNetworkUsageDescription` plus `NSBonjourServices` containing
`_solis-hub._tcp` so discovery works. Remote connections are always `wss://`
through Cloudflare, so nothing else is relaxed.

## Connection behaviour the app inherits

- A hub found by Bonjour is used only after the person chooses it (`preferredHubID`).
  A manually typed LAN URL or remote URL needs no choice.
- Over http nothing carrying the token is sent until the hub at that numeric
  address has proved it is the person's; see "Proving the hub" below.
- Endpoints are tried LAN first with a 2 s connect timeout, then the remote URL,
  and the client reconnects LAN-first when the network path changes
  (`HubClient.networkPathChanged()`, driven by `HubEndpointResolver`'s path
  revision).
- Reconnect backoff runs from 1 s to 30 s with the jitter taken downwards from
  the ceiling, and resets only after a connection stayed up for 10 s, so a hub
  that accepts and immediately closes is not retried in a tight loop.
- `stop()` finishes a client for good; make a new `HubClient` on foreground.

## Proving the hub

Another network can have a device at the hub's home address, or one that
advertises the hub. `URLSessionHTTPTransport` and `URLSessionHubTransport`
therefore ask an http address for a proof (`GET /v1/identity`) before they send
anything else to it, and send the request to the numeric address that gave it.
An https address is not asked. An app gets this by using the package's clients
with their default transports.

- A refusal is a `HubIdentityError`, whose `errorDescription` is written to be
  shown. `HubClient` reports it as `.disconnected(.unreachable(text))` when no
  address works. Try the next address after one: away from home it is expected.
- A hub from before `/v1/identity` is refused. One with the older proof is
  accepted at a typed address and refused if found by Bonjour, so release a hub
  update before an app that adopts this.
- A hub in a container, behind port forwarding or behind a reverse proxy cannot
  prove an http address. Use its https address. An updated hub does not answer
  http from a public address either.
- http never uses the system's proxy.
- Call `HubClient.networkPathChanged()` when the path changes. It ends earlier
  checks as well as reconnecting.

For a route this package has no client for, send the request through the same
transport, with the endpoint it is for:

```swift
var request = URLRequest(url: endpoint.httpURL(path: "/v1/energy"))
for (name, value) in auth.headers(for: endpoint.kind) {
    request.setValue(value, forHTTPHeaderField: name)
}
let (data, response) = try await URLSessionHTTPTransport().fetch(request, for: endpoint)
```

`fetch(_:)` without the endpoint treats the address as typed. Use the form above
for an endpoint that may have been found by Bonjour. A `HubHTTPTransport` of
your own that wraps one of these must implement `fetch(_:for:)` too, or the
endpoint is lost. An http request without a bearer token is refused, because
there would be nothing to check the proof with. Never send a request to the hub
through a `URLSession` of your own.

In tests, put `HubProvingTransport(wrapping:addresses:)` around a fake transport
to run the real check against it, and assert that an impostor was sent only
`/v1/identity`.

The check does not encrypt anything. [SECURITY.md](../SECURITY.md) lists its
limits.

## What the package gives you

| Piece | Purpose |
| --- | --- |
| `StreamEnvelope`, `StreamDecoder` and the contract types | The same models the menu bar decodes |
| `HubServerMessage`, `HubHello`, `HubSnapshot`, `HubPollerStatus` | Every protocol message, decoded with the same snake_case strategy |
| `HubSources`, `HubSourceStatus`, `HubSourceWarning` | Whether the hub's Octopus and Hypervolt work, and the warning to show when one is off or failing |
| `StreamStateMerger`, `HubFeedState` | Carry forward `configuration`, `recent_events` and `octopus_schedule` exactly as the menu bar does, so every consumer sees identical semantics |
| `HubClient` | Connection, bearer and Cloudflare headers, application-level ping and liveness, reconnect with jittered backoff from 1 s to 30 s, attention, and an `AsyncStream<HubEvent>` |
| `HubEndpointResolver`, `HubEndpointSelector` | Bonjour discovery, LAN first with a 2 s timeout then the remote URL, re-evaluated when the network path changes |
| `HubHistoryClient`, `HubStatusClient`, `HubConnectionTester` | Typed calls for the history endpoints, `/v1/octopus/dispatches` and `/v1/status`, and a "Test connection" helper that reports which endpoint answered |
| `URLSessionHTTPTransport`, `URLSessionHubTransport`, `HubIdentityError` | The transports that make an http hub prove itself first, and why one was refused |
| `HubProvingTransport` | The same check around a transport of your own, for tests |
| `HubCredentials` | Keychain storage, with an `accessGroup` parameter so a widget can share the credentials later |

`HubEvent` is `connected(endpoint)`, `hello`, `snapshot`, `sample`,
`pollerStatus`, `sources` or `disconnected(reason)`. The client reports
`incompatible` and backs off if the hub's protocol or stream schema is one it
does not know.

## Source health

A hub reports whether its data sources work: `sources` on `hello`, `snapshot`
and `GET /v1/status`, and a `sources` message whenever one changes state. Each
of `octopus` and `hypervolt` has a `state` (`ok`, `off`, `failing` or
`not_signed_in`), a `detail` and a `last_ok` time. `off` means signed in but
switched off in the hub's settings; `failing` means nothing new from Octopus
for an hour or from the charger for 30 minutes. `HubFeedState.sources` keeps
the latest, and `HubSources.warnings` words the off and failing ones for a
banner, as the menu bar shows them. A hub older than this sends no `sources`,
so the field is nil. A state or source a newer hub adds still decodes: the raw
`state` is kept and `kind` is `.unknown(state)`, which is not warned about.

`HubHistoryClient.octopusDispatches()` reads the hub's last view of Octopus's
planned and completed dispatches, and returns nil when Octopus is not active on
the hub.

## A minimal SwiftUI example

```swift
import SolisHubKit
import SwiftUI

@MainActor
final class InverterFeed: ObservableObject {
    @Published private(set) var state = HubFeedState()
    private var client: HubClient?
    private var task: Task<Void, Never>?

    func connect(lan: String, remote: String) throws {
        // A stopped client is finished for good, so every foreground makes a new one.
        guard client == nil, let auth = try HubCredentials().load() else { return }
        let settings = HubConnectionSettings(
            lanURL: HubURLInput.lan(lan),
            remoteURL: HubURLInput.remote(remote)
        )
        let endpoints = HubEndpointSelector.candidates(settings: settings, discovered: [])
        let client = HubClient(endpoints: endpoints, auth: auth)
        self.client = client
        task = Task { [weak self] in
            for await event in client.events {
                self?.state.apply(event)
            }
        }
        client.setAttention(true)   // the screen is visible
        Task { await client.start() }
    }

    func disconnect() async {
        await client?.stop()        // call when the app moves to the background
        task?.cancel()
        client = nil
    }
}

struct LiveView: View {
    @StateObject private var feed = InverterFeed()
    @Environment(\.scenePhase) private var scenePhase

    var body: some View {
        VStack {
            if let reading = feed.state.envelope?.reading {
                Text("\(reading.batterySocPercent)%")
            }
            if let note = feed.state.poller?.summary(now: .now) {
                Text(note).font(.footnote)
            }
        }
        .onChange(of: scenePhase, initial: true) { _, phase in
            if phase == .active {
                try? feed.connect(lan: "solis-hub.local", remote: "https://energy.example.com")
            } else {
                Task { await feed.disconnect() }
            }
        }
    }
}
```

The example leaves out the Bonjour resolver for brevity; a real app starts
`HubEndpointResolver`, feeds its `updates` into `HubEndpointSelector` and calls
`updateEndpoints(_:)` on the client when the network path changes. The menu
bar's `HubSource.swift` is the reference consumer. The example is not compiled
by CI, so check the signatures against the package when you adopt it.

## Backfilling charts

On connect, call `HubHistoryClient.samples(since:resolution:)` with `.compact`
for 24-hour charts and `.native` for the 30-minute control chart, then apply
live samples, de-duplicating by timestamp. The control history endpoints
(`controlMinutes`, `controlEvents`) expose the poller's own minute aggregates and
event log if the app wants more than the in-memory window.

## What the app must not do

- Open a Modbus connection of any kind.
- Offer to change control settings, enable or disable control, or write to the
  inverter, Hypervolt or Octopus. The hub has no such command, by design.
- Cache the token anywhere but the Keychain, or log an `Authorization` header or
  a Cloudflare secret. `HubAuth` prints as redacted for this reason.
