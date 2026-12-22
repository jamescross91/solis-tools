import Foundation
import Network

/// Makes a hub prove that it holds the token before the token is sent to it.
///
/// Over plain http nothing says who is at an address. Another network can have
/// a machine at the hub's address, and any device can advertise the hub or
/// answer for its name. So nothing goes out over http, by any client in this
/// package, until the numeric address it is about to go to has answered a fresh
/// question correctly; and it then goes to that address, whatever the name
/// resolves to by then. https is left alone: TLS already names the host.
///
/// Every mutable property is guarded by `lock`, which is what makes the
/// `@unchecked Sendable` honest.
final class HubProver: @unchecked Sendable {
    typealias Fetch = @Sendable (URLRequest) async throws -> (Data, HTTPURLResponse)
    typealias Lookup = @Sendable (String, HubAddress.Family) async throws -> [HubAddress]

    /// One for the app, so that every client learns of a network change and a
    /// burst of requests from several of them costs one check.
    static let shared: HubProver = {
        let prover = HubProver(
            ask: { try await HubSession.data(for: $0, in: questions) }
        )
        prover.watchNetwork()
        return prover
    }()

    private static let questions = HubSession.make(HubSession.direct())

    /// Long enough for the tariff, plan and history of one refresh, and too
    /// short to walk from home to a network that has the same addresses.
    static let reuse: Duration = .seconds(10)
    static let longestCheck: TimeInterval = 5
    private static let mostAddresses = 8

    /// What was proved, and by what: a proof for one token, or one only good
    /// enough for a typed address, says nothing for another.
    private struct Target: Hashable {
        let host: String
        let port: Int
        let token: String
        let isDiscovered: Bool
    }

    private struct Proven: Sendable {
        let address: HubAddress
        /// When the question went out, not when it was answered.
        let askedAt: ContinuousClock.Instant
        let generation: Int
    }

    private struct Check: Hashable {
        let target: Target
        let limit: TimeInterval
        let generation: Int
    }

    private struct Name: Hashable {
        let host: String
        let family: HubAddress.Family
    }

    private let ask: Fetch
    private let lookUp: Lookup
    private let now: @Sendable () -> ContinuousClock.Instant

    private let lock = NSLock()
    private var generation = 0
    private var proven: [Target: Proven] = [:]
    private var checks: [Check: Task<Proven, any Error>] = [:]
    private var lookups: [Name: Task<[HubAddress], any Error>] = [:]
    private var monitor: NWPathMonitor?

    /// `ask` must reach the address in the request and nothing else: no proxy,
    /// no redirect. The clock keeps running while the device sleeps, and
    /// nothing on the network can set it.
    init(
        ask: @escaping Fetch,
        lookUp: @escaping Lookup = HubProver.systemLookup,
        now: @escaping @Sendable () -> ContinuousClock.Instant = { ContinuousClock.now }
    ) {
        self.ask = ask
        self.lookUp = lookUp
        self.now = now
    }

    // MARK: Sending

    /// Sends `request` by `secure` if it is https, and by `direct`, to the
    /// address that proved itself, if it is http.
    func fetch(
        _ request: URLRequest, isDiscovered: Bool, secure: Fetch, direct: Fetch
    ) async throws -> (Data, HTTPURLResponse) {
        switch request.url?.scheme?.lowercased() {
        case "https": return try await secure(request)
        case "http": break
        default: throw URLError(.unsupportedURL)
        }
        let target = try Self.target(of: request, isDiscovered: isDiscovered)
        let limit = min(request.timeoutInterval, Self.longestCheck)
        return try await withProof(of: target, within: limit, reusing: true) { address in
            let (data, response) = try await direct(Self.aimed(request, at: address))
            if response.statusCode == 401 { self.forget(target) }
            return (data, response)
        }
    }

    /// The same for a WebSocket's upgrade request. Always asks: a connection
    /// lasts for hours, so one more round trip is nothing.
    func open<Socket>(
        _ request: URLRequest, for endpoint: HubEndpoint, direct: (URLRequest) throws -> Socket
    ) async throws -> Socket {
        let target = try Self.target(of: request, isDiscovered: endpoint.requiresProof)
        let limit = endpoint.kind == .lan ? 2 : Self.longestCheck
        return try await withProof(of: target, within: limit, reusing: false) { address in
            try direct(Self.aimed(request, at: address))
        }
    }

    /// Whatever was proved was proved on another network.
    func networkChanged() {
        lock.withLock {
            generation += 1
            proven.removeAll()
        }
    }

