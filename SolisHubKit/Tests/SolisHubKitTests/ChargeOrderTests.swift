import Foundation
import XCTest

@testable import SolisHubKit

final class ChargeOrderTests: XCTestCase {
    private func order(
        _ priority: String = "battery", batteryKw: Double = 0, level: Int = 100, carKw: Double = 0,
        share: Int = 0
    ) -> ChargeOrderSettings {
        ChargeOrderSettings(
            evPriority: priority, batteryFirstKw: batteryKw, batteryFirstUntilPercent: level,
            evFirstKw: carKw, evSharePercent: share
        )
    }

    // MARK: Choosing an order

    func testChoosingToShareFillsInAShareAndLeavingItPutsTheSavedOneBack() {
        let saved = order()
        var edited = saved
        edited.choose("balanced", saved: saved)
        XCTAssertEqual(edited, order("balanced", share: 50))
        edited.sharePercent = 70
        edited.choose("battery", saved: saved)
        XCTAssertEqual(edited, saved)
    }

    /// Someone who looks at another order and comes back finds their own share,
    /// and none if they had none: it is not theirs to lose by looking.
    func testComingBackToASavedSharedOrderRestoresItsShare() {
        for share in [0, 30] {
            let saved = order("balanced", share: share)
            var edited = saved
            edited.choose("battery", saved: saved)
            edited.choose("balanced", saved: saved)
            XCTAssertEqual(edited, saved)
            edited.hasShare = true
            edited.sharePercent = 70
            edited.choose("ev", saved: saved)
            edited.choose("balanced", saved: saved)
            XCTAssertEqual(edited, saved)
        }
    }

    /// A hub from before the share refuses a settings file with one in it, so
    /// it must be possible to have none again, and to leave the order with none.
    func testAShareCanGoBackToOff() {
        var edited = order("balanced", share: 50)
        edited.hasShare = false
        XCTAssertEqual(edited, order("balanced"))
        let saved = edited
        edited.choose("battery", saved: saved)
        XCTAssertEqual(edited, order("battery"))
    }

    func testAShareAlreadySetIsNotReplaced() {
        let saved = order(share: 30)
        var edited = saved
        edited.choose("balanced", saved: saved)
        XCTAssertEqual(edited.evSharePercent, 30)
    }

    /// Someone who has run "Balanced" since before there was a share keeps it
    /// until they set one.
    func testAnExistingBalancedWithNoShareIsLeftAlone() {
        let saved = order("balanced")
        var edited = saved
        edited.choose("balanced", saved: saved)
        XCTAssertEqual(edited, saved)
        XCTAssertFalse(edited.hasShare)
        edited.hasShare = true
        XCTAssertEqual(edited.evSharePercent, 50)
    }

    func testFlippingTheOrderKeepsTheOtherOrdersRefinements() {
        let saved = order(batteryKw: 3.5, level: 80, carKw: 4.5)
        var edited = saved
        edited.choose("ev", saved: saved)
        XCTAssertEqual(edited, order("ev", batteryKw: 3.5, level: 80, carKw: 4.5))
        edited.choose("battery", saved: saved)
        XCTAssertEqual(edited, saved)
    }

    /// A 1 on the way to 1.5, and then another order: its field is gone, so
    /// nobody could correct it.
    func testAFigureOutOfRangeDoesNotOutliveItsField() {
        let edits: [(from: ChargeOrderSettings, to: String, edit: (inout ChargeOrderSettings) -> Void)] = [
            (order("battery", batteryKw: 6, level: 60, carKw: 5), "ev", { $0.batteryLimitKw = 26 }),
            (order("battery", batteryKw: 6, level: 60, carKw: 5), "ev", { $0.batteryLevelPercent = 6 }),
            (order("ev", batteryKw: 6, level: 60, carKw: 5), "battery", { $0.carLimitKw = 1 }),
            (order("balanced", batteryKw: 6, share: 40), "battery", { $0.sharePercent = 4 }),
        ]
        for (saved, next, edit) in edits {
            var edited = saved
            edit(&edited)
            XCTAssertNotNil(edited.problem)
            var greyed = edited
            greyed.putBackOutOfRange(saved: saved)
            XCTAssertEqual(greyed, saved)

            edited.choose(next, saved: saved)
            XCTAssertNil(edited.problem)
            edited.choose(saved.evPriority, saved: saved)
            XCTAssertEqual(edited, saved)
        }

        // Saved as off, so off is what it goes back to.
        let off = order("ev")
        var edited = off
        edited.hasCarLimit = true
        edited.carLimitKw = 1
        edited.choose("battery", saved: off)
        XCTAssertEqual(edited, order("battery"))

        // A figure that can be used is an edit, and is kept.
        edited = order("ev", carKw: 5)
        edited.carLimitKw = 7
        edited.choose("battery", saved: order("ev", carKw: 5))
        XCTAssertEqual(edited, order("battery", carKw: 7))
    }

