import Foundation

/// A numeric IP address, compared by its bytes: one IPv6 address can be
/// written many ways. An IPv4 address in its IPv6 form
/// is the IPv4 one.
struct HubAddress: Hashable, Sendable {
    enum Family: Sendable, CaseIterable {
        case ipv4
        case ipv6
    }

    private let bytes: [UInt8]

    /// Nil for anything but four or sixteen bytes, and for a link-local IPv6
    /// address, which means nothing without its interface.
    init?(bytes: [UInt8]) {
        switch bytes.count {
        case 4:
            self.bytes = bytes
        case 16 where bytes[0] == 0xfe && bytes[1] & 0xc0 == 0x80:
            return nil
        case 16 where bytes.prefix(10).allSatisfy({ $0 == 0 }) && bytes[10] == 0xff && bytes[11] == 0xff:
            self.bytes = Array(bytes.suffix(4))
        case 16:
            self.bytes = bytes
        default:
            return nil
        }
    }

    /// Nil when the text is a name, or not an address at all.
    init?(_ text: String) {
        var parsed = [UInt8](repeating: 0, count: 16)
        if inet_pton(AF_INET, text, &parsed) == 1 {
            self.init(bytes: Array(parsed.prefix(4)))
        } else if inet_pton(AF_INET6, text, &parsed) == 1 {
            self.init(bytes: parsed)
        } else {
            return nil
        }
    }

    /// As it goes in a URL: IPv6 in brackets.
    var urlHost: String {
        guard bytes.count == 16 else { return bytes.map { String($0) }.joined(separator: ".") }
        let text = withUnsafeTemporaryAllocation(of: CChar.self, capacity: Int(INET6_ADDRSTRLEN)) { buffer in
            inet_ntop(AF_INET6, bytes, buffer.baseAddress, socklen_t(buffer.count)).map { String(cString: $0) }
        }
        return "[\(text ?? "::")]"
    }

    /// The same request aimed at this address. Built from its parts rather than
    /// by editing the URL, so nothing else that was in it, such as a user name,
    /// comes along.
    func url(inPlaceOfTheHostIn url: URL) -> URL? {
        guard let components = URLComponents(url: url, resolvingAgainstBaseURL: true),
              let scheme = components.scheme
        else { return nil }
        let query = components.percentEncodedQuery.map { "?\($0)" } ?? ""
        return URL(
            string: "\(scheme)://\(urlHost):\(url.port ?? 80)\(components.percentEncodedPath)\(query)"
        )
    }

    /// The addresses of one kind that a name has, empty when it has none. Blocks
    /// for as long as the system takes, and nothing can hurry it.
    static func lookUp(_ host: String, _ family: Family) -> [HubAddress] {
        var hints = addrinfo()
        hints.ai_family = family == .ipv4 ? AF_INET : AF_INET6
        hints.ai_protocol = Int32(IPPROTO_TCP)
        var list: UnsafeMutablePointer<addrinfo>?
        guard getaddrinfo(host, nil, &hints, &list) == 0 else { return [] }
        defer { freeaddrinfo(list) }
        var found: [HubAddress] = []
        var next = list
        while let entry = next?.pointee {
            next = entry.ai_next
            guard let socketAddress = entry.ai_addr.map({ UnsafeRawPointer($0) }) else { continue }
            let bytes: [UInt8]
            switch entry.ai_family {
            case AF_INET:
                bytes = withUnsafeBytes(of: socketAddress.load(as: sockaddr_in.self).sin_addr) { Array($0) }
            case AF_INET6:
                bytes = withUnsafeBytes(of: socketAddress.load(as: sockaddr_in6.self).sin6_addr) { Array($0) }
            default:
                continue
            }
            if let address = HubAddress(bytes: bytes), !found.contains(address) {
                found.append(address)
            }
        }
        return found
    }
}
