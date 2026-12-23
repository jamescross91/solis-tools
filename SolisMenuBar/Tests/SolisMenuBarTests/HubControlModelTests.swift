import Foundation
import SolisHubKit
import XCTest

@testable import SolisMenuBar

/// Answers every hub alike and records where each request went.
final class HubsTransport: HubHTTPTransport, @unchecked Sendable {
    private let lock = NSLock()
    private var requests: [URLRequest] = []

    var recorded: [URLRequest] {
        lock.withLock { requests }
    }

    func sent(_ method: String) -> [URLRequest] {
        recorded.filter { $0.httpMethod == method }
    }

    /// How long each answer takes.
    let delay: Duration

    /// What a read is answered with, and what a save is.
    private var read: String?
    private let saved: String

    /// What a read is answered with from now on; nil for no answer at all.
    func answerReads(with answer: String?) {
        lock.withLock { read = answer }
    }

    init(
        delay: Duration = .zero, read: String = HubsTransport.state, saved: String = HubsTransport.state
    ) {
        self.delay = delay
        self.read = read
        self.saved = saved
    }

    func fetch(_ request: URLRequest) async throws -> (Data, HTTPURLResponse) {
        lock.withLock { requests.append(request) }
        try await Task.sleep(for: delay)
        let answer: String? = request.httpMethod == "PUT" ? saved : lock.withLock { read }
        guard let answer else { throw URLError(.timedOut) }
        let response = HTTPURLResponse(
            url: request.url!, statusCode: 200, httpVersion: "HTTP/1.1", headerFields: nil
        )!
        return (Data(answer.utf8), response)
    }

    static let state = """
        {
          "settings": {
            "dynamic_voltage_enabled": true, "dynamic_import_enabled": true,
            "dynamic_export_enabled": false, "minimum_voltage": 212.0,
            "maximum_voltage": 259.0, "voltage_safety_margin": 1.5,
            "voltage_deadband": 1.0, "maximum_import_kw": 23.0,
            "import_headroom_kw": 1.5, "export_headroom_kw": 1.0,
            "maximum_export_kw": 10.0, "site_export_permission_kw": 10.0,
            "increase_step_w": 500, "reduction_step_w": 500,
            "near_limit_reduction_w": 1000, "emergency_reduction_w": 3000,
            "control_settle_time": 10.0, "control_activation_delay": 10.0,
            "control_deactivation_delay": 10.0, "import_activation_kw": 1.0,
            "export_activation_kw": 0.5, "minimum_write_interval": 60.0,
            "hypervolt_enabled": false, "ev_priority": "battery", "octopus_enabled": false
          },
          "source": "app",
          "export_control_validated": false,
          "hypervolt": {"signed_in": false, "charger_id": null},
          "octopus": {"signed_in": false, "account_number": null, "device_id": null}
        }
        """

    /// As a hub that knows the charge order's refinements answers.
    static func newer(
        order: String = "battery", share: Int = 0, live: String, restarted: Bool? = nil
    ) -> String {
        state
            .replacingOccurrences(
                of: "\"ev_priority\": \"battery\"",
                with: """
                    "ev_priority": "\(order)", "battery_first_kw": 0,
                    "battery_first_until_percent": 100, "ev_first_kw": 0,
                    "ev_share_percent": \(share)
                    """
            )
            .replacingOccurrences(
                of: "\"source\": \"app\",",
                with: "\"source\": \"app\", \"live_settings\": \(live),"
                    + (restarted.map { " \"restarted\": \($0)," } ?? "")
            )
    }
}

/// A hub that keeps what it is sent, and that another app changes too.
final class KeepingHub: HubHTTPTransport, @unchecked Sendable {
    private let lock = NSLock()
    private var settings: [String: Any]
    private var live: [String]
    private var signedIn = false
    private var isReachable = true
    private var held: Set<String> = []
    private var saves: [[String: Any]] = []
    private var reads = 0

    init(_ changes: [String: Any] = [:], live: [String]? = nil) throws {
        let state = try JSONSerialization.jsonObject(
            with: Data(HubsTransport.newer(live: "[]").utf8)
        ) as? [String: Any]
        settings = try XCTUnwrap(state?["settings"] as? [String: Any])
        settings.merge(changes) { $1 }
        self.live = live ?? [
            "ev_priority", "battery_first_kw", "battery_first_until_percent", "ev_first_kw", "ev_share_percent",
        ]
    }

    /// Another app saves these.
    func change(_ changes: [String: Any]) {
        lock.withLock { settings.merge(changes) { $1 } }
    }

    func setReachable(_ reachable: Bool) {
        lock.withLock { isReachable = reachable }
    }

    /// The requests whose answers wait, so that a test can do something
    /// meanwhile.
    func hold(_ methods: Set<String>) {
        lock.withLock { held = methods }
    }

    var saved: [[String: Any]] { lock.withLock { saves } }
    var readCount: Int { lock.withLock { reads } }

    func fetch(_ request: URLRequest) async throws -> (Data, HTTPURLResponse) {
        let answer: Data? = try lock.withLock {
            if request.httpMethod == "GET" { reads += 1 }
            guard isReachable else { return nil }
            if request.httpMethod == "PUT" {
                let sent = try JSONSerialization.jsonObject(with: request.httpBody ?? Data()) as? [String: Any]
                settings = sent ?? [:]
                saves.append(settings)
            } else if request.httpMethod == "POST" {
                signedIn = true
            }
            return try JSONSerialization.data(withJSONObject: [
                "settings": settings, "source": "app", "export_control_validated": false,
                "live_settings": live, "hypervolt": ["signed_in": signedIn], "octopus": ["signed_in": false],
            ])
        }
        while lock.withLock({ held.contains(request.httpMethod ?? "") }) {
            try await Task.sleep(for: .milliseconds(1))
        }
        guard let answer else { throw URLError(.timedOut) }
        let response = HTTPURLResponse(
            url: request.url!, statusCode: 200, httpVersion: "HTTP/1.1", headerFields: nil
        )!
        return (answer, response)
    }
}

