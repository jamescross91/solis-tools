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

        // Settings saved from elsewhere meanwhile are not taken with it.
        transport.answerReads(
            with: HubsTransport.newer(share: 30, live: Self.allLive)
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

        // Known now, so not asked a third time.
        let reads = transport.sent("GET").count
        _ = await model.prepareToApply(for: hub)
        XCTAssertEqual(transport.sent("GET").count, reads)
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

    func testOpeningTheFormAgainReadsWhatIsLiveUnlessThereIsAnEdit() async {
        let transport = HubsTransport(read: HubsTransport.newer(live: "[]"))
        let model = HubControlModel(transport: transport)
        let hub = target("hub-a.local", token: "token")
        await model.targetChanged(to: hub)
        transport.answerReads(with: HubsTransport.newer(live: Self.allLive))
        model.draft.chargeOrder.hasBatteryLimit = true
        await model.targetChanged(to: hub)
        XCTAssertEqual(transport.sent("GET").count, 1)

        model.revert()
        await model.targetChanged(to: hub)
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
}
