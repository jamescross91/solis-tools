import Foundation
import SolisHubKit

/// How much of one chart is already held, so that a reconnect asks the hub
/// only for what was missed. Measured in the hub's own timestamps, never this
/// Mac's clock, which may disagree with them.
struct BackfillProgress {
    let window: TimeInterval
    /// Every sample the hub had up to here is held.
    private(set) var completeUpTo: Date?
    private var isContinuous = false

    /// Asked for again each time, so that a hub row still being filled when it
    /// was last read is read whole.
    private static let overlap: TimeInterval = 120

    init(window: TimeInterval) {
        self.window = window
    }

    /// Where to ask from on a new connection. Samples that arrive before the
    /// answer say nothing about the gap before them, so they do not count.
    mutating func begin(now: Date) -> Date {
        isContinuous = false
        let full = now.addingTimeInterval(-window)
        guard let completeUpTo else { return full }
        return max(full, completeUpTo.addingTimeInterval(-Self.overlap))
    }

    mutating func filled(upTo newest: Date?) {
        guard let newest else { return }
        completeUpTo = max(newest, completeUpTo ?? newest)
        isContinuous = true
    }

    mutating func received(_ date: Date) {
        guard isContinuous, let held = completeUpTo, date > held else { return }
        completeUpTo = date
    }

    mutating func interrupted() {
        isContinuous = false
    }

    mutating func reset() {
        completeUpTo = nil
        isContinuous = false
    }
}

/// Hub mode: the dashboard is fed by a solis-hub over its WebSocket, and this
/// Mac runs no poller at all. Nothing here can construct or start a
/// PollerProcessSource, and an unreachable hub is reported and retried, never
/// worked around.
@MainActor
final class HubSource: TelemetrySource {
    let events: AsyncStream<TelemetryEvent>

    private let continuation: AsyncStream<TelemetryEvent>.Continuation
    private let settings: HubSourceSettings
    private let transport: any HubTransport
    private let historyTransport: any HubHTTPTransport
    /// Starts as saved and grows as the hub says where it is.
    private var connection: HubConnectionSettings
    private var network: HubNetworkState?
    private var client: HubClient?
    private var resolver: HubEndpointResolver?
    private var clientTask: Task<Void, Never>?
    private var resolverTask: Task<Void, Never>?
    private var backfillTask: Task<Void, Never>?
    private var longProgress = BackfillProgress(window: HistoryBuffer.retentionInterval)
    private var controlProgress = BackfillProgress(window: ControlHistoryBuffer.retentionInterval)
    private var endpoint: HubEndpoint?
    private var attention = false
    private var link = HubLinkInfo()

    init(
        settings: HubSourceSettings,
        transport: any HubTransport = URLSessionHubTransport(),
        historyTransport: any HubHTTPTransport = URLSessionHTTPTransport()
    ) {
        let (stream, continuation) = makeTelemetryStream()
        events = stream
        self.continuation = continuation
        self.settings = settings
        self.transport = transport
        self.historyTransport = historyTransport
        connection = settings.connection
    }

    func start() {
        guard client == nil else { return }
        continuation.yield(.status(.connecting))
        let client = HubClient(auth: settings.auth, transport: transport)
        let resolver = HubEndpointResolver()
        self.client = client
        self.resolver = resolver
        client.setAttention(attention)

        let stream = client.events
        clientTask = Task { [weak self] in
            for await event in stream {
                self?.handle(event)
            }
        }

        let updates = resolver.updates
        resolverTask = Task { [weak self] in
            var pathRevision = 0
            for await network in updates {
                self?.network = network
                await self?.refreshEndpoints()
                // Leaving or reaching home can change nothing in the candidate
                // list, so the client is told directly to start over.
                if network.pathRevision != pathRevision {
                    pathRevision = network.pathRevision
                    await client.networkPathChanged()
                }
            }
        }
        resolver.start()
        Task { await client.start() }
    }

    func stop() async -> Bool {
        resolver?.stop()
        resolverTask?.cancel()
        backfillTask?.cancel()
        if let client {
            await client.stop()
        }
        // Stopping the client finishes its stream, which ends this task.
        await clientTask?.value
        resolverTask = nil
        clientTask = nil
        backfillTask = nil
        client = nil
        resolver = nil
        continuation.yield(.status(.stopped))
        continuation.finish()
        return true
    }

    private func refreshEndpoints() async {
        guard let client, let network else { return }
        let candidates = HubEndpointSelector.candidates(
            settings: connection,
            discovered: network.discovered,
            pathSatisfied: network.pathSatisfied
        )
        await client.updateEndpoints(candidates)
    }