@MainActor
final class HubControlModelTests: XCTestCase {
    private func target(_ host: String, token: String) -> HubAdminTarget {
        HubAdminTarget(
            connection: HubConnectionSettings(lanURL: URL(string: "http://\(host):8765")!),
            auth: HubAuth(token: token)
        )
    }

    func testNothingIsSentToANewHubUntilItsOwnSettingsHaveLoaded() async {
        let transport = HubsTransport()
        let model = HubControlModel(transport: transport)
        let hubA = target("hub-a.local", token: "token-a")
        let hubB = target("hub-b.local", token: "token-b")
        await model.load(from: hubA)
        model.draft.minimumVoltage = 210
        model.hypervoltEmail = "me@example.com"
        model.hypervoltPassword = "meant-for-b"
        model.octopusAPIKey = "sk_live_meant_for_b"

        // The form now names hub B, but what is on screen came from A.
        XCTAssertFalse(model.isCurrent(for: hubB))
        await model.apply(for: hubB)
        await model.signInToHypervolt(for: hubB)
        await model.signInToOctopus(for: hubB)
        XCTAssertEqual(transport.sent("PUT").count, 0)
        XCTAssertEqual(transport.sent("POST").count, 0)
        guard case .failed = model.applyState, case .failed = model.hypervoltState,
              case .failed = model.octopusState
        else {
            return XCTFail("acting on another hub's settings was not refused")
        }
    }

    func testChangingTheHubDropsTheOldSettingsAndActsOnTheNewHub() async throws {
        let transport = HubsTransport()
        let model = HubControlModel(transport: transport)
        let hubA = target("hub-a.local", token: "token-a")
        let hubB = target("hub-b.local", token: "token-b")
        await model.targetChanged(to: hubA)
        model.draft.minimumVoltage = 210

        await model.targetChanged(to: hubB)
        XCTAssertTrue(model.isCurrent(for: hubB))
        XCTAssertFalse(model.hasChanges, "an edit made for hub A survived the switch to B")
        model.draft.minimumVoltage = 211
        await model.apply(for: hubB)
        let put = try XCTUnwrap(transport.sent("PUT").first)
        XCTAssertEqual(put.url?.host, "hub-b.local")
        XCTAssertEqual(put.value(forHTTPHeaderField: "Authorization"), "Bearer token-b")
    }

    func testANewTokenForTheSameAddressIsAnotherTarget() async {
        let transport = HubsTransport()
        let model = HubControlModel(transport: transport)
        await model.load(from: target("hub-a.local", token: "old"))
        XCTAssertFalse(model.isCurrent(for: target("hub-a.local", token: "new")))
    }

    func testABonjourResultForTheSameHubIsNotAChange() async {
        let model = HubControlModel(transport: HubsTransport())
        var hub = target("hub-a.local", token: "token")
        await model.load(from: hub)
        hub.discovered = [DiscoveredHub(name: "Hub", hubID: "id", url: URL(string: "http://10.0.0.5:8765"))]
        XCTAssertTrue(model.isCurrent(for: hub))
    }

    /// A hub known only by its advertisement has no address until Bonjour has
    /// found it, which was reported as a failure and never tried again.
    func testAHubStillBeingLookedForIsReadOnceItsAddressIsKnown() async {
        let transport = HubsTransport()
        let model = HubControlModel(transport: transport)
        let looking = HubAdminTarget(
            connection: HubConnectionSettings(preferredHubID: "hub-1"), auth: HubAuth(token: "token")
        )
        await model.targetChanged(to: looking)
        XCTAssertEqual(model.loadState, .searching)
        await model.addressesFound(for: looking)
        XCTAssertEqual(model.loadState, .searching)
        XCTAssertEqual(transport.recorded.count, 0)

        let found = target("hub-a.local", token: "token")
        await model.addressesFound(for: found)
        XCTAssertEqual(model.loadState, .loaded)

        // Once loaded, an address that moves must not cost an unsaved edit.
        model.draft.minimumVoltage = 210
        await model.addressesFound(for: found)
        XCTAssertEqual(model.draft.minimumVoltage, 210)
        XCTAssertEqual(transport.recorded.count, 1)
    }

    /// The view cancels a load when another address turns up, and the form was
    /// then left "reading" for good, with Reload disabled.
    func testALoadCancelledByAnotherAddressIsMadeAgain() async {
        let transport = HubsTransport(delay: .milliseconds(300))
        let model = HubControlModel(transport: transport)
        let hub = target("hub-a.local", token: "token")
        await model.targetChanged(
            to: HubAdminTarget(
                connection: HubConnectionSettings(preferredHubID: "hub-1"), auth: HubAuth(token: "token")
            )
        )
        let first = Task { await model.addressesFound(for: hub) }
        while transport.recorded.isEmpty {
            await Task.yield()
        }
        // One still being answered is left alone.
        await model.addressesFound(for: hub)
        XCTAssertEqual(transport.recorded.count, 1)
        first.cancel()
        await first.value

        await model.addressesFound(for: hub)
        XCTAssertEqual(model.loadState, .loaded)
    }