    private func withProof<Result>(
        of target: Target, within limit: TimeInterval, reusing: Bool,
        send: (HubAddress) async throws -> Result
    ) async throws -> Result {
        for _ in 0..<2 {
            let proof = try await prove(target, within: limit, reusing: reusing)
            try Task.checkCancellation()
            // Judged at the moment of sending: the network can change while a
            // check is under way, and a suspended app can wake up somewhere
            // else between any two lines.
            guard isCurrent(proof) else { continue }
            do {
                return try await send(proof.address)
            } catch {
                forget(target)
                throw error
            }
        }
        throw Self.error(.networkConnectionLost, "The network changed while the hub was being checked.")
    }

    private static func target(of request: URLRequest, isDiscovered: Bool) throws -> Target {
        guard let url = request.url, let host = url.host, !host.isEmpty else { throw URLError(.badURL) }
        let bare = host.trimmingCharacters(in: CharacterSet(charactersIn: "[]")).lowercased()
        let prefix = "Bearer "
        guard let header = request.value(forHTTPHeaderField: "Authorization"),
              header.hasPrefix(prefix), header.count > prefix.count
        else {
            // With no token there is no telling whose hub this is, and what
            // the request carries may be as secret as the token.
            throw HubIdentityError.notProven(host: bare)
        }
        return Target(
            host: bare, port: url.port ?? 80, token: String(header.dropFirst(prefix.count)),
            isDiscovered: isDiscovered
        )
    }

    private static func aimed(_ request: URLRequest, at address: HubAddress) throws -> URLRequest {
        guard let url = request.url.flatMap(address.url(inPlaceOfTheHostIn:)) else { throw URLError(.badURL) }
        var aimed = request
        aimed.url = url
        return aimed
    }

    // MARK: What is already proven

    private func prove(
        _ target: Target, within limit: TimeInterval, reusing: Bool
    ) async throws -> Proven {
        guard reusing else { return try await check(target, within: limit) }
        let task: Task<Proven, any Error> = lock.withLock {
            if let proof = proven[target], isCurrentLocked(proof) {
                return Task { proof }
            }
            // One begun on another network is not worth waiting for.
            let key = Check(target: target, limit: limit, generation: generation)
            if let running = checks[key] { return running }
            let task = Task {
                defer { lock.withLock { checks[key] = nil } }
                let proof = try await check(target, within: limit)
                lock.withLock {
                    proven = proven.filter { isCurrentLocked($0.value) }
                    proven[target] = proof
                }
                return proof
            }
            checks[key] = task
            return task
        }
        return try await Waiter.value(of: task)
    }

    private func isCurrent(_ proof: Proven) -> Bool {
        lock.withLock { isCurrentLocked(proof) }
    }

    private func isCurrentLocked(_ proof: Proven) -> Bool {
        proof.generation == generation && proof.askedAt.duration(to: now()) <= Self.reuse
    }

    private func forget(_ target: Target) {
        lock.withLock { proven[target] = nil }
    }

    private func watchNetwork() {
        let monitor = NWPathMonitor()
        // Every update counts, the first included. Home and a cafe can look
        // exactly alike here, so there is no judging which ones matter.
        monitor.pathUpdateHandler = { [weak self] _ in self?.networkChanged() }
        monitor.start(queue: DispatchQueue(label: "solis-hub.prover"))
        lock.withLock { self.monitor = monitor }
    }

    // MARK: The check

    private enum Step: Sendable {
        case found([HubAddress])
        case passed(Proven)
        case refused(HubIdentityError)
        case failed(any Error)
        case outOfTime
    }

    /// Asks every address the host has at once; the first to prove itself wins.
    private func check(_ target: Target, within limit: TimeInterval) async throws -> Proven {
        let generation = lock.withLock { self.generation }
        let outcome = await withTaskGroup(of: Step.self) { group -> Result<Proven, any Error> in
            defer { group.cancelAll() }
            var running = 0
            if let address = HubAddress(target.host) {
                running = 1
                group.addTask { .found([address]) }
            } else {
                // Separately, and each used as it arrives: a .local name on a
                // hub with no IPv6 answers for IPv4 at once, and for IPv6 only
                // when the system gives up, which is too late.
                for family in HubAddress.Family.allCases {
                    running += 1
                    group.addTask { await self.addresses(of: target.host, family) }
                }
            }
            group.addTask {
                try? await Task.sleep(for: .seconds(limit))
                return .outOfTime
            }

            var asked: Set<HubAddress> = []
            var refusal: HubIdentityError?
            var failure: (any Error)?
            while running > 0, let step = await group.next() {
                running -= 1
                switch step {
                case let .found(addresses):
                    for address in addresses
                    where asked.count < Self.mostAddresses && asked.insert(address).inserted {
                        running += 1
                        group.addTask { await self.question(address, for: target, within: limit, generation) }
                    }
                case let .passed(proof):
                    return .success(proof)
                case let .refused(error):
                    if error.telling >= refusal?.telling ?? 0 { refusal = error }
                case let .failed(error):
                    failure = error
                case .outOfTime:
                    return .failure(
                        refusal ?? failure ?? Self.error(.timedOut, "The hub did not answer in time.")
                    )
                }
            }
            return .failure(
                refusal ?? failure ?? Self.error(.cannotFindHost, "No address was found for \(target.host).")
            )
        }
        // A cancelled check ends early and finds nothing, which is not news
        // about the hub.
        try Task.checkCancellation()
        return try outcome.get()
    }

