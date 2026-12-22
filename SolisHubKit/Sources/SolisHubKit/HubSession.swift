import Foundation

/// Refuses every redirect. URLSession would otherwise follow one and carry the
/// bearer token and Cloudflare headers to whatever host it names, so a hub
/// that answers with a redirect is reported as a failure instead.
final class RefuseRedirectsDelegate: NSObject, URLSessionTaskDelegate, @unchecked Sendable {
    func urlSession(
        _ session: URLSession,
        task: URLSessionTask,
        willPerformHTTPRedirection response: HTTPURLResponse,
        newRequest request: URLRequest,
        completionHandler: @escaping @Sendable (URLRequest?) -> Void
    ) {
        completionHandler(nil)
    }
}

/// The two URLSessions everything here sends by. The request says which, so no
/// caller can hand an http request to the one that would use a proxy.
///
/// A class so that the sessions can be invalidated when the last reference goes.
final class HubSessions: Sendable {
    private let secure = HubSession.make(HubSession.standard())
    private let direct = HubSession.make(HubSession.direct())

    deinit {
        // A session retains its delegate until it is invalidated.
        secure.finishTasksAndInvalidate()
        direct.finishTasksAndInvalidate()
    }

    func session(for request: URLRequest) -> URLSession {
        ["https", "wss"].contains(request.url?.scheme?.lowercased()) ? secure : direct
    }

    func data(for request: URLRequest) async throws -> (Data, HTTPURLResponse) {
        try await HubSession.data(for: request, in: session(for: request))
    }
}

/// How each of the two is made: one for https and one for http, which must
/// reach the very address that was checked.
enum HubSession {
    static func standard() -> URLSessionConfiguration {
        let configuration = URLSessionConfiguration.ephemeral
        // The callers own reconnection and their own timeouts; a session that
        // quietly waits for connectivity would hide an unreachable hub.
        configuration.waitsForConnectivity = false
        configuration.requestCachePolicy = .reloadIgnoringLocalCacheData
        // Each request carries its own deadline; this is only a backstop.
        configuration.timeoutIntervalForRequest = 60
        return configuration
    }

    /// Without a proxy. The network can set one, and one at home could fetch
    /// the real hub's proof and then be handed the token.
    static func direct() -> URLSessionConfiguration {
        let configuration = standard()
        configuration.connectionProxyDictionary = [:]
        return configuration
    }

    static func make(_ configuration: URLSessionConfiguration) -> URLSession {
        URLSession(configuration: configuration, delegate: RefuseRedirectsDelegate(), delegateQueue: nil)
    }

    static func data(
        for request: URLRequest, in session: URLSession
    ) async throws -> (Data, HTTPURLResponse) {
        let (data, response) = try await session.data(for: request)
        guard let http = response as? HTTPURLResponse else { throw HubHTTPError.invalidResponse }
        return (data, http)
    }
}