    func testAFormEmptiedWhileLookingForTheHubSaysWhatIsMissing() async {
        let model = HubControlModel(transport: HubsTransport())
        await model.targetChanged(
            to: HubAdminTarget(
                connection: HubConnectionSettings(preferredHubID: "hub-1"), auth: HubAuth(token: "token")
            )
        )
        XCTAssertEqual(model.loadState, .searching)
        await model.targetChanged(to: nil)
        XCTAssertEqual(model.loadState, .failed("Enter the hub address and token above first."))
    }

    /// A new order reaches a running poller without a restart, and was then
    /// reported as having changed nothing. This hub is too old to say so.
    func testAChangeThatNeededNoRestartIsNotCalledNoChange() async throws {
        let ordered = HubsTransport.state
            .replacingOccurrences(of: "\"ev_priority\": \"battery\"", with: "\"ev_priority\": \"ev\"")
        let model = HubControlModel(transport: HubsTransport(saved: ordered))
        let hub = target("hub-a.local", token: "token")
        await model.load(from: hub)
        XCTAssertFalse(model.canApply)
        model.draft.evPriority = "ev"
        let order = try XCTUnwrap(model.applyPrompt)
        XCTAssertEqual(order.label, "Apply")
        XCTAssertTrue(try XCTUnwrap(order.warning).contains("An older one has to restart"))
        await model.apply(for: hub)
        XCTAssertEqual(model.applyState, .succeeded("Saved. In use now."))

        await model.apply(for: hub)
        XCTAssertEqual(
            model.applyState, .succeeded("Saved. The hub was already running these settings.")
        )
        model.draft.evPriority = "ev"
        model.draft.minimumVoltage = 210
        XCTAssertEqual(model.applyPrompt?.label, "Apply and restart the hub's poller")
    }

    private static let allLive = """
        ["ev_priority", "battery_first_kw", "battery_first_until_percent", "ev_first_kw", "ev_share_percent"]
        """

    /// The whole of what the owner does: flip the order with a limit and carry on.
    func testAChangeTheHubTakesLiveIsSentWithoutAWarning() async throws {
        let transport = HubsTransport(
            read: HubsTransport.newer(live: Self.allLive),
            saved: HubsTransport.newer(live: Self.allLive, restarted: false)
                .replacingOccurrences(of: "\"battery_first_kw\": 0", with: "\"battery_first_kw\": 3")
        )
        let model = HubControlModel(transport: transport)
        let hub = target("hub-a.local", token: "token")
        await model.load(from: hub)
        model.draft.chargeOrder.hasBatteryLimit = true
        XCTAssertTrue(model.canApply)
        let prompt = try XCTUnwrap(model.applyPrompt)
        XCTAssertEqual(prompt.label, "Apply")
        XCTAssertNil(prompt.warning)

        await model.apply(for: hub)
        XCTAssertEqual(model.applyState, .succeeded("Saved. In use now."))
        let put = try XCTUnwrap(transport.sent("PUT").first?.httpBody)
        let body = try XCTUnwrap(JSONSerialization.jsonObject(with: put) as? [String: Any])
        XCTAssertEqual(body["battery_first_kw"] as? Double, 3)
        XCTAssertEqual(body["battery_first_until_percent"] as? Int, 100)
    }

    func testARestartIsStillWarnedAboutAndReported() async {
        let model = HubControlModel(
            transport: HubsTransport(
                read: HubsTransport.newer(live: "[]"),
                saved: HubsTransport.newer(live: "[]", restarted: true)
            )
        )
        let hub = target("hub-a.local", token: "token")
        await model.load(from: hub)
        model.draft.chargeOrder.hasBatteryLimit = true
        XCTAssertNotNil(model.applyPrompt?.warning)
        await model.apply(for: hub)
        guard case let .succeeded(message) = model.applyState else { return XCTFail("not saved") }
        XCTAssertTrue(message.contains("restarting with these settings"), message)
    }

    /// Only looking at the shared order must not leave an edit behind.
    func testLeavingTheSharedOrderBeforeApplyingLeavesNoChange() async {
        let model = HubControlModel(
            transport: HubsTransport(read: HubsTransport.newer(live: Self.allLive))
        )
        await model.load(from: target("hub-a.local", token: "token"))
        let saved = model.state?.settings.chargeOrder
        model.draft.chargeOrder.choose("balanced", saved: saved)
        XCTAssertEqual(model.draft.evSharePercent, 50)
        XCTAssertTrue(model.hasChanges)
        model.draft.chargeOrder.choose("battery", saved: saved)
        XCTAssertFalse(model.hasChanges)
    }

    func testAFigureOutOfRangeCannotBeApplied() async {
        let model = HubControlModel(
            transport: HubsTransport(read: HubsTransport.newer(live: Self.allLive))
        )
        await model.load(from: target("hub-a.local", token: "token"))
        model.draft.hypervoltEnabled = true
        model.draft.chargeOrder.hasBatteryLimit = true
        model.draft.chargeOrder.batteryLimitKw = 26
        XCTAssertFalse(model.canApply)
        model.draft.chargeOrder.batteryLimitKw = 25
        XCTAssertTrue(model.canApply)
    }

    // MARK: What the poller takes live, read again

