import Foundation
import XCTest
@testable import SolisHubKit

final class HubTransportTests: XCTestCase {
    private let auth = HubAuth(token: "a-token-for-the-hub-on-this-machine")

    /// The address list changing while the first handshake is in flight is
    /// what Bonjour resolving the chosen hub does a few milliseconds after
    /// every launch. The client wedged on it for good, with no error and no
    /// retry, because the aborted receive never returned. Each delay lands the
    /// change at a different point of the handshake; every one must end in a
    /// result.
    func testChangingEndpointsDuringTheHandshakeStillReachesAResult() async throws {
        let server = try LocalHub(.hub(token: auth.token))
        let name = HubEndpoint(kind: .lan, baseURL: URL(string: "http://localhost:\(server.port)")!)
        let address = HubEndpoint(kind: .lan, baseURL: URL(string: "http://127.0.0.1:\(server.port)")!)

        for delayMicroseconds in [0, 500, 1_000, 2_000, 3_000, 4_000, 6_000, 10_000] {
            let client = HubClient(auth: auth)
            let outcome = Task { () -> Bool in
                var sawNoEndpoint = false
                for await event in client.events {
                    guard case let .disconnected(reason) = event else { continue }
                    if reason == .noEndpoint {
                        sawNoEndpoint = true
                        continue
                    }
                    return sawNoEndpoint
                }
                return false
            }
            await client.start()
            try await Task.sleep(nanoseconds: 100_000_000)
            await client.updateEndpoints([name])
            try await Task.sleep(nanoseconds: UInt64(delayMicroseconds) * 1_000)
            await client.updateEndpoints([address, name])

            let finished = await withTaskGroup(of: Bool.self) { group in
                group.addTask { await outcome.value }
                group.addTask {
                    try? await Task.sleep(nanoseconds: 6_000_000_000)
                    return false
                }
                let first = await group.next() ?? false
                group.cancelAll()
                return first
            }
            await client.stop()
            XCTAssertTrue(
                finished,
                "no result six seconds after the endpoints changed \(delayMicroseconds) µs into the handshake"
            )
            if !finished { return }
        }
    }

    /// Whatever URLSession does with a cancelled upgrade, close() itself must
    /// fail a receive that is waiting, so nothing above it can be left hanging.
    func testClosingDuringTheHandshakeNeverLeavesAReceivePending() async throws {
        let server = try LocalHub(.hub(token: auth.token))
        let endpoint = HubEndpoint(
            kind: .lan, baseURL: URL(string: "http://127.0.0.1:\(server.port)")!
        )
        let transport = URLSessionHubTransport()

        for delayMicroseconds in stride(from: 0, through: 12_000, by: 1_000) {
            let socket = try await transport.open(endpoint, headers: auth.headers(for: .lan))
            let receive = Task { () -> Void in
                _ = try? await socket.receive()
            }
            try await Task.sleep(nanoseconds: UInt64(delayMicroseconds) * 1_000)
            socket.close()

            let finished = await withTaskGroup(of: Bool.self) { group in
                group.addTask {
                    await receive.value
                    return true
                }
                group.addTask {
                    try? await Task.sleep(nanoseconds: 3_000_000_000)
                    return false
                }
                let first = await group.next() ?? false
                group.cancelAll()
                return first
            }
            XCTAssertTrue(
                finished,
                "receive() was still pending 3 s after close() at \(delayMicroseconds) µs"
            )
            if !finished { return }
        }
    }

    func testReceiveAfterCloseFailsImmediately() async throws {
        let server = try LocalHub(.hub(token: auth.token))
        let endpoint = HubEndpoint(
            kind: .lan, baseURL: URL(string: "http://127.0.0.1:\(server.port)")!
        )
        let socket = try await URLSessionHubTransport().open(endpoint, headers: auth.headers(for: .lan))
        socket.close()
        do {
            _ = try await socket.receive()
            XCTFail("receive() on a closed socket returned")
        } catch {
            // Any failure is right; what matters is that it does not suspend.
        }
    }

    // MARK: On real sockets, with the real sessions

    private func endpoint(_ hub: LocalHub, isDiscovered: Bool = false) -> HubEndpoint {
        HubEndpoint(
            kind: .lan, baseURL: URL(string: "http://127.0.0.1:\(hub.port)")!, requiresProof: isDiscovered
        )
    }

    func testAProvenHubIsSentTheTokenByBothTransports() async throws {
        let hub = try LocalHub(.hub(token: auth.token))
        for isDiscovered in [false, true] {
            let endpoint = endpoint(hub, isDiscovered: isDiscovered)
            let entries = try await HubHistoryClient(endpoint: endpoint, auth: auth)
                .samples(since: nil, resolution: .native)
            XCTAssertEqual(entries, [])
            let socket = try await URLSessionHubTransport().open(endpoint, headers: auth.headers(for: .lan))
            let first = try await socket.receive()
            XCTAssertEqual(first, "hello")
            socket.close()
        }
        XCTAssertEqual(hub.beyondIdentity.count, 4)
        XCTAssertTrue(hub.beyondIdentity.allSatisfy { $0.contains("Bearer \(auth.token)") })
    }