    // MARK: Switches and figures

    /// A switch touched by mistake and touched again has changed nothing.
    func testASwitchTurnedOffAndOnAgainKeepsItsFigure() {
        let saved = order(batteryKw: 6, level: 60, carKw: 5, share: 30)
        var edited = saved
        edited.hasBatteryLimit = false
        edited.hasBatteryLevel = false
        edited.hasCarLimit = false
        edited.hasShare = false
        XCTAssertEqual(edited, order())
        // The greyed fields show what turning them on would bring back.
        XCTAssertEqual(edited.batteryLimitKw, 6)
        XCTAssertEqual(edited.batteryLevelPercent, 60)
        XCTAssertEqual(edited.carLimitKw, 5)
        XCTAssertEqual(edited.sharePercent, 30)
        edited.hasBatteryLimit = true
        edited.hasBatteryLevel = true
        edited.hasCarLimit = true
        edited.hasShare = true
        XCTAssertEqual(edited, saved)
    }

    /// The last figure is the last usable one, not a digit on the way to it.
    func testAHalfTypedFigureIsNotTheOneASwitchGoesBackTo() {
        var edited = order(batteryKw: 6, level: 60, carKw: 5, share: 30)
        for level in [1, 10, 100] {  // 100, a digit at a time
            edited.batteryLevelPercent = level
        }
        XCTAssertFalse(edited.hasBatteryLevel)
        edited.batteryLimitKw = 0.1
        edited.carLimitKw = 1
        edited.sharePercent = 4
        edited.hasBatteryLimit = false
        edited.hasCarLimit = false
        edited.hasShare = false
        edited.hasBatteryLimit = true
        edited.hasBatteryLevel = true
        edited.hasCarLimit = true
        edited.hasShare = true
        XCTAssertEqual(edited, order(batteryKw: 6, level: 60, carKw: 5, share: 30))

        edited.batteryLimitKw = 8
        edited.hasBatteryLimit = false
        edited.hasBatteryLimit = true
        XCTAssertEqual(edited.batteryFirstKw, 8)
    }

    /// A form edits the hub's settings, which hold only the five values
    /// themselves, so the figure has to survive in them between two clicks.
    func testTheHubsSettingsRememberAFigureWithoutSendingOrComparingIt() throws {
        let saved = try state(live: nil).settings
        var draft = saved
        draft.chargeOrder.hasCarLimit = true
        draft.chargeOrder.carLimitKw = 7
        draft.chargeOrder.hasCarLimit = false
        XCTAssertEqual(draft, saved)
        XCTAssertEqual(draft.chargeOrder.carLimitKw, 7)
        let sent = try JSONSerialization.jsonObject(with: JSONEncoder().encode(draft))
        XCTAssertEqual((sent as? [String: Any])?.count, 29)
        draft.chargeOrder.hasCarLimit = true
        XCTAssertEqual(draft.evFirstKw, 7)
    }

