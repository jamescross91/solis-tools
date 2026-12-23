import Foundation
import SolisHubKit
import XCTest

@testable import SolisMenuBar

@MainActor
final class HubAddressTests: XCTestCase {
    private var suite = ""
    private var defaults: UserDefaults!

    override func setUp() async throws {
        suite = "solis-address-tests-\(UUID().uuidString)"
        defaults = UserDefaults(suiteName: suite)
    }

    override func tearDown() async throws {
        defaults.removePersistentDomain(forName: suite)
    }

    /// The Keychain is never written here, only queried for a service that
    /// does not exist.
    private func model() -> HubSettingsModel {
        HubSettingsModel(defaults: defaults, credentials: HubCredentials(service: suite))
    }

    func testAnHttpsAddressIsTheRemoteOneAndAnythingElseTheLAN() {
        let remote = HubSettingsStore.compose(
            address: "https://pi.tail1.ts.net", lan: "", preferredHubID: "", learnedRemote: ""
        )
        XCTAssertEqual(remote.remoteURL?.absoluteString, "https://pi.tail1.ts.net")
        XCTAssertNil(remote.lanURL)
        let lan = HubSettingsStore.compose(
            address: "192.168.1.20", lan: "", preferredHubID: "", learnedRemote: ""
        )
        XCTAssertEqual(lan.lanURL?.absoluteString, "http://192.168.1.20:8765")
        XCTAssertNil(lan.remoteURL)
    }

    func testOneAddressThenTheHubFillsInTheRest() {
        defaults.set("https://pi.tail1.ts.net", forKey: HubSettingsStore.addressKey)
        XCTAssertNil(HubSettingsStore.connectionSettings(defaults).preferredHubID)
        XCTAssertTrue(HubSettingsStore.learn(hubID: "hub-1", publicURL: "https://pi.tail1.ts.net", defaults))
        let connection = HubSettingsStore.connectionSettings(defaults)
        XCTAssertEqual(connection.preferredHubID, "hub-1")
        XCTAssertEqual(connection.learnedRemoteURL?.absoluteString, "https://pi.tail1.ts.net")
        XCTAssertFalse(HubSettingsStore.learn(hubID: "hub-1", publicURL: "https://pi.tail1.ts.net", defaults))
    }

    func testALanOnlySetupLearnsWhereToGoAway() {
        defaults.set("raspberrypi.local", forKey: HubSettingsStore.addressKey)
        HubSettingsStore.learn(hubID: "hub-1", publicURL: "https://pi.tail1.ts.net", defaults)
        let candidates = HubEndpointSelector.candidates(
            settings: HubSettingsStore.connectionSettings(defaults), discovered: []
        )
        XCTAssertEqual(candidates.map(\.kind), [.lan, .remote])
        XCTAssertEqual(candidates.last?.baseURL.absoluteString, "https://pi.tail1.ts.net")
    }

    func testAPublicAddressThatIsNotHttpsIsNeverLearned() {
        HubSettingsStore.learn(hubID: "hub-1", publicURL: "http://pi.tail1.ts.net", defaults)
        XCTAssertNil(HubSettingsStore.connectionSettings(defaults).learnedRemoteURL)
    }

    /// The new hub's token would otherwise be sent to the old hub's public
    /// address whenever the new one could not be reached.
    func testAnotherHubsPublicAddressIsForgotten() {
        defaults.set("raspberrypi.local", forKey: HubSettingsStore.addressKey)
        HubSettingsStore.learn(hubID: "hub-1", publicURL: "https://pi.tail1.ts.net", defaults)
        // An older hub that never sends an address is still the same hub.
        HubSettingsStore.learn(hubID: "hub-1", publicURL: nil, defaults)
        let known = HubSettingsStore.connectionSettings(defaults)
        XCTAssertNotNil(known.learnedRemoteURL)
        XCTAssertEqual(HubSettingsStore.learned(known, hubID: "hub-1", publicURL: nil), known)

        let moved = HubSettingsStore.learned(known, hubID: "hub-2", publicURL: nil)
        XCTAssertEqual(moved.preferredHubID, "hub-2")
        XCTAssertNil(moved.learnedRemoteURL)
        HubSettingsStore.learn(hubID: "hub-2", publicURL: nil, defaults)
        XCTAssertNil(HubSettingsStore.connectionSettings(defaults).learnedRemoteURL)
    }

    /// Before the new hub has ever answered, its token is what tells it from
    /// the old one, already while the form is being filled in.
    func testANewTokenForgetsTheLearnedAddressAndANewAddressDoesNot() {
        defer { try? HubCredentials(service: suite).delete() }
        let form = model()
        form.addressText = "raspberrypi.local"
        form.token = "one"
        _ = form.save()
        HubSettingsStore.learn(hubID: "hub-1", publicURL: "https://pi.tail1.ts.net", defaults)
        form.preferredHubID = "hub-1"
        XCTAssertNotNil(form.connection.learnedRemoteURL)

        form.addressText = "raspberrypi.local:8765"
        XCTAssertNotNil(form.connection.learnedRemoteURL)
        form.token = "two"
        XCTAssertNil(form.connection.learnedRemoteURL)
        form.token = "one"
        XCTAssertNotNil(form.connection.learnedRemoteURL)
        // Clearing the choice names no other hub.
        form.clearChoice()
        XCTAssertNotNil(form.connection.learnedRemoteURL)
        form.preferredHubID = "hub-2"
        XCTAssertNil(form.connection.learnedRemoteURL)

        form.preferredHubID = "hub-1"
        form.token = "two"
        _ = form.save()
        XCTAssertNil(HubSettingsStore.connectionSettings(defaults).learnedRemoteURL)
    }

    func testTheTwoAddressSettingsKeepWorkingAndBecomeOneOnSave() {
        defaults.set("ws://raspberrypi.local:8765", forKey: HubSettingsStore.lanKey)
        defaults.set("https://pi.tail1.ts.net", forKey: HubSettingsStore.remoteKey)
        let before = HubSettingsStore.connectionSettings(defaults)
        XCTAssertEqual(before.lanURL?.host, "raspberrypi.local")
        XCTAssertEqual(before.remoteURL?.host, "pi.tail1.ts.net")

        let form = model()
        XCTAssertEqual(form.addressText, "https://pi.tail1.ts.net")
        XCTAssertEqual(form.lanText, "ws://raspberrypi.local:8765")
        form.token = "token"
        // Saving touches the Keychain item for this test's own service only.
        _ = form.save()
        XCTAssertNil(defaults.string(forKey: HubSettingsStore.remoteKey))
        let after = HubSettingsStore.connectionSettings(defaults)
        XCTAssertEqual(after.lanURL, before.lanURL)
        XCTAssertEqual(after.remoteURL, before.remoteURL)
        try? HubCredentials(service: suite).delete()
    }

    func testALanOnlyLegacySetupBecomesTheAddress() {
        defaults.set("192.168.1.20:8765", forKey: HubSettingsStore.lanKey)
        let form = model()
        XCTAssertEqual(form.addressText, "192.168.1.20:8765")
        XCTAssertEqual(form.lanText, "")
    }

    func testAnAddressThatIsNeitherKindIsFlagged() {
        let form = model()
        form.addressText = "https://"
        XCTAssertNotNil(form.addressProblem)
        form.addressText = "https://pi.tail1.ts.net"
        XCTAssertNil(form.addressProblem)
    }
}