    /// The answer to turning control on names nothing live, because the poller
    /// it started has not sent a sample. Every later change of order was then
    /// warned about as a restart, until Reload.
    func testAnEmptyListIsReadAgainBeforeAsking() async throws {
        let transport = HubsTransport(read: HubsTransport.newer(live: "[]"))
        let model = HubControlModel(transport: transport)
        let hub = target("hub-a.local", token: "token")
        await model.load(from: hub)
        model.draft.chargeOrder.choose("ev", saved: model.state?.settings.chargeOrder)
        XCTAssertNotNil(model.applyPrompt?.warning)

        transport.answerReads(
            with: HubsTransport.newer(live: Self.allLive)
                .replacingOccurrences(
                    of: "\"signed_in\": false, \"charger_id\"", with: "\"signed_in\": true, \"charger_id\""
                )
        )
        let answer = await model.prepareToApply(for: hub)
        let prompt = try XCTUnwrap(answer)
        XCTAssertEqual(prompt.label, "Apply")
        XCTAssertNil(prompt.warning)
        XCTAssertEqual(model.draft.evPriority, "ev", "the edit was lost")
        XCTAssertEqual(model.state?.settings.evSharePercent, 0)
        XCTAssertEqual(model.state?.hypervolt.signedIn, true)
        XCTAssertEqual(model.applyState, .idle)
        XCTAssertNil(model.changedElsewhere)

        // Known now, but the settings may be others by the next click.
        let reads = transport.sent("GET").count
        _ = await model.prepareToApply(for: hub)
        XCTAssertEqual(transport.sent("GET").count, reads + 1)
    }

    func testAHubThatDoesNotAnswerAgainMayHaveToRestart() async throws {
        let transport = HubsTransport(read: HubsTransport.newer(live: "[]"))
        let model = HubControlModel(transport: transport)
        let hub = target("hub-a.local", token: "token")
        await model.load(from: hub)
        model.draft.chargeOrder.hasBatteryLimit = true
        transport.answerReads(with: nil)
        let answer = await model.prepareToApply(for: hub)
        let prompt = try XCTUnwrap(answer)
        XCTAssertTrue(try XCTUnwrap(prompt.warning).contains("may have to restart"))
        XCTAssertEqual(model.applyPrompt, prompt, "the dialog shows other words")
        XCTAssertEqual(model.draft.batteryFirstKw, 3)
        XCTAssertTrue(model.canApply)

        // An answer that nothing is live is one: that does restart.
        transport.answerReads(with: HubsTransport.newer(live: "[]"))
        let certain = await model.prepareToApply(for: hub)
        XCTAssertEqual(certain?.label, "Apply and restart the hub's poller")
    }

    func testOpeningTheFormAgainReadsWhatIsLiveAndKeepsAnEdit() async {
        let transport = HubsTransport(read: HubsTransport.newer(live: "[]"))
        let model = HubControlModel(transport: transport)
        let hub = target("hub-a.local", token: "token")
        await model.targetChanged(to: hub)
        transport.answerReads(with: HubsTransport.newer(live: Self.allLive))
        model.draft.chargeOrder.hasBatteryLimit = true
        await model.targetChanged(to: hub)
        XCTAssertEqual(transport.sent("GET").count, 2)
        XCTAssertEqual(model.state?.liveSettings?.count, 5)
        XCTAssertEqual(model.draft.batteryFirstKw, 3)
        XCTAssertNil(model.changedElsewhere)

        model.revert()
        await model.targetChanged(to: hub)
        XCTAssertEqual(transport.sent("GET").count, 3)
        XCTAssertEqual(model.state?.liveSettings?.count, 5)
        XCTAssertEqual(model.loadState, .loaded)

        // A hub that is out of reach now leaves the form as it was.
        transport.answerReads(with: nil)
        await model.targetChanged(to: hub)
        XCTAssertEqual(model.state?.liveSettings?.count, 5)
        XCTAssertEqual(model.loadState, .loaded)
    }

    // MARK: What the form says and keeps

    /// "In use now" is about what is on screen, so not beside another order.
    func testTheSuccessMessageGoesWhileTheFormShowsSomethingElse() async {
        let model = HubControlModel(
            transport: HubsTransport(
                read: HubsTransport.newer(live: Self.allLive),
                saved: HubsTransport.newer(order: "ev", live: Self.allLive, restarted: false)
            )
        )
        let hub = target("hub-a.local", token: "token")
        await model.load(from: hub)
        model.draft.chargeOrder.choose("ev", saved: model.state?.settings.chargeOrder)
        await model.apply(for: hub)
        XCTAssertEqual(model.applyOutcome, .succeeded("Saved. In use now."))
        model.draft.chargeOrder.choose("battery", saved: model.state?.settings.chargeOrder)
        XCTAssertEqual(model.applyOutcome, .idle)
        model.draft.chargeOrder.choose("ev", saved: model.state?.settings.chargeOrder)
        XCTAssertEqual(model.applyOutcome, .succeeded("Saved. In use now."))

        // A failure is about the attempt, and stays.
        model.draft.minimumVoltage = 300
        await model.apply(for: hub)
        XCTAssertEqual(model.applyOutcome, .failed("The minimum voltage must be below the maximum."))
    }

    func testAnEditMadeWhileTheHubIsAnsweringIsKept() async {
        let transport = HubsTransport(
            delay: .milliseconds(300), read: HubsTransport.newer(live: Self.allLive),
            saved: HubsTransport.newer(order: "ev", live: Self.allLive, restarted: false)
        )
        let model = HubControlModel(transport: transport)
        let hub = target("hub-a.local", token: "token")
        await model.load(from: hub)
        model.draft.chargeOrder.choose("ev", saved: model.state?.settings.chargeOrder)
        let applying = Task { await model.apply(for: hub) }
        while transport.sent("PUT").isEmpty {
            await Task.yield()
        }
        model.draft.minimumVoltage = 210
        await applying.value
        XCTAssertEqual(model.state?.settings.evPriority, "ev")
        XCTAssertEqual(model.draft.minimumVoltage, 210)
        XCTAssertTrue(model.hasChanges)
    }