    /// Nor may a figure block Apply from a section that has been greyed.
    func testGreyedFieldsGoBackToWhatIsSaved() throws {
        var saved = try state(live: nil).settings
        saved.hypervoltEnabled = true
        saved.evFirstKw = 5
        var draft = saved
        draft.evFirstKw = 1
        draft.minimumVoltage = 300
        // Still on screen, and so left to the person.
        var shown = draft
        shown.putBackUnusableFigures(saved: saved)
        XCTAssertEqual(shown, draft)

        var noCharger = draft
        noCharger.hypervoltEnabled = false
        noCharger.putBackUnusableFigures(saved: saved)
        XCTAssertEqual(noCharger.evFirstKw, 5)
        XCTAssertEqual(noCharger.minimumVoltage, 300)

        draft.dynamicVoltageEnabled = false
        draft.putBackUnusableFigures(saved: saved)
        XCTAssertEqual(draft.evFirstKw, 5)
        XCTAssertEqual(draft.minimumVoltage, saved.minimumVoltage)
        XCTAssertEqual(draft.maximumVoltage, saved.maximumVoltage)
    }

    /// A screen reader reads the switch and the field one after the other.
    func testASwitchAndItsFieldHaveDifferentNames() {
        let names = [
            ChargeOrderWording.batteryLimit, ChargeOrderWording.batteryLimitFigure,
            ChargeOrderWording.batteryLevel, ChargeOrderWording.batteryLevelFigure,
            ChargeOrderWording.carLimit, ChargeOrderWording.carLimitFigure,
            ChargeOrderWording.share, ChargeOrderWording.shareFigure,
        ]
        XCTAssertEqual(Set(names).count, names.count)
    }

    func testASwitchStartsAtTheFigureShownAndWritesTheDefaultWhenTurnedOff() {
        var edited = order()
        XCTAssertFalse(edited.hasBatteryLimit)
        XCTAssertFalse(edited.hasBatteryLevel)
        XCTAssertFalse(edited.hasCarLimit)
        let shown = (edited.batteryLimitKw, edited.batteryLevelPercent, edited.carLimitKw)
        edited.hasBatteryLimit = true
        edited.hasBatteryLevel = true
        edited.hasCarLimit = true
        XCTAssertEqual(edited, order(batteryKw: 3, level: 80, carKw: 4))
        XCTAssertEqual(edited.batteryFirstKw, shown.0)
        XCTAssertEqual(edited.batteryFirstUntilPercent, shown.1)
        XCTAssertEqual(edited.evFirstKw, shown.2)

        edited.hasBatteryLimit = false
        edited.hasBatteryLevel = false
        edited.hasCarLimit = false
        XCTAssertEqual(edited, order())
    }

    /// A field can write its figure back when it loses the keyboard, with its
    /// switch already off. And 0 is typed on the way to 0.5.
    func testAFigureNeitherTurnsASwitchOnNorTurnsOneOff() {
        var edited = order()
        edited.batteryLimitKw = 5
        edited.batteryLevelPercent = 60
        edited.carLimitKw = 5
        edited.sharePercent = 60
        XCTAssertEqual(edited, order())

        edited = order(batteryKw: 3, level: 80, carKw: 4, share: 50)
        edited.batteryLimitKw = 0
        edited.carLimitKw = 0
        edited.sharePercent = 0
        XCTAssertEqual(edited, order(batteryKw: 3, level: 80, carKw: 4, share: 50))
        edited.batteryLimitKw = 0.5
        edited.batteryLevelPercent = 85
        edited.carLimitKw = 1.5
        edited.sharePercent = 90
        XCTAssertEqual(edited, order(batteryKw: 0.5, level: 85, carKw: 1.5, share: 90))
        // The one exception: "until 100%" is the same as never handing over.
        edited.batteryLevelPercent = 100
        XCTAssertFalse(edited.hasBatteryLevel)
    }

    func testEachRangeIsCheckedAndOffIsAlwaysAllowed() {
        XCTAssertNil(order().problem)
        XCTAssertNil(order(batteryKw: 0.5, level: 10, carKw: 1.5, share: 10).problem)
        XCTAssertNil(order(batteryKw: 25, level: 99, carKw: 25, share: 90).problem)
        for wrong in [
            order(batteryKw: 0.4), order(batteryKw: 25.1), order(batteryKw: .nan),
            order(level: 9), order(level: 101),
            order(carKw: 1.4), order(carKw: 25.1), order(share: 9), order(share: 91),
        ] {
            XCTAssertNotNil(wrong.problem, "\(wrong)")
        }
    }