    /// What the hub says about itself on an authenticated connection: its ID,
    /// so its Bonjour advertisement is tried first at home, and where it is
    /// away. Saved for next time, and used at once: a Mac that connected
    /// through the public address while at home moves to the LAN as soon as
    /// the hub there has proved itself.
    private func learn(from hello: HubHello) {
        HubSettingsStore.learn(hubID: hello.hubId, publicURL: hello.publicUrl)
        let updated = HubSettingsStore.learned(
            connection, hubID: hello.hubId, publicURL: hello.publicUrl
        )
        guard updated != connection else { return }
        connection = updated
        Task { await refreshEndpoints() }
    }

    func setAttention(_ visible: Bool) {
        attention = visible
        client?.setAttention(visible)
    }

    private func handle(_ event: HubEvent) {
        switch event {
        case let .connected(endpoint):
            link.isConnected = true
            link.endpointKind = endpoint.kind
            link.disconnectReason = nil
            continuation.yield(.hubLink(link))
            self.endpoint = endpoint
            startBackfill(from: endpoint)
        case let .hello(hello):
            if let known = link.hubID, known != hello.hubId, let endpoint {
                // Another hub at the same address, with a history of its own.
                longProgress.reset()
                controlProgress.reset()
                startBackfill(from: endpoint)
            }
            link.hubVersion = hello.hubVersion
            link.hubID = hello.hubId
            link.sources = hello.sources
            learn(from: hello)
            continuation.yield(.hubLink(link))
            if let poller = hello.poller {
                apply(poller)
            }
        case let .snapshot(snapshot):
            // Besides greeting a connection, a hub sends one in place of the
            // samples a slow client had fallen behind on. Those are missing
            // here, so the next connection has to ask for them.
            longProgress.interrupted()
            controlProgress.interrupted()
            if let poller = snapshot.poller {
                apply(poller)
            }
            if let sources = snapshot.sources, sources != link.sources {
                link.sources = sources
                continuation.yield(.hubLink(link))
            }
            if let envelope = snapshot.envelope {
                // Authoritative: drop whatever was carried from an earlier run
                // before applying it (see StreamStateMerger).
                continuation.yield(.carriedStateReset)
                continuation.yield(.envelope(envelope))
            } else {
                continuation.yield(.carriedStateReset)
            }
        case let .sample(envelope):
            if let date = StreamDecoder.date(from: envelope.timestamp) {
                longProgress.received(date)
                controlProgress.received(date)
            }
            continuation.yield(.envelope(envelope))
        case let .pollerStatus(status):
            apply(status)
        case let .sources(sources):
            link.sources = sources
            continuation.yield(.hubLink(link))
        case let .disconnected(reason):
            longProgress.interrupted()
            controlProgress.interrupted()
            link.isConnected = false
            link.disconnectReason = reason.summary
            continuation.yield(.hubLink(link))
            switch reason {
            case .stopped:
                break
            case .endpointChanged:
                continuation.yield(.status(.connecting))
            case .incompatible(let detail):
                continuation.yield(.status(.failed(detail)))
            default:
                // The last data stays on screen with its age; the status is
                // all that changes, and the client keeps retrying.
                continuation.yield(.status(.failed(reason.summary)))
            }
        }
    }

    private func apply(_ poller: HubPollerStatus) {
        if let message = poller.summary() {
            continuation.yield(.status(.degraded(message)))
        } else {
            continuation.yield(.status(.live))
        }
    }

    /// Chart history comes from the hub, so a popover opened after a day of
    /// running shows a day of history rather than the time since this app
    /// launched. A reconnect asks only for what was missed. A failure is not
    /// worth a banner: the charts then simply start from now, as Direct mode's
    /// do, and the next connection asks for the whole gap again.
    private func startBackfill(from endpoint: HubEndpoint) {
        backfillTask?.cancel()
        let history = HubHistoryClient(
            endpoint: endpoint, auth: settings.auth, transport: historyTransport
        )
        let now = Date()
        let longSince = longProgress.begin(now: now)
        let controlSince = controlProgress.begin(now: now)
        // Each half is used by itself, so one failing does not lose the other.
        backfillTask = Task { [weak self] in
            async let compact = try? history.samples(since: longSince, resolution: .compact)
            async let native = try? history.samples(since: controlSince, resolution: .native)
            if let points = Self.points(await native), !Task.isCancelled, let self {
                controlProgress.filled(upTo: points.map(\.date).max())
                continuation.yield(.backfill(long: [], control: points))
            }
            if let points = Self.points(await compact), !Task.isCancelled, let self {
                longProgress.filled(upTo: points.map(\.date).max())
                continuation.yield(.backfill(long: points, control: []))
            }
        }
    }

    private static func points(_ entries: [HubHistoryEntry]?) -> [HistoryPoint]? {
        entries?.compactMap { HistoryPoint(entry: $0) }
    }
}
