import Foundation

public enum HubHTTPError: Error, Equatable, LocalizedError {
    case status(Int)
    /// The hub refused the request and said why, as `{"error": "..."}`.
    case rejected(status: Int, message: String)
    case invalidResponse
    case decoding

    public var errorDescription: String? {
        switch self {
        case let .rejected(_, message):
            return message
        case let .status(code) where code == 401 || code == 403:
            return "The hub rejected the access token or Cloudflare Access credentials."
        case .status(429):
            return "The hub is rate limiting this client."
        case let .status(code):
            return "The hub answered HTTP \(code)."
        case .invalidResponse:
            return "The hub's answer was not an HTTP response."
        case .decoding:
            return "The hub's answer could not be read."
        }
    }
}

/// The seam between the HTTP calls and URLSession, for tests.
///
/// An app may also send requests of its own through one of these, for a route
/// this package has no client for. URLSessionHTTPTransport makes the hub prove
/// itself first, so such a request needs only `auth.headers(for:)` on it.
public protocol HubHTTPTransport: Sendable {
    /// For an address the person gave.
    func fetch(_ request: URLRequest) async throws -> (Data, HTTPURLResponse)
    /// For any endpoint. One found on the network has more to prove than one
    /// the person typed, and only the endpoint says which it is.
    func fetch(_ request: URLRequest, for endpoint: HubEndpoint) async throws -> (Data, HTTPURLResponse)
}

extension HubHTTPTransport {
    public func fetch(
        _ request: URLRequest, for endpoint: HubEndpoint
    ) async throws -> (Data, HTTPURLResponse) {
        try await fetch(request)
    }
}

/// Every request over http waits until the hub at that address has proved it
/// holds the request's bearer token, and is not sent if it does not; see
/// HubProver. It then throws a HubIdentityError.
///
/// A class rather than a struct so the sessions it owns can be invalidated
/// when the last reference goes; each history client builds one.
public final class URLSessionHTTPTransport: HubHTTPTransport {
    private let secure = HubSession.make(HubSession.standard())
    private let direct = HubSession.make(HubSession.direct())
    private let prover = HubProver.shared

    public init() {}

    deinit {
        // A session retains its delegate until it is invalidated.
        secure.finishTasksAndInvalidate()
        direct.finishTasksAndInvalidate()
    }

    public func fetch(_ request: URLRequest) async throws -> (Data, HTTPURLResponse) {
        try await fetch(request, isDiscovered: false)
    }

    public func fetch(
        _ request: URLRequest, for endpoint: HubEndpoint
    ) async throws -> (Data, HTTPURLResponse) {
        try await fetch(request, isDiscovered: endpoint.requiresProof)
    }

    private func fetch(
        _ request: URLRequest, isDiscovered: Bool
    ) async throws -> (Data, HTTPURLResponse) {
        try await prover.fetch(
            request, isDiscovered: isDiscovered,
            secure: { [secure] in try await HubSession.data(for: $0, in: secure) },
            direct: { [direct] in try await HubSession.data(for: $0, in: direct) }
        )
    }
}

/// The same check in front of another transport, so that a test can play a hub
/// or an impostor and see exactly what an app would have sent it.
public final class HubProvingTransport: HubHTTPTransport {
    private let wrapped: any HubHTTPTransport
    private let prover: HubProver

    /// `addresses` gives a name's numeric addresses in place of the system's
    /// lookup, which a test should not depend on.
    public convenience init(
        wrapping transport: any HubHTTPTransport,
        addresses: (@Sendable (String) async throws -> [String])? = nil
    ) {
        let ask: HubProver.Fetch = { try await transport.fetch($0) }
        guard let addresses else {
            self.init(wrapping: transport, prover: HubProver(ask: ask))
            return
        }
        self.init(wrapping: transport, prover: HubProver(ask: ask, lookUp: { host, family in
            // Everything at once: the addresses say themselves which kind they are.
            guard family == .ipv4 else { return [] }
            return try await addresses(host).compactMap { HubAddress($0) }
        }))
    }

    init(wrapping transport: any HubHTTPTransport, prover: HubProver) {
        wrapped = transport
        self.prover = prover
    }

    public func fetch(_ request: URLRequest) async throws -> (Data, HTTPURLResponse) {
        try await fetch(request, isDiscovered: false)
    }

    public func fetch(
        _ request: URLRequest, for endpoint: HubEndpoint
    ) async throws -> (Data, HTTPURLResponse) {
        try await fetch(request, isDiscovered: endpoint.requiresProof)
    }

    private func fetch(
        _ request: URLRequest, isDiscovered: Bool
    ) async throws -> (Data, HTTPURLResponse) {
        try await prover.fetch(
            request, isDiscovered: isDiscovered,
            secure: { [wrapped] in try await wrapped.fetch($0) },
            direct: { [wrapped] in try await wrapped.fetch($0) }
        )
    }
}