    // MARK: Applying

    private func state(live: String?, restarted: Bool? = nil, control: Bool = true) throws -> HubSettingsState {
        var json = HubAdminClientTests.stateJSON
            .replacingOccurrences(
                of: "\"ev_priority\": \"ev\",",
                with: """
                    "ev_priority": "ev", "battery_first_kw": 0, "battery_first_until_percent": 100,
                    "ev_first_kw": 0, "ev_share_percent": 0,
                    """
            )
        if let live {
            json = json.replacingOccurrences(of: "\"source\":", with: "\"live_settings\": \(live), \"source\":")
        }
        if let restarted {
            json = json.replacingOccurrences(of: "\"source\":", with: "\"restarted\": \(restarted), \"source\":")
        }
        if !control {
            json = json.replacingOccurrences(
                of: "\"dynamic_voltage_enabled\": true", with: "\"dynamic_voltage_enabled\": false"
            )
        }
        return try StreamDecoder.makeJSONDecoder().decode(HubSettingsState.self, from: Data(json.utf8))
    }

    private static let allLive = """
        ["ev_priority", "battery_first_kw", "battery_first_until_percent", "ev_first_kw", "ev_share_percent"]
        """

    /// Each of the five on its own, so that one left out or crossed with
    /// another shows.
    func testEachSettingIsLiveExactlyWhenTheHubNamesIt() throws {
        let all = try state(live: Self.allLive)
        let edits: [(name: String, edit: (inout HubControlSettings) -> Void)] = [
            ("ev_priority", { $0.evPriority = "battery" }),
            ("battery_first_kw", { $0.batteryFirstKw = 3 }),
            ("battery_first_until_percent", { $0.batteryFirstUntilPercent = 80 }),
            ("ev_first_kw", { $0.evFirstKw = 4 }),
            ("ev_share_percent", { $0.evSharePercent = 50 }),
        ]
        for (name, edit) in edits {
            var draft = all.settings
            edit(&draft)
            XCTAssertEqual(all.appliesWithoutRestart(draft), true, name)
            let only = try state(live: "[\"\(name)\"]")
            XCTAssertEqual(only.appliesWithoutRestart(draft), true, name)
            let others = edits.map(\.name).filter { $0 != name }
            let without = try state(live: "[\"" + others.joined(separator: "\", \"") + "\"]")
            XCTAssertEqual(without.appliesWithoutRestart(draft), false, name)
        }
    }

