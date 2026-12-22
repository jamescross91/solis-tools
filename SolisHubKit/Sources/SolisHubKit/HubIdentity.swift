import CryptoKit
import Foundation

/// Why the hub's token was not sent to an address. The host is the one asked
/// for, as typed. An address that did not answer at all is not one of these:
/// that is the connection's own error, as it always was.
public enum HubIdentityError: Error, LocalizedError, Sendable, Equatable {
    /// Something answered, but not with a proof.
    case notProven(host: String)
    /// A real hub made the proof, for another address: whatever is here passed
    /// the question on.
    case wrongAddress(host: String)
    /// The proof was made with another token, or made up.
    case wrongToken(host: String)
    /// A hub from before the proof this needs, or something posing as one.
    case tooOld(host: String)

    public var errorDescription: String? {
        switch self {
        case let .notProven(host):
            "\(host) did not prove it is your hub, so the token was not sent. Away from home this is "
                + "expected. At home, enter the hub's own address, or its https address if it is in a "
                + "container or behind a proxy."
        case let .wrongAddress(host):
            "\(host) passed the check on to a hub at another address, so the token was not sent. If "
                + "your hub runs in a container or behind port forwarding, use its https address. "
                + "Otherwise do not trust this network."
        case let .wrongToken(host):
            "The hub at \(host) does not hold this access token, so it was not sent. Check the token. "
                + "If it is right, this is not your hub."
        case let .tooOld(host):
            "The hub at \(host) is too old to prove it is yours, so the token was not sent. Update the "
                + "hub, or use its https address."
        }
    }

    /// Several addresses can each refuse for a reason of their own; the higher
    /// one says more about what is wrong.
    var telling: Int {
        switch self {
        case .wrongAddress: 3
        case .wrongToken: 2
        case .tooOld: 1
        case .notProven: 0
        }
    }
}

/// What a hub answers at GET /v1/identity to show that it holds this client's
/// token, without either side sending it. HubProver asks; this knows what a
/// right answer is.
public enum HubIdentity {
    /// Version 1 says only that some hub with the token saw the nonce, so
    /// anything between can pass it on. A hub that knows version 2 gives it
    /// only for the 32-digit nonces that older clients send.
    public static func proof(token: String, nonce: String) -> String {
        code("solis-hub-identity:\(nonce)", token: token)
    }

    /// Version 2 covers the address and port the hub's own socket accepted the
    /// question on, so passing it on gives a proof for the wrong address.
    public static func proof(token: String, nonce: String, address: String, port: Int) -> String {
        code("solis-hub-identity-v2\n\(nonce)\n\(address)\n\(port)", token: token)
    }

    private static func code(_ message: String, token: String) -> String {
        let key = SymmetricKey(data: Data(token.utf8))
        let code = HMAC<SHA256>.authenticationCode(for: Data(message.utf8), using: key)
        return code.map { String(format: "%02x", $0) }.joined()
    }

    /// 64 digits, where every client before version 2 sent 32. An updated hub
    /// gives a nonce this long no version 1 proof, so removing the version 2
    /// one from its answer leaves nothing that would pass.
    static func randomNonce() -> String {
        var generator = SystemRandomNumberGenerator()
        return (0..<32).map { _ in String(format: "%02x", UInt8.random(in: 0...255, using: &generator)) }
            .joined()
    }

    struct Question {
        let nonce: String
        /// As the person gave it, for the error.
        let host: String
        let address: HubAddress
        let port: Int
        let token: String
        /// Found on the network rather than typed, so version 1 will not do.
        let isDiscovered: Bool
    }

    private struct Answer: Decodable {
        struct Version2: Decodable {
            let address: String
            let port: Int
            let proof: String
        }

        let proof: String?
        let hasVersion2: Bool
        let version2: Version2?

        private enum CodingKeys: String, CodingKey {
            case proof
            case version2 = "v2"
        }

        init(from decoder: any Decoder) throws {
            let container = try decoder.container(keyedBy: CodingKeys.self)
            proof = try? container.decode(String.self, forKey: .proof)
            // One that is there but unreadable must not pass for one that is not.
            hasVersion2 = container.contains(.version2)
            version2 = try? container.decode(Version2.self, forKey: .version2)
        }
    }

    /// Throws unless the answer proves that the hub at the address asked holds
    /// the token.
    static func check(_ data: Data, status: Int, for question: Question) throws {
        let host = question.host
        // From a hub older than this route, or from anything that would like
        // to be taken for one.
        if status == 401 { throw HubIdentityError.tooOld(host: host) }
        guard status == 200, let answer = try? JSONDecoder().decode(Answer.self, from: data) else {
            throw HubIdentityError.notProven(host: host)
        }
        if answer.hasVersion2 {
            guard let claim = answer.version2,
                  (2...45).contains(claim.address.utf8.count),
                  claim.address.utf8.allSatisfy({ Array("0123456789abcdef.:".utf8).contains($0) }),
                  let address = HubAddress(claim.address),
                  (1...65535).contains(claim.port)
            else { throw HubIdentityError.notProven(host: host) }
            let expected = proof(
                token: question.token, nonce: question.nonce, address: claim.address, port: claim.port
            )
            guard claim.proof == expected else { throw HubIdentityError.wrongToken(host: host) }
            guard address == question.address, claim.port == question.port else {
                throw HubIdentityError.wrongAddress(host: host)
            }
            return
        }
        guard let given = answer.proof else { throw HubIdentityError.notProven(host: host) }
        guard given == proof(token: question.token, nonce: question.nonce) else {
            throw HubIdentityError.wrongToken(host: host)
        }
        guard !question.isDiscovered else { throw HubIdentityError.tooOld(host: host) }
    }
}