    private func question(
        _ address: HubAddress, for target: Target, within limit: TimeInterval, _ generation: Int
    ) async -> Step {
        let question = HubIdentity.Question(
            nonce: HubIdentity.randomNonce(), host: target.host, address: address, port: target.port,
            token: target.token, isDiscovered: target.isDiscovered
        )
        guard let url = URL(
            string: "http://\(address.urlHost):\(target.port)\(HubProtocol.identityPath)?nonce=\(question.nonce)"
        ) else { return .failed(URLError(.badURL)) }
        var request = URLRequest(url: url)
        request.timeoutInterval = limit
        request.cachePolicy = .reloadIgnoringLocalCacheData
        let askedAt = now()
        do {
            let (data, response) = try await ask(request)
            try HubIdentity.check(data, status: response.statusCode, for: question)
            return .passed(Proven(address: address, askedAt: askedAt, generation: generation))
        } catch let error as HubIdentityError {
            return .refused(error)
        } catch {
            return .failed(error)
        }
    }

    private static func error(_ code: URLError.Code, _ message: String) -> URLError {
        URLError(code, userInfo: [NSLocalizedDescriptionKey: message])
    }

    // MARK: Names

    /// A lookup cannot be cancelled, so a second request for the same name
    /// joins the one running and nobody has to wait for either.
    private func addresses(of host: String, _ family: HubAddress.Family) async -> Step {
        let name = Name(host: host, family: family)
        let task: Task<[HubAddress], any Error> = lock.withLock {
            if let running = lookups[name] { return running }
            let task = Task {
                defer { lock.withLock { lookups[name] = nil } }
                return try await lookUp(host, family)
            }
            lookups[name] = task
            return task
        }
        do {
            return .found(try await Waiter.value(of: task))
        } catch {
            return .failed(error)
        }
    }

    private static let lookupQueue = DispatchQueue(label: "solis-hub.lookup", attributes: .concurrent)

    /// On a queue of its own, because getaddrinfo blocks its thread.
    static let systemLookup: Lookup = { host, family in
        await withCheckedContinuation { continuation in
            lookupQueue.async {
                continuation.resume(returning: HubAddress.lookUp(host, family))
            }
        }
    }
}

/// Waits for a task that others may be waiting for too. Resumes with whichever
/// comes first, its result or the caller being cancelled, which can be before
/// there is a continuation to resume.
private final class Waiter<Value: Sendable>: @unchecked Sendable {
    /// The task's result, or a CancellationError as soon as the caller is
    /// cancelled. The task itself carries on.
    static func value(of task: Task<Value, any Error>) async throws -> Value {
        let waiter = Waiter()
        return try await withTaskCancellationHandler {
            try await withCheckedThrowingContinuation { continuation in
                waiter.wait(continuation)
                Task { waiter.finish(await task.result) }
            }
        } onCancel: {
            waiter.finish(.failure(CancellationError()))
        }
    }

    private let lock = NSLock()
    private var continuation: CheckedContinuation<Value, any Error>?
    private var result: Result<Value, any Error>?

    func wait(_ continuation: CheckedContinuation<Value, any Error>) {
        let result = lock.withLock {
            if self.result == nil { self.continuation = continuation }
            return self.result
        }
        if let result { continuation.resume(with: result) }
    }

    func finish(_ result: Result<Value, any Error>) {
        let continuation = lock.withLock {
            guard self.result == nil else { return nil as CheckedContinuation<Value, any Error>? }
            self.result = result
            defer { self.continuation = nil }
            return self.continuation
        }
        continuation?.resume(with: result)
    }
}