    func testOneSettingThatIsNotLiveRestartsTheRest() throws {
        let hub = try state(live: Self.allLive)
        var draft = hub.settings
        draft.evPriority = "battery"
        draft.batteryFirstKw = 3
        XCTAssertEqual(hub.applyPrompt(for: draft), HubApplyPrompt(label: "Apply", warning: nil))
        draft.minimumVoltage = 210
        XCTAssertEqual(hub.appliesWithoutRestart(draft), false)
        let prompt = hub.applyPrompt(for: draft)
        XCTAssertEqual(prompt.label, "Apply and restart the hub's poller")
        XCTAssertNotNil(prompt.warning)
        // A setting this app has not heard of is no reason to call it live.
        let newer = try state(live: #"["ev_priority", "minimum_voltage"]"#)
        XCTAssertEqual(newer.appliesWithoutRestart(draft), false)
    }

    func testAHubThatDoesNotSayWhatIsLiveKeepsTheOlderWords() throws {
        let hub = try state(live: nil)
        var draft = hub.settings
        draft.evPriority = "battery"
        XCTAssertNil(hub.appliesWithoutRestart(draft))
        let prompt = hub.applyPrompt(for: draft)
        XCTAssertEqual(prompt.label, "Apply")
        XCTAssertTrue(try XCTUnwrap(prompt.warning).contains("An older one has to restart"))
        draft.batteryFirstKw = 3
        XCTAssertNil(hub.appliesWithoutRestart(draft))
        XCTAssertEqual(hub.applyPrompt(for: draft).label, "Apply and restart the hub's poller")
    }

    /// A hub cannot say what a poller takes until it has sent a sample, so an
    /// empty list is asked about again, unless control is off and it is right.
    func testAnEmptyListIsReadAgainOnlyWithControlOn() throws {
        XCTAssertTrue(try state(live: "[]").liveSettingsMayBeOutOfDate)
        XCTAssertFalse(try state(live: "[]", control: false).liveSettingsMayBeOutOfDate)
        XCTAssertFalse(try state(live: Self.allLive).liveSettingsMayBeOutOfDate)
        XCTAssertFalse(try state(live: nil).liveSettingsMayBeOutOfDate)
    }

    func testReadingAgainTakesOnlyWhatIsLiveAndTheAccounts() throws {
        let before = try state(live: "[]", restarted: true)
        let json = HubAdminClientTests.stateJSON
            .replacingOccurrences(of: "\"minimum_voltage\": 212.0", with: "\"minimum_voltage\": 220.0")
            .replacingOccurrences(of: "\"signed_in\": true", with: "\"signed_in\": false")
            .replacingOccurrences(of: "\"source\":", with: "\"live_settings\": [\"ev_priority\"], \"source\":")
        let later = try StreamDecoder.makeJSONDecoder().decode(HubSettingsState.self, from: Data(json.utf8))
        XCTAssertNotEqual(later.settings, before.settings)
        XCTAssertNotEqual(later.hypervolt, before.hypervolt)
        let after = before.takingLiveSettings(from: later)
        XCTAssertEqual(after.settings, before.settings)
        XCTAssertEqual(after.source, before.source)
        XCTAssertEqual(after.liveSettings, ["ev_priority"])
        XCTAssertEqual(after.hypervolt, later.hypervolt)
        XCTAssertEqual(after.octopus, later.octopus)
    }

    /// Not told is not the same as told that nothing is live.
    func testAHubThatCouldNotBeAskedAgainMayHaveToRestart() throws {
        let hub = try state(live: "[]")
        var draft = hub.settings
        draft.chargeOrder.choose("battery", saved: hub.settings.chargeOrder)
        draft.chargeOrder.hasBatteryLimit = true
        XCTAssertEqual(hub.applyPrompt(for: draft).label, "Apply and restart the hub's poller")
        let softer = hub.applyPrompt(for: draft, couldNotReadAgain: true)
        XCTAssertEqual(softer.label, "Apply")
        XCTAssertTrue(try XCTUnwrap(softer.warning).contains("may have to restart"))
        // Anything else restarts whatever the poller would have said.
        draft.minimumVoltage = 210
        XCTAssertEqual(
            hub.applyPrompt(for: draft, couldNotReadAgain: true).label, "Apply and restart the hub's poller"
        )
    }

    /// The hub reads Octopus itself, so with control off this restarts nothing
    /// and is in use at once.
    func testOctopusAloneWithControlOffRestartsNothingAndIsInUse() throws {
        for live in ["[]", nil] as [String?] {
            let hub = try state(live: live, control: false)
            var draft = hub.settings
            draft.octopusEnabled.toggle()
            XCTAssertEqual(hub.applyPrompt(for: draft), HubApplyPrompt(label: "Apply", warning: nil))
            draft.minimumVoltage = 210
            XCTAssertNotNil(hub.applyPrompt(for: draft).warning)
        }
        let saved = try state(live: "[]", restarted: false, control: false)
        var previous = saved.settings
        previous.octopusEnabled.toggle()
        XCTAssertEqual(saved.saveConfirmation(replacing: previous), "Saved. In use now.")
        previous.hypervoltEnabled.toggle()
        XCTAssertEqual(saved.saveConfirmation(replacing: previous), "Saved.")

        // With control on the poller is given it, by starting again.
        let on = try state(live: Self.allLive)
        var draft = on.settings
        draft.octopusEnabled.toggle()
        XCTAssertNotNil(on.applyPrompt(for: draft).warning)
    }

    func testTheAnswerToASaveSaysWhatHappened() throws {
        let live = try state(live: Self.allLive, restarted: false)
        var previous = live.settings
        previous.evPriority = "battery"
        XCTAssertEqual(live.saveConfirmation(replacing: previous), "Saved. In use now.")
        XCTAssertEqual(
            live.saveConfirmation(replacing: live.settings),
            "Saved. The hub was already running these settings."
        )
        let restarted = try state(live: Self.allLive, restarted: true)
        XCTAssertTrue(
            restarted.saveConfirmation(replacing: previous).contains("restarting with these settings")
        )
        // Saved for later: with control off nothing runs on them.
        let off = try state(live: "[]", restarted: false, control: false)
        var before = off.settings
        before.evPriority = "battery"
        XCTAssertEqual(
            off.saveConfirmation(replacing: before),
            "Saved. The hub will use these settings when dynamic control is on."
        )
    }

    // MARK: Settings changed elsewhere

    /// Every setting on its own, by its name on the wire, so that one added
    /// later and left out of the move shows here.
    func testEachSettingThatWasEditedIsKeptAndTheRestAreTheHubs() throws {
        let base = try state(live: Self.allLive).settings
        let encoder = JSONEncoder()
        encoder.keyEncodingStrategy = .convertToSnakeCase
        let fields = try XCTUnwrap(
            JSONSerialization.jsonObject(with: encoder.encode(base)) as? [String: Any]
        )
        XCTAssertEqual(fields.count, 29)
        /// `base` with `names` changed, by an amount that says who did it.
        func changing(_ names: some Sequence<String>, by amount: Int) throws -> HubControlSettings {
            var changed = fields
            for name in names {
                switch try XCTUnwrap(fields[name]) {
                case let text as String: changed[name] = "\(text)\(amount)"
                case let number as NSNumber where name.hasSuffix("_enabled"): changed[name] = !number.boolValue
                case let number as NSNumber: changed[name] = number.intValue + amount
                default: XCTFail(name)
                }
            }
            return try StreamDecoder.makeJSONDecoder().decode(
                HubControlSettings.self, from: JSONSerialization.data(withJSONObject: changed)
            )
        }
        for name in fields.keys {
            let edit = try changing([name], by: 1)
            XCTAssertNotEqual(edit, base, name)
            let others = fields.keys.filter { $0 != name }
            let later = try changing(others, by: 2)
            let both = edit.movingEdit(from: base, onto: later)
            XCTAssertNotEqual(both, later, name)
            // Taking the hub's changes off again leaves the edit alone.
            XCTAssertEqual(both.movingEdit(from: later, onto: base), edit, name)
            // Changed in both places, the person's is kept.
            XCTAssertEqual(edit.movingEdit(from: base, onto: try changing([name], by: 2)), edit, name)
        }
        let later = try changing(fields.keys, by: 2)
        XCTAssertEqual(base.movingEdit(from: base, onto: later), later)
    }

    func testAnEditIsNotMovedToASettingTheHubDoesNotKnow() throws {
        let base = try state(live: Self.allLive).settings
        var draft = base
        draft.chargeOrder.choose("battery", saved: base.chargeOrder)
        draft.chargeOrder.hasBatteryLimit = true
        draft.chargeOrder.batteryLimitKw = 6
        draft.chargeOrder.hasBatteryLimit = false
        draft.chargeOrder.hasBatteryLimit = true
        // The hub was put back to an older version.
        var later = base
        later.batteryFirstKw = nil
        let moved = draft.movingEdit(from: base, onto: later)
        XCTAssertEqual(moved.evPriority, "battery")
        XCTAssertNil(moved.batteryFirstKw)
        // A switch's last figure is the form's own memory.
        XCTAssertEqual(moved.chargeOrder.batteryLimitKw, 6)
    }

    func testAMovedEditIsPointedOutOnlyWhenThereIsOne() throws {
        let before = try state(live: Self.allLive)
        let later = try StreamDecoder.makeJSONDecoder().decode(
            HubSettingsState.self,
            from: Data(
                HubAdminClientTests.stateJSON
                    .replacingOccurrences(of: "\"maximum_import_kw\": 23.0", with: "\"maximum_import_kw\": 8.0")
                    .utf8
            )
        )
        var draft = before.settings
        XCTAssertEqual(
            before.movingEdit(draft, onto: later), HubMovedEdit(draft: later.settings, notice: nil)
        )
        draft.minimumVoltage = 210
        XCTAssertEqual(before.movingEdit(draft, onto: before), HubMovedEdit(draft: draft, notice: nil))
        let moved = before.movingEdit(draft, onto: later)
        XCTAssertEqual(moved.draft.maximumImportKw, 8)
        XCTAssertEqual(moved.draft.minimumVoltage, 210)
        XCTAssertTrue(try XCTUnwrap(moved.notice).contains("your changes kept"))
        // The same change made in both places leaves nothing to apply.
        var same = before.settings
        same.maximumImportKw = 8
        let done = before.movingEdit(same, onto: later)
        XCTAssertEqual(done.draft, later.settings)
        XCTAssertTrue(try XCTUnwrap(done.notice).contains("nothing to apply"))
    }

    /// Its field is no longer on screen, so nobody could correct it, and it
    /// would block Apply.
    func testAHalfTypedFigureGoesWhenTheOrderWasChangedElsewhere() throws {
        let cases: [(from: String, to: String, type: (inout HubControlSettings) -> Void)] = [
            ("battery", "ev", { $0.batteryFirstKw = 30 }),
            ("battery", "ev", { $0.batteryFirstUntilPercent = 5 }),
            ("ev", "battery", { $0.evFirstKw = 1 }),
            ("balanced", "ev", { $0.evSharePercent = 5 }),
        ]
        let hub = try state(live: Self.allLive)
        func holding(_ settings: HubControlSettings) -> HubSettingsState {
            HubSettingsState(
                settings: settings, source: hub.source, exportControlValidated: hub.exportControlValidated,
                hypervolt: hub.hypervolt, octopus: hub.octopus, restarted: nil,
                liveSettings: hub.liveSettings, message: nil
            )
        }
        for (from, to, type) in cases {
            var base = hub.settings
            base.evPriority = from
            let before = holding(base)
            var draft = base
            type(&draft)
            draft.minimumVoltage = 210
            XCTAssertNotNil(draft.chargeOrder.problem, from)

            var other = base
            other.evPriority = to
            let moved = before.movingEdit(draft, onto: holding(other)).draft
            var expected = other
            expected.minimumVoltage = 210
            XCTAssertEqual(moved, expected, from)
            XCTAssertNil(moved.chargeOrder.problem, from)

            // With the order left alone the field is still there to correct.
            other = base
            other.maximumImportKw = 8
            let kept = before.movingEdit(draft, onto: holding(other)).draft
            XCTAssertNotNil(kept.chargeOrder.problem, from)
        }
    }

    /// Nobody knows what is being replaced, so nothing goes in unasked.
    func testEveryPromptWarnsWhenTheHubDidNotAnswer() throws {
        let edits: [(inout HubControlSettings) -> Void] = [
            { $0.evPriority = "battery" }, { $0.minimumVoltage = 210 }, { $0.octopusEnabled.toggle() },
        ]
        for (live, control) in [(Self.allLive, true), ("[]", true), ("[]", false), (nil, true)] as [(String?, Bool)] {
            let hub = try state(live: live, control: control)
            for edit in edits {
                var draft = hub.settings
                edit(&draft)
                let warning = try XCTUnwrap(hub.applyPrompt(for: draft, couldNotReadAgain: true).warning)
                XCTAssertTrue(warning.contains("did not answer"), warning)
            }
        }
        let hub = try state(live: Self.allLive)
        var draft = hub.settings
        draft.evPriority = "battery"
        let prompt = hub.applyPrompt(for: draft, couldNotReadAgain: true)
        XCTAssertEqual(prompt.label, "Apply")
        XCTAssertTrue(try XCTUnwrap(prompt.warning).contains("may have to restart"))
    }
}
