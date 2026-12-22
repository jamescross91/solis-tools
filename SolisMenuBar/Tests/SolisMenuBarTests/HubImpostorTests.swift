import Foundation
import SolisHubKit
import XCTest

@testable import SolisMenuBar

private let token = "a-token-for-the-hub-0123456789abcdef"

/// Something at the hub's home address that is not the hub, behind the kit's
/// check, with the real hub at its public address.
private final class ImpostorAtHome: HubHTTPTransport, @unchecked Sendable {
    private let lock = NSLock()
    private var requests: [URLRequest] = []

    var overHttp: [URLRequest] {
        lock.withLock { requests.filter { $0.url?.scheme == "http" } }
    }

    var overHttps: [URLRequest] {
        lock.withLock { requests.filter { $0.url?.scheme == "https" } }
    }

    func fetch(_ request: URLRequest) async throws -> (Data, HTTPURLResponse) {
        lock.withLock { requests.append(request) }
        let isHub = request.url?.scheme == "https"
        let response = HTTPURLResponse(
            url: request.url!, statusCode: isHub ? 200 : 404, httpVersion: nil, headerFields: nil
        )!
        let body = request.url?.path == "/v1/status" ? Self.status : HubsTransport.state
        return (Data((isHub ? body : "").utf8), response)
    }

    private static let status = """
        {"hub_version": "0.11.0", "hub_protocol_version": 1, "hub_id": "hub-1",
         "poller": {"state": "running", "since": null, "restarts": 0, "last_exit_code": null,
                    "next_attempt_at": null}, "clients": 1, "envelope_age_s": 1.5}
        """

    func assertGivenNothing(line: UInt = #line) {
        XCTAssertFalse(overHttp.isEmpty, "never asked", line: line)
        for request in overHttp {
            XCTAssertEqual(request.url?.path, "/v1/identity", line: line)
            XCTAssertNil(request.httpBody, line: line)
            XCTAssertEqual(request.allHTTPHeaderFields ?? [:], [:], line: line)
        }
    }
}

/// Answers every request on a real socket with 401, as the cheapest impostor
/// would, and keeps what it was sent.
private final class ImpostorServer: @unchecked Sendable {
    let port: UInt16
    private let lock = NSLock()
    private var received = ""

    var everythingReceived: String { lock.withLock { received } }

    init() throws {
        // A client that stops while being answered must not end the tests.
        signal(SIGPIPE, SIG_IGN)
        let listener = socket(AF_INET, SOCK_STREAM, 0)
        var address = sockaddr_in()
        address.sin_family = sa_family_t(AF_INET)
        address.sin_addr.s_addr = inet_addr("127.0.0.1")
        var length = socklen_t(MemoryLayout<sockaddr_in>.size)
        let isListening = withUnsafeMutablePointer(to: &address) {
            $0.withMemoryRebound(to: sockaddr.self, capacity: 1) {
                bind(listener, $0, length) == 0 && listen(listener, 16) == 0
                    && getsockname(listener, $0, &length) == 0
            }
        }
        guard isListening else { throw XCTSkip("could not open a local listener") }
        port = UInt16(bigEndian: address.sin_port)
        Thread.detachNewThread { [self] in
            while true {
                let client = accept(listener, nil, nil)
                if client < 0 { return }
                var buffer = [UInt8](repeating: 0, count: 4096)
                let count = read(client, &buffer, buffer.count)
                lock.withLock { received += String(decoding: buffer.prefix(max(0, count)), as: UTF8.self) }
                let answer = Array("HTTP/1.1 401 Unauthorized\r\nContent-Length: 0\r\nConnection: close\r\n\r\n".utf8)
                _ = write(client, answer, answer.count)
                close(client)
            }
        }
    }
}

/// The stream's real transport over http, and a hub that says hello over https.
private struct HubAwayFromHome: HubTransport {
    final class Socket: HubSocket, @unchecked Sendable {
        private let frames: AsyncStream<String>
        private let continuation: AsyncStream<String>.Continuation

        init() {
            (frames, continuation) = AsyncStream.makeStream(of: String.self)
            continuation.yield(
                #"{"type":"hello","hub_protocol_version":1,"hub_version":"0.11.0","stream_schema_version":2,"hub_id":""}"#
            )
        }

        func send(_ text: String) async throws {}

        func receive() async throws -> String {
            for await frame in frames { return frame }
            throw HubTransportError.closed(code: 1000, reason: nil)
        }

        func close() {
            continuation.finish()
        }
    }

    private let real = URLSessionHubTransport()

    func open(_ endpoint: HubEndpoint, headers: [String: String]) async throws -> any HubSocket {
        endpoint.kind == .remote ? Socket() : try await real.open(endpoint, headers: headers)
    }
}

@MainActor
final class HubImpostorTests: XCTestCase {
    private let home = "http://192.168.1.50:8765"
    private let away = "https://pi.tail1.ts.net"