    /// The figure a switch goes back to lasts as long as the form does.
    func testALimitTurnedOffAndAppliedStillHasItsFigure() async {
        let transport = HubsTransport(
            read: HubsTransport.newer(live: Self.allLive)
                .replacingOccurrences(of: "\"battery_first_kw\": 0", with: "\"battery_first_kw\": 6"),
            saved: HubsTransport.newer(live: Self.allLive, restarted: false)
        )
        let model = HubControlModel(transport: transport)
        let hub = target("hub-a.local", token: "token")
        await model.load(from: hub)
        model.draft.chargeOrder.hasBatteryLimit = false
        await model.apply(for: hub)
        XCTAssertFalse(model.hasChanges)
        model.draft.chargeOrder.hasBatteryLimit = true
        XCTAssertEqual(model.draft.batteryFirstKw, 6)
    }

    // MARK: Number fields

    private func loaded(_ transport: HubsTransport) async -> HubControlModel {
        let model = HubControlModel(transport: transport)
        await model.load(from: target("hub-a.local", token: "token"))
        model.draft.hypervoltEnabled = true
        return model
    }

    /// As a field does it, a keystroke at a time.
    private func type(_ texts: [String], into model: HubControlModel) {
        for text in texts {
            model.draft.chargeOrder.batteryLimitKw = model.entries.type(
                text, in: ChargeOrderForm.batteryLimitField, value: model.draft.chargeOrder.batteryLimitKw
            )
        }
    }

    private static let minimumVoltage = FigureFieldID(group: .limits, label: "Minimum voltage")

    private func typeMinimumVoltage(_ texts: [String], into model: HubControlModel) {
        for text in texts {
            model.draft.minimumVoltage = model.entries.type(
                text, in: Self.minimumVoltage, value: model.draft.minimumVoltage
            )
        }
    }

    /// Clicking Apply does not take the keyboard from a field, and the figure
    /// before was sent: 3 kW here, where the form said 6.
    func testAFigureStillBeingTypedIsWhatApplySends() async throws {
        let transport = HubsTransport(read: HubsTransport.newer(live: Self.allLive))
        let model = await loaded(transport)
        model.draft.chargeOrder.hasBatteryLimit = true
        type(["", "6"], into: model)
        typeMinimumVoltage(["21", "210"], into: model)
        await model.apply(for: target("hub-a.local", token: "token"))
        let put = try XCTUnwrap(transport.sent("PUT").first?.httpBody)
        let body = try XCTUnwrap(JSONSerialization.jsonObject(with: put) as? [String: Any])
        XCTAssertEqual(body["battery_first_kw"] as? Double, 6)
        XCTAssertEqual(body["minimum_voltage"] as? Double, 210)
        // Whatever the hub answered with is what the form shows then.
        XCTAssertEqual(model.draft.minimumVoltage, 212)
        XCTAssertFalse(model.hasChanges)
    }

    func testTextThatIsNoFigureBlocksApplyAndSaysWhere() async {
        let transport = HubsTransport(read: HubsTransport.newer(live: Self.allLive))
        let model = await loaded(transport)
        model.draft.chargeOrder.hasBatteryLimit = true
        XCTAssertTrue(model.canApply)
        for text in ["", "0", "0.", "x"] {
            type([text], into: model)
            XCTAssertFalse(model.canApply, text)
            XCTAssertEqual(model.problem, "Battery's limit: enter a number above 0.")
        }
        await model.apply(for: target("hub-a.local", token: "token"))
        XCTAssertEqual(transport.sent("PUT").count, 0)
        type(["0.5"], into: model)
        XCTAssertTrue(model.canApply)

        typeMinimumVoltage(["21", "2", ""], into: model)
        XCTAssertEqual(model.problem, "Minimum voltage: enter a number.")
        // Clearing 212 goes through 2, which nobody chose.
        XCTAssertEqual(model.draft.minimumVoltage, 212)
        XCTAssertTrue(model.canRevert)
        model.revert()
        XCTAssertNil(model.problem)
        XCTAssertEqual(model.entries.text(for: Self.minimumVoltage, value: 212), "212")

        // Text alone can be reverted, though the setting behind it is as saved.
        XCTAssertFalse(model.canRevert)
        typeMinimumVoltage([""], into: model)
        XCTAssertFalse(model.hasChanges)
        XCTAssertTrue(model.canRevert)
    }

    /// A field that has gone or been greyed cannot be corrected.
    func testAHiddenOrGreyedFieldNeverBlocksApply() async {
        let hides: [(String, (HubControlModel) -> Void)] = [
            ("another order", { $0.draft.chargeOrder.choose("ev", saved: $0.state?.settings.chargeOrder) }),
            ("limit off", { $0.draft.chargeOrder.hasBatteryLimit = false }),
            ("no charger", { $0.draft.hypervoltEnabled = false }),
            ("control off", { $0.draft.dynamicVoltageEnabled = false }),
        ]
        for text in ["", "0.1", "26"] {
            for (name, hide) in hides {
                let model = await loaded(HubsTransport(read: HubsTransport.newer(live: Self.allLive)))
                // Something else to apply, whatever becomes of the limit.
                model.draft.octopusEnabled = true
                model.draft.chargeOrder.hasBatteryLimit = true
                type([text], into: model)
                XCTAssertFalse(model.canApply, "\(name), \(text)")
                hide(model)
                XCTAssertNil(model.problem, "\(name), \(text)")
                XCTAssertTrue(model.canApply, "\(name), \(text)")
            }
        }

        let model = await loaded(HubsTransport(read: HubsTransport.newer(live: Self.allLive)))
        typeMinimumVoltage(["300"], into: model)
        XCTAssertEqual(model.problem, "The minimum voltage must be below the maximum.")
        model.draft.dynamicVoltageEnabled = false
        XCTAssertTrue(model.canApply)
        XCTAssertEqual(model.draft.minimumVoltage, 212)
    }

