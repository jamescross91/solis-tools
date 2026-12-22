import XCTest

@testable import SolisHubKit

private let token = "a-token-for-the-hub-0123456789abcdef"
private let auth = HubAuth(token: token, cloudflareClientID: "id", cloudflareClientSecret: "cf-secret")

/// The machines at some numeric addresses, and everything they were sent.
private final class FakeNetwork: HubHTTPTransport, @unchecked Sendable {
    enum Machine: Sendable {
        /// A hub with this change. It gives version 1 only to a 32-digit nonce.
        case hub(token: String)
        /// A hub with /v1/identity from before version 2.
        case olderHub(token: String)
        /// Passes the question on to a real, updated hub.
        case relay(to: String, port: Int = 8765)
        case answers(Int, String)
        /// Any answer to a nonce.
        case plays(@Sendable (_ nonce: String) -> String)
        case refusesConnections
        case silent
    }

    private let lock = NSLock()
    private var machines: [String: Machine]
    private var requests: [URLRequest] = []
    private var status = 200
    private var onAnswer: (@Sendable () -> Void)?
    private var delay: Duration

    init(_ machines: [String: Machine], delay: Duration = .zero) {
        self.machines = machines
        self.delay = delay
    }

    func put(_ machine: Machine, at address: String) {
        lock.withLock { machines[address] = machine }
    }

    /// The hub's answer to everything but the identity question.
    func answer(with status: Int) {
        lock.withLock { self.status = status }
    }

    /// Runs once, after the next proof is made and before it is delivered.
    func beforeNextProofArrives(_ work: @escaping @Sendable () -> Void) {
        lock.withLock { onAnswer = work }
    }

    var recorded: [URLRequest] { lock.withLock { requests } }
    var questions: [URLRequest] { recorded.filter { $0.url?.path == "/v1/identity" } }
    var others: [URLRequest] { recorded.filter { $0.url?.path != "/v1/identity" } }

    func fetch(_ request: URLRequest) async throws -> (Data, HTTPURLResponse) {
        let url = request.url!
        let host = url.host!.trimmingCharacters(in: CharacterSet(charactersIn: "[]"))
        let isQuestion = url.path == "/v1/identity"
        let (machine, status, delay) = lock.withLock {
            requests.append(request)
            return (machines[host], self.status, self.delay)
        }
        if delay > .zero { try await Task.sleep(for: delay) }
        func reply(_ status: Int, _ body: String) -> (Data, HTTPURLResponse) {
            (Data(body.utf8), HTTPURLResponse(url: url, statusCode: status, httpVersion: nil, headerFields: nil)!)
        }
        switch machine {
        case nil, .silent:
            try await Task.sleep(for: .seconds(60))
            throw URLError(.timedOut)
        case .refusesConnections:
            throw URLError(.cannotConnectToHost)
        case _ where !isQuestion:
            return reply(status, HubAdminClientTests.stateJSON)
        case let .answers(status, body):
            return reply(status, body)
        case let .plays(answer):
            return reply(200, answer(Self.nonce(in: url)))
        case let .olderHub(token):
            let proof = HubIdentity.proof(token: token, nonce: Self.nonce(in: url))
            return reply(200, #"{"hub_id":"h","proof":"\#(proof)"}"#)
        case let .hub(token):
            let answer = Self.updated(token: token, nonce: Self.nonce(in: url), address: host, port: url.port!)
            let work = lock.withLock {
                defer { onAnswer = nil }
                return onAnswer
            }
            work?()
            return reply(200, answer)
        case let .relay(address, port):
            return reply(200, Self.updated(token: token, nonce: Self.nonce(in: url), address: address, port: port))
        }
    }

    private static func nonce(in url: URL) -> String {
        String(url.query!.dropFirst("nonce=".count))
    }

    static func updated(token: String, nonce: String, address: String, port: Int) -> String {
        let proof = HubIdentity.proof(token: token, nonce: nonce, address: address, port: port)
        let version1 = nonce.count == 32 ? #""proof":"\#(HubIdentity.proof(token: token, nonce: nonce))","# : ""
        return #"{"hub_id":"h",\#(version1)"v2":{"address":"\#(address)","port":\#(port),"proof":"\#(proof)"}}"#
    }
}

private final class FakeClock: @unchecked Sendable {
    private let lock = NSLock()
    private var instant = ContinuousClock.now

    var now: ContinuousClock.Instant { lock.withLock { instant } }