    private func target(away: String?) -> HubAdminTarget {
        HubAdminTarget(
            connection: HubConnectionSettings(
                lanURL: URL(string: home), learnedRemoteURL: away.flatMap { URL(string: $0) }
            ),
            auth: HubAuth(token: token)
        )
    }

    func testTheSettingsFormGivesAnImpostorNothingAndSaysWhy() async {
        let impostor = ImpostorAtHome()
        let model = HubControlModel(transport: HubProvingTransport(wrapping: impostor))
        await model.targetChanged(to: target(away: nil))
        guard case let .failed(message) = model.loadState else { return XCTFail("\(model.loadState)") }
        XCTAssertTrue(message.contains("192.168.1.50 did not prove it is your hub"), message)
        impostor.assertGivenNothing()
    }

    func testTheSettingsFormAndTheSignInsUseTheLearnedAddressInstead() async {
        let impostor = ImpostorAtHome()
        let model = HubControlModel(transport: HubProvingTransport(wrapping: impostor))
        let target = target(away: away)
        await model.targetChanged(to: target)
        XCTAssertEqual(model.loadState, .loaded)
        model.hypervoltEmail = "me@example.com"
        model.hypervoltPassword = "pa55"
        await model.signInToHypervolt(for: target)
        model.octopusAPIKey = "sk_live_abc"
        await model.signInToOctopus(for: target)
        await model.apply(for: target)
        impostor.assertGivenNothing()
        XCTAssertEqual(impostor.overHttps.map(\.url?.host), Array(repeating: "pi.tail1.ts.net", count: 4))
    }

    func testTestConnectionGivesAnImpostorNothing() async throws {
        for learned in [nil, away] {
            let impostor = ImpostorAtHome()
            let defaults = try temporaryDefaults(prefix: "impostor")
            let model = HubSettingsModel(
                defaults: defaults, credentials: HubCredentials(service: "solis-tools.tests.impostor"),
                transport: HubProvingTransport(wrapping: impostor)
            )
            model.addressText = learned ?? ""
            model.lanText = "192.168.1.50"
            model.token = token
            model.testConnection()
            while model.testState == .running {
                try await Task.sleep(for: .milliseconds(5))
            }
            switch model.testState {
            case let .succeeded(message):
                XCTAssertEqual(learned, away)
                XCTAssertTrue(message.contains("remote address"), message)
            case let .failed(message):
                XCTAssertNil(learned)
                XCTAssertTrue(message.contains("192.168.1.50 did not prove it is your hub"), message)
            default:
                XCTFail("\(model.testState)")
            }
            impostor.assertGivenNothing()
        }
    }

    /// Nil if it has not come after a while. Without the check on the hub it
    /// never comes, and a test that hangs does not say so.
    private func first<Found>(
        from source: HubSource, _ find: (HubLinkInfo) -> Found?
    ) async -> Found? {
        let patience = Task {
            try await Task.sleep(for: .seconds(20))
            _ = await source.stop()
        }
        defer { patience.cancel() }
        for await event in source.events {
            if case let .hubLink(link) = event, let found = find(link) { return found }
        }
        return nil
    }

    func testTheDashboardGivesAnImpostorNothingAndSaysWhy() async throws {
        let impostor = try ImpostorServer()
        let source = HubSource(
            settings: HubSourceSettings(
                connection: HubConnectionSettings(lanURL: URL(string: "http://127.0.0.1:\(impostor.port)")),
                auth: HubAuth(token: token)
            )
        )
        source.start()
        let reason = await first(from: source) { link -> String? in
            // No address is known until the source has looked at the network.
            link.disconnectReason.flatMap { $0.contains("127.0.0.1") ? $0 : nil }
        }
        _ = await source.stop()
        XCTAssertTrue(reason?.contains("is too old to prove it is yours") ?? false, reason ?? "nothing")
        XCTAssertTrue(impostor.everythingReceived.contains("GET /v1/identity"))
        XCTAssertFalse(impostor.everythingReceived.contains(token))
        XCTAssertFalse(impostor.everythingReceived.contains("/v1/stream"))
    }

    func testTheDashboardUsesTheLearnedAddressInstead() async throws {
        let impostor = try ImpostorServer()
        let history = ImpostorAtHome()
        let source = HubSource(
            settings: HubSourceSettings(
                connection: HubConnectionSettings(
                    lanURL: URL(string: "http://127.0.0.1:\(impostor.port)"), learnedRemoteURL: URL(string: away)
                ),
                auth: HubAuth(token: token)
            ),
            transport: HubAwayFromHome(),
            historyTransport: HubProvingTransport(wrapping: history)
        )
        source.start()
        let connected = await first(from: source) { $0.isConnected ? $0 : nil }
        XCTAssertEqual(connected?.endpointKind, .remote)
        _ = await source.stop()
        XCTAssertTrue(impostor.everythingReceived.contains("GET /v1/identity"))
        XCTAssertFalse(impostor.everythingReceived.contains(token))
        XCTAssertEqual(history.overHttp, [])
    }
}