    /// The question is a stranger's business: nothing in it may be a secret.
    func testTheQuestionCarriesNothingButTheNonce() async throws {
        let hub = try LocalHub(.raw(LocalHub.response(404, "")))
        _ = try? await HubHistoryClient(endpoint: endpoint(hub), auth: auth).controlEvents(since: nil)
        let question = try XCTUnwrap(hub.requests.first)
        XCTAssertNotNil(question.range(
            of: "^GET /v1/identity\\?nonce=[0-9a-f]{64} HTTP/1.1\r\n", options: .regularExpression
        ))
        XCTAssertTrue(question.contains("Host: 127.0.0.1:\(hub.port)\r\n"), question)
        for forbidden in ["authorization", "cf-access", "cookie", auth.token] {
            XCTAssertFalse(question.lowercased().contains(forbidden), question)
        }
    }

    /// Following one would let anything here borrow the real hub's answer.
    func testARedirectedQuestionIsNotFollowed() async throws {
        let hub = try LocalHub(.hub(token: auth.token))
        let elsewhere = LocalHub.response(
            307, "", headers: "Location: http://127.0.0.1:\(hub.port)/v1/identity?nonce=00\r\n"
        )
        let impostor = try LocalHub(.raw(elsewhere))
        await assertRefusedByBoth(endpoint(impostor), .notProven(host: "127.0.0.1"))
        XCTAssertEqual(impostor.beyondIdentity, [])
        XCTAssertEqual(hub.requests, [])
    }

    func testARedirectAfterTheProofIsNotFollowed() async throws {
        let other = try LocalHub(.raw(""))
        let hub = try LocalHub(
            .hub(token: auth.token),
            answer: LocalHub.response(
                307, "", headers: "Location: http://127.0.0.1:\(other.port)/v1/history/samples\r\n"
            )
        )
        do {
            _ = try await HubHistoryClient(endpoint: endpoint(hub), auth: auth)
                .samples(since: nil, resolution: .native)
            XCTFail("a redirect was taken for an answer")
        } catch {
            XCTAssertEqual(error as? HubHTTPError, .status(307))
        }
        XCTAssertEqual(other.requests, [])
    }

    func testAnImpostorOnARealSocketGetsNothing() async throws {
        let impostor = try LocalHub(.raw(LocalHub.response(401, "")))
        await assertRefusedByBoth(endpoint(impostor), .tooOld(host: "127.0.0.1"))
        XCTAssertEqual(impostor.beyondIdentity, [])
    }

    private func assertRefusedByBoth(
        _ endpoint: HubEndpoint, _ expected: HubIdentityError, line: UInt = #line
    ) async {
        do {
            _ = try await HubHistoryClient(endpoint: endpoint, auth: auth)
                .samples(since: nil, resolution: .native)
            XCTFail("a request was sent", line: line)
        } catch {
            XCTAssertEqual(error as? HubIdentityError, expected, line: line)
        }
        do {
            _ = try await URLSessionHubTransport().open(endpoint, headers: auth.headers(for: .lan))
            XCTFail("a stream was opened", line: line)
        } catch {
            XCTAssertEqual(error as? HubIdentityError, expected, line: line)
        }
    }

    /// The network can set a proxy, which must never stand between the check
    /// and the hub.
    func testHttpUsesNoProxyAndHttpsKeepsTheSystems() {
        XCTAssertEqual(HubSession.direct().connectionProxyDictionary?.count, 0)
        XCTAssertNil(HubSession.standard().connectionProxyDictionary)
        let sessions = HubSessions()
        for (url, usesProxy) in [
            ("http://10.0.0.5:8765/", false), ("ws://10.0.0.5:8765/", false), ("HTTP://10.0.0.5/", false),
            ("https://hub.example.com/", true), ("wss://hub.example.com/", true),
        ] {
            let session = sessions.session(for: URLRequest(url: URL(string: url)!))
            XCTAssertEqual(session.configuration.connectionProxyDictionary == nil, usesProxy, url)
        }
    }

    /// The network an app is told has changed is the one its other clients
    /// proved the hub on.
    func testToldOfANetworkChangeTheNextRequestAsksAgain() async throws {
        XCTAssertTrue(HubProver.shared.isWatchingTheNetwork)
        let hub = try LocalHub(.hub(token: auth.token))
        let history = HubHistoryClient(endpoint: endpoint(hub), auth: auth)
        _ = try await history.samples(since: nil, resolution: .native)
        let before = hub.requests.count - hub.beyondIdentity.count
        await HubClient(endpoints: [], auth: auth).networkPathChanged()
        _ = try await history.samples(since: nil, resolution: .native)
        XCTAssertGreaterThan(hub.requests.count - hub.beyondIdentity.count, before)
    }
}