    func testClosingTheAdvancedSettingsDropsWhatIsNoFigureInThem() async {
        let model = await loaded(HubsTransport(read: HubsTransport.newer(live: Self.allLive)))
        let step = FigureFieldID(group: .advanced, label: "Increase step", isWhole: true)
        model.showsAdvanced = true
        XCTAssertEqual(model.entries.type("", in: step, value: 500), 500)
        XCTAssertEqual(model.problem, "Increase step: enter a whole number.")
        model.showsAdvanced = false
        XCTAssertNil(model.problem)
    }

    // MARK: Settings changed from another app

    private var hub: HubAdminTarget { target("hub-a.local", token: "token") }

    private func opened(_ transport: KeepingHub) async -> HubControlModel {
        let model = HubControlModel(transport: transport)
        await model.targetChanged(to: hub)
        return model
    }

    private func waitUntil(_ isSo: () -> Bool) async {
        for _ in 0..<2_000 where !isSo() {
            try? await Task.sleep(for: .milliseconds(1))
        }
        XCTAssertTrue(isSo(), "waited in vain")
    }

    /// As the Apply button does it. True when it applied without a dialog.
    private func click(_ model: HubControlModel) async -> Bool {
        guard let prompt = await model.prepareToApply(for: hub), prompt.warning == nil else { return false }
        await model.apply(for: hub)
        return true
    }

    /// A form weeks old put the import limit back to 23 when only the order
    /// was changed.
    func testAFormOpenedAgainShowsWhatAnotherAppHasSaved() async throws {
        let transport = try KeepingHub()
        let model = await opened(transport)
        transport.change(["maximum_import_kw": 8])
        await model.targetChanged(to: hub)
        XCTAssertEqual(model.draft.maximumImportKw, 8)
        XCTAssertFalse(model.hasChanges)
        XCTAssertNil(model.changedElsewhere)

        model.draft.chargeOrder.choose("ev", saved: model.state?.settings.chargeOrder)
        let applied = await click(model)
        XCTAssertTrue(applied)
        XCTAssertEqual(transport.saved.last?["maximum_import_kw"] as? Double, 8)
        XCTAssertEqual(transport.saved.last?["ev_priority"] as? String, "ev")
        XCTAssertEqual(model.applyOutcome, .succeeded("Saved. In use now."))

        // Which is no longer so of what is shown once another app changes it.
        transport.change(["ev_priority": "battery"])
        await model.targetChanged(to: hub)
        XCTAssertEqual(model.draft.evPriority, "battery")
        XCTAssertEqual(model.applyOutcome, .idle)
    }

    /// And one that is simply left open finds out at the click.
    func testAnEditIsMovedOntoWhatAnotherAppSavedAndAppliedOnlyAfterAnotherClick() async throws {
        let transport = try KeepingHub()
        let model = await opened(transport)
        model.draft.chargeOrder.choose("ev", saved: model.state?.settings.chargeOrder)
        transport.change(["maximum_import_kw": 8])
        var applied = await click(model)
        XCTAssertFalse(applied)
        XCTAssertEqual(transport.saved.count, 0)
        XCTAssertTrue(try XCTUnwrap(model.changedElsewhere).contains("changed elsewhere"))
        XCTAssertEqual(model.draft.maximumImportKw, 8)
        XCTAssertEqual(model.draft.evPriority, "ev")
        XCTAssertTrue(model.canApply)

        applied = await click(model)
        XCTAssertTrue(applied)
        XCTAssertNil(model.changedElsewhere)
        XCTAssertEqual(transport.saved.last?["maximum_import_kw"] as? Double, 8)
        XCTAssertEqual(transport.saved.last?["ev_priority"] as? String, "ev")
    }

    /// Both changed the one setting. The person's stays, but they are told: the
    /// draft is as it was at the click, which is no sign that all is well.
    func testASettingChangedInBothPlacesIsNotReplacedUnseen() async throws {
        let transport = try KeepingHub()
        let model = await opened(transport)
        model.draft.chargeOrder.choose("ev", saved: model.state?.settings.chargeOrder)
        transport.change(["ev_priority": "balanced"])
        var applied = await click(model)
        XCTAssertFalse(applied)
        XCTAssertEqual(transport.saved.count, 0)
        XCTAssertNotNil(model.changedElsewhere)
        XCTAssertEqual(model.applyOutcome, .idle)
        XCTAssertEqual(model.draft.evPriority, "ev")
        applied = await click(model)
        XCTAssertTrue(applied)
        XCTAssertEqual(transport.saved.last?["ev_priority"] as? String, "ev")
    }