    func advance(_ duration: Duration) {
        lock.withLock { instant += duration }
    }
}

/// Every address a name is given, with the number of times it was asked for.
private final class FakeNames: @unchecked Sendable {
    private let lock = NSLock()
    private var names: [String: [String]]
    private var asked: [String] = []
    let ipv4Delay: Duration
    let ipv6Delay: Duration

    init(_ names: [String: [String]] = [:], ipv4Delay: Duration = .zero, ipv6Delay: Duration = .zero) {
        self.names = names
        self.ipv4Delay = ipv4Delay
        self.ipv6Delay = ipv6Delay
    }

    func set(_ name: String, _ addresses: [String]) {
        lock.withLock { names[name] = addresses }
    }

    var lookups: [String] { lock.withLock { asked } }

    /// Ignores cancellation, as getaddrinfo does.
    @Sendable func lookUp(_ host: String, _ family: HubAddress.Family) async throws -> [HubAddress] {
        let addresses = lock.withLock {
            if family == .ipv4 { asked.append(host) }
            return names[host] ?? []
        }
        let delay = family == .ipv4 ? ipv4Delay : ipv6Delay
        if delay > .zero {
            await withCheckedContinuation { continuation in
                DispatchQueue.global().asyncAfter(deadline: .now() + delay.seconds) { continuation.resume() }
            }
        }
        return addresses.filter { $0.contains(":") == (family == .ipv6) }.compactMap { HubAddress($0) }
    }
}

private extension Duration {
    var seconds: Double {
        Double(components.seconds) + Double(components.attoseconds) / 1e18
    }
}

/// Everything the kit sends goes through one of the two transports here, both
/// asking the same prover.
private struct Bench {
    let network: FakeNetwork
    let names: FakeNames
    let clock = FakeClock()
    let prover: HubProver
    let http: HubProvingTransport
    let stream: URLSessionHubTransport
    let dialled = Dialled()

    final class Dialled: @unchecked Sendable {
        private let lock = NSLock()
        private var requests: [URLRequest] = []
        var recorded: [URLRequest] { lock.withLock { requests } }
        func add(_ request: URLRequest) { lock.withLock { requests.append(request) } }
    }

    init(_ machines: [String: FakeNetwork.Machine], names: FakeNames = FakeNames(), delay: Duration = .zero) {
        let network = FakeNetwork(machines, delay: delay)
        self.network = network
        self.names = names
        let clock = self.clock
        let dialled = self.dialled
        prover = HubProver(
            ask: { try await network.fetch($0) }, lookUp: names.lookUp, now: { clock.now }
        )
        http = HubProvingTransport(wrapping: network, prover: prover)
        stream = URLSessionHubTransport(prover: prover) { request, _ in
            dialled.add(request)
            return FakeSocket(frames: [Fixtures.hello()], endsAfterFrames: false)
        }
    }

    func endpoint(_ address: String, isDiscovered: Bool = false) -> HubEndpoint {
        HubEndpoint(kind: .lan, baseURL: URL(string: address)!, requiresProof: isDiscovered)
    }

    func read(_ endpoint: HubEndpoint) async throws {
        _ = try await HubAdminClient(endpoint: endpoint, auth: auth, transport: http).settings()
    }

    func open(_ endpoint: HubEndpoint) async throws {
        _ = try await stream.open(endpoint, headers: auth.headers(for: endpoint.kind))
    }

    /// Nothing but questions went out, and no question gave anything away.
    func assertNothingSecretWasSent(_ note: String = "", line: UInt = #line) {
        XCTAssertEqual(network.others, [], note, line: line)
        XCTAssertEqual(dialled.recorded, [], note, line: line)
        for question in network.questions {
            XCTAssertEqual(question.allHTTPHeaderFields ?? [:], [:], note, line: line)
            XCTAssertNil(question.httpBody, note, line: line)
            XCTAssertFalse(question.url!.absoluteString.contains(token), note, line: line)
        }
    }
}

private func thrown(by work: () async throws -> Void) async -> (any Error)? {
    do {
        try await work()
        return nil
    } catch {
        return error
    }
}

final class HubProverTests: XCTestCase {
    private let address = "http://10.0.0.5:8765"

    // MARK: The decision table

    func testHttpsIsSentWithoutACheck() async throws {
        let bench = Bench(["pi.tail1.ts.net": .answers(404, "")])
        let endpoint = HubEndpoint(kind: .remote, baseURL: URL(string: "https://pi.tail1.ts.net")!)
        try await bench.read(endpoint)
        try await bench.open(endpoint)
        XCTAssertEqual(bench.network.recorded.map { $0.url?.absoluteString }, ["https://pi.tail1.ts.net/v1/settings"])
        XCTAssertEqual(bench.dialled.recorded.map { $0.url?.absoluteString }, ["wss://pi.tail1.ts.net/v1/stream"])
        XCTAssertEqual(bench.dialled.recorded.first?.value(forHTTPHeaderField: "CF-Access-Client-Secret"), "cf-secret")
    }

