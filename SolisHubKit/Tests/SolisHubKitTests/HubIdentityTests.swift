import XCTest

@testable import SolisHubKit

final class HubIdentityTests: XCTestCase {
    private let token = "example-token-0123456789abcdef0123456789ab"
    private let nonce = "00112233445566778899aabbccddeeff"

    func testVersion1MatchesTheHubsPython() {
        // hmac.new(token, b"solis-hub-identity:" + nonce, hashlib.sha256).hexdigest()
        XCTAssertEqual(
            HubIdentity.proof(token: "test-token-0123456789abcdef0123456789", nonce: nonce),
            "43ee03ed7292768998491ff1ba8d7b5c1de85ad945da92eec90089ef5866c8b3"
        )
        XCTAssertEqual(
            HubIdentity.proof(token: token, nonce: nonce),
            "beed064d2de69cb3a12c29bf4f73ba1d7394f031e7467c6d7ed6f9dddf08b625"
        )
        XCTAssertEqual(
            HubIdentity.proof(token: token, nonce: nonce + "f0e1d2c3b4a5968778695a4b3c2d1e0f"),
            "96220105f12e59287013002e80472d2a23828c1d767d0d2a6699492c887a8711"
        )
    }

    /// The hub's tests hold the same values.
    func testVersion2MatchesTheSharedVectors() {
        let other = "Zq3-_example_second_token_9f8e7d6c5b4a39281706"
        let second = "f0e1d2c3b4a5968778695a4b3c2d1e0f"
        let long = String(repeating: "0123456789abcdef", count: 8)
        let vectors: [(token: String, nonce: String, address: String, port: Int, proof: String)] = [
            (token, nonce, "192.168.1.50", 8765, "d335c2f2f6e9b26d49c6836155983aa2da0bc926461e9961e4461ea62b257f93"),
            (token, nonce, "192.168.1.51", 8765, "d447c6db00d7210c5c065249adeb05366df03119f6b4fb1c94c19611db4f63b4"),
            (token, nonce, "192.168.1.50", 8766, "568395f9329bc812c804ca4b45e6524efae48fd00b7556a4d4f71cf78c4cdfb1"),
            (token, second, "192.168.1.50", 8765, "fff3e78630dfd3604bf89b97443e476001c0ed78aa45cd04dd48a53d9556f732"),
            (other, nonce, "192.168.1.50", 8765, "9dbca42db5212d43efa41e961aa9abc6478bf394ec91d5d945e97ec7e2bc1aac"),
            (token, nonce, "100.101.102.103", 8765, "9b0d49fc9ae6fffc28c2ee793707ed8aff5e15180b9b37f47f4c031c0f626e6a"),
            (token, nonce, "127.0.0.1", 80, "42c130f1c62ac38261ac8ce4913bffe1ea958b6ad9107d68ec2ff7e3f3b47803"),
            (token, nonce, "fd00::50", 8765, "b0d0bd2db78376ed4b90cd000105b53e6076d8b54477b61b64c5eda938ba95cc"),
            (token, long, "2001:db8:1:2::50", 65535, "06928180f18b9e0d999a173045414f1b5d52e8f700a302d6c8783dbeb3cf2a11"),
            (token, nonce, "fd7a:115c:a1e0::1", 8765, "74ee937f1b0a9dafacdd7741ce77d7a151f5424a53f727885d97225203e2b94e"),
            (token, nonce + second, "192.168.1.50", 8765, "e8dc1fd6f0592d5cc316e472fe7cfa7ab4764c38b3a9a3557735a6a4b17e4efd"),
        ]
        for (number, vector) in vectors.enumerated() {
            XCTAssertEqual(
                HubIdentity.proof(
                    token: vector.token, nonce: vector.nonce, address: vector.address, port: vector.port
                ),
                vector.proof, "vector \(number + 1)"
            )
        }
    }