    /// A save that failed must not leave the next read unheeded.
    func testTheHubIsReadAgainAfterASaveThatFailed() async throws {
        let transport = try KeepingHub()
        let model = await opened(transport)
        model.draft.chargeOrder.choose("ev", saved: model.state?.settings.chargeOrder)
        transport.setReachable(false)
        await model.apply(for: hub)
        guard case .failed = model.applyState else { return XCTFail("saved") }
        transport.setReachable(true)
        transport.change(["maximum_import_kw": 8])
        let applied = await click(model)
        XCTAssertFalse(applied)
        XCTAssertNotNil(model.changedElsewhere)
        XCTAssertEqual(model.draft.maximumImportKw, 8)
    }

    func testAnEditInAFormOpenedAgainIsMovedToo() async throws {
        let transport = try KeepingHub()
        let model = await opened(transport)
        typeMinimumVoltage(["210"], into: model)
        transport.change(["maximum_import_kw": 8, "ev_priority": "ev"])
        await model.targetChanged(to: hub)
        XCTAssertEqual(model.draft.minimumVoltage, 210)
        XCTAssertEqual(model.draft.maximumImportKw, 8)
        XCTAssertEqual(model.draft.evPriority, "ev")
        XCTAssertNotNil(model.changedElsewhere)
        model.revert()
        XCTAssertNil(model.changedElsewhere)
        XCTAssertFalse(model.hasChanges)

        // The other app made the same change: nothing is left to apply.
        model.draft.octopusEnabled = true
        transport.change(["octopus_enabled": true])
        let applied = await click(model)
        XCTAssertFalse(applied)
        XCTAssertFalse(model.canApply)
        XCTAssertTrue(try XCTUnwrap(model.changedElsewhere).contains("nothing to apply"))
        await model.targetChanged(to: hub)
        XCTAssertNil(model.changedElsewhere)
    }

    /// Text that is no figure must not go on blocking a field that now shows
    /// the hub's.
    func testHalfTypedTextGoesWhenTheHubsSettingsHaveChanged() async throws {
        let transport = try KeepingHub()
        let model = await opened(transport)
        typeMinimumVoltage([""], into: model)
        await model.targetChanged(to: hub)
        XCTAssertEqual(model.problem, "Minimum voltage: enter a number.")
        transport.change(["minimum_voltage": 220])
        await model.targetChanged(to: hub)
        XCTAssertNil(model.problem)
        XCTAssertEqual(model.entries.text(for: Self.minimumVoltage, value: model.draft.minimumVoltage), "220")
    }

    /// A restart is confirmed, but the dialog does not show the settings.
    func testAChangeThatRestartsIsReadAgainFirstToo() async throws {
        let transport = try KeepingHub()
        let model = await opened(transport)
        model.draft.minimumVoltage = 210
        transport.change(["maximum_import_kw": 8])
        var prompt = await model.prepareToApply(for: hub)
        XCTAssertNil(prompt)
        XCTAssertNotNil(model.changedElsewhere)
        prompt = await model.prepareToApply(for: hub)
        XCTAssertEqual(prompt?.label, "Apply and restart the hub's poller")
        XCTAssertEqual(model.draft.maximumImportKw, 8)
    }

    func testALiveChangeIsConfirmedWhenTheHubDoesNotAnswerFirst() async throws {
        let transport = try KeepingHub()
        let model = await opened(transport)
        model.draft.chargeOrder.hasBatteryLimit = true
        transport.setReachable(false)
        let answer = await model.prepareToApply(for: hub)
        let warning = try XCTUnwrap(answer?.warning)
        XCTAssertEqual(answer?.label, "Apply")
        XCTAssertTrue(warning.contains("may have to restart"), warning)
        XCTAssertTrue(warning.contains("changed elsewhere"), warning)
        XCTAssertEqual(model.applyPrompt, answer, "the dialog shows other words")

        transport.setReachable(true)
        let applied = await click(model)
        XCTAssertTrue(applied)
    }

    /// A sign-in answers with the settings as well. Measuring the edit against
    /// those without moving it hid the other app's change from the next read.
    func testASignInsAnswerMovesAnEditToo() async throws {
        let transport = try KeepingHub()
        let model = await opened(transport)
        model.draft.chargeOrder.choose("ev", saved: model.state?.settings.chargeOrder)
        // The dialog is open, and the answer to a sign-in arrives behind it.
        _ = await model.prepareToApply(for: hub)
        transport.change(["maximum_import_kw": 8])
        model.hypervoltEmail = "me@example.com"
        model.hypervoltPassword = "made-up"
        await model.signInToHypervolt(for: hub)
        XCTAssertEqual(model.state?.hypervolt.signedIn, true)
        XCTAssertEqual(model.draft.maximumImportKw, 8)
        XCTAssertEqual(model.draft.evPriority, "ev")
        XCTAssertNotNil(model.changedElsewhere)
        await model.apply(for: hub)
        XCTAssertEqual(transport.saved.count, 0, "applied what the person has not seen")
        let applied = await click(model)
        XCTAssertTrue(applied)
        XCTAssertEqual(transport.saved.last?["maximum_import_kw"] as? Double, 8)
    }

    /// While a save is on its way nobody knows whose settings are newer.
    func testASignInDuringASaveTakesOnlyTheAccounts() async throws {
        let transport = try KeepingHub()
        let model = await opened(transport)
        model.draft.chargeOrder.choose("ev", saved: model.state?.settings.chargeOrder)
        transport.hold(["PUT"])
        let saving = Task { await model.apply(for: hub) }
        await waitUntil { !transport.saved.isEmpty }
        model.hypervoltEmail = "me@example.com"
        model.hypervoltPassword = "made-up"
        await model.signInToHypervolt(for: hub)
        XCTAssertEqual(model.state?.hypervolt.signedIn, true)
        XCTAssertEqual(model.applyState, .running)
        transport.hold([])
        await saving.value
        XCTAssertNil(model.changedElsewhere)
        XCTAssertFalse(model.hasChanges)
        XCTAssertEqual(model.draft.evPriority, "ev")
    }