    func testAProvenHubIsUsedHoweverItWasFound() async throws {
        for isDiscovered in [false, true] {
            let bench = Bench(["10.0.0.5": .hub(token: token)])
            let endpoint = bench.endpoint(address, isDiscovered: isDiscovered)
            try await bench.read(endpoint)
            try await bench.open(endpoint)
            XCTAssertEqual(
                bench.network.others.first?.value(forHTTPHeaderField: "Authorization"), "Bearer \(token)"
            )
            XCTAssertEqual(bench.network.others.first?.url?.absoluteString, "http://10.0.0.5:8765/v1/settings")
            XCTAssertEqual(
                bench.dialled.recorded.map { $0.url?.absoluteString }, ["ws://10.0.0.5:8765/v1/stream"]
            )
        }
    }

    func testEveryAnswerThatIsNotAProofIsRefused() async throws {
        let host = "10.0.0.5"
        let zeros = String(repeating: "0", count: 64)
        /// A real hub's answer, changed on the way.
        func changed(_ change: @escaping @Sendable (String) -> String) -> FakeNetwork.Machine {
            .plays { change(FakeNetwork.updated(token: token, nonce: $0, address: host, port: 8765)) }
        }
        let old = FakeNetwork.updated(token: token, nonce: HubIdentity.randomNonce(), address: host, port: 8765)
        let cases: [(name: String, machine: FakeNetwork.Machine, error: HubIdentityError)] = [
            ("a relay at home", .relay(to: "10.0.0.9"), .wrongAddress(host: host)),
            ("a port mapping", .relay(to: "10.0.0.5", port: 9000), .wrongAddress(host: host)),
            ("a container", .relay(to: "172.17.0.2"), .wrongAddress(host: host)),
            ("another hub", .hub(token: "someone-elses-token"), .wrongToken(host: host)),
            ("another older hub", .olderHub(token: "someone-elses-token"), .wrongToken(host: host)),
            ("a made-up version 1 proof", .answers(200, #"{"proof":"\#(zeros)"}"#), .wrongToken(host: host)),
            ("a replayed answer", .answers(200, old), .wrongToken(host: host)),
            (
                "a relay that rewrites the address",
                .plays {
                    FakeNetwork.updated(token: token, nonce: $0, address: "10.0.0.9", port: 8765)
                        .replacingOccurrences(of: "10.0.0.9", with: host)
                },
                .wrongToken(host: host)
            ),
            (
                "version 2 taken out",
                changed { _ in #"{"hub_id":"h"}"# }, .notProven(host: host)
            ),
            (
                "a bad version 2 beside a good version 1",
                .plays { nonce in
                    #"{"proof":"\#(HubIdentity.proof(token: token, nonce: nonce))","v2":null}"#
                },
                .notProven(host: host)
            ),
            ("no such route", .answers(404, ""), .notProven(host: host)),
            ("forbidden", .answers(403, ""), .notProven(host: host)),
            ("a server error", .answers(502, "{}"), .notProven(host: host)),
            ("a redirect", .answers(307, ""), .notProven(host: host)),
            ("a sign-in page", .answers(200, "<html>Welcome to the Wi-Fi</html>"), .notProven(host: host)),
            ("no address", changed { $0.replacingOccurrences(of: "address", with: "at") }, .notProven(host: host)),
            ("an address in capitals", .relay(to: "FD00::50"), .notProven(host: host)),
            ("a name for an address", .relay(to: "pi.local"), .notProven(host: host)),
            ("an address in pieces", .relay(to: "1.2.3"), .notProven(host: host)),
            ("no port", .relay(to: host, port: 0), .notProven(host: host)),
            ("too high a port", .relay(to: host, port: 65_536), .notProven(host: host)),
            ("a hub from before the route", .answers(401, ""), .tooOld(host: host)),
        ]
        for (name, machine, expected) in cases {
            for isDiscovered in [false, true] {
                let bench = Bench([host: machine])
                let endpoint = bench.endpoint(address, isDiscovered: isDiscovered)
                let fetched = await thrown { try await bench.read(endpoint) }
                XCTAssertEqual(fetched as? HubIdentityError, expected, name)
                let opened = await thrown { try await bench.open(endpoint) }
                XCTAssertEqual(opened as? HubIdentityError, expected, name)
                bench.assertNothingSecretWasSent(name)
            }
        }
    }

    func testAHubNotYetUpdatedIsGoodEnoughForATypedAddressOnly() async throws {
        let typed = Bench(["10.0.0.5": .olderHub(token: token)])
        try await typed.read(typed.endpoint(address))
        try await typed.open(typed.endpoint(address))
        XCTAssertEqual(typed.network.others.count, 1)
        XCTAssertEqual(typed.dialled.recorded.count, 1)

        let found = Bench(["10.0.0.5": .olderHub(token: token)])
        let endpoint = found.endpoint(address, isDiscovered: true)
        for call in Self.everyCall(found, endpoint) {
            let error = await thrown(by: call.work)
            XCTAssertTrue(
                "\(error?.localizedDescription ?? "")".contains("too old to prove"), "\(call.name): \(String(describing: error))"
            )
        }
        found.assertNothingSecretWasSent()
    }

    /// Nothing is remembered about what a hub could once do, so one put back to
    /// an older version, or restored from a backup, works again at once.
    func testAHubPutBackToAnOlderVersionStillWorksAtATypedAddress() async throws {
        let bench = Bench(["10.0.0.5": .hub(token: token)])
        try await bench.read(bench.endpoint(address))
        bench.network.put(.olderHub(token: token), at: "10.0.0.5")
        bench.clock.advance(.seconds(11))
        try await bench.read(bench.endpoint(address))
        try await bench.open(bench.endpoint(address))
        XCTAssertEqual(bench.network.others.count, 2)
        XCTAssertEqual(bench.dialled.recorded.count, 1)
    }

    /// A pass for the typed address must not carry over to the same address
    /// advertised by who knows what.
    func testATypedPassIsNotReusedForADiscoveredAddress() async throws {
        let bench = Bench(["10.0.0.5": .olderHub(token: token)])
        try await bench.read(bench.endpoint(address))
        let error = await thrown { try await bench.read(bench.endpoint(address, isDiscovered: true)) }
        XCTAssertEqual(error as? HubIdentityError, .tooOld(host: "10.0.0.5"))
    }

    func testAnAddressThatDoesNotAnswerIsUnreachableAsBefore() async throws {
        let bench = Bench(["10.0.0.5": .refusesConnections])
        let refused = await thrown { try await bench.read(bench.endpoint(address)) }
        XCTAssertEqual((refused as? URLError)?.code, .cannotConnectToHost)
        guard case .connectionFailed? = await thrown(by: { try await bench.open(bench.endpoint(address)) })
            as? HubTransportError
        else { return XCTFail("not a failed connection") }

        bench.network.put(.silent, at: "10.0.0.5")
        let started = Date()
        let client = HubStatusClient(endpoint: bench.endpoint(address), auth: auth, transport: bench.http, timeout: 0.2)
        let silent = await thrown { _ = try await client.status() }
        XCTAssertEqual((silent as? URLError)?.code, .timedOut)
        let opened = await thrown { try await bench.open(bench.endpoint(address)) }
        XCTAssertEqual(opened as? HubTransportError, .timedOut)
        XCTAssertLessThan(Date().timeIntervalSince(started), 4)
        bench.assertNothingSecretWasSent()
    }

    func testARequestThatNamesNoTokenOrNoWebAddressIsNotSent() async throws {
        let bench = Bench(["10.0.0.5": .hub(token: token)])
        var request = URLRequest(url: URL(string: "http://10.0.0.5:8765/v1/tariff")!)
        let bare = await thrown { _ = try await bench.http.fetch(request) }
        XCTAssertEqual(bare as? HubIdentityError, .notProven(host: "10.0.0.5"))
        // Anyone can make the proof for an empty token, and the body may hold a
        // password.
        bench.network.put(.hub(token: ""), at: "10.0.0.5")
        for header in ["Bearer ", "Bearer", "Basic \(token)"] {
            request.setValue(header, forHTTPHeaderField: "Authorization")
            let empty = await thrown { _ = try await bench.http.fetch(request) }
            XCTAssertEqual(empty as? HubIdentityError, .notProven(host: "10.0.0.5"), header)
        }
        request.url = URL(string: "ftp://10.0.0.5/v1/tariff")
        request.setValue("Bearer \(token)", forHTTPHeaderField: "Authorization")
        let strange = await thrown { _ = try await bench.http.fetch(request) }
        XCTAssertEqual((strange as? URLError)?.code, .unsupportedURL)
        let opened = await thrown {
            _ = try await bench.stream.open(bench.endpoint(address), headers: [:])
        }
        XCTAssertEqual(opened as? HubIdentityError, .notProven(host: "10.0.0.5"))
        XCTAssertEqual(bench.network.recorded, [])
        XCTAssertEqual(bench.dialled.recorded, [])
    }

    // MARK: Every client

    private struct Call {
        let name: String
        let work: @Sendable () async throws -> Void
    }

    private static func everyCall(_ bench: Bench, _ endpoint: HubEndpoint) -> [Call] {
        let history = HubHistoryClient(endpoint: endpoint, auth: auth, transport: bench.http)
        let admin = HubAdminClient(endpoint: endpoint, auth: auth, transport: bench.http)
        let status = HubStatusClient(endpoint: endpoint, auth: auth, transport: bench.http)
        return [
            Call(name: "samples") { _ = try await history.samples(since: nil, resolution: .native) },
            Call(name: "minutes") { _ = try await history.controlMinutes(since: nil) },
            Call(name: "events") { _ = try await history.controlEvents(since: nil) },
            Call(name: "dispatches") { _ = try await history.octopusDispatches() },
            Call(name: "status") { _ = try await status.status() },
            Call(name: "settings") { _ = try await admin.settings() },
            Call(name: "save") {
                let state = try StreamDecoder.makeJSONDecoder().decode(
                    HubSettingsState.self, from: Data(HubAdminClientTests.stateJSON.utf8)
                )
                _ = try await admin.save(state.settings)
            },
            Call(name: "Hypervolt") { _ = try await admin.signInToHypervolt(email: "me@example.com", password: "pa55") },
            Call(name: "Octopus") { _ = try await admin.signInToOctopus(apiKey: "sk_live_abc") },
            Call(name: "connect") {
                _ = try await HubAdminClient.connect(candidates: [endpoint], auth: auth, transport: bench.http)
            },
            Call(name: "Test connection") {
                _ = try await HubConnectionTester.test(candidates: [endpoint], auth: auth, transport: bench.http)
            },
            Call(name: "stream") { try await bench.open(endpoint) },
        ]
    }

    func testNoClientSendsAnImpostorAnything() async throws {
        for machine in [FakeNetwork.Machine.answers(401, ""), .answers(404, ""), .relay(to: "10.0.0.9")] {
            for isDiscovered in [false, true] {
                let bench = Bench(["10.0.0.5": machine])
                for call in Self.everyCall(bench, bench.endpoint(address, isDiscovered: isDiscovered)) {
                    let error = await thrown(by: call.work)
                    XCTAssertTrue(
                        (error?.localizedDescription ?? "").contains("token was not sent"), "\(call.name): \(String(describing: error))"
                    )
                }
                bench.assertNothingSecretWasSent()
            }
        }
    }

    func testTheStreamMovesOnFromAnImpostorToTheNextAddress() async throws {
        let bench = Bench(["10.0.0.5": .answers(401, "")])
        let remote = HubEndpoint(kind: .remote, baseURL: URL(string: "https://energy.example.com")!)
        let client = HubClient(
            endpoints: [bench.endpoint(address), remote], auth: auth, transport: bench.stream, jitter: { 0 }
        )
        let log = EventLog(client)
        await client.start()
        let seen = await log.wait(for: { if case .connected(remote) = $0 { return true } else { return false } })
        await client.stop()
        XCTAssertTrue(seen)
        XCTAssertEqual(bench.dialled.recorded.map { $0.url?.host }, ["energy.example.com"])
        // Away from home this is every connection, so nothing is said about it.
        XCTAssertFalse(log.events.contains { event in
            if case .disconnected(.unreachable) = event { return true } else { return false }
        })
    }

    func testAHubThatWasRefusedIsTheReasonGivenWhenNothingWorks() async throws {
        let bench = Bench(["10.0.0.5": .answers(401, ""), "10.0.0.6": .refusesConnections])
        let client = HubClient(
            endpoints: [bench.endpoint(address), bench.endpoint("http://10.0.0.6:8765")], auth: auth,
            transport: bench.stream, jitter: { 0 }
        )
        let log = EventLog(client)
        await client.start()
        let expected = HubIdentityError.tooOld(host: "10.0.0.5").localizedDescription
        let seen = await log.wait(for: {
            if case .disconnected(.unreachable(expected)) = $0 { return true } else { return false }
        })
        await client.stop()
        XCTAssertTrue(seen, "\(log.events)")
    }

    // MARK: Names

    func testOnlyTheProvenAddressOfANameIsUsedAndTheNameIsLookedUpOnce() async throws {
        let names = FakeNames(["pi.local": ["10.0.0.66", "10.0.0.5"]])
        let bench = Bench(["10.0.0.5": .hub(token: token), "10.0.0.66": .relay(to: "10.0.0.5")], names: names)
        bench.network.beforeNextProofArrives { names.set("pi.local", ["10.0.0.66"]) }
        try await bench.read(bench.endpoint("http://pi.local:8765"))
        XCTAssertEqual(bench.network.others.map { $0.url?.host }, ["10.0.0.5"])
        XCTAssertEqual(names.lookups, ["pi.local"])
        XCTAssertEqual(Set(bench.network.questions.map { $0.url!.query! }).count, bench.network.questions.count)

        // A new stream asks again, so it is refused what the name means now.
        let error = await thrown { try await bench.open(bench.endpoint("http://pi.local:8765")) }
        XCTAssertEqual(error as? HubIdentityError, .wrongAddress(host: "pi.local"))
        XCTAssertEqual(bench.dialled.recorded, [])
    }

    func testTheMostTellingRefusalIsGivenForANameWithSeveralAddresses() async throws {
        let bench = Bench(
            [
                "10.0.0.1": .answers(404, ""), "10.0.0.2": .answers(401, ""), "10.0.0.3": .relay(to: "10.0.0.9"),
                "10.0.0.4": .hub(token: "another"), "10.0.0.6": .refusesConnections,
            ],
            names: FakeNames(["pi.local": ["10.0.0.1", "10.0.0.2", "10.0.0.3", "10.0.0.4", "10.0.0.6"]])
        )
        let error = await thrown { try await bench.read(bench.endpoint("http://pi.local:8765")) }
        XCTAssertEqual(error as? HubIdentityError, .wrongAddress(host: "pi.local"))
        bench.assertNothingSecretWasSent()
    }

    func testAtMostEightAddressesAreAsked() async throws {
        let crowd = (1...12).map { "10.0.1.\($0)" }
        let bench = Bench(
            Dictionary(uniqueKeysWithValues: crowd.map { ($0, .answers(404, "")) }),
            names: FakeNames(["pi.local": crowd])
        )
        _ = await thrown { try await bench.read(bench.endpoint("http://pi.local:8765")) }
        XCTAssertEqual(bench.network.questions.count, 8)
    }

    func testIPv6AddressesAreAskedAndUsedInBrackets() async throws {
        // The hub writes its address its own way; the bytes are what count.
        let bench = Bench(
            ["fd00::50": .relay(to: "fd00:0:0::50")], names: FakeNames(["pi.local": ["fe80::1", "fd00::50"]])
        )
        try await bench.read(bench.endpoint("http://pi.local:8765"))
        try await bench.open(bench.endpoint("http://[FD00:0::50]:8765"))
        XCTAssertEqual(bench.network.others.first?.url?.absoluteString, "http://[fd00::50]:8765/v1/settings")
        XCTAssertEqual(bench.dialled.recorded.first?.url?.absoluteString, "ws://[fd00::50]:8765/v1/stream")
        XCTAssertFalse(bench.network.questions.contains { $0.url!.absoluteString.contains("fe80") })
    }

    func testPortEightyIsTheSameGivenOrNot() async throws {
        for text in ["http://10.0.0.5", "http://10.0.0.5:80"] {
            let bench = Bench(["10.0.0.5": .relay(to: "10.0.0.5", port: 80)])
            try await bench.read(bench.endpoint(text))
            XCTAssertEqual(bench.network.others.count, 1)
        }
    }

    func testANameWithNoAddressSaysSo() async throws {
        let bench = Bench([:])
        let error = await thrown { try await bench.read(bench.endpoint("http://pi.local:8765")) }
        XCTAssertEqual((error as? URLError)?.code, .cannotFindHost)
        XCTAssertEqual(error?.localizedDescription, "No address was found for pi.local.")
    }

    /// What a hub with no IPv6 does to a .local name.
    func testAnIPv6LookupThatNeverAnswersDoesNotDelayIPv4() async throws {
        let names = FakeNames(["pi.local": ["10.0.0.5"]], ipv6Delay: .seconds(4))
        let bench = Bench(["10.0.0.5": .hub(token: token)], names: names)
        let started = Date()
        try await bench.open(bench.endpoint("http://pi.local:8765"))
        XCTAssertLessThan(Date().timeIntervalSince(started), 1.5)
    }

    func testTheDeadlineCoversASlowLookup() async throws {
        let names = FakeNames(["pi.local": ["10.0.0.5"]], ipv4Delay: .seconds(4), ipv6Delay: .seconds(4))
        let bench = Bench(["10.0.0.5": .hub(token: token)], names: names)
        let started = Date()
        let error = await thrown { try await bench.open(bench.endpoint("http://pi.local:8765")) }
        XCTAssertEqual(error as? HubTransportError, .timedOut)
        XCTAssertLessThan(Date().timeIntervalSince(started), 3.5)
    }

    // MARK: Stopping

    func testCancellingDuringALookupReturnsAtOnceAsACancellation() async throws {
        let names = FakeNames(["pi.local": ["10.0.0.5"]], ipv4Delay: .seconds(4), ipv6Delay: .seconds(4))
        let bench = Bench(["10.0.0.5": .hub(token: token)], names: names)
        let endpoint = bench.endpoint("http://pi.local:8765")
        let calls: [@Sendable () async throws -> Void] = [
            { try await bench.read(endpoint) }, { try await bench.open(endpoint) },
        ]
        for call in calls {
            let task = Task { await thrown(by: call) }
            try await Task.sleep(for: .milliseconds(100))
            let started = Date()
            task.cancel()
            let error = await task.value
            XCTAssertTrue(error is CancellationError, "\(String(describing: error))")
            XCTAssertLessThan(Date().timeIntervalSince(started), 1)
        }
    }

    func testStoppingTheStreamClientDuringALookupReturnsAtOnce() async throws {
        let names = FakeNames(["pi.local": ["10.0.0.5"]], ipv4Delay: .seconds(4), ipv6Delay: .seconds(4))
        let bench = Bench(["10.0.0.5": .hub(token: token)], names: names)
        let client = HubClient(
            endpoints: [bench.endpoint("http://pi.local:8765")], auth: auth, transport: bench.stream
        )
        await client.start()
        try await Task.sleep(for: .milliseconds(100))
        let started = Date()
        await client.stop()
        XCTAssertLessThan(Date().timeIntervalSince(started), 1)
        XCTAssertEqual(bench.dialled.recorded, [])
    }

    /// Opening an address that has since been replaced would leave the client
    /// connected to it.
    func testNewAddressesDuringACheckAreUsedAtOnce() async throws {
        let bench = Bench(["10.0.0.7": .silent, "10.0.0.5": .hub(token: token)])
        let wanted = bench.endpoint(address)
        let client = HubClient(
            endpoints: [bench.endpoint("http://10.0.0.7:8765")], auth: auth, transport: bench.stream,
            sleep: { _ in try await Task.sleep(for: .milliseconds(1)) }, jitter: { 0 }
        )
        let log = EventLog(client)
        await client.start()
        try await Task.sleep(for: .milliseconds(100))
        let started = Date()
        await client.updateEndpoints([wanted])
        let seen = await log.wait(for: { if case .connected(wanted) = $0 { return true } else { return false } })
        XCTAssertTrue(seen)
        XCTAssertLessThan(Date().timeIntervalSince(started), 1.5)
        await client.stop()
        XCTAssertEqual(bench.dialled.recorded.map { $0.url?.host }, ["10.0.0.5"])
    }

    // MARK: How long a check lasts

    func testRequestsReuseACheckForTenSecondsAndStreamsNever() async throws {
        let bench = Bench(["10.0.0.5": .hub(token: token)])
        let endpoint = bench.endpoint(address)
        try await bench.read(endpoint)
        bench.clock.advance(.seconds(10))
        try await bench.read(endpoint)
        XCTAssertEqual(bench.network.questions.count, 1)
        bench.clock.advance(.milliseconds(1))
        try await bench.read(endpoint)
        XCTAssertEqual(bench.network.questions.count, 2)
        try await bench.open(endpoint)
        try await bench.open(endpoint)
        XCTAssertEqual(bench.network.questions.count, 4)
    }

    func testAPassIsForOneTokenAndOnePort() async throws {
        let bench = Bench(["10.0.0.5": .hub(token: token)])
        try await bench.read(bench.endpoint(address))
        try await bench.read(bench.endpoint("http://10.0.0.5:8766"))
        XCTAssertEqual(bench.network.questions.count, 2)
        let other = HubAdminClient(
            endpoint: bench.endpoint(address), auth: HubAuth(token: "another"), transport: bench.http
        )
        let error = await thrown { _ = try await other.settings() }
        XCTAssertEqual(error as? HubIdentityError, .wrongToken(host: "10.0.0.5"))
    }

    func testANetworkChangeA401AndAFailureEachEndAPass() async throws {
        let bench = Bench(["10.0.0.5": .hub(token: token)])
        let endpoint = bench.endpoint(address)
        try await bench.read(endpoint)
        bench.prover.networkChanged()
        try await bench.read(endpoint)
        XCTAssertEqual(bench.network.questions.count, 2)

        bench.network.answer(with: 401)
        _ = await thrown { try await bench.read(endpoint) }
        bench.network.answer(with: 200)
        try await bench.read(endpoint)
        XCTAssertEqual(bench.network.questions.count, 3)

        bench.network.put(.refusesConnections, at: "10.0.0.5")
        let failed = await thrown { try await bench.read(endpoint) }
        XCTAssertEqual((failed as? URLError)?.code, .cannotConnectToHost)
        XCTAssertEqual(bench.network.questions.count, 3)
        bench.network.put(.hub(token: token), at: "10.0.0.5")
        try await bench.read(endpoint)
        XCTAssertEqual(bench.network.questions.count, 4)
    }

    /// Home when it asked, somewhere else when it would have sent: the device
    /// slept, or the network was swapped, between the two.
    func testAPassThatIsStaleByTheTimeOfSendingIsNotUsed() async throws {
        for wokeUpLater in [false, true] {
            for isStream in [false, true] {
                let bench = Bench(["10.0.0.5": .hub(token: token)])
                let endpoint = bench.endpoint(address)
                bench.network.beforeNextProofArrives { [network = bench.network, clock = bench.clock, prover = bench.prover] in
                    network.put(.answers(401, ""), at: "10.0.0.5")
                    if wokeUpLater { clock.advance(.seconds(3600)) } else { prover.networkChanged() }
                }
                let error = await thrown {
                    if isStream { try await bench.open(endpoint) } else { try await bench.read(endpoint) }
                }
                XCTAssertEqual(error as? HubIdentityError, .tooOld(host: "10.0.0.5"))
                XCTAssertEqual(bench.network.questions.count, 2)
                bench.assertNothingSecretWasSent()
            }
        }
    }

    func testStillHomeAfterANetworkChangeDuringTheCheckIsCheckedAgainAndUsed() async throws {
        let bench = Bench(["10.0.0.5": .hub(token: token)])
        bench.network.beforeNextProofArrives { [prover = bench.prover] in prover.networkChanged() }
        try await bench.read(bench.endpoint(address))
        XCTAssertEqual(bench.network.questions.count, 2)
        XCTAssertEqual(bench.network.others.count, 1)
    }

    func testTenRequestsAtOnceMakeOneCheckAndCancellingOneLeavesTheRest() async throws {
        let bench = Bench(["10.0.0.5": .hub(token: token)], delay: .milliseconds(200))
        let endpoint = bench.endpoint(address)
        let tasks = (0..<10).map { _ in Task { await thrown { try await bench.read(endpoint) } } }
        try await Task.sleep(for: .milliseconds(80))
        tasks[0].cancel()
        let first = await tasks[0].value
        XCTAssertTrue(first is CancellationError, "\(String(describing: first))")
        for task in tasks.dropFirst() {
            let error = await task.value
            XCTAssertNil(error)
        }
        XCTAssertEqual(bench.network.questions.count, 1)
        XCTAssertEqual(bench.network.others.count, 9)
    }

    // MARK: For the apps' own tests

    func testAnAppCanPutTheCheckInFrontOfItsOwnRequests() async throws {
        let network = FakeNetwork(["10.0.0.5": .hub(token: token)])
        let transport = HubProvingTransport(wrapping: network) { name in
            name == "pi.local" ? ["10.0.0.5"] : []
        }
        var request = URLRequest(url: URL(string: "http://pi.local:8765/v1/tariff?a=b")!)
        for (name, value) in auth.headers(for: .lan) {
            request.setValue(value, forHTTPHeaderField: name)
        }
        _ = try await transport.fetch(request)
        XCTAssertEqual(network.others.map { $0.url?.absoluteString }, ["http://10.0.0.5:8765/v1/tariff?a=b"])

        network.put(.answers(404, ""), at: "10.0.0.5")
        let fresh = HubProvingTransport(wrapping: network) { _ in ["10.0.0.5"] }
        let error = await thrown { _ = try await fresh.fetch(request) }
        XCTAssertEqual(error as? HubIdentityError, .notProven(host: "pi.local"))
        XCTAssertEqual(network.others.count, 1)
    }

    func testTheSystemLooksUpNames() async throws {
        let addresses = try await HubProver.systemLookup("localhost", .ipv4)
        XCTAssertEqual(addresses, [HubAddress("127.0.0.1")])
        let none = try await HubProver.systemLookup("no-such-host.invalid", .ipv4)
        XCTAssertEqual(none, [])
    }
}