/// One authenticated GET against one endpoint, shared by the typed clients.
struct HubRESTCore: Sendable {
    let endpoint: HubEndpoint
    let auth: HubAuth
    let transport: any HubHTTPTransport
    let timeout: TimeInterval

    func get<T: Decodable>(
        _ path: String,
        query: [(name: String, value: String)] = [],
        as type: T.Type
    ) async throws -> T {
        var request = URLRequest(url: endpoint.httpURL(path: path, query: query))
        request.timeoutInterval = timeout
        request.cachePolicy = .reloadIgnoringLocalCacheData
        request.setValue("application/json", forHTTPHeaderField: "Accept")
        for (name, value) in auth.headers(for: endpoint.kind) {
            request.setValue(value, forHTTPHeaderField: name)
        }
        return try await perform(request, as: type)
    }

    /// A PUT or POST with a JSON body, for the settings and sign-in calls.
    func send<T: Decodable>(
        _ method: String,
        _ path: String,
        body: some Encodable,
        as type: T.Type
    ) async throws -> T {
        var request = URLRequest(url: endpoint.httpURL(path: path))
        request.httpMethod = method
        request.timeoutInterval = timeout
        request.cachePolicy = .reloadIgnoringLocalCacheData
        request.setValue("application/json", forHTTPHeaderField: "Accept")
        request.setValue("application/json", forHTTPHeaderField: "Content-Type")
        for (name, value) in auth.headers(for: endpoint.kind) {
            request.setValue(value, forHTTPHeaderField: name)
        }
        let encoder = JSONEncoder()
        encoder.keyEncodingStrategy = .convertToSnakeCase
        request.httpBody = try encoder.encode(body)
        return try await perform(request, as: type)
    }

    private struct Refusal: Decodable {
        let error: String
    }

    private func perform<T: Decodable>(_ request: URLRequest, as type: T.Type) async throws -> T {
        let (data, response) = try await transport.fetch(request, for: endpoint)
        guard response.statusCode == 200 else {
            // The hub explains a refused change; 401 and 429 carry no body and
            // keep their generic descriptions.
            if let refusal = try? JSONDecoder().decode(Refusal.self, from: data) {
                throw HubHTTPError.rejected(status: response.statusCode, message: refusal.error)
            }
            throw HubHTTPError.status(response.statusCode)
        }
        do {
            return try StreamDecoder.makeJSONDecoder().decode(type, from: data)
        } catch {
            throw HubHTTPError.decoding
        }
    }
}

public struct HubStatus: Decodable, Sendable, Equatable {
    public let hubVersion: String
    public let hubProtocolVersion: Int
    public let hubId: String
    public let poller: HubPollerStatus
    public let clients: Int
    public let envelopeAgeS: Double?
    public let publicUrl: String?
    /// Nil from a hub older than source reporting.
    public let sources: HubSources?
}

/// GET /v1/status: cheap, authenticated, and independent of the WebSocket,
/// which makes it the right call for "Test connection".
public struct HubStatusClient: Sendable {
    private let core: HubRESTCore

    public init(
        endpoint: HubEndpoint,
        auth: HubAuth,
        transport: any HubHTTPTransport = URLSessionHTTPTransport(),
        timeout: TimeInterval = 10
    ) {
        core = HubRESTCore(endpoint: endpoint, auth: auth, transport: transport, timeout: timeout)
    }

    public func status() async throws -> HubStatus {
        try await core.get("/v1/status", as: HubStatus.self)
    }
}

public struct HubConnectionTestResult: Sendable, Equatable {
    /// Which address answered, and so whether this was LAN or remote.
    public let endpoint: HubEndpoint
    public let status: HubStatus
}

public struct HubConnectionTestError: Error, LocalizedError, Sendable {
    public let attempts: [(endpoint: HubEndpoint, message: String)]

    public var errorDescription: String? {
        if attempts.isEmpty {
            return "No hub address to test. Enter a LAN or remote address, or pick a discovered hub."
        }
        return attempts
            .map { "\($0.endpoint.displayName): \($0.message)" }
            .joined(separator: "\n")
    }
}

public enum HubConnectionTester {
    /// Asks each candidate in order, with the same LAN-then-remote timeouts as
    /// the live connection, and reports the first to answer.
    public static func test(
        candidates: [HubEndpoint],
        auth: HubAuth,
        configuration: HubClientConfiguration = HubClientConfiguration(),
        transport: any HubHTTPTransport = URLSessionHTTPTransport()
    ) async throws -> HubConnectionTestResult {
        var attempts: [(endpoint: HubEndpoint, message: String)] = []
        for endpoint in candidates {
            let client = HubStatusClient(
                endpoint: endpoint,
                auth: auth,
                transport: transport,
                timeout: configuration.connectTimeout(for: endpoint.kind)
            )
            do {
                return HubConnectionTestResult(endpoint: endpoint, status: try await client.status())
            } catch {
                attempts.append((endpoint, error.localizedDescription))
            }
        }
        throw HubConnectionTestError(attempts: attempts)
    }
}
