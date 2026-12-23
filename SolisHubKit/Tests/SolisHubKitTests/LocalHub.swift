import CryptoKit
import Foundation
import XCTest
@testable import SolisHubKit

/// A hub, or something else, on a real socket on this machine. It answers
/// GET /v1/identity as told, then sends one text frame to a WebSocket and a
/// short JSON answer to anything else, and keeps every request it was sent.
final class LocalHub: @unchecked Sendable {
    enum Identity {
        case hub(token: String)
        /// Any answer at all, as it goes on the wire.
        case raw(String)
    }

    let port: UInt16
    private let identity: Identity
    private let answer: String?
    private let lock = NSLock()
    private var received: [String] = []

    /// `answer` replaces everything but the identity answer.
    init(_ identity: Identity, answer: String? = nil) throws {
        self.identity = identity
        self.answer = answer
        // The client closes mid-handshake on purpose, so a write can hit a
        // closed socket; without this it kills the whole test process.
        signal(SIGPIPE, SIG_IGN)
        let fd = socket(AF_INET, SOCK_STREAM, 0)
        var address = sockaddr_in()
        address.sin_family = sa_family_t(AF_INET)
        address.sin_addr.s_addr = inet_addr("127.0.0.1")
        address.sin_port = 0
        let bound = withUnsafePointer(to: &address) {
            $0.withMemoryRebound(to: sockaddr.self, capacity: 1) {
                bind(fd, $0, socklen_t(MemoryLayout<sockaddr_in>.size))
            }
        }
        guard bound == 0, listen(fd, 16) == 0 else {
            Darwin.close(fd)
            throw XCTSkip("could not open a local listener")
        }
        var assigned = sockaddr_in()
        var length = socklen_t(MemoryLayout<sockaddr_in>.size)
        _ = withUnsafeMutablePointer(to: &assigned) {
            $0.withMemoryRebound(to: sockaddr.self, capacity: 1) {
                getsockname(fd, $0, &length)
            }
        }
        port = UInt16(bigEndian: assigned.sin_port)
        // Listens until the tests are over: closing it would free its number
        // for the next one while this thread may still be about to use it.
        Thread.detachNewThread { [self] in
            while true {
                let client = Darwin.accept(fd, nil, nil)
                if client < 0 { return }
                Thread.detachNewThread { [self] in
                    serve(client)
                    Darwin.close(client)
                }
            }
        }
    }

    /// Each request's first line and headers, and its body.
    var requests: [String] {
        lock.withLock { received }
    }

    /// The requests that were not the question a stranger may be asked.
    var beyondIdentity: [String] {
        requests.filter { !$0.hasPrefix("GET /v1/identity?") }
    }

    private func serve(_ client: Int32) {
        var request = Data()
        var byte: UInt8 = 0
        while !request.suffix(4).elementsEqual([13, 10, 13, 10]) {
            guard read(client, &byte, 1) == 1 else { return }
            request.append(byte)
        }
        let text = String(decoding: request, as: UTF8.self)
        lock.withLock { received.append(text) }
        if text.hasPrefix("GET /v1/identity?nonce=") {
            write(identityAnswer(to: text), to: client)
            return
        }
        if let answer {
            write(answer, to: client)
            return
        }
        guard let line = text.split(separator: "\r\n").first(where: {
            $0.lowercased().hasPrefix("sec-websocket-key:")
        }) else {
            write(Self.response(200, "[]"), to: client)
            return
        }
        let key = line.split(separator: ":", maxSplits: 1)[1].trimmingCharacters(in: .whitespaces)
        let digest = Insecure.SHA1.hash(
            data: Data((key + "258EAFA5-E914-47DA-95CA-C5AB0DC85B11").utf8)
        )
        let accept = Data(digest).base64EncodedString()
        write(
            "HTTP/1.1 101 Switching Protocols\r\nUpgrade: websocket\r\n"
                + "Connection: Upgrade\r\nSec-WebSocket-Accept: \(accept)\r\n\r\n",
            to: client
        )
        let payload = Array("hello".utf8)
        let frame = [0x81, UInt8(payload.count)] + payload
        _ = frame.withUnsafeBufferPointer { Darwin.write(client, $0.baseAddress, $0.count) }
        // Hold the connection open: the client decides when it ends.
        Thread.sleep(forTimeInterval: 5)
    }

    private func identityAnswer(to request: String) -> String {
        switch identity {
        case let .raw(text):
            return text
        case let .hub(token):
            let nonce = String(request.dropFirst("GET /v1/identity?nonce=".count).prefix { $0 != " " })
            let proof = HubIdentity.proof(token: token, nonce: nonce, address: "127.0.0.1", port: Int(port))
            return Self.response(
                200, #"{"hub_id":"h","v2":{"address":"127.0.0.1","port":\#(port),"proof":"\#(proof)"}}"#
            )
        }
    }

    static func response(_ status: Int, _ body: String, headers: String = "") -> String {
        "HTTP/1.1 \(status) Status\r\nContent-Length: \(body.utf8.count)\r\nConnection: close\r\n"
            + "\(headers)\r\n\(body)"
    }

    private func write(_ text: String, to client: Int32) {
        _ = Array(text.utf8).withUnsafeBufferPointer { Darwin.write(client, $0.baseAddress, $0.count) }
    }
}