    /// The form can be opened again, and left waiting for its read, just as
    /// something else is under way that knows better.
    func testAReadThatIsOvertakenBringsNothingOldBack() async throws {
        let transport = try KeepingHub()
        let model = await opened(transport)
        transport.hold(["GET"])
        var reading = Task { await model.targetChanged(to: hub) }
        await waitUntil { transport.readCount == 2 }
        model.hypervoltEmail = "me@example.com"
        model.hypervoltPassword = "made-up"
        await model.signInToHypervolt(for: hub)
        transport.hold([])
        await reading.value
        XCTAssertEqual(model.state?.hypervolt.signedIn, true)

        // Read before the save, answered after it.
        transport.hold(["GET"])
        reading = Task { await model.targetChanged(to: hub) }
        await waitUntil { transport.readCount == 3 }
        model.draft.chargeOrder.choose("ev", saved: model.state?.settings.chargeOrder)
        await model.apply(for: hub)
        transport.hold([])
        await reading.value
        XCTAssertEqual(model.draft.evPriority, "ev")
        XCTAssertFalse(model.hasChanges)

        // Read and answered while a save is on its way.
        transport.hold(["GET", "PUT"])
        transport.change(["maximum_import_kw": 8])
        reading = Task { await model.targetChanged(to: hub) }
        await waitUntil { transport.readCount == 4 }
        model.draft.octopusEnabled = true
        let saving = Task { await model.apply(for: hub) }
        await waitUntil { transport.saved.count == 2 }
        transport.hold(["PUT"])
        await reading.value
        XCTAssertNil(model.changedElsewhere)
        transport.hold([])
        await saving.value
        XCTAssertFalse(model.hasChanges)
    }

    // MARK: What a field goes back to, and what is applied

    private func clearedAndHidden(_ model: HubControlModel) {
        type([""], into: model)
        XCTAssertEqual(model.problem, "Battery's limit: enter a number above 0.")
        model.draft.chargeOrder.choose("ev", saved: model.state?.settings.chargeOrder)
        XCTAssertNil(model.problem)
    }

    /// 6 was applied over 3, and clearing the field brought back 3.
    func testAFieldClearedAfterASaveGoesBackToTheSavedFigure() async throws {
        let transport = try KeepingHub(["hypervolt_enabled": true, "battery_first_kw": 3])
        let model = await opened(transport)
        type(["", "6"], into: model)
        await model.apply(for: hub)
        XCTAssertEqual(transport.saved.last?["battery_first_kw"] as? Double, 6)
        clearedAndHidden(model)
        XCTAssertEqual(model.draft.batteryFirstKw, 6)
        XCTAssertEqual(model.state?.settings.batteryFirstKw, 6)
    }

    func testAFieldClearedDuringASaveGoesBackToTheFigureBeingSaved() async throws {
        let transport = try KeepingHub(["hypervolt_enabled": true, "battery_first_kw": 3])
        let model = await opened(transport)
        type(["6"], into: model)
        transport.hold(["PUT"])
        let saving = Task { await model.apply(for: hub) }
        await waitUntil { !transport.saved.isEmpty }
        type([""], into: model)
        transport.hold([])
        await saving.value
        clearedAndHidden(model)
        XCTAssertEqual(model.draft.batteryFirstKw, 6)
    }

    /// Nothing was saved, so the figure from before is still the right one.
    func testAFieldClearedAfterAFailedSaveGoesBackToTheFigureFromBefore() async throws {
        let transport = try KeepingHub(["hypervolt_enabled": true, "battery_first_kw": 3])
        let model = await opened(transport)
        type(["6"], into: model)
        transport.setReachable(false)
        await model.apply(for: hub)
        guard case .failed = model.applyState else { return XCTFail("saved") }
        XCTAssertEqual(model.draft.batteryFirstKw, 6)
        // Again, with the field cleared before the failure is known.
        transport.hold(["PUT"])
        let saving = Task { await model.apply(for: hub) }
        await waitUntil { model.applyState == .running }
        type([""], into: model)
        transport.hold([])
        await saving.value
        XCTAssertNotNil(model.problem, "the text typed since was dropped")
        type(["6"], into: model)

        model.revert()
        type(["6"], into: model)
        await model.apply(for: hub)
        clearedAndHidden(model)
        XCTAssertEqual(model.draft.batteryFirstKw, 3)
    }

    /// 1, on the way to 12, was applied by a click made on 6.
    func testAFigureTypedDuringTheReadWaitsForAnotherClick() async throws {
        let transport = try KeepingHub(["hypervolt_enabled": true, "battery_first_kw": 3])
        let model = await opened(transport)
        type(["6"], into: model)
        transport.hold(["GET"])
        let clicking = Task { await click(model) }
        await waitUntil { transport.readCount == 2 }
        type(["", "1"], into: model)
        transport.hold([])
        var applied = await clicking.value
        XCTAssertFalse(applied)
        XCTAssertEqual(transport.saved.count, 0)
        guard case let .failed(message) = model.applyOutcome else { return XCTFail("nothing was said") }
        XCTAssertTrue(message.contains("Apply again"), message)

        type(["12"], into: model)
        applied = await click(model)
        XCTAssertTrue(applied)
        XCTAssertEqual(transport.saved.last?["battery_first_kw"] as? Double, 12)
    }
}