    /// The length is what tells an updated hub to give no version 1 proof.
    func testEachNonceIsFreshAndLongerThanAnyOlderClients() {
        let nonces = (0..<20).map { _ in HubIdentity.randomNonce() }
        XCTAssertEqual(Set(nonces).count, 20)
        for nonce in nonces {
            XCTAssertNotNil(nonce.range(of: "^[0-9a-f]{64}$", options: .regularExpression), nonce)
        }
    }

    func testAnAddressIsComparedByWhatItIsNotHowItIsWritten() {
        XCTAssertEqual(HubAddress("::ffff:192.168.1.50"), HubAddress("192.168.1.50"))
        XCTAssertEqual(HubAddress("FD00:0:0:0:0:0:0:50"), HubAddress("fd00::50"))
        XCTAssertNotEqual(HubAddress("fd00::50"), HubAddress("fd00::51"))
        XCTAssertNotEqual(HubAddress("::192.168.1.50"), HubAddress("192.168.1.50"))
        for unusable in ["fe80::1", "fe80::1%en0", "FEBF::1", "pi.local", "", "192.168.1", "192.168.1.50 "] {
            XCTAssertNil(HubAddress(unusable), unusable)
        }
    }

    func testAnAddressTakesTheHostsPlaceAndNothingElseComesAlong() throws {
        let cases = [
            ("http://me:secret@pi.local/v1/x?since=a%2Bb&kind=c#d", "192.168.1.50", "http://192.168.1.50:80/v1/x?since=a%2Bb&kind=c"),
            ("ws://pi.local:8765/v1/stream", "FD00:0::50", "ws://[fd00::50]:8765/v1/stream"),
            ("http://[::1]:8765/v1/status", "::1", "http://[::1]:8765/v1/status"),
        ]
        for (typed, address, expected) in cases {
            let url = try XCTUnwrap(HubAddress(address)).url(inPlaceOfTheHostIn: try XCTUnwrap(URL(string: typed)))
            XCTAssertEqual(url?.absoluteString, expected)
        }
    }

    func testOnlyBonjourResultsNeedTheStricterProofAndTheLearnedAddressComesLast() {
        let settings = HubConnectionSettings(
            lanURL: URL(string: "http://192.168.1.20:8765"),
            remoteURL: URL(string: "https://energy.example.com"),
            preferredHubID: "hub-1",
            learnedRemoteURL: URL(string: "https://pi.tail1.ts.net")
        )
        let candidates = HubEndpointSelector.candidates(
            settings: settings,
            discovered: [DiscoveredHub(name: "Hub", hubID: "hub-1", url: URL(string: "http://10.0.0.5:8765"))]
        )
        XCTAssertEqual(candidates.map(\.baseURL.absoluteString), [
            "http://10.0.0.5:8765", "http://192.168.1.20:8765",
            "https://energy.example.com", "https://pi.tail1.ts.net",
        ])
        XCTAssertEqual(candidates.map(\.requiresProof), [true, false, false, false])
    }

    func testOneAddressIsEnoughWhenItIsTheLearnedOne() {
        let settings = HubConnectionSettings(
            remoteURL: URL(string: "https://pi.tail1.ts.net"),
            learnedRemoteURL: URL(string: "https://pi.tail1.ts.net")
        )
        XCTAssertEqual(HubEndpointSelector.candidates(settings: settings, discovered: []).count, 1)
    }

    func testTheHelloCarriesThePublicAddress() throws {
        let text = #"{"type":"hello","hub_protocol_version":1,"hub_version":"0.9.0","stream_schema_version":2,"hub_id":"hub-1","public_url":"https://pi.tail1.ts.net","poller":null}"#
        guard case let .hello(hello) = try HubServerMessage.decode(text) else {
            return XCTFail("not a hello")
        }
        XCTAssertEqual(hello.publicUrl, "https://pi.tail1.ts.net")
        let older = #"{"type":"hello","hub_protocol_version":1,"hub_version":"0.8.0","stream_schema_version":2,"hub_id":"hub-1"}"#
        guard case let .hello(old) = try HubServerMessage.decode(older) else { return XCTFail("not a hello") }
        XCTAssertNil(old.publicUrl)
    }
}
